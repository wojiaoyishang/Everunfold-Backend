"""Public DTOs. Fields are deliberately separate from private persistence models."""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Self

from pydantic import Field, model_validator

from app.core.schemas import ErrorResponse as ErrorResponse
from app.core.schemas import PublicModel as PublicModel
from app.core.schemas import PublicResponse as PublicResponse
from app.modules.content.component_document import ComponentDocument, ContentEditMode
from app.modules.content.editor_schema import PublicEditorSettings
from app.modules.content.seo import GlossaryDiscoveryEntry
from app.modules.media.schemas import MediaURL as MediaURL
from app.modules.pages.schemas import PublicManagedPage

ContentKind = Literal["article", "shuoshuo", "page"]
TaxonomyKind = Literal["category", "tag"]
CommentFormat = Literal["plain", "markdown"]


class Page[T](PublicModel):
    items: list[T]
    page: int = Field(ge=1)
    page_size: int = Field(ge=1, le=100)
    total: int = Field(ge=0)


class TaxonomyDTO(PublicModel):
    id: str
    slug: str
    name: str
    kind: TaxonomyKind
    count: int = Field(ge=0)


class NavigationItem(PublicModel):
    label: str
    labels: dict[str, str] = Field(default_factory=dict, max_length=32)
    href: str
    icon: str = ""


class SiteStats(PublicModel):
    articles: int = Field(ge=0)
    pages: int = Field(ge=0)
    comments: int = Field(ge=0)
    tags: int = Field(ge=0)
    categories: int = Field(ge=0)


class SiteDTO(PublicModel):
    name: str
    description: str
    author: str
    avatar_url: str | None
    hero_url: str | None
    hero_title: str
    hero_subtitle: str
    notice: str
    navigation: list[NavigationItem]
    stats: SiteStats


class ContentTranslation(PublicModel):
    id: str
    language: str
    path: str = Field(pattern="^/")
    access: Literal["public", "password", "scheduled", "captcha"] = "public"
    is_original: bool = False


class ContentSummary(PublicEditorSettings):
    access: Literal["public", "password", "scheduled", "captcha"] = "public"
    captcha_required: bool = False
    password_required: bool = False
    opens_at: datetime | None = None
    id: str
    kind: ContentKind
    title: str
    path: str = Field(pattern="^/")
    excerpt: str
    show_encrypted_excerpt: bool = Field(default=False, exclude_if=lambda value: not value)
    hide_card_excerpt: bool = Field(default=False, exclude_if=lambda value: not value)
    language: str
    translation_group_id: str | None = None
    translations: list[ContentTranslation] = Field(default_factory=list)
    published_at: datetime
    updated_at: datetime
    author: str
    cover_url: str | None
    reading_minutes: int = Field(ge=1)
    word_count: int = Field(ge=0)
    categories: list[TaxonomyDTO]
    tags: list[TaxonomyDTO]
    comment_count: int = Field(ge=0)
    pinned: bool

    @model_validator(mode="after")
    def validate_encrypted_excerpt(self) -> Self:
        if self.access != "public" and self.excerpt and not self.show_encrypted_excerpt:
            raise ValueError("An encrypted excerpt must be explicitly public")
        if self.show_encrypted_excerpt and (
            self.kind != "article" or self.access not in {"password", "scheduled"}
        ):
            raise ValueError("Only an encrypted article can expose an excerpt")
        return self


class ContentBlock(PublicModel):
    id: str = Field(min_length=1)
    type: Literal["markdown", "html"]
    content: str


class ContentDetail(ContentSummary):
    edit_mode: ContentEditMode = Field(default="blocks", exclude_if=lambda v: v == "blocks")
    component_document: ComponentDocument | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    read_receipt: str = ""
    unlocked_comments: list[PublicComment] = Field(default_factory=list)
    content: list[ContentBlock]
    media_urls: dict[str, MediaURL]
    extra_css: str = Field(default="", max_length=16000, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def no_restricted_payload(self) -> Self:
        if self.access != "public" and (
            self.content
            or self.component_document is not None
            or self.media_urls
            or self.extra_css
            or (self.cover_url and self.kind != "article")
            or self.share_image_url
            or any(key != "allow_indexing" for key in self.seo_overrides())
            or self.word_count
            or self.comment_count
        ):
            raise ValueError("Restricted snapshots may contain only the public shell")
        if self.access == "scheduled" and not self.opens_at:
            raise ValueError("Scheduled content requires an opening time")
        return self


class PublicComment(PublicModel):
    id: str
    parent_id: str | None
    author: str
    content: str = Field(description="按 format 以纯文本或安全 Markdown 展示")
    created_at: datetime
    reply_to: str | None = None
    format: CommentFormat = Field(default="plain", exclude_if=lambda value: value == "plain")
    website: str | None = Field(default=None, exclude_if=lambda value: value is None)


class TaxonomyList(PublicModel):
    items: list[TaxonomyDTO]


class PublicSnapshot(PublicModel):
    schema_version: Literal[
        "0.1.0",
        "0.2.0",
        "0.3.0",
        "0.4.0",
        "0.5.0",
        "0.6.0",
        "0.7.0",
        "0.8.0",
        "0.9.0",
        "0.10.0",
        "0.11.0",
    ] = "0.11.0"
    source_epoch: str = Field(min_length=1)
    generation: int = Field(ge=1)
    exported_at: datetime
    site: SiteDTO
    contents: list[ContentDetail]
    comments: dict[str, list[PublicComment]]
    taxonomies: list[TaxonomyDTO]
    pages: list[PublicManagedPage] = Field(default_factory=list)
    unavailable_plugin_page_paths: list[str] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    glossary: list[GlossaryDiscoveryEntry] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
