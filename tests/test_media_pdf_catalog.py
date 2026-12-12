from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.core.database import Base, Database
from app.modules.media.models import MediaAsset
from app.modules.media.schemas import MediaQuery
from app.modules.media.service import MediaService


@pytest.mark.anyio
async def test_pdf_filter_precedes_count_and_pagination(
    disposable_postgres: str, test_settings: Settings
) -> None:
    db = Database(disposable_postgres)
    try:
        async with db.engine.begin() as connection:
            await connection.run_sync(Base.metadata.tables[MediaAsset.__tablename__].create)
        now = datetime.now(UTC)
        types = [
            ("application/pdf", "label.data"),
            ("application/octet-stream", "older.PDF"),
            ("image/jpeg", "wrong.pdf"),
            *[("application/octet-stream", f"file-{n}.txt") for n in range(60)],
        ]
        async with db.session() as session:
            for i, (mime, name) in enumerate(types):
                identity = uuid4()
                session.add(
                    MediaAsset(
                        id=identity,
                        uploader_id=uuid4(),
                        filename=name,
                        mime=mime,
                        size=1,
                        sha256="0" * 64,
                        object_key=str(identity),
                        title="shared title",
                        created_at=now + timedelta(seconds=i),
                        status="ready",
                    )
                )
            await session.commit()
            catalog = await MediaService(session, test_settings).catalog_media(
                MediaQuery(kind="pdf", query="shared")
            )
            assert catalog.total == 2
            assert [i.label for i in catalog.items] == ["older.PDF", "label.data"]
            assert all(i.kind == "file" for i in catalog.items)
    finally:
        await db.close()
