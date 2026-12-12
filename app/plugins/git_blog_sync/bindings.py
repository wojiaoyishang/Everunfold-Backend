"""Bind only drafts the synchronizer actually created to their repository source."""

from uuid import UUID

from sqlalchemy import ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class GitBlogSyncBinding(Base):
    __tablename__ = "git_blog_sync_bindings"

    provider: Mapped[str] = mapped_column(String(16), primary_key=True)
    repository: Mapped[str] = mapped_column(String(255), primary_key=True)
    branch: Mapped[str] = mapped_column(String(255), primary_key=True)
    path: Mapped[str] = mapped_column(Text, primary_key=True)
    draft_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_drafts.id", ondelete="CASCADE"), unique=True
    )
    revision: Mapped[int]
    digest: Mapped[str] = mapped_column(String(64))
    image_paths: Mapped[list[str] | None] = mapped_column(JSONB(none_as_null=True))
