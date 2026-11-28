"""Resolve a registered receiver and verify its node ID and pairing epoch on the wire."""

import re

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.runtime import Runtime
from app.modules.auth.service import AuthFailure
from app.modules.content.models import SiteSettings
from app.modules.settings.cache_schemas import CacheReceiverTarget
from app.modules.settings.node_registry import NODE_ID, read_targets
from app.modules.settings.sync_access import SyncVisit


async def authenticated_frontend(runtime: Runtime, session: AsyncSession, request: Request) -> str:
    from app.modules.settings.extensions_router import authorize_node

    node = request.headers.get("x-everunfold-node-id", "")
    if not re.fullmatch(NODE_ID, node):
        raise AuthFailure(403, 40320, "缺少有效的前端节点标识")
    visit = SyncVisit(
        operation="internal_plugin_request", node_id=node, peer_ip="", token_check="unchecked"
    )
    await authorize_node(node, request, session, runtime.settings, visit)
    return node


async def verify_frontend_node(
    runtime: Runtime, session: AsyncSession, node_id: str
) -> CacheReceiverTarget:
    """Plugins choose a registered ID. The receiver URL comes from the private directory."""
    from app.modules.settings.cache_router import ReceiverFailure, receiver_request

    target = (await read_targets(session, runtime.settings)).get(node_id)
    site = await session.get(SiteSettings, 1)
    if site is None or target is None:
        raise AuthFailure(404, 40420, "前端节点尚未配对")
    expected = CacheReceiverTarget(node_id=node_id, source_epoch=str(site.source_epoch))
    try:
        return await receiver_request(
            runtime, target, expected, CacheReceiverTarget, operation="identity"
        )
    except ReceiverFailure as exc:
        raise AuthFailure(502, 50220, f"前端身份核验失败（{exc.state}）") from exc
