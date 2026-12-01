"""Persist per-file upload workflows and keep pending assets private."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0071_media_upload_workflow"
down_revision = "0070_media_mirror_full_sync"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_media_assets_status"), "media_assets", type_="check")
    op.create_check_constraint(
        op.f("ck_media_assets_status"),
        "media_assets",
        "status IN ('staging', 'processing', 'ready', 'failed')",
    )
    op.add_column("media_upload_receipts", sa.Column("workflow", postgresql.JSONB()))
    op.add_column("media_upload_receipts", sa.Column("retry_at", sa.DateTime(timezone=True)))
    op.create_index("ix_media_upload_receipts_retry_at", "media_upload_receipts", ["retry_at"])


def downgrade() -> None:
    op.execute("""
        UPDATE media_assets
        SET status = 'staging',
            deleted_at = COALESCE(deleted_at, CURRENT_TIMESTAMP)
        WHERE status IN ('processing', 'failed')
    """)
    op.drop_index("ix_media_upload_receipts_retry_at", table_name="media_upload_receipts")
    op.drop_column("media_upload_receipts", "retry_at")
    op.drop_column("media_upload_receipts", "workflow")
    op.drop_constraint(op.f("ck_media_assets_status"), "media_assets", type_="check")
    op.create_check_constraint(
        op.f("ck_media_assets_status"), "media_assets", "status IN ('staging', 'ready')"
    )
