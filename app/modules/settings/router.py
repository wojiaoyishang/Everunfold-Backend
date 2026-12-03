"""Private administration APIs; browser calls FastAPI directly."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, Request

from app.core.responses import JSONResponseSuccess
from app.core.schemas import ErrorResponse, PublicResponse
from app.modules.auth.business_auth import authorize_business
from app.modules.auth.permissions import Actor
from app.modules.auth.router import auth_runtime, cookie
from app.modules.auth.service import AuthFailure, AuthService
from app.modules.comments.discussion import save_discussion_settings, settings_from_data
from app.modules.comments.discussion_schema import DiscussionSettings
from app.modules.settings.browser_origins import node_origins
from app.modules.settings.cdn import require_cdn_admin, save_cdn
from app.modules.settings.cdn_schemas import CdnState, SaveCdnSettings, configured_cdn
from app.modules.settings.cors_settings import (
    STORE_KEY as CORS_KEY,
)
from app.modules.settings.cors_settings import (
    BrowserOriginSettings,
    BrowserOriginState,
    SaveBrowserOrigins,
    configured_origins,
)
from app.modules.settings.media_mirror import (
    read_media_mirror,
    read_media_mirror_progress,
    start_media_mirror_full_sync,
    sync_media_mirror,
)
from app.modules.settings.media_mirror_schemas import (
    MediaMirrorFullSyncReceipt,
    MediaMirrorLegacySettingsState,
    MediaMirrorProgressState,
    MediaMirrorSettingsState,
    MediaMirrorSyncReceipt,
    MediaMirrorView,
    StartMediaMirrorFullSync,
    SyncMediaMirror,
)
from app.modules.settings.models import SettingsAudit
from app.modules.settings.navigation import navigation_resources
from app.modules.settings.node_registry import NodeId, registry_record
from app.modules.settings.page_injection_schemas import (
    PageInjectionRules,
    PageInjectionState,
    SavePageInjections,
)
from app.modules.settings.page_injections import (
    configured_rules,
    effective_rules,
    require_code_admin,
    save_rules,
)
from app.modules.settings.schemas import (
    NavigationCatalog,
    NavigationQuery,
    NodeList,
    PolicyState,
    SavePolicy,
    SaveSettings,
    SettingsState,
)
from app.modules.settings.service import SettingsService

router = APIRouter(
    prefix="/v1/admin",
    tags=["settings"],
    responses={
        status: {"model": ErrorResponse} for status in (401, 403, 404, 409, 413, 415, 422, 500, 503)
    },
)


@dataclass
class Access:
    service: SettingsService
    actor: Actor


async def access(request: Request) -> AsyncIterator[Access]:
    runtime = auth_runtime(request)
    async with runtime.database.session_factory() as session:
        user, readonly = await authorize_business(request, session, runtime)
        yield Access(SettingsService(session, runtime.settings), user)
        if user.auth_method == "api_key" and readonly and session.in_transaction():
            await session.commit()


Authorized = Annotated[Access, Depends(access, scope="function")]
PRIVATE_RULES = {"Cache-Control": "private, no-store"}


def require_site_admin(ctx: Authorized) -> None:
    if ctx.actor.role != "admin" or ctx.actor.auth_method != "session":
        raise AuthFailure(403, 40364, "仅限通过浏览器登录的站点管理员")


async def cors_settings_view(ctx: Access, policy: BrowserOriginState) -> BrowserOriginSettings:
    config = ctx.service.config.cors
    nodes = await registry_record(ctx.service.session) if config.use_frontend_registry else None
    return BrowserOriginSettings(
        **policy.model_dump(),
        deployment_origins=config.allowed_origins,
        node_origins=node_origins(nodes),
    )


@router.get("/settings/cors", response_model=PublicResponse[BrowserOriginSettings])
async def get_browser_origins(ctx: Authorized) -> JSONResponseSuccess:
    require_site_admin(ctx)
    policy = configured_origins((await ctx.service.site()).data)
    return JSONResponseSuccess(data=await cors_settings_view(ctx, policy), headers=PRIVATE_RULES)


@router.patch("/settings/cors", response_model=PublicResponse[BrowserOriginSettings])
async def update_browser_origins(
    change: SaveBrowserOrigins, ctx: Authorized
) -> JSONResponseSuccess:
    require_site_admin(ctx)
    record = await ctx.service.site(locked=True)
    previous = configured_origins(record.data)
    if previous.revision != change.expected_revision:
        raise AuthFailure(409, 40920, "跨域设置已更改，请重新读取后再保存")
    policy = previous
    if previous.allowed_origins != change.allowed_origins:
        policy = BrowserOriginState(
            revision=previous.revision + 1, allowed_origins=change.allowed_origins
        )
        record.data = {**record.data, CORS_KEY: policy.model_dump()}
        ctx.service.session.add(
            SettingsAudit(
                user_id=ctx.actor.id,
                resource="browser-cors",
                revision=policy.revision,
                changes={"before": previous.allowed_origins, "after": policy.allowed_origins},
            )
        )
    view = await cors_settings_view(ctx, policy)
    await ctx.service.session.commit()
    return JSONResponseSuccess(data=view, headers=PRIVATE_RULES)


@router.get("/settings/cdn", response_model=PublicResponse[CdnState])
async def get_cdn_settings(ctx: Authorized) -> JSONResponseSuccess:
    require_cdn_admin(ctx.actor)
    return JSONResponseSuccess(
        data=configured_cdn((await ctx.service.site()).data), headers=PRIVATE_RULES
    )


@router.patch("/settings/cdn", response_model=PublicResponse[CdnState])
async def update_cdn_settings(payload: SaveCdnSettings, ctx: Authorized) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await save_cdn(ctx.service, ctx.actor, payload), headers=PRIVATE_RULES
    )


@router.get(
    "/settings/media-mirror",
    response_model=PublicResponse[MediaMirrorSettingsState | MediaMirrorLegacySettingsState],
)
async def get_media_mirror_settings(
    request: Request, ctx: Authorized, view: MediaMirrorView | None = None
) -> JSONResponseSuccess:
    state = await read_media_mirror(ctx.service, ctx.actor, auth_runtime(request))
    return JSONResponseSuccess(
        data=state if view == "configuration" else state.legacy_status(),
        headers=PRIVATE_RULES,
    )


@router.get(
    "/frontend-nodes/{node_id}/media-mirror/progress",
    response_model=PublicResponse[MediaMirrorProgressState],
)
async def get_media_mirror_progress(
    node_id: NodeId, request: Request, ctx: Authorized
) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await read_media_mirror_progress(
            ctx.service, ctx.actor, auth_runtime(request), node_id
        ),
        headers=PRIVATE_RULES,
    )


@router.post(
    "/frontend-nodes/{node_id}/media-mirror/sync",
    response_model=PublicResponse[MediaMirrorSyncReceipt],
)
async def queue_media_mirror_sync(
    node_id: str, payload: SyncMediaMirror, ctx: Authorized
) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await sync_media_mirror(ctx.service, ctx.actor, node_id, payload),
        headers=PRIVATE_RULES,
    )


@router.post(
    "/frontend-nodes/{node_id}/media-mirror/full-sync",
    response_model=PublicResponse[MediaMirrorFullSyncReceipt],
)
async def queue_media_mirror_full_sync(
    node_id: NodeId, payload: StartMediaMirrorFullSync, ctx: Authorized
) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await start_media_mirror_full_sync(ctx.service, ctx.actor, node_id, payload),
        headers=PRIVATE_RULES,
    )


@router.get("/settings/page-injections", response_model=PublicResponse[PageInjectionState])
async def get_page_injections(ctx: Authorized) -> JSONResponseSuccess:
    require_code_admin(ctx.actor)
    return JSONResponseSuccess(
        data=configured_rules((await ctx.service.site()).data), headers=PRIVATE_RULES
    )


@router.patch("/settings/page-injections", response_model=PublicResponse[PageInjectionState])
async def update_page_injections(
    payload: SavePageInjections, ctx: Authorized
) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await save_rules(ctx.service, ctx.actor, payload), headers=PRIVATE_RULES
    )


@router.get("/page-injections", response_model=PublicResponse[PageInjectionRules])
async def admin_page_injections(ctx: Authorized) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=effective_rules((await ctx.service.site()).data, "admin"), headers=PRIVATE_RULES
    )


@router.get("/page-injections/account", response_model=PublicResponse[PageInjectionRules])
async def account_page_injections(request: Request) -> JSONResponseSuccess:
    runtime = auth_runtime(request)
    async with runtime.database.session_factory() as session:
        user = await AuthService(
            session, runtime.settings.auth, runtime.password_limiter
        ).require_user(cookie(request), None, write=False)
        rules = (
            PageInjectionRules()
            if user.must_change_password
            else effective_rules(
                (await SettingsService(session, runtime.settings).site()).data, "account"
            )
        )
        return JSONResponseSuccess(data=rules, headers=PRIVATE_RULES)


@router.get("/settings", response_model=PublicResponse[SettingsState])
async def get_settings(ctx: Authorized) -> JSONResponseSuccess:
    return JSONResponseSuccess(data=await ctx.service.state())


@router.get("/settings/discussion", response_model=PublicResponse[DiscussionSettings])
async def get_discussion_settings(ctx: Authorized) -> JSONResponseSuccess:
    site = await ctx.service.site()
    return JSONResponseSuccess(data=settings_from_data(site.data))


@router.patch("/settings/discussion", response_model=PublicResponse[DiscussionSettings])
async def update_discussion_settings(
    payload: DiscussionSettings, ctx: Authorized
) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await save_discussion_settings(ctx.service, payload, ctx.actor.id)
    )


@router.post("/settings/navigation-resources", response_model=PublicResponse[NavigationCatalog])
async def query_navigation(payload: NavigationQuery, ctx: Authorized) -> JSONResponseSuccess:
    return JSONResponseSuccess(data=await navigation_resources(ctx.service.session, payload))


@router.patch("/settings", response_model=PublicResponse[SettingsState])
async def save_settings(payload: SaveSettings, ctx: Authorized) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await ctx.service.save(
            payload,
            ctx.actor.id,
            allow_plugin_activation=ctx.actor.role == "admin"
            and ctx.actor.auth_method == "session",
        )
    )


def cache_view(data: PolicyState | NodeList) -> JSONResponseSuccess:
    # Node plugin options are only returned by the plugin management resource.
    for item in data.nodes if isinstance(data, NodeList) else [data]:
        item.value = item.value.model_copy(update={"plugins": None})
    return JSONResponseSuccess(data=data, headers=PRIVATE_RULES)


@router.get("/frontend-nodes", response_model=PublicResponse[NodeList])
async def nodes(ctx: Authorized) -> JSONResponseSuccess:
    return cache_view(await ctx.service.nodes())


@router.get("/frontend-nodes/{node_id}/cache-policy", response_model=PublicResponse[PolicyState])
async def policy(node_id: str, ctx: Authorized) -> JSONResponseSuccess:
    return cache_view(await ctx.service.policy(node_id))


@router.patch("/frontend-nodes/{node_id}/cache-policy", response_model=PublicResponse[PolicyState])
async def save_policy(node_id: str, payload: SavePolicy, ctx: Authorized) -> JSONResponseSuccess:
    return cache_view(
        await ctx.service.save_policy(
            node_id,
            payload,
            ctx.actor.id,
        )
    )


@router.post("/frontend-nodes/{node_id}/sync", response_model=PublicResponse[NodeList])
async def retry(node_id: str, ctx: Authorized) -> JSONResponseSuccess:
    return cache_view(await ctx.service.retry(node_id, ctx.actor.id))
