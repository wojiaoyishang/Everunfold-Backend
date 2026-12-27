"""Build the public article index without rewriting existing articles or settings."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.modules.maintenance.glossary_models import article_source

revision = "0076_glossary_articles"
down_revision = "0075_glossary_tags"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "glossary_terms",
        sa.Column("article_relations", postgresql.JSONB(), nullable=False, server_default="[]"),
    )
    op.create_check_constraint(
        op.f("ck_glossary_terms_article_relations"),
        "glossary_terms",
        "jsonb_typeof(article_relations) = 'array'",
    )
    index = op.create_table(
        "glossary_article_sources",
        sa.Column(
            "content_id",
            postgresql.UUID(),
            sa.ForeignKey("contents.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("prose", sa.Text(), nullable=False),
        sa.Column("prose_keys", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("links", postgresql.ARRAY(sa.Text()), nullable=False),
    )
    contents = sa.table(
        "contents",
        sa.column("id", postgresql.UUID()),
        sa.column("kind", sa.Text()),
        sa.column("publication_status", sa.Text()),
        sa.column("visibility", sa.Text()),
        sa.column("captcha_read_required", sa.Boolean()),
        sa.column("content", postgresql.JSONB()),
        sa.column("component_document", postgresql.JSONB()),
    )
    query = (
        sa.select(contents.c.id, contents.c.content, contents.c.component_document)
        .where(
            contents.c.kind == "article",
            contents.c.publication_status == "published",
            contents.c.visibility == "public",
            contents.c.captcha_read_required.is_(False),
        )
        .order_by(contents.c.id)
        .limit(32)
    )
    connection = op.get_bind()
    batch = connection.execute(query).all()
    while batch:
        connection.execute(
            index.insert(),
            [
                {"content_id": row.id, **article_source(row.content, row.component_document)}
                for row in batch
            ],
        )
        batch = connection.execute(query.where(contents.c.id > batch[-1].id)).all()
    op.create_index("ix_glossary_article_links", index.name, ["links"], postgresql_using="gin")
    op.create_index("ix_glossary_article_prose", index.name, ["prose_keys"], postgresql_using="gin")


def downgrade() -> None:
    op.drop_table("glossary_article_sources")
    op.drop_constraint(op.f("ck_glossary_terms_article_relations"), "glossary_terms", type_="check")
    op.drop_column("glossary_terms", "article_relations")
