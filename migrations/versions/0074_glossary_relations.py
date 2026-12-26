"""Store ordered glossary references and exclusions without changing existing terms."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0074_glossary_relations"
down_revision = "0073_auth_delivery_sync_cache"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "glossary_terms",
        sa.Column("relations", postgresql.JSONB(), nullable=False, server_default="[]"),
    )
    op.create_check_constraint(
        op.f("ck_glossary_terms_relations"), "glossary_terms", "jsonb_typeof(relations) = 'array'"
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_glossary_terms_relations"), "glossary_terms", type_="check")
    op.drop_column("glossary_terms", "relations")
