"""Persist the media mirror queue and per-node backfill progress."""

import sqlalchemy as sa
from alembic import op

revision = "0068_media_mirror"
down_revision = "0067_workspace_cards"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "media_mirror_deliveries",
        sa.Column("node_id", sa.String(64), primary_key=True),
        sa.Column("source_epoch", sa.Uuid(), primary_key=True),
        sa.Column("object_key", sa.String(256), primary_key=True),
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("mime", sa.String(64), nullable=False),
        sa.Column("filename", sa.String(160), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("visibility", sa.String(8), nullable=False),
        sa.Column("operation", sa.String(10), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("delivered_at", sa.DateTime(timezone=True)),
        sa.Column("lease", sa.Uuid()),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("error", sa.String(48)),
    )
    op.create_index(
        "ix_media_mirror_due", "media_mirror_deliveries", ["source_epoch", "next_attempt_at"]
    )
    op.create_table(
        "media_mirror_scans",
        sa.Column("node_id", sa.String(64), primary_key=True),
        sa.Column("source_epoch", sa.Uuid(), primary_key=True),
        sa.Column("receiver_url", sa.String(512), nullable=False),
        sa.Column("after_id", sa.Uuid()),
        sa.Column("next_scan_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("media_mirror_scans")
    op.drop_table("media_mirror_deliveries")
