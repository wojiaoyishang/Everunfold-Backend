"""Exercise the real Python sender and Node receiver without an installed site."""

import asyncio
import hashlib
import json
import os
import secrets
import subprocess
import time
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx2 as httpx
import pytest
from sqlalchemy import select

from app.core.config import Settings
from app.core.database import Base
from app.core.jobs.models import TaskPlan
from app.core.jobs.service import now
from app.core.plugins.loader import plugin_catalog
from app.core.runtime import Runtime
from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.content.models import Content, SiteSettings
from app.modules.content.publication_models import ContentRelease
from app.modules.media.models import MediaAsset
from app.modules.media.storage import LocalObjectStorage
from app.modules.settings.delivery import deliver_batch
from app.modules.settings.extensions_schemas import FrontendPluginInfo
from app.modules.settings.media_mirror import read_media_mirror, sync_media_mirror
from app.modules.settings.media_mirror_schemas import (
    MIRROR_RECEIVER,
    MIRROR_SENDER,
    SyncMediaMirror,
)
from app.modules.settings.media_mirror_targets import Destination
from app.modules.settings.models import (
    CacheEventRecord,
    FrontendExtensionInventory,
    FrontendNodeRegistry,
    NodePolicy,
    SettingsAudit,
    SettingsDeliveryEvent,
)
from app.modules.settings.node_plugin_schemas import NodePluginChange, Values, WorkerPluginState
from app.modules.settings.node_plugins import change_plugin
from app.modules.settings.node_registry import NodeBinding, node_cipher
from app.modules.settings.service import SettingsService
from app.plugins.media_mirror_sender.models import MediaMirrorDelivery, MediaMirrorScan
from app.plugins.media_mirror_sender.outbox import stage_media_change
from app.plugins.media_mirror_sender.transport import send
from app.plugins.media_mirror_sender.worker import claim, complete, deliver

NODE = "paired-test"
DEPLOYED_PREFIX = "/deployed-files"
CUSTOM_PREFIX = "/replica-files"
CUSTOM_DIRECTORY = "library/archive"


