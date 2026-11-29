"""One-use, origin-bound handoff. Only the gateway can recover the parent session."""

import hashlib
import json
import re
import secrets
from dataclasses import asdict, dataclass
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from fastapi import APIRouter, Request

from app.core.plugins.frontend_identity import verify_frontend_node
from app.core.responses import JSONResponseSuccess
from app.core.runtime import Runtime
from app.core.schemas import PublicResponse
from app.core.workspace_address import issued_workspace_host, workspace_host, workspace_origin
from app.modules.auth.router import auth_runtime, cookie
from app.modules.auth.service import AuthFailure
from app.modules.settings.node_plugin_schemas import WorkspaceTicket
from app.modules.settings.node_registry import NodeId, read_targets
from app.modules.settings.router import PRIVATE_RULES, Authorized, require_site_admin
from app.modules.settings.workspace_domain import read_workspace_domain, save_workspace_domain
from app.modules.settings.workspace_domain_schemas import SaveWorkspaceDomain, WorkspaceDomainState

router = APIRouter(tags=["extensions"])
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
SESSION_SECONDS = 1800


@dataclass(frozen=True)
class WorkspaceGrant:
    node: str
    epoch: str
    origin: str
    parent: str
    user: str
    credential: str


def grant_key(runtime: Runtime, kind: str, token: str) -> str:
    digest = hashlib.sha256(token.encode()).hexdigest()
    return f"{runtime.settings.redis_prefix}workspace:{kind}:{digest}"


async def store_grant(runtime: Runtime, kind: str, grant: WorkspaceGrant) -> str:
    token = secrets.token_urlsafe(32)
    await runtime.redis.set(
        grant_key(runtime, kind, token),
        Fernet(token + "=").encrypt(json.dumps(asdict(grant)).encode()),
        ex=45 if kind == "ticket" else SESSION_SECONDS,
    )
    return token


async def load_grant(runtime: Runtime, kind: str, token: str, origin: str) -> WorkspaceGrant | None:
    if not TOKEN.fullmatch(token):
        return None
    key = grant_key(runtime, kind, token)
    data = await (runtime.redis.getdel(key) if kind == "ticket" else runtime.redis.get(key))
    if not data:
        return None
    grant = WorkspaceGrant(**json.loads(Fernet(token + "=").decrypt(data)))
    return grant if grant.origin == origin else None


@router.get(
    "/v1/admin/settings/workspace-domain", response_model=PublicResponse[WorkspaceDomainState]
)
async def get_workspace_domain(ctx: Authorized) -> JSONResponseSuccess:
    require_site_admin(ctx)
    return JSONResponseSuccess(data=await read_workspace_domain(ctx.service), headers=PRIVATE_RULES)


@router.patch(
    "/v1/admin/settings/workspace-domain", response_model=PublicResponse[WorkspaceDomainState]
)
async def update_workspace_domain(
    payload: SaveWorkspaceDomain, ctx: Authorized
) -> JSONResponseSuccess:
    require_site_admin(ctx)
    state = await save_workspace_domain(ctx.service, payload, user_id=ctx.actor.id)
    return JSONResponseSuccess(data=state, headers=PRIVATE_RULES)


@router.post(
    "/v1/admin/frontend-nodes/{node_id}/workspace-session",
    response_model=PublicResponse[WorkspaceTicket],
)
async def open_workspace(node_id: NodeId, request: Request, ctx: Authorized) -> JSONResponseSuccess:
    runtime = auth_runtime(request)
    parent = request.headers.get("origin", "")
    primary = cookie(request)
    if ctx.actor.auth_method != "session" or not primary or not parent:
        raise AuthFailure(403, 40310, "工作区需要已登录的后台会话")
    template = (await read_workspace_domain(ctx.service)).effective_template
    if not template:
        raise AuthFailure(409, 40927, "远程后台工作区域名尚未启用")
    parent_host = urlsplit(parent).netloc
    if issued_workspace_host(parent_host) and workspace_host(template, parent_host):
        raise AuthFailure(403, 40310, "请从站点后台切换节点")
    target = (await read_targets(ctx.service.session, runtime.settings)).get(node_id)
    if not target or not target.enabled or not target.settings_receiver_url:
        raise AuthFailure(409, 40925, "目标节点未启用或未配对")
    identity = await verify_frontend_node(runtime, ctx.service.session, node_id)
    origin = workspace_origin(template, node_id, parent, str(ctx.actor.id))
    grant = WorkspaceGrant(
        node_id, str(identity.source_epoch), origin, parent, str(ctx.actor.id), primary
    )
    return JSONResponseSuccess(
        data=WorkspaceTicket(origin=origin, ticket=await store_grant(runtime, "ticket", grant)),
        headers={"Cache-Control": "private, no-store"},
    )
