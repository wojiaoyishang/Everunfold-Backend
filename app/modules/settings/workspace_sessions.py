"""One-use, origin-bound handoff. Only the gateway can recover the parent session."""

import hashlib
import json
import re
import secrets
from dataclasses import asdict, dataclass

from cryptography.fernet import Fernet
from fastapi import APIRouter, Request

from app.core.plugins.frontend_identity import verify_frontend_node
from app.core.responses import JSONResponseSuccess
from app.core.runtime import Runtime
from app.core.schemas import PublicResponse
from app.modules.auth.router import auth_runtime, cookie
from app.modules.auth.service import AuthFailure
from app.modules.settings.node_plugin_schemas import WorkspaceTicket
from app.modules.settings.node_registry import NodeBinding, NodeId, read_targets
from app.modules.settings.router import Authorized

router = APIRouter(tags=["extensions"])
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
SESSION_SECONDS = 1800


@dataclass(frozen=True)
class WorkspaceGrant:
    node: str
    epoch: str
    parent: str
    user: str
    credential: str
    binding: str


def binding_id(target: NodeBinding, runtime: Runtime, node: str) -> str:
    material = "\0".join(
        (target.settings_receiver_url or "", target.token(runtime.settings, node, "outbound"))
    )
    return hashlib.sha256(material.encode()).hexdigest()


def grant_key(runtime: Runtime, kind: str, token: str) -> str:
    digest = hashlib.sha256(token.encode()).hexdigest()
    return f"{runtime.settings.redis_prefix}workspace:v2:{kind}:{digest}"


async def store_grant(runtime: Runtime, kind: str, grant: WorkspaceGrant) -> str:
    token = secrets.token_urlsafe(32)
    await runtime.redis.set(
        grant_key(runtime, kind, token),
        Fernet(token + "=").encrypt(json.dumps(asdict(grant)).encode()),
        ex=45 if kind == "ticket" else SESSION_SECONDS,
    )
    return token


async def load_grant(runtime: Runtime, kind: str, token: str) -> WorkspaceGrant | None:
    if not TOKEN.fullmatch(token):
        return None
    key = grant_key(runtime, kind, token)
    data = await (runtime.redis.getdel(key) if kind == "ticket" else runtime.redis.get(key))
    if not data:
        return None
    return WorkspaceGrant(**json.loads(Fernet(token + "=").decrypt(data)))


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
    if not parent.startswith(("https://", "http://")):
        raise AuthFailure(403, 40310, "请从站点后台切换节点")
    target = (await read_targets(ctx.service.session, runtime.settings)).get(node_id)
    if not target or not target.enabled or not target.settings_receiver_url:
        raise AuthFailure(409, 40925, "目标节点未启用或未配对")
    identity = await verify_frontend_node(runtime, ctx.service.session, node_id)
    grant = WorkspaceGrant(
        node_id,
        str(identity.source_epoch),
        parent,
        str(ctx.actor.id),
        primary,
        binding_id(target, runtime, node_id),
    )
    return JSONResponseSuccess(
        data=WorkspaceTicket(ticket=await store_grant(runtime, "ticket", grant)),
        headers={"Cache-Control": "private, no-store"},
    )
