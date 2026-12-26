"""Versioned per-content settings; publishing policies remain separate commands."""

import re
import unicodedata
from typing import Literal
from urllib.parse import unquote
from uuid import UUID

from pydantic import AwareDatetime, Field, field_validator

from app.core.schemas import PublicModel
from app.modules.captcha.schemas import CaptchaOverride
from app.modules.content.seo import SeoFields


class ReservedContentPath(ValueError):
    pass


def content_path(value: str) -> str:
    value = unicodedata.normalize("NFC", unquote(value.strip(), errors="strict"))
    if not value:
        return ""
    if (
        not value.startswith("/")
        or value.startswith("//")
        or any(char.isspace() or ord(char) < 32 for char in value)
        or any(char in value for char in "\\?#%<>")
        or any(part in {"", ".", ".."} for part in value[1:].split("/"))
    ):
        raise ValueError("请输入不含查询参数的站内绝对路径")
    first = value.split("/")[1].lower()
    if first in {
        "admin",
        "account",
        "login",
        "api",
        "v1",
        "internal",
        "_nodes",
        "_next",
        "reference",
        "media",
        "archives",
        "article",
        "categories",
        "category",
        "tag",
        "tags",
        "search",
        "ss",
        "glossary",
        "favicon.ico",
        "robots.txt",
        "feed.xml",
        "atom.xml",
        "sitemap.xml",
        "manifest.webmanifest",
    } or first.startswith("."):
        raise ReservedContentPath("该路径由系统使用")
    return value


class ArticleOverrides(PublicModel):
    article_layout: Literal["inherit", "wide", "sidebar"] = "inherit"
    show_toc: bool | None = None
    show_reader: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    show_share: bool | None = None
    show_related: bool | None = None
    show_afterword: bool | None = None


class EditorSettings(ArticleOverrides, SeoFields):
    byline: str = Field(default="", max_length=100)
    share_image_media_id: UUID | None = None
    extra_css: str = Field(default="", max_length=16000, exclude_if=lambda value: not value)
    show_encrypted_excerpt: bool = Field(default=False, exclude_if=lambda value: not value)
    hide_card_excerpt: bool = Field(default=False, exclude_if=lambda value: not value)

    @field_validator("byline")
    @classmethod
    def normalize_byline(cls, value: str) -> str:
        return " ".join(value.split())

    path: str = Field(default="", max_length=500)
    display_published_at: AwareDatetime | None = None
    cover_media_id: UUID | None = None
    categories: list[str] = Field(default_factory=list, max_length=20)
    tags: list[str] = Field(default_factory=list, max_length=30)
    pinned: bool = False
    comments_open: bool = True
    show_image_viewer: bool = True
    show_glossary_tooltips: bool = True
    show_glossary_footnotes: bool = True
    captcha_read: CaptchaOverride = "inherit"
    captcha_comment: CaptchaOverride = "inherit"
    seo_title: str = Field(default="", max_length=200)
    seo_description: str = Field(default="", max_length=500)
    visibility: Literal["public", "password"] = "public"
    opens_at: AwareDatetime | None = None

    @field_validator("path")
    @classmethod
    def normalized_path(cls, value: str) -> str:
        return content_path(value)

    @field_validator("categories", "tags")
    @classmethod
    def normalized_terms(cls, values: list[str]) -> list[str]:
        result: dict[str, str] = {}
        for raw in values:
            value = unicodedata.normalize("NFC", raw.strip())
            if not value or len(value) > 60 or re.search(r"[\x00-\x1f]", value):
                raise ValueError("分类与标签须为 1 至 60 字符")
            result.setdefault(value.casefold(), value)
        return list(result.values())


class EditorTerm(PublicModel):
    name: str
    kind: str
    id: UUID
    count: int = Field(default=0, ge=0)
    parent_id: UUID | None = None


class EditorTermCreate(PublicModel):
    name: str = Field(min_length=1, max_length=60)
    parent_id: UUID | None = None


class EditorCatalog(PublicModel):
    default_article_category: str = ""
    default_article_comments: bool = True
    terms: list[EditorTerm]


class PublicEditorSettings(ArticleOverrides, SeoFields):
    share_image_url: str | None = None
    comments_open: bool = True
    show_image_viewer: bool = True
    show_glossary_tooltips: bool = True
    show_glossary_footnotes: bool = True
    seo_title: str = ""
    seo_description: str = ""