@pytest.mark.skipif(
    not os.getenv("EVERUNFOLD_TEST_MEDIA_FRONTEND"), reason="needs frontend checkout"
)
def test_paired_media_round_trip(
    tmp_path: Path,
    test_settings: Settings,
    disposable_postgres: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frontend = Path(os.environ["EVERUNFOLD_TEST_MEDIA_FRONTEND"])
    root = tmp_path / "frontend"
    root.mkdir()
    epoch, token = uuid4(), secrets.token_hex(32)
    config = Settings.model_validate(
        {
            **test_settings.model_dump(),
            "database": {"url": disposable_postgres},
            "media": {"uploads_path": str(tmp_path / "originals")},
        }
    )
    monkeypatch.setenv(config.auth.application_master_key_env, secrets.token_hex(32))
    monkeypatch.setenv("TEST_MEDIA_OUT", secrets.token_hex(32))  # Superseded by the registry.
    settings_file = root / "config.yaml"
    settings_file.write_text(
        json.dumps(
            {
                "component": "frontend",
                "version": 1,
                "application": {
                    "FRONTEND_NODE_ID": NODE,
                    "BACKEND_BASE_URL": "http://127.0.0.1:1",
                    "backend": {
                        "allowed_peer_ips": ["127.0.0.1/32"],
                        "fastapi_to_nextjs_token_env": "TEST_PAIRED_IN",
                    },
                    "settings": {"source_epoch": str(epoch)},
                },
                "environment": {
                    "TEST_PAIRED_IN": token,
                    "EVERUNFOLD_MEDIA_MIRROR_PUBLIC_PREFIX": DEPLOYED_PREFIX,
                },
            }
        ),
        encoding="utf-8",
    )
    process = subprocess.Popen(
        [
            "node",
            "--import",
            "tsx",
            "--import",
            "./tools/extensions/node.mjs",
            "tests/fixtures/paired-media-node.mts",
            str(root),
        ],
        cwd=frontend,
        env={**os.environ, "CONFIG_FILE": str(settings_file)},
        stdin=subprocess.PIPE,
    )
    try:
        ready = root / "receiver.json"
        deadline = time.monotonic() + 60
        while not ready.exists():
            assert process.poll() is None and time.monotonic() < deadline, "fixture did not start"
            time.sleep(0.1)
        fixture = json.loads(ready.read_text("utf-8"))
        destination = Destination(f"http://127.0.0.1:{fixture['port']}", token)
        package = FrontendPluginInfo.model_validate(fixture["plugin"])
        asyncio.run(exercise(config, root, epoch, destination, package))
    finally:
        assert process.stdin
        process.stdin.close()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


async def report_applied_worker(
    runtime: Runtime, client: httpx.AsyncClient, expected_revision: int
) -> None:
    async with asyncio.timeout(12):
        while True:
            response = await client.get("/__paired-media/worker")
            if response.status_code == 200:
                worker = WorkerPluginState.model_validate(response.json())
                if worker.revision == expected_revision:
                    break
            await asyncio.sleep(0.1)
    async with runtime.database.session() as session, session.begin():
        row = await session.get(FrontendExtensionInventory, NODE)
        assert row is not None
        row.data = {
            **row.data,
            "management": {
                **row.data["management"],
                "workers": [worker.model_dump(mode="json")],
            },
        }


async def stage_receiver_settings(
    runtime: Runtime,
    config: Settings,
    actor: Actor,
    expected_revision: int,
    options: Values,
) -> int:
    async with runtime.database.session() as session:
        service = SettingsService(session, config)
        node = (await read_media_mirror(service, actor, runtime)).nodes[0]
        assert node.build and node.paths_configurable
        site = await service.site()
        policy = await change_plugin(
            service,
            NODE,
            MIRROR_RECEIVER,
            NodePluginChange(
                source_epoch=site.source_epoch,
                expected_revision=expected_revision,
                expected_build=node.build,
                options=options,
            ),
            actor.id,
        )
        assert policy.revision == expected_revision + 1
        assert policy.value.plugins and policy.value.plugins.options[MIRROR_RECEIVER] == options
        state = await read_media_mirror(service, actor, runtime)
        assert state.nodes[0].readiness == "awaiting_receiver"
        assert state.nodes[0].receiver_settings.receive_directory == CUSTOM_DIRECTORY
        assert state.nodes[0].receiver_settings.public_prefix == options.get("public_prefix")
        return policy.revision


async def exercise(
    config: Settings, root: Path, epoch: UUID, target: Destination, package: FrontendPluginInfo
) -> None:
    runtime = Runtime.create(config)
    db = runtime.database
    actor = Actor(uuid4(), "operator", "Operator", "admin", {})
    asset_id = uuid4()
    payload = b"fixture bytes only"
    key = f"2026/11/{asset_id}/original.bin"
    asset = MediaAsset(
        id=asset_id,
        uploader_id=actor.id,
        object_key=key,
        filename="original.bin",
        mime="application/octet-stream",
        size=len(payload),
        status="ready",
        sha256=hashlib.sha256(payload).hexdigest(),
    )
    uploads = root / "var/instance/media-mirror" / NODE / str(epoch) / "uploads"
    destination_file = uploads / key
    binding = NodeBinding(
        settings_receiver_url=target.origin,
        nextjs_to_fastapi_token_env="TEST_MEDIA_IN",
        fastapi_to_nextjs_token_env="TEST_MEDIA_OUT",
        encrypted_outbound=node_cipher(config, NODE, "outbound")
        .encrypt(target.token.encode())
        .decode(),
    )
    flags = {"enabled": [MIRROR_RECEIVER], "services": [MIRROR_RECEIVER]}
    report = {
        "source_epoch": str(epoch),
        "server_allowed": [MIRROR_RECEIVER],
        "expected_workers": 1,
    }
    inventory = {
        "pages": {"protocol": "pages-1", "pages": []},
        "plugins": [package.model_dump(mode="json")],
    }
    change = SyncMediaMirror(source_epoch=epoch, expected_revision=1)
    try:
        async with db.engine.begin() as connection:
            await connection.run_sync(
                Base.metadata.create_all,
                tables=[
                    Base.metadata.tables[m.__tablename__]
                    for m in (
                        SiteSettings,
                        Content,
                        ContentRelease,
                        TaskPlan,
                        FrontendNodeRegistry,
                        NodePolicy,
                        FrontendExtensionInventory,
                        CacheEventRecord,
                        MediaAsset,
                        MediaMirrorScan,
                        MediaMirrorDelivery,
                        SettingsAudit,
                        SettingsDeliveryEvent,
                    )
                ],
            )
        storage = LocalObjectStorage(config.uploads_directory)
        storage.publish(key, payload, asset.sha256)
        async with db.session() as s, s.begin():
            s.add_all(
                [
                    SiteSettings(
                        id=1,
                        source_epoch=epoch,
                        data={
                            "_backend_plugins": plugin_catalog().snapshot(),
                            "extensions": {"enabled_plugins": [MIRROR_SENDER]},
                            "_media_mirror": {
                                "targets": {NODE: {"receiver_url": "https://retired.invalid"}}
                            },
                        },
                    ),
                    FrontendNodeRegistry(
                        id=1,
                        revision=1,
                        nodes={NODE: {"enabled": True, "base_url": "https://published.invalid"}},
                        bindings={NODE: binding.model_dump()},
                    ),
                    NodePolicy(node_id=NODE, revision=1, data={"plugins": flags}),
                    FrontendExtensionInventory(
                        node_id=NODE, reported_at=now(), data={**inventory, "management": report}
                    ),
                    TaskPlan(id=MIRROR_SENDER + ".deliver", enabled=True, next_at=now()),
                    asset,
                ]
            )
        async with db.session() as s:
            await stage_media_change(s, asset, "put", config)
            await s.rollback()
            assert not await s.scalar(select(MediaMirrorDelivery))
            await stage_media_change(s, asset, "put", config)
            await s.commit()
        assert (await deliver(config))["processed"] == 0  # Desired but not yet acknowledged.
        assert not destination_file.exists()
        async with httpx.AsyncClient(base_url=target.origin, trust_env=False) as client:
            await report_applied_worker(runtime, client, 1)
        async with db.session() as s:
            service = SettingsService(s, config)
            state = await read_media_mirror(service, actor, runtime)
            assert state.sender_available and state.sender_enabled and state.delivery_enabled
            assert state.sender_settings.uploads_path == config.media.uploads_path
            assert state.nodes[0].connection == "online" and state.nodes[0].queue["pending"] == 1
            assert (
                target.origin not in state.model_dump_json()
                and target.token not in state.model_dump_json()
            )
            with pytest.raises(AuthFailure):
                await sync_media_mirror(
                    service, actor, NODE, SyncMediaMirror(source_epoch=uuid4(), expected_revision=1)
                )
            await s.rollback()
            assert not await s.scalar(select(SettingsAudit))
            row = await s.scalar(select(MediaMirrorDelivery))
            assert row
            row.attempts = config.outbox.max_attempts
            row.next_attempt_at = now() + timedelta(hours=1)
            await s.commit()
            assert (await sync_media_mirror(service, actor, NODE, change)).requeued == 1
        (leased,) = await claim(db, config, epoch, [NODE], 1)
        async with db.session() as s:
            assert (
                await sync_media_mirror(SettingsService(s, config), actor, NODE, change)
            ).requeued == 0
            row = await s.scalar(select(MediaMirrorDelivery))
            assert row and row.lease == leased.lease
            # A receipt for the pre-rotation token cannot confirm this lease.
        assert not await complete(db, config, leased, Destination(target.origin, "old"), None)
        assert (await deliver(config))["delivered"] == 1
        assert destination_file.read_bytes() == payload
        async with db.session() as s:
            service = SettingsService(s, config)
            state = await read_media_mirror(service, actor, runtime)
            assert state.nodes[0].queue["last_success_at"] and not state.nodes[0].queue["pending"]
            assert (await sync_media_mirror(service, actor, NODE, change)).requeued == 0
        assert (await deliver(config))["processed"] == 0

        async with httpx.AsyncClient(base_url=target.origin, trust_env=False) as client:
            original = await client.get(f"{DEPLOYED_PREFIX}/{key}")
            assert original.status_code == 200 and original.content == payload
            revision = await stage_receiver_settings(
                runtime,
                config,
                actor,
                1,
                {"receive_directory": CUSTOM_DIRECTORY, "public_prefix": CUSTOM_PREFIX},
            )
            assert (await deliver(config))["processed"] == 0
            assert await deliver_batch(config) == 1
            await report_applied_worker(runtime, client, revision)
            assert (await client.get(f"{CUSTOM_PREFIX}/{key}")).status_code == 404
            assert (await client.get(f"{DEPLOYED_PREFIX}/{key}")).status_code == 404
            async with db.session() as session:
                state = await read_media_mirror(SettingsService(session, config), actor, runtime)
                assert state.nodes[0].connection == "online" and state.nodes[0].scan_pending
                row = await session.scalar(select(MediaMirrorDelivery))
                assert row is not None and row.delivered_at is not None
            # A legacy sender without the current location binding cannot claim a receipt.
            assert await send(client, row, target, storage, 5) == "receiver_conflict"

            assert (await deliver(config))["delivered"] == 1
            assert (await deliver(config))["processed"] == 0
            replica = uploads.with_suffix(".locations") / CUSTOM_DIRECTORY / ".objects" / key
            assert replica.read_bytes() == destination_file.read_bytes() == payload
            public = await client.get(f"{CUSTOM_PREFIX}/{key}")
            assert public.status_code == 200 and public.content == payload

            revision = await stage_receiver_settings(
                runtime,
                config,
                actor,
                revision,
                {"receive_directory": CUSTOM_DIRECTORY, "public_prefix": ""},
            )
            assert await deliver_batch(config) == 1
            await report_applied_worker(runtime, client, revision)
            assert (await deliver(config))["processed"] == 0  # URL-only change.
            assert (await client.get(f"{CUSTOM_PREFIX}/{key}")).status_code == 404
            assert (await client.get(f"{DEPLOYED_PREFIX}/{key}")).status_code == 404
            assert replica.read_bytes() == payload

            revision = await stage_receiver_settings(
                runtime, config, actor, revision, {"receive_directory": CUSTOM_DIRECTORY}
            )
            assert await deliver_batch(config) == 1
            await report_applied_worker(runtime, client, revision)
            assert (await deliver(config))["processed"] == 0
            inherited = await client.get(f"{DEPLOYED_PREFIX}/{key}")
            assert inherited.status_code == 200 and inherited.content == payload
    finally:
        await runtime.close()
