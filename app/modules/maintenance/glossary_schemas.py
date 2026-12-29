"""Glossary records used in both content packages and the plugin API."""

from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from app.core.schemas import PublicModel
from app.modules.content.schemas import MediaURL
from app.modules.content.seo import SeoFields
from app.modules.settings.languages import LanguageCode

from .glossary_patterns import validate_regex
from .glossary_tags import normalize_tags

GlossaryStatus = Literal["draft", "published", "archived"]


GlossaryLanguage = Literal["*"] | LanguageCode


class GlossaryBlock(PublicModel):
    id: UUID
    type: Literal["markdown", "html"] = "markdown"
    content: str = Field(max_length=100_000)


class GlossaryMatchRule(PublicModel):
    kind: Literal["literal", "regex"] = "literal"
    pattern: str = Field(min_length=1, max_length=160)
    enabled: bool = True
    case_sensitive: bool = False
    whole_word: bool = True
    priority: int = Field(default=0, ge=0, le=100)

    @model_validator(mode="after")
    def validate_pattern(self) -> Self:
        if not self.pattern.strip():
            raise ValueError("匹配文字不能为空")
        if self.kind == "regex":
            validate_regex(self.pattern)
        return self


class GlossarySeo(SeoFields):
    allow_indexing: bool = Field(default=True, exclude_if=lambda value: value)
    share_image_media_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)

    def stored(self) -> dict[str, object]:
        return {
            **self.seo_overrides(),
            **(
                {"share_image_media_id": str(self.share_image_media_id)}
                if self.share_image_media_id
                else {}
            ),
        }


class GlossaryRelation(PublicModel):
    target_id: UUID
    mode: Literal["include", "exclude"]


class GlossaryFields(GlossarySeo):
    language: GlossaryLanguage = "*"
    slug: str = Field(min_length=1, max_length=120)
    title: str = Field(min_length=1, max_length=120)
    summary: str = Field(default="", max_length=500)
    body: list[GlossaryBlock] = Field(max_length=128)
    feature_media_id: UUID | None = None
    show_image_viewer: bool = True
    aliases: list[str] = Field(default_factory=list, max_length=20)
    auto_match_title: bool = True
    match_rules: list[GlossaryMatchRule] | None = Field(default=None, max_length=30)
    tags: list[str] | None = Field(
        default=None, max_length=20, exclude_if=lambda value: value is None
    )
    _normalize_tags = field_validator("tags")(normalize_tags)
    # An older client omits relations. Only an explicit [] clears the editor's choices.
    relations: list[GlossaryRelation] | None = Field(
        default=None, max_length=100, exclude_if=lambda value: value is None
    )
    article_relations: list[GlossaryRelation] | None = Field(
        default=None, max_length=100, exclude_if=lambda value: value is None
    )
    status: GlossaryStatus = "draft"

    @field_validator("slug")
    @classmethod
    def valid_slug(cls, value: str) -> str:
        value = value.strip()
        if (
            not value
            or value in {".", ".."}
            or any(char.isspace() or char in "/?#%<>\\" for char in value)
        ):
            raise ValueError("slug 只能包含非空路径片段")
        return value

    @field_validator("title")
    @classmethod
    def trimmed(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("不能为空")
        return value

    @field_validator("summary")
    @classmethod
    def optional_summary(cls, value: str) -> str:
        return value.strip()

    @field_validator("aliases")
    @staticmethod
    def unique_aliases(values: list[str]) -> list[str]:
        result: list[str] = []
        seen: set[str] = set()
        for raw in values:
            value = " ".join(raw.split())
            if not value or len(value) > 80 or any(ord(char) < 32 for char in value):
                raise ValueError("别名为 1 至 80 个可见字符")
            key = value.casefold()
            if key not in seen:
                seen.add(key)
                result.append(value)
        return result

    @model_validator(mode="after")
    def bounded_body(self) -> Self:
        if self.relations and len({edge.target_id for edge in self.relations}) != len(
            self.relations
        ):
            raise ValueError("同一词条只能关联或排除一次")
        if self.article_relations and len(
            {edge.target_id for edge in self.article_relations}
        ) != len(self.article_relations):
            raise ValueError("同一文章只能关联或排除一次")
        if len({block.id for block in self.body}) != len(self.body):
            raise ValueError("正文块 ID 不可重复")
        if sum(len(block.content) for block in self.body) > 200_000:
            raise ValueError("正文不能超过 200000 字符")
        return self


class GlossaryCreate(PublicModel):
    operation_id: UUID
    term_id: UUID
    fields: GlossaryFields


class GlossaryListItem(PublicModel):
    id: UUID
    language: str
    slug: str
    title: str
    summary: str
    feature_media_id: UUID | None = None
    feature_image: MediaURL | None = None
    show_image_viewer: bool = True
    aliases: list[str]
    tags: list[str] = Field(default_factory=list)
    auto_match_title: bool
    match_rules: list[GlossaryMatchRule] | None
    status: GlossaryStatus
    revision: int
    updated_at: datetime
    published_at: datetime | None


class GlossaryDetail(GlossaryListItem, GlossarySeo):
    workflow_id: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    body: list[GlossaryBlock]
    relations: list[GlossaryRelation] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    article_relations: list[GlossaryRelation] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    feature_image: MediaURL | None = None
    share_image_url: str | None = None
    media_urls: dict[str, MediaURL] = Field(default_factory=dict)
    created_by: UUID
    updated_by: UUID
