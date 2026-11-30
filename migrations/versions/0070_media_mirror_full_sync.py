"""Track one durable full media resync at a time per paired node and source epoch."""

import sqlalchemy as sa
from alembic import op

revision = "0070_media_mirror_full_sync"
down_revision = "0069_workspace_relay"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "media_mirror_full_syncs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("node_id", sa.String(64), nullable=False),
        sa.Column("source_epoch", sa.Uuid(), nullable=False),
        sa.Column("binding_hash", sa.String(64), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("cancelled", sa.Boolean(), nullable=False, server_default="false"),
    )
    op.create_index(
        "ix_media_mirror_full_sync_latest",
        "media_mirror_full_syncs",
        ["node_id", "source_epoch", "started_at"],
    )
    op.create_index(
        "uq_media_mirror_full_sync_active",
        "media_mirror_full_syncs",
        ["node_id", "source_epoch"],
        unique=True,
        postgresql_where=sa.text("finished_at IS NULL"),
    )
    op.create_table(
        "media_mirror_full_sync_items",
        sa.Column(
            "sync_id",
            sa.Uuid(),
            sa.ForeignKey("media_mirror_full_syncs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("object_key", sa.String(256), primary_key=True),
        sa.Column("state", sa.String(12), nullable=False, server_default="pending"),
        sa.Column("queued_at", sa.DateTime(timezone=True)),
        sa.Column("error", sa.String(48)),
        sa.CheckConstraint("state IN ('pending', 'confirmed', 'failed', 'skipped')", name="state"),
    )
    op.create_index(
        "ix_media_mirror_full_sync_items_pending",
        "media_mirror_full_sync_items",
        ["sync_id", "queued_at", "object_key"],
        postgresql_where=sa.text("state = 'pending'"),
    )
    op.create_table(
        "media_mirror_full_sync_requests",
        sa.Column("node_id", sa.String(64), primary_key=True),
        sa.Column("source_epoch", sa.Uuid(), primary_key=True),
        sa.Column("request_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "sync_id",
            sa.Uuid(),
            sa.ForeignKey("media_mirror_full_syncs.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_media_mirror_full_sync_requests_sync_id",
        "media_mirror_full_sync_requests",
        ["sync_id"],
    )


def downgrade() -> None:
    op.drop_table("media_mirror_full_sync_requests")
    op.drop_table("media_mirror_full_sync_items")
    op.drop_table("media_mirror_full_syncs")
