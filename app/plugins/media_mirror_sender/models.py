"""Durable desired state and backfill progress for each media replica."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class MediaMirrorDelivery(Base):
    __tablename__ = "media_mirror_deliveries"
    __table_args__ = (Index("ix_media_mirror_due", "source_epoch", "next_attempt_at"),)

    node_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_epoch: Mapped[UUID] = mapped_column(primary_key=True)
    object_key: Mapped[str] = mapped_column(String(256), primary_key=True)
    event_id: Mapped[UUID] = mapped_column()
    revision: Mapped[int] = mapped_column(Integer)
    mime: Mapped[str] = mapped_column(String(64))
    filename: Mapped[str] = mapped_column(String(160))
    size: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    visibility: Mapped[str] = mapped_column(String(8))
    operation: Mapped[str] = mapped_column(String(10))
    attempts: Mapped[int] = mapped_column(Integer)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease: Mapped[UUID | None] = mapped_column()
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(String(48))


class MediaMirrorScan(Base):
    __tablename__ = "media_mirror_scans"

    node_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_epoch: Mapped[UUID] = mapped_column(primary_key=True)
    # Keep the existing column and checkpoints; custom locations store a binding digest here.
    receiver_url: Mapped[str] = mapped_column(String(512))
    after_id: Mapped[UUID | None] = mapped_column()
    next_scan_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MediaMirrorFullSync(Base):
    __tablename__ = "media_mirror_full_syncs"
    __table_args__ = (
        Index("ix_media_mirror_full_sync_latest", "node_id", "source_epoch", "started_at"),
        Index(
            "uq_media_mirror_full_sync_active",
            "node_id",
            "source_epoch",
            unique=True,
            postgresql_where=text("finished_at IS NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    node_id: Mapped[str] = mapped_column(String(64))
    source_epoch: Mapped[UUID] = mapped_column()
    binding_hash: Mapped[str] = mapped_column(String(64))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")


class MediaMirrorFullSyncItem(Base):
    __tablename__ = "media_mirror_full_sync_items"
    __table_args__ = (
        CheckConstraint("state IN ('pending', 'confirmed', 'failed', 'skipped')", name="state"),
        Index(
            "ix_media_mirror_full_sync_items_pending",
            "sync_id",
            "queued_at",
            "object_key",
            postgresql_where=text("state = 'pending'"),
        ),
    )

    sync_id: Mapped[UUID] = mapped_column(
        ForeignKey("media_mirror_full_syncs.id", ondelete="CASCADE"), primary_key=True
    )
    object_key: Mapped[str] = mapped_column(String(256), primary_key=True)
    state: Mapped[str] = mapped_column(String(12), server_default="pending")
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(String(48))


class MediaMirrorFullSyncRequest(Base):
    __tablename__ = "media_mirror_full_sync_requests"

    node_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_epoch: Mapped[UUID] = mapped_column(primary_key=True)
    request_id: Mapped[UUID] = mapped_column(primary_key=True)
    sync_id: Mapped[UUID] = mapped_column(
        ForeignKey("media_mirror_full_syncs.id", ondelete="CASCADE"), index=True
    )
