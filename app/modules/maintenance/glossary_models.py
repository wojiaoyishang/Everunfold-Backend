"""Persistent term and operation records used by maintenance and the glossary plugin."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ColumnElement,
    Connection,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    delete,
    event,
    inspect,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, insert
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, Mapper, mapped_column

from app.core.database import Base
from app.modules.content.component_document import ComponentDocument
from app.modules.content.models import Content

from .glossary_prose import pattern_keys, prose_keys, searchable_source, term_links, term_source
from .glossary_tags import tag_key


class GlossaryTerm(Base):
    __tablename__ = "glossary_terms"
    __table_args__ = (
        UniqueConstraint("language", "slug", name="uq_glossary_terms_language_slug"),
        CheckConstraint(
            "status IN ('draft', 'published', 'archived')",
            name="ck_glossary_terms_status",
        ),
        CheckConstraint("revision >= 1", name="ck_glossary_terms_revision"),
        CheckConstraint("jsonb_typeof(aliases) = 'array'", name="ck_glossary_terms_aliases"),
        CheckConstraint("jsonb_typeof(relations) = 'array'", name="relations"),
        CheckConstraint("jsonb_typeof(article_relations) = 'array'", name="article_relations"),
        CheckConstraint(
            "match_rules IS NULL OR jsonb_typeof(match_rules) = 'array'",
            name="match_rules",
        ),
        Index("ix_glossary_terms_public", "language", "status", "title"),
        Index("ix_glossary_tag_keys", "tag_keys", postgresql_using="gin"),
        Index("ix_glossary_prose_keys", "prose_keys", postgresql_using="gin"),
        Index("ix_glossary_pattern_keys", "pattern_keys", postgresql_using="gin"),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    language: Mapped[str] = mapped_column(String(32))
    slug: Mapped[str] = mapped_column(String(120))
    title: Mapped[str] = mapped_column(String(120))
    summary: Mapped[str] = mapped_column(Text)
    feature_media_id: Mapped[str] = mapped_column(String(64), default="")
    seo: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    show_image_viewer: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    body_markdown: Mapped[str | None] = mapped_column(Text)
    body: Mapped[list[dict[str, object]]] = mapped_column(JSONB, default=list)
    aliases: Mapped[list[str]] = mapped_column(JSONB, default=list)
    tags: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list, server_default="{}")
    tag_keys: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list, server_default="{}")
    prose: Mapped[str] = mapped_column(Text, deferred=True, server_default="")
    prose_keys: Mapped[list[str]] = mapped_column(ARRAY(Text), deferred=True, server_default="{}")
    pattern_keys: Mapped[list[str]] = mapped_column(ARRAY(Text), deferred=True, server_default="{}")
    relations: Mapped[list[dict[str, str]]] = mapped_column(
        JSONB, default=list, server_default="[]"
    )
    article_relations: Mapped[list[dict[str, str]]] = mapped_column(
        JSONB, default=list, server_default="[]"
    )
    auto_match_title: Mapped[bool] = mapped_column(Boolean, default=True)
    match_rules: Mapped[list[dict[str, object]] | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(String(16), default="draft")
    revision: Mapped[int] = mapped_column(Integer, default=1)
    created_by: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    updated_by: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


@event.listens_for(GlossaryTerm, "before_insert")
@event.listens_for(GlossaryTerm, "before_update")
def index_term(mapper: Mapper[GlossaryTerm], connection: Connection, row: GlossaryTerm) -> None:
    """Keep projections consistent in every write path, including package imports."""
    state = inspect(row)
    if state.pending or state.attrs.tags.history.has_changes():
        row.tag_keys = [tag_key(tag) for tag in row.tags or []]
    if state.pending or any(state.attrs[k].history.has_changes() for k in ("body", "summary")):
        row.prose = term_source(row.body or [], row.summary or "")
        row.prose_keys = prose_keys(row.prose)
    patterns = ("title", "aliases", "auto_match_title", "match_rules")
    if state.pending or any(state.attrs[k].history.has_changes() for k in patterns):
        row.pattern_keys = pattern_keys(
            row.title, row.aliases or [], row.auto_match_title is not False, row.match_rules
        )


class GlossaryArticleSource(Base):
    __tablename__ = "glossary_article_sources"
    __table_args__ = (
        Index("ix_glossary_article_prose", "prose_keys", postgresql_using="gin"),
        Index("ix_glossary_article_links", "links", postgresql_using="gin"),
    )

    content_id: Mapped[UUID] = mapped_column(
        ForeignKey("contents.id", ondelete="CASCADE"), primary_key=True
    )
    prose: Mapped[str] = mapped_column(Text)
    prose_keys: Mapped[list[str]] = mapped_column(ARRAY(Text))
    links: Mapped[list[str]] = mapped_column(ARRAY(Text))


def article_conditions(language: str) -> list[ColumnElement[bool]]:
    conditions = [
        Content.kind == "article",
        Content.publication_status == "published",
        Content.visibility == "public",
        Content.captcha_read_required.is_(False),
    ]
    if language != "*":
        conditions.append(Content.language == language)
    return conditions


def article_source(
    blocks: list[dict[str, Any]], component_document: dict[str, Any] | None
) -> dict[str, Any]:
    if component_document is not None:
        document = ComponentDocument.model_validate(component_document)
        blocks = [{"content": document.text()}]
    prose = searchable_source(blocks)
    return {"prose": prose, "prose_keys": prose_keys(prose), "links": term_links(blocks)}


@event.listens_for(Content, "after_insert")
@event.listens_for(Content, "after_update")
def index_article(mapper: Mapper[Content], connection: Connection, row: Content) -> None:
    """Index only edited articles in the writer transaction. Tags are resolved live."""
    state = inspect(row)
    fields = (
        "kind",
        "publication_status",
        "visibility",
        "captcha_read_required",
        "content",
        "component_document",
    )
    if not state.pending and not any(state.attrs[field].history.has_changes() for field in fields):
        return
    if (
        row.kind != "article"
        or row.publication_status != "published"
        or row.visibility != "public"
        or row.captcha_read_required
    ):
        if not state.pending:
            connection.execute(
                delete(GlossaryArticleSource).where(GlossaryArticleSource.content_id == row.id)
            )
        return
    projection = article_source(row.content or [], row.component_document)
    statement = insert(GlossaryArticleSource).values(content_id=row.id, **projection)
    connection.execute(
        statement.on_conflict_do_update(
            index_elements=["content_id"], set_={key: statement.excluded[key] for key in projection}
        )
    )


class GlossaryOperation(Base):
    __tablename__ = "glossary_operations"

    operation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    term_id: Mapped[UUID] = mapped_column(
        ForeignKey("glossary_terms.id", ondelete="CASCADE"),
        nullable=False,
    )
    actor_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
