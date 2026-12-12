"""Provider-pinned reads and the actual PostgreSQL/media/draft transaction boundary."""

import base64
import hashlib
import io
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import httpx2 as httpx
import pytest
from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.database import Base, Database
from app.modules.auth.models import User
from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.content.collaboration.document import seed
from app.modules.content.collaboration.models import CollaborationDocument
from app.modules.content.draft_models import ContentDraft
from app.modules.content.draft_schemas import DraftBlock, DraftCreate, DraftFields, DraftSave
from app.modules.content.draft_service import DraftService
from app.modules.content.models import Content, SiteSettings
from app.modules.content.version_service import snapshot_fields
from app.modules.media.models import MediaAsset, MediaUploadReceipt
from app.modules.media.schemas import MediaItem, MediaUpload
from app.modules.media.service import MediaService
from app.plugins.git_blog_sync.bindings import GitBlogSyncBinding
from app.plugins.git_blog_sync.config import SyncSource
from app.plugins.git_blog_sync.patterns import matches_markdown, validate_patterns
from app.plugins.git_blog_sync.sync import SyncResult, synchronize
from app.plugins.git_blog_sync.transport import Blob, RepositoryReader, Snapshot, SyncError


def rule(provider: str = "github") -> SyncSource:
    return SyncSource(
        uuid4(),
        "gitee" if provider == "gitee" else "github",
        "org/blog",
        "docs/v1",
        ("README.md", "docs/**/*.md", "!docs/private/**"),
        "fixture-token",
    )


def test_path_rules_use_directory_segments_and_exclusions() -> None:
    patterns = validate_patterns(rule().paths)
    for name in ["README.md", "docs/readme.md", "docs/nested/deep/readme.md"]:
        assert matches_markdown(name, patterns)
    for name in ["other/README.md", "docs/private/x.md", "docs/a.png", "docs/n/deep.txt"]:
        assert not matches_markdown(name, patterns)
    assert not matches_markdown("docs/deep/a.md", ("docs/*.md",))
    for invalid in [("../*.md",), ("!ignore.md",), ("docs//a.md",), ("a**b.md",)]:
        with pytest.raises(ValueError):
            validate_patterns(invalid)


@pytest.mark.anyio
@pytest.mark.parametrize("provider", ["github", "gitee"])
async def test_reads_only_pinned_provider_objects(provider: str) -> None:
    commit, tree_sha, oid = "a" * 40, "b" * 40, "c" * 40
    observed = []

    def handler(request: httpx.Request) -> httpx.Response:
        observed.append(request)
        assert request.url.host == ("gitee.com" if provider == "gitee" else "api.github.com")
        assert request.headers["Authorization"] == (
            "token fixture-token" if provider == "gitee" else "Bearer fixture-token"
        )
        assert "fixture-token" not in str(request.url)
        path = request.url.path
        data: dict[str, object]
        if "/branches/" in path:
            data = {
                "name": "docs/v1",
                "commit": {"sha": commit, "commit": {"tree": {"sha": tree_sha}}},
            }
        elif path.endswith("/git/trees/" + tree_sha):
            data = {
                "sha": tree_sha,
                "truncated": False,
                "tree": [
                    {"type": "blob", "mode": "100644", "path": "README.md", "size": 4, "sha": oid},
                    {"type": "blob", "mode": "120000", "path": "linked.md", "sha": oid},
                    {"type": "commit", "mode": "160000", "path": "embedded", "sha": oid},
                ],
            }
        else:
            assert path.endswith("/git/blobs/" + oid)
            data = {"content": base64.b64encode(b"data").decode(), "encoding": "base64", "sha": oid}
        return httpx.Response(200, json=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        reader = RepositoryReader(client, rule(provider))
        tree = await reader.snapshot()
        assert tree.commit == commit and set(tree.files) == {"README.md"}
        assert await reader.read_blob(tree.files["README.md"], 4) == b"data"
        with pytest.raises(SyncError):
            await reader.read_blob(tree.files["README.md"], 3)
    assert len(observed) == 3


@pytest.mark.anyio
async def test_truncated_tree_and_cross_origin_redirect_are_refused() -> None:
    async def run(response: httpx.Response) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.host == "api.github.com"
            if "/branches/" in request.url.path:
                return httpx.Response(200, json={"name": "docs/v1", "commit": {"sha": "a" * 40}})
            return response

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(SyncError):
                await RepositoryReader(client, rule()).snapshot()

    await run(httpx.Response(200, json={"tree": [], "truncated": True}))
    await run(httpx.Response(302, headers={"location": "https://elsewhere.example/tree"}))


def png(color: str) -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (2, 2), color).save(output, format="PNG")
    return output.getvalue()


