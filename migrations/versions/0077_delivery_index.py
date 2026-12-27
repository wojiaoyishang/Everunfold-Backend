"""Keep one immutable release per revision with a compact receipt comparison index."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0077_delivery_index"
down_revision = "0076_glossary_articles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Old snapshots and old full-payload events remain readable without a table rewrite.
    op.add_column("content_releases", sa.Column("receipt_index", JSONB(), nullable=True))


def downgrade() -> None:
    # Restore the exact wire envelope before an older worker can claim or retry these rows.
    op.execute(
        """
        UPDATE settings_delivery_events e
        SET payload = jsonb_build_object(
            'protocol', 'content-1', 'node_id', e.node_id, 'resource', e.resource,
            'source_epoch', e.source_epoch, 'revision', e.revision, 'value', r.snapshot
        )
        FROM content_releases r
        WHERE e.resource = 'public-content' AND e.payload->'release_ref' = 'true'::jsonb
          AND r.source_epoch = e.source_epoch AND r.revision = e.revision
        """
    )
    if op.get_bind().scalar(
        sa.text(
            """SELECT 1 FROM settings_delivery_events
               WHERE resource = 'public-content' AND payload->'release_ref' = 'true'::jsonb
               LIMIT 1"""
        )
    ):
        raise RuntimeError("公开内容投递缺少关联快照，已停止回退")
    op.drop_column("content_releases", "receipt_index")
