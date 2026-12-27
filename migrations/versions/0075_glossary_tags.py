"""Index glossary tags and visible prose for single-hop term recommendations."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.modules.maintenance.glossary_prose import pattern_keys, prose_keys, term_source

revision = "0075_glossary_tags"
down_revision = "0074_glossary_relations"
branch_labels = None
depends_on = None

KEYS = ("tag_keys", "prose_keys", "pattern_keys")


def upgrade() -> None:
    for name in ("tags", *KEYS):
        op.add_column(
            "glossary_terms",
            sa.Column(name, postgresql.ARRAY(sa.Text()), nullable=False, server_default="{}"),
        )
    op.add_column(
        "glossary_terms", sa.Column("prose", sa.Text(), nullable=False, server_default="")
    )

    # Each term is processed once. Keyset batches cap memory independent of dictionary size.
    connection = op.get_bind()
    table = sa.table(
        "glossary_terms",
        sa.column("id", postgresql.UUID()),
        sa.column("body", postgresql.JSONB()),
        sa.column("summary", sa.Text()),
        sa.column("title", sa.Text()),
        sa.column("aliases", postgresql.JSONB()),
        sa.column("auto_match_title", sa.Boolean()),
        sa.column("match_rules", postgresql.JSONB()),
        sa.column("prose", sa.Text()),
        sa.column("prose_keys", postgresql.ARRAY(sa.Text())),
        sa.column("pattern_keys", postgresql.ARRAY(sa.Text())),
    )
    query = sa.select(table).order_by(table.c.id).limit(64)
    batch = connection.execute(query).all()
    while batch:
        updates = []
        for row in batch:
            prose = term_source(row.body, row.summary)
            updates.append(
                {
                    "identity": row.id,
                    "prose": prose,
                    "prose_keys": prose_keys(prose),
                    "pattern_keys": pattern_keys(
                        row.title, row.aliases, row.auto_match_title, row.match_rules
                    ),
                }
            )
        connection.execute(table.update().where(table.c.id == sa.bindparam("identity")), updates)
        batch = connection.execute(query.where(table.c.id > batch[-1].id)).all()

    for key in KEYS:
        op.create_index(f"ix_glossary_{key}", "glossary_terms", [key], postgresql_using="gin")


def downgrade() -> None:
    for key in KEYS:
        op.drop_index(f"ix_glossary_{key}", table_name="glossary_terms")
    for name in ("prose", "tags", *KEYS):
        op.drop_column("glossary_terms", name)
