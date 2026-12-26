"""Private deployment invitations. Redis holds no node credentials or raw codes."""

import base64
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Awaitable
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator

from app.core.config import is_loopback_host, validate_http_base
from app.core.redis_keys import redis_key
from app.core.runtime import Runtime
from app.core.schemas import PublicModel
from app.modules.auth.service import AuthFailure
from app.modules.media.locking import lock_references
from app.modules.settings.node_deployment_schemas import (
    DeploymentNodeChange,
    NodeCredentials,
    ReceiverConfiguration,
)
from app.modules.settings.node_management import manage_node, new_binding
from app.modules.settings.node_registry import (
    MAX_NODES,
    NodeBinding,
    NodeId,
    NodeRegistration,
    read_directory,
    registration_bindings,
)
from app.modules.settings.service import SettingsService

TTL = 600
# Reserve a node and index its invitation atomically across API workers.
_CREATE = """
redis.call('ZREMRANGEBYSCORE', KEYS[3], '-inf', ARGV[1])
if redis.call('ZCARD', KEYS[3]) >= tonumber(ARGV[2]) then return -1 end
if redis.call('EXISTS', KEYS[2], KEYS[1]) > 0 then return 0 end
redis.call('SET', KEYS[1], ARGV[3], 'EX', ARGV[4])
redis.call('SET', KEYS[2], ARGV[5], 'EX', ARGV[4])
redis.call('ZADD', KEYS[3], ARGV[6], ARGV[5])
redis.call('EXPIRE', KEYS[3], ARGV[4])
return 1
"""
# Changes require the exact state read by this worker. No transition extends the TTL.
_SWAP = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
redis.call('SET', KEYS[1], ARGV[2], 'KEEPTTL')
if ARGV[3] == 'release' and redis.call('GET', KEYS[2]) == ARGV[4] then
  redis.call('DEL', KEYS[2])
  redis.call('ZREM', KEYS[3], ARGV[4])
