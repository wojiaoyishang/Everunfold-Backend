import hashlib
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4, uuid5

import pytest
from sqlalchemy import func, select

from app.core.config import Settings
from app.core.database import Base, Database
from app.modules.auth.avatar_models import UserAvatar
from app.modules.auth.avatar_service import avatar_signature
from app.modules.auth.models import User
from app.modules.auth.service import AuthFailure
from app.modules.media.models import MediaAsset, MediaUploadReceipt
from app.modules.media.receive import receive_upload, staging_directory, temporary_upload
from app.modules.media.schemas import MediaUpload
from app.modules.media.service import MediaService
from app.modules.media.staging_recovery import RETENTION, maintain_staging
from app.modules.media.storage import LocalObjectStorage
from app.modules.media.upload_limits import require_upload_size
from app.modules.media.upload_validation import validate_upload
from app.modules.media.upload_workflow import reconcile_uploads


@pytest.mark.anyio
async def test_receive_cleanup_digest_and_streamed_validation(tmp_path: Path) -> None:
    root = tmp_path / "uploads"
    pieces = [b"x" * 512_000, b"y" * 512_000]

    async def chunks() -> AsyncIterator[bytes]:
        for piece in pieces:
            yield piece

    async with receive_upload(root, uuid4(), chunks(), lambda n: require_upload_size(n, 1)) as data:
        assert data.size == sum(map(len, pieces))
        assert data.digest == hashlib.sha256(b"".join(pieces)).hexdigest()
        assert avatar_signature("filename.png", data) == avatar_signature(
            "filename.png", b"".join(pieces)
        )
        with patch.object(Path, "read_bytes", side_effect=AssertionError("reads entire file")):
            assert validate_upload(data, "test.bin", "library")[:2] == (
                "application/octet-stream",
                "bin",
            )
            LocalObjectStorage(root).publish("test/original.bin", data, data.digest)
    assert not list(staging_directory(root).iterdir())
    assert (root / "test/original.bin").read_bytes() == b"".join(pieces)
    with pytest.raises(AuthFailure):
        async with receive_upload(root, None, chunks(), lambda n: require_upload_size(n, 0)):
            pytest.fail("should have rejected oversize input")
    assert not list(staging_directory(root).iterdir())

    async def disconnect() -> AsyncIterator[bytes]:
        yield b"x"
        raise ConnectionError("fixture")

    with pytest.raises(ConnectionError):
        async with receive_upload(root, None, disconnect(), lambda _: None):
            pytest.fail("should have raised")
    assert not list(staging_directory(root).iterdir())


@pytest.mark.anyio
async def test_reconcile_interrupted_publications_and_clean_idle_parts(
    disposable_postgres: str, test_settings: Settings, tmp_path: Path
) -> None:
    from migrations import model_metadata  # noqa: F401

    config = Settings.model_validate(
        {
            **test_settings.model_dump(),
            "database": {"url": disposable_postgres},
            "media": {"uploads_path": str(tmp_path / "uploads")},
        }
    )
    db = Database(disposable_postgres)
    actor = uuid4()
    upload_id = uuid4()
    stale = datetime.now(UTC) - RETENTION - timedelta(minutes=1)
    storage = LocalObjectStorage(config.uploads_directory)
    parts = staging_directory(storage.root)
    parts.mkdir(parents=True)
    content = b"fully received"
    digest = hashlib.sha256(content).hexdigest()
    owners = {
        case: uuid4()
        for case in ("original", "part", "missing", "busy", "mismatch", "avatar", "fresh")
    }
    owners["original"] = uuid5(actor, str(upload_id))

    try:
        async with db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with db.session() as session:
            session.add(
                User(
                    id=actor,
                    username="media",
                    display_name="Media",
                    role="admin",
                    password_hash="fixture",
                    created_at=stale,
                )
            )
            await session.commit()
            for case, identity in owners.items():
                key = f"2026/01/{identity}/original.bin"
                asset = MediaAsset(
                    id=identity,
                    uploader_id=actor,
                    filename=f"{case}.bin",
                    object_key=key,
                    sha256=digest,
                    mime="application/octet-stream",
                    size=len(content),
                    purpose="avatar" if case == "avatar" else "library",
                    status="staging",
                    created_at=datetime.now(UTC) if case == "fresh" else stale,
                )
                session.add(asset)
                await session.flush()
                session.add(
                    MediaUploadReceipt(
                        id=identity, asset_id=identity, signature="f" * 64, reused=False
                    )
                )
                if case in {"original", "avatar", "mismatch"}:
                    payload = b"wrong" if case == "mismatch" else content
                    storage.publish(key, payload, hashlib.sha256(payload).hexdigest())
                if case == "avatar":
                    session.add(
                        UserAvatar(
                            id=identity,
                            user_id=actor,
                            filename="avatar.webp",
                            signature="x",
                            created_at=stale,
                        )
                    )
            await session.commit()
        part = parts / f"{owners['part']}.{uuid4()}.part"
        part.write_bytes(content)
        os.utime(part, times=(stale.timestamp(), stale.timestamp()))
        orphan = parts / f"{uuid4()}.part"
        orphan.write_bytes(b"abandoned legacy input")
        os.utime(orphan, times=(stale.timestamp(), stale.timestamp()))
        with temporary_upload(storage.root, owners["busy"]) as (active, _):
            os.utime(active, times=(stale.timestamp(), stale.timestamp()))
            assert (await maintain_staging(config))[
                "processed"
            ] == 7  # Six receipts and one orphan.
            assert part.exists() and active.exists() and not orphan.exists()
            await reconcile_uploads(config)
            assert not part.exists() and active.exists()
        async with db.session() as session:
            rows = {a.id: a for a in await session.scalars(select(MediaAsset))}
            for case in ("original", "part", "avatar"):
                assert rows[owners[case]].status == "ready"
                assert storage.matches(rows[owners[case]].object_key, digest)
            for case in ("busy", "fresh"):
                assert rows[owners[case]].status == "staging"
            assert rows[owners["missing"]].status == "failed"
            assert rows[owners["missing"]].purged_at is not None
            assert rows[owners["mismatch"]].status == "failed"
            assert storage.path(rows[owners["mismatch"]].object_key).read_bytes() == b"wrong"
            avatar = await session.get(UserAvatar, owners["avatar"])
            assert avatar and avatar.asset_id == owners["avatar"]
            assert await session.scalar(select(func.count()).select_from(MediaUploadReceipt)) == 7
            assert (
                await MediaService(session, config).upload_status(str(upload_id), actor)
            ).status == "ready"
            bad_retry = MediaUpload(upload_id=str(upload_id), filename="different.bin")
            with pytest.raises(AuthFailure) as conflict:
                await MediaService(session, config).start_upload_media(bad_retry, b"other", actor)
            assert conflict.value.status == 409
    finally:
        await db.close()