@pytest.mark.anyio
async def test_pinned_markdown_private_images_and_manual_draft_conflict(
    disposable_postgres: str,
    test_settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from migrations import model_metadata  # noqa: F401

    config = Settings.model_validate(
        {
            **test_settings.model_dump(),
            "database": {"url": disposable_postgres},
            "media": {"uploads_path": str(tmp_path / "media")},
        }
    )
    source = rule()
    data = {
        "README.md": b"# Repo\n\n![logo](images/a.png)\n\n`![example](missing.png)`",
        "images/a.png": png("red"),
        "docs/private/x.md": b"# secret",
        "docs/extra/b.md": b"# B\n![same](../../images/a.png)",
    }

    blob_reads: list[str] = []

    async def snapshot(reader: RepositoryReader) -> Snapshot:
        return Snapshot(
            "a" * 40, {p: Blob(hashlib.sha256(v).hexdigest(), len(v)) for p, v in data.items()}
        )

    async def read_blob(reader: RepositoryReader, blob: Blob, limit: int) -> bytes:
        path = next(p for p, v in data.items() if hashlib.sha256(v).hexdigest() == blob.sha)
        found = data[path]
        blob_reads.append(path)
        assert len(found) <= limit
        return found

    monkeypatch.setattr(RepositoryReader, "snapshot", snapshot)
    monkeypatch.setattr(RepositoryReader, "read_blob", read_blob)
    db = Database(disposable_postgres)
    try:
        async with db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with db.session() as s, s.begin():
            user = User(
                username="editor",
                display_name="Editor",
                password_hash="fixture",
                role="admin",
                created_at=datetime.now(UTC),
            )
            s.add(user)
            s.add(
                SiteSettings(
                    id=1,
                    data={
                        "name": "Blog",
                        "description": "",
                        "author": "Editor",
                        "avatar_url": None,
                        "hero_url": None,
                        "hero_title": "",
                        "hero_subtitle": "",
                        "notice": "",
                    },
                )
            )
            await s.flush()
            actor = Actor.browser(user)
            unrelated = await DraftService(s, config).mutate(
                "create",
                DraftCreate(
                    type_id="article",
                    operation_id=uuid4(),
                    fields=DraftFields(
                        title="Repo", body=[DraftBlock(id=uuid4(), content="local")]
                    ),
                ),
                actor,
                commit=False,
            )

        async def run(current: SyncSource = source) -> SyncResult:
            async with db.session() as s, s.begin():
                return await synchronize(s, config, current, actor)

        # A timeout after the native workflow accepts an image must resume its receipt.
        native_upload = MediaService.upload_media

        async def interrupted(
            media: MediaService, payload: MediaUpload, data: bytes, owner: UUID
        ) -> MediaItem:
            await native_upload(media, payload, data, owner)
            raise AuthFailure(503, 50331, "资源仍在处理")

        with monkeypatch.context() as patch:
            patch.setattr(MediaService, "upload_media", interrupted)
            with pytest.raises(SyncError, match="50331"):
                await run()
        assert (await run()).created == 2
        async with db.session() as s, s.begin():
            legacy = await s.get(
                GitBlogSyncBinding, (source.provider, source.repository, source.branch, "README.md")
            )
            assert legacy is not None
            legacy.image_paths = None
        blob_reads.clear()
        assert (await run()).unchanged == 2 and blob_reads == ["README.md"]
        blob_reads.clear()
        first = await run()
        assert blob_reads == []
        narrowed = replace(source, paths=("README.md",))
        assert (await run(narrowed)).unchanged == 1 and not blob_reads
        assert (first.created, first.updated, first.unchanged) == (0, 0, 2)

        async def linked(s: AsyncSession, path: str) -> ContentDraft:
            binding = await s.get(
                GitBlogSyncBinding, (source.provider, source.repository, source.branch, path)
            )
            assert binding
            row = await s.get(ContentDraft, binding.draft_id)
            assert row
            return row

        async with db.session() as s, s.begin():
            doc = await linked(s, "README.md")
            assert doc.id != unrelated.id and doc.published_revision is None and doc.title == "Repo"
            assert "`![example](missing.png)`" in doc.body[0]["content"]
            asset = await s.scalar(select(MediaAsset))
            assert asset and asset.status == "ready"
            assert f"site://media/{asset.id}" in doc.body[0]["content"]
            first_image = asset.id
            receipt = await s.scalar(select(MediaUploadReceipt))
            assert receipt and receipt.workflow and receipt.workflow["phase"] == "ready"
            assert await s.scalar(select(func.count()).select_from(MediaUploadReceipt)) == 1
            assert await s.scalar(select(func.count()).select_from(Content)) == 0
            await DraftService(s, config).mutate(
                "publish",
                DraftSave(
                    id=doc.id,
                    expected_revision=doc.revision,
                    operation_id=uuid4(),
                    fields=snapshot_fields(doc),
                ),
                actor,
                commit=False,
            )
            # An opened, unmodified collaborative editor still accepts later source changes.
            state = seed(snapshot_fields(doc), source_first=True).get_update()
            s.add(
                CollaborationDocument(
                    draft_id=doc.id,
                    epoch=uuid4(),
                    committed_seq=0,
                    initial_seq=0,
                    source_first=True,
                    state=state,
                    initial_state=state,
                    media_ids=[],
                    updated_at=datetime.now(UTC),
                )
            )
        data["images/a.png"] = png("blue")
        assert (await run()).updated == 2
        async with db.session() as s, s.begin():
            doc = await linked(s, "README.md")
            assert str(first_image) not in doc.body[0]["content"]
            other = await linked(s, "docs/extra/b.md")
            await DraftService(s, config).mutate(
                "save",
                DraftSave(
                    id=other.id,
                    expected_revision=other.revision,
                    operation_id=uuid4(),
                    fields=DraftFields(
                        title="Manually edited",
                        body=[DraftBlock(id=uuid4(), content="handwritten")],
                    ),
                ),
                actor,
                commit=False,
            )
            published = await s.get(Content, doc.id)
            assert published and str(first_image) in str(published.content)
            assert published.publication_status == "published"
        data["docs/extra/b.md"] = b"# changed upstream"
        del data["README.md"]
        data["docs/moved.md"] = b"# Moved"
        result = await run()
        assert result.conflicts == ("docs/extra/b.md",) and result.created == 1
        async with db.session() as s:
            assert (await linked(s, "README.md")).deleted_at is None
            assert (await linked(s, "docs/extra/b.md")).body[0]["content"] == "handwritten"
            original = await s.get(ContentDraft, unrelated.id)
            assert original and original.body[0]["content"] == "local"
    finally:
        await db.close()
