"""Immutable complete public releases; private working drafts never enter this table."""

import hashlib
import json
from typing import Any
from uuid import UUID

from sqlalchemy import Integer
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class ContentRelease(Base):
    __tablename__ = "content_releases"
    source_epoch: Mapped[UUID] = mapped_column(primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    # Legacy releases have no index. Keep the original snapshot for delivery and rollback.
    receipt_index: Mapped[dict[str, str] | None] = mapped_column(
        JSONB(none_as_null=True), deferred=True
    )


def receipt_index(snapshot: dict[str, Any]) -> dict[str, str]:
    """Include every rendered field and that item's comments, independent of JSON key order."""
    comments = snapshot["comments"]
    return {
        item["id"]: hashlib.sha256(
            json.dumps(
                [item, comments.get(item["id"])],
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode()
        ).hexdigest()
        for item in snapshot["contents"]
    }
