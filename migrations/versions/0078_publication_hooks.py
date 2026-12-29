"""Retain public progress metadata alongside existing outbox leases."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0078_publication_hooks"
down_revision = "0077_delivery_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("cache_event_deliveries", sa.Column("progress", JSONB(), nullable=True))
    op.execute(
        "CREATE INDEX ix_cache_events_content ON cache_events "
        "((data->>'content_id'), (data->>'source_epoch'), ((data->>'revision')::bigint) DESC)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX ix_cache_events_content")
    op.drop_column("cache_event_deliveries", "progress")
