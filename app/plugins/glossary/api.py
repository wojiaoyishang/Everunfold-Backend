"""Public index and permission-scoped administration routes."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request

from app.modules.auth.service import AuthFailure
from app.modules.captcha.read_grants import read_grant_target
from app.modules.maintenance.glossary_terms import create_term
from app.plugin_sdk import JSONResponseSuccess, PluginRequest, PublicResponse

from .articles import preview_articles, related_articles
from .content_matching import content_matches, preview_matches, restricted_content_matches
from .hooks import archive_hook, create_hook, hook_detail, list_hooks, public_hooks, update_hook
from .public_terms import public_index, public_term
from .relations import preview_related_terms, related_terms
from .schemas import (
    ArticlePreview,
    ContentGlossaryMatches,
    GlossaryCreate,
    GlossaryDetail,
    GlossaryHookArchive,
    GlossaryHookCreate,
    GlossaryHookItem,
    GlossaryHookList,
    GlossaryHookQuery,
    GlossaryHookUpdate,
    GlossaryList,
    GlossaryMatchPreviewInput,
    GlossaryMatchPreviewOutput,
    GlossaryQuery,
    GlossaryUpdate,
    PublicGlossaryDetail,
    PublicGlossaryHooks,
    PublicGlossaryIndex,
    TermArticles,
    TermRelationPreview,
    TermRelations,
)
from .service import list_terms, read_term, update_term

public = APIRouter()
read_admin = APIRouter()
write_admin = APIRouter()


@public.get("/index", response_model=PublicResponse[PublicGlossaryIndex])
async def index(
    ctx: PluginRequest,
    language: str | None = Query(default=None, max_length=32),
    tag: str | None = Query(default=None, max_length=80),
) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await public_index(ctx.session, language, ctx.runtime.settings, tag=tag)
    )


@public.get("/terms/{slug}", response_model=PublicResponse[PublicGlossaryDetail])
async def term(
    slug: str,
    ctx: PluginRequest,
    language: str | None = Query(default=None, max_length=32),
) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await public_term(ctx.session, slug, language, ctx.runtime.settings)
    )


@public.get("/for-term/{term_id}", response_model=PublicResponse[TermRelations])
async def relations(
    term_id: UUID,
    ctx: PluginRequest,
    language: str | None = Query(default=None, max_length=32),
) -> JSONResponseSuccess:
    return JSONResponseSuccess(data=await related_terms(ctx.session, term_id, language))


@read_admin.post("/admin/relations/preview", response_model=PublicResponse[TermRelations])
async def preview_relations(
    payload: TermRelationPreview, ctx: PluginRequest
) -> JSONResponseSuccess:
    return JSONResponseSuccess(data=await preview_related_terms(ctx.session, payload))


@public.get("/articles-for-term/{term_id}", response_model=PublicResponse[TermArticles])
async def articles(
    term_id: UUID,
    ctx: PluginRequest,
    language: str | None = Query(default=None, max_length=32),
) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await related_articles(ctx.session, term_id, language, ctx.runtime.settings)
    )


@read_admin.post("/admin/articles/preview", response_model=PublicResponse[TermArticles])
async def article_preview(payload: ArticlePreview, ctx: PluginRequest) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await preview_articles(ctx.session, payload, ctx.runtime.settings)
    )


@public.get("/for-content/{content_id}", response_model=PublicResponse[ContentGlossaryMatches])
async def matches(content_id: UUID, ctx: PluginRequest) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await content_matches(ctx.session, content_id, ctx.runtime.settings)
    )


@public.post("/for-content/{content_id}", response_model=PublicResponse[ContentGlossaryMatches])
async def unlocked_matches(
    content_id: UUID, request: Request, ctx: PluginRequest
) -> JSONResponseSuccess:
    if await read_grant_target(request, ctx.session) != content_id:
        raise AuthFailure(403, 40388, "请先解锁正文再查看术语")
    return JSONResponseSuccess(
        data=await restricted_content_matches(ctx.session, content_id, ctx.runtime.settings)
    )


@public.get("/hooks/for-target", response_model=PublicResponse[PublicGlossaryHooks])
async def hooks_for_target(
    ctx: PluginRequest,
    surface: Annotated[
        Literal["article", "shuoshuo", "page", "code"],
        Query(),
    ] = "code",
    content_id: Annotated[UUID | None, Query()] = None,
    page_id: Annotated[UUID | None, Query()] = None,
    language: Annotated[str | None, Query(max_length=32)] = None,
) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await public_hooks(
            ctx.session,
            surface,
            content_id,
            page_id,
            language,
            ctx.runtime.settings,
        )
    )


@read_admin.post("/admin/query", response_model=PublicResponse[GlossaryList])
async def query(payload: GlossaryQuery, ctx: PluginRequest) -> JSONResponseSuccess:
    return JSONResponseSuccess(data=await list_terms(ctx.session, payload, ctx.runtime.settings))


@read_admin.post("/admin/preview", response_model=PublicResponse[GlossaryMatchPreviewOutput])
async def preview(payload: GlossaryMatchPreviewInput, ctx: PluginRequest) -> JSONResponseSuccess:
    return JSONResponseSuccess(data=preview_matches(payload))


@read_admin.get("/admin/terms/{term_id}", response_model=PublicResponse[GlossaryDetail])
async def admin_term(term_id: UUID, ctx: PluginRequest) -> JSONResponseSuccess:
    return JSONResponseSuccess(data=await read_term(ctx.session, term_id, ctx.runtime.settings))


@read_admin.post("/admin/hooks/query", response_model=PublicResponse[GlossaryHookList])
async def query_hooks(
    payload: GlossaryHookQuery,
    ctx: PluginRequest,
) -> JSONResponseSuccess:
    return JSONResponseSuccess(data=await list_hooks(ctx.session, payload))


@read_admin.get("/admin/hooks/{hook_id}", response_model=PublicResponse[GlossaryHookItem])
async def admin_hook(hook_id: UUID, ctx: PluginRequest) -> JSONResponseSuccess:
    return JSONResponseSuccess(data=await hook_detail(ctx.session, hook_id))


@write_admin.post("/admin/terms", response_model=PublicResponse[GlossaryDetail])
async def create(payload: GlossaryCreate, ctx: PluginRequest) -> JSONResponseSuccess:
    assert ctx.actor is not None
    return JSONResponseSuccess(
        data=await create_term(ctx.session, ctx.actor, payload, ctx.runtime.settings)
    )


@write_admin.patch("/admin/terms/{term_id}", response_model=PublicResponse[GlossaryDetail])
async def update(term_id: UUID, payload: GlossaryUpdate, ctx: PluginRequest) -> JSONResponseSuccess:
    assert ctx.actor is not None
    return JSONResponseSuccess(
        data=await update_term(
            ctx.session,
            ctx.actor,
            term_id,
            payload,
            ctx.runtime.settings,
        )
    )


@write_admin.post("/admin/hooks", response_model=PublicResponse[GlossaryHookItem])
async def create_glossary_hook(
    payload: GlossaryHookCreate,
    ctx: PluginRequest,
) -> JSONResponseSuccess:
    assert ctx.actor is not None
    return JSONResponseSuccess(data=await create_hook(ctx.session, ctx.actor, payload))


@write_admin.patch("/admin/hooks/{hook_id}", response_model=PublicResponse[GlossaryHookItem])
async def update_glossary_hook(
    hook_id: UUID,
    payload: GlossaryHookUpdate,
    ctx: PluginRequest,
) -> JSONResponseSuccess:
    assert ctx.actor is not None
    return JSONResponseSuccess(data=await update_hook(ctx.session, ctx.actor, hook_id, payload))


@write_admin.post(
    "/admin/hooks/{hook_id}/archive",
    response_model=PublicResponse[GlossaryHookItem],
)
async def archive_glossary_hook(
    hook_id: UUID,
    payload: GlossaryHookArchive,
    ctx: PluginRequest,
) -> JSONResponseSuccess:
    assert ctx.actor is not None
    return JSONResponseSuccess(data=await archive_hook(ctx.session, ctx.actor, hook_id, payload))