end
return 1
"""
_LIMIT = """
local n = redis.call('INCR', KEYS[1])
if n == 1 then redis.call('EXPIRE', KEYS[1], 60) end
return n
"""


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class Create(PublicModel):
    node_id: NodeId


class Review(PublicModel):
    invitation_id: str = Field(pattern=r"^[a-f0-9]{64}$")


class Authorize(Review):
    fingerprint: str = Field(pattern=r"^[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}$")
    allow_private_http: bool = False
    allowed_peer_ips: list[str] | None = Field(default=None, min_length=1, max_length=32)

    @field_validator("allowed_peer_ips")
    @classmethod
    def valid_peers(cls, values: list[str] | None) -> list[str] | None:
        return NodeBinding.valid_peers(values)


class Submit(PublicModel):
    code: SecretStr = Field(min_length=24, max_length=24)
    site_url: str = Field(min_length=1, max_length=512, pattern=r"^[^\s\\\x00-\x1f\x7f?#*]+$")
    receiver_url: str = Field(min_length=1, max_length=512)

    @field_validator("site_url")
    @classmethod
    def public_origin(cls, value: str) -> str:
        parsed = urlsplit(validate_http_base(value))
        if parsed.scheme != "https" and not is_loopback_host(parsed.hostname or ""):
            raise ValueError("public URL requires HTTPS")
        return value.rstrip("/")


class Poll(Review):
    proof: SecretStr = Field(min_length=43, max_length=43)


class Invitation(PublicModel):
    node_id: NodeId
    expires_at: int
    state: Literal["created", "pending", "approved", "consumed", "revoked"] = "created"
    site_url: str = ""
    receiver_url: str = ""
    peer: str = ""
    proof_digest: str = ""
    fingerprint: str = ""
    allow_private_http: bool = False
    allowed_peer_ips: list[str] | None = None


class Invitations:
    def __init__(self, runtime: Runtime, scope: str):
        self.runtime = runtime
        self.prefix = redis_key(runtime.settings, "node-invitation", scope) + ":"

    async def script(self, script: str, key: str, *args: str, node: str = "") -> int:
        keys = [self.prefix + key]
        if node:
            keys.extend([self.prefix + "node:" + node, self.prefix + "active"])
        result = self.runtime.redis.eval(script, len(keys), *keys, *args)
        return int(await cast(Awaitable[Any], result))

    async def limit(self, action: str, peer: str) -> None:
        maximum = {"create": 12, "submit": 24, "poll": 180}.get(action)
        if maximum and await self.script(_LIMIT, action + ":" + digest(peer)) > maximum:
            raise AuthFailure(429, 42921, "邀请请求频繁，请稍后重试", 60)

    async def create(self, command: Create) -> dict[str, Any]:
        settings = self.runtime.settings
        if not settings.BACKEND_BASE_URL:
            raise AuthFailure(409, 40927, "请先配置后端发布 URL")
        async with self.runtime.database.session_factory() as session:
            directory = await read_directory(session, settings)
            if command.node_id in directory.entries or command.node_id in registration_bindings(
                directory, settings
            ):
                raise AuthFailure(409, 40927, "此节点已登记或配对，请使用新的节点 ID")
        invitation = Invitation(node_id=command.node_id, expires_at=int(time.time()) + TTL)
        code = secrets.token_urlsafe(18)
        identity = digest(code)
        reserved = await self.script(
            _CREATE,
            identity,
            str(int(time.time())),
            str(MAX_NODES),
            invitation.model_dump_json(),
            str(TTL),
            identity,
            str(invitation.expires_at),
            node=command.node_id,
        )
        if reserved < 0:
            raise AuthFailure(409, 40927, "待处理邀请已达上限，请先完成或撤销部分邀请")
        if not reserved:
            raise AuthFailure(409, 40927, "该节点已有邀请，请在邀请列表中查看或撤销")
        return {
            "invitation_id": identity,
            "code": code,
            "node_id": invitation.node_id,
            "expires_at": invitation.expires_at,
        }

    async def overview(self) -> dict[str, Any]:
        """List unexpired invitations without disclosing any authentication material."""
        redis = self.runtime.redis
        ids = await redis.zrangebyscore(self.prefix + "active", int(time.time()) + 1, "+inf")
        active = []
        if ids:
            rows = await redis.mget([self.prefix + key.decode() for key in ids])
            for identity, raw in zip(ids, rows, strict=True):
                if not raw:
                    continue
                item = Invitation.model_validate_json(raw)
                if (
                    item.state not in {"created", "pending", "approved"}
                    or item.expires_at <= time.time()
                ):
                    continue
                active.append(
                    {
                        "invitation_id": identity.decode(),
                        **item.model_dump(exclude={"proof_digest"}),
                    }
                )
        settings = self.runtime.settings
        planned = getattr(settings.nodes_monitor, "planned_frontends", [])
        if planned:
            async with self.runtime.database.session_factory() as session:
                directory = await read_directory(session, settings)
            taken = set(directory.entries) | set(registration_bindings(directory, settings))
            taken.update(entry["node_id"] for entry in active)
            planned = [node for node in planned if node not in taken]
        return {"invitations": active, "planned_frontends": planned}

    async def load(self, identity: str) -> tuple[Invitation, bytes]:
        raw = await self.runtime.redis.get(self.prefix + identity)
        if not raw:
            raise AuthFailure(410, 41021, "邀请无效或已过期")
        current = Invitation.model_validate_json(raw)
        if current.expires_at <= time.time():
            raise AuthFailure(410, 41021, "邀请无效或已过期")
        return current, raw

    async def swap(self, identity: str, previous: bytes, current: Invitation) -> None:
        if not await self.script(
            _SWAP,
            identity,
            previous.decode(),
            current.model_dump_json(),
            "release" if current.state in {"consumed", "revoked"} else "keep",
            identity,
            node=current.node_id,
        ):
            raise AuthFailure(409, 40927, "邀请状态已改变，请刷新后重试")

    async def submit(self, payload: Submit, peer: str) -> dict[str, Any]:
        identity = digest(payload.code.get_secret_value())
        current, raw = await self.load(identity)
        if current.state != "created":
            raise AuthFailure(410, 41021, "邀请无效或已过期")
        # Syntax only. No receiver is contacted until the operator approves the exact URL.
        receiver = ReceiverConfiguration(
            settings_receiver_url=payload.receiver_url, allow_private_http=True
        )
        proof = secrets.token_urlsafe(32)
        current.proof_digest = digest(proof)
        current.fingerprint = "-".join(current.proof_digest[i : i + 4].upper() for i in (0, 4, 8))
        current.state = "pending"
        current.site_url = payload.site_url
        current.receiver_url = receiver.settings_receiver_url
        current.peer = peer
        await self.swap(identity, raw, current)
        return {
            "proof": proof,
            "invitation_id": identity,
            "node_id": current.node_id,
            "fingerprint": current.fingerprint,
            "expires_at": current.expires_at,
        }

    async def review(self, action: str, payload: Review) -> dict[str, Any]:
        current, raw = await self.load(payload.invitation_id)
        if action == "revoke":
            if current.state == "consumed":
                raise AuthFailure(409, 40927, "已兑换，请在节点清单中检查并停用")
            current.state = "revoked"
        elif isinstance(payload, Authorize):
            if current.state != "pending" or current.fingerprint != payload.fingerprint:
                raise AuthFailure(409, 40927, "申请不匹配，请重新核对校验码")
            ReceiverConfiguration(
                settings_receiver_url=current.receiver_url,
                allow_private_http=payload.allow_private_http,
            )
            current.allow_private_http = payload.allow_private_http
            current.allowed_peer_ips = payload.allowed_peer_ips
            current.state = "approved"
        if action != "status":
            await self.swap(payload.invitation_id, raw, current)
        return current.model_dump(exclude={"proof_digest"})

    async def poll(self, payload: Poll) -> dict[str, Any]:
        current, raw = await self.load(payload.invitation_id)
        if not hmac.compare_digest(current.proof_digest, digest(payload.proof.get_secret_value())):
            raise AuthFailure(410, 41021, "邀请无效或已过期")
        if current.state == "pending":
            return {"state": "pending"}
        if current.state != "approved":
            raise AuthFailure(410, 41021, "邀请无效或已过期")
        # Consume before DB work. A concurrent approval, cancellation or second poll
        # cannot receive the same credentials. A failed exchange needs a fresh invite.
        current.state = "consumed"
        await self.swap(payload.invitation_id, raw, current)
        return {"state": "redeemed", "connection": await self.register(current)}

    async def register(self, current: Invitation) -> str:
        settings = self.runtime.settings
        inbound, outbound = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        binding = new_binding(current.node_id)
        async with self.runtime.database.session_factory() as session:
            # Read the revision under the same transaction lock that manage_node uses.
            # Parallel redemptions for different nodes must not lose their one-time grants.
            await lock_references(session)
            directory = await read_directory(session, settings)
            site = await SettingsService(session, settings).site()
            bundle = {
                "format": "everunfold-node-connection/v1",
                "node_id": current.node_id,
                "backend_public_url": settings.BACKEND_BASE_URL,
                "source_epoch": str(site.source_epoch),
                "tokens": {
                    "inbound": {"name": binding.nextjs_to_fastapi_token_env, "value": inbound},
                    "outbound": {"name": binding.fastapi_to_nextjs_token_env, "value": outbound},
                },
            }
            command = DeploymentNodeChange(
                action="add",
                node_id=current.node_id,
                expected_revision=directory.revision,
                registration=NodeRegistration(enabled=True),
                connection=ReceiverConfiguration(
                    settings_receiver_url=current.receiver_url,
                    allow_private_http=current.allow_private_http,
                ),
                credentials=NodeCredentials(
                    inbound=SecretStr(inbound), outbound=SecretStr(outbound)
                ),
                allowed_peer_ips=current.allowed_peer_ips,
            )
            await manage_node(session, settings, command, invitation=True)
        return base64.b64encode(json.dumps(bundle).encode()).decode()

    async def handle(self, action: str, body: bytearray, peer: str) -> dict[str, Any]:
        await self.limit(action, peer)
        if action == "create":
            return await self.create(Create.model_validate_json(body))
        if action == "submit":
            return await self.submit(Submit.model_validate_json(body), peer)
        if action == "poll":
            return await self.poll(Poll.model_validate_json(body))
        if action == "approve":
            return await self.review(action, Authorize.model_validate_json(body))
        if action in {"status", "revoke"}:
            return await self.review(action, Review.model_validate_json(body))
        raise AuthFailure(404, 40420, "资源不存在")
