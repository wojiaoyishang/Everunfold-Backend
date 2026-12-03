"""Public content views and historical moment likes, separate from the snapshot."""

from uuid import UUID

from pydantic import Field

from app.modules.content.schemas import PublicModel, PublicResponse


class ReaderMetricsQuery(PublicModel):
    ids: list[UUID] = Field(min_length=1, max_length=20)


class ArticleViewInput(PublicModel):
    content_id: UUID


class ArticleViewMetric(PublicModel):
    content_id: UUID
    views: int = Field(ge=0, le=(1 << 53) - 1)
    historical_likes: int | None = Field(
        default=None, ge=0, le=(1 << 53) - 1, exclude_if=lambda value: value is None
    )


class ArticleMetrics(PublicModel):
    items: list[ArticleViewMetric]


class ReaderMetricsContract(PublicModel):
    metrics_query: ReaderMetricsQuery
    article_metrics: PublicResponse[ArticleMetrics]
    article_view_input: ArticleViewInput
    article_view: PublicResponse[ArticleViewMetric]
