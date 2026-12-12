"""Exercise the real Python sender and Node receiver without an installed site."""

import asyncio
import hashlib
import json
import os
import secrets
import subprocess
import time
from datetime import timedelta
from importlib import import_module
from pathlib import Path
from uuid import UUID, uuid4, uuid5

import httpx2 as httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select
from sqlalchemy.engine import Connection

from app.core.config import Settings
from app.core.database import Base
from app.core.jobs.models import TaskPlan
from app.core.jobs.service import now
from app.core.plugins.loader import plugin_catalog
from app.core.runtime import Runtime
from app.modules.auth.avatar_models import UserAvatar
from app.modules.auth.models import User
from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.content.models import Content, SiteSettings
from app.modules.content.publication_models import ContentRelease
from app.modules.media.models import MediaAsset, MediaUploadReceipt
from app.modules.media.schemas import MediaUpload
from app.modules.media.service import MediaService
from app.modules.media.storage import LocalObjectStorage
from app.modules.media.upload_workflow import reconcile_uploads
from app.modules.settings.cache_router import receiver_request
from app.modules.settings.cache_schemas import CacheReceiverTarget
from app.modules.settings.delivery import deliver_batch
from app.modules.settings.extensions_schemas import ExtensionInventory
from app.modules.settings.extensions_service import install_inventory
from app.modules.settings.media_mirror import (
    MediaMirrorReceiverPaths,
    read_media_mirror,
    sync_media_mirror,
)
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
    TranslationOverride,
)
from app.modules.settings.node_plugin_schemas import NodePluginChange, Values
from app.modules.settings.node_plugins import change_plugin
from app.modules.settings.node_registry import NodeBinding, node_cipher, read_targets
from app.modules.settings.service import SettingsService
from app.plugins.media_mirror_sender.full_sync import (
    full_sync_statuses,
    prepare_full_sync_page,
    start_full_sync,
)
from app.plugins.media_mirror_sender.models import MediaMirrorDelivery, MediaMirrorScan
from app.plugins.media_mirror_sender.outbox import (
    delivery_values,
    reset_deliveries,
    stage_media_change,
)
from app.plugins.media_mirror_sender.transport import send
from app.plugins.media_mirror_sender.upload_step import start as start_mirror_upload
from app.plugins.media_mirror_sender.worker import claim, complete, deliver

NODE = "paired-test"
DEPLOYED_PREFIX = "/deployed-files"
CUSTOM_PREFIX = "/replica-files"
CUSTOM_DIRECTORY = "library/archive"


def upgrade_full_sync_schema(connection: Connection) -> None:
    migration = import_module("migrations.versions.0070_media_mirror_full_sync")
    with Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()


@pytest.mark.skipif(
    not os.getenv("EVERUNFOLD_TEST_MEDIA_FRONTEND"), reason="needs frontend checkout"
)
def test_paired_media_round_trip(
    tmp_path: Path,
    test_settings: Settings,
    disposable_postgres: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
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
                        "nextjs_to_fastapi_token_env": "TEST_PAIRED_REPORT",
                    },
                    "settings": {"source_epoch": str(epoch)},
                },
                "environment": {
                    "TEST_PAIRED_IN": token,
                    "TEST_PAIRED_REPORT": secrets.token_hex(32),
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
        inventory_file = root / "inventory.json"
        while not ready.exists() or not inventory_file.exists():
            assert process.poll() is None and time.monotonic() < deadline, "fixture did not start"
            time.sleep(0.1)
        fixture = json.loads(ready.read_text("utf-8"))
        destination = Destination(f"http://127.0.0.1:{fixture['port']}", token)
        inventory = ExtensionInventory.model_validate_json(inventory_file.read_bytes())
        (receiver,) = inventory.plugins
        assert receiver.id == MIRROR_RECEIVER and receiver.management is None
        assert not receiver.components
        asyncio.run(exercise(config, root, epoch, destination, inventory))
        failures = [
            r.media_upload_failure for r in caplog.records if hasattr(r, "media_upload_failure")
        ]
        assert {record["failure_policy"] for record in failures} == {"continue", "rollback"}
        assert all(record["reason"] == "check_reported_failure" for record in failures)
    finally:
        assert process.stdin
        process.stdin.close()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


async def report_applied_worker(runtime: Runtime, root: Path, expected_revision: int) -> None:
    async with asyncio.timeout(15):
        while True:
            inventory = ExtensionInventory.model_validate_json(
                (root / "inventory.json").read_bytes()
            )
            if inventory.management and any(
                w.revision == expected_revision and MIRROR_RECEIVER in w.services
                for w in inventory.management.workers
            ):
                break
            await asyncio.sleep(0.1)
    (receiver,) = inventory.plugins
    assert receiver.management is not None
    assert {f.key for f in receiver.management.fields} == {"receive_directory", "public_prefix"}
    async with runtime.database.session() as session:
        await install_inventory(session, runtime.settings, NODE, inventory)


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
    config: Settings, root: Path, epoch: UUID, target: Destination, inventory: ExtensionInventory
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
                        MediaUploadReceipt,
                        User,
                        UserAvatar,
                        MediaMirrorScan,
                        MediaMirrorDelivery,
                        SettingsAudit,
                        SettingsDeliveryEvent,
                        TranslationOverride,
                    )
                ],
            )
            await connection.run_sync(upgrade_full_sync_schema)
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
                        node_id=NODE, reported_at=now(), data=inventory.model_dump(mode="json")
                    ),
                    TaskPlan(id=MIRROR_SENDER + ".deliver", enabled=True, next_at=now()),
                    asset,
                ]
            )
        async with db.session() as s:
            await stage_media_change(s, asset, "put", config)
            assert not await s.scalar(select(MediaMirrorDelivery))
            assert await start_mirror_upload(s, asset, config) is not None
            await s.rollback()
            assert not await s.scalar(select(MediaMirrorDelivery))
            assert await start_mirror_upload(s, asset, config) is not None
            await s.commit()
        assert (await deliver(config))["processed"] == 0  # Desired but not yet acknowledged.
        assert not destination_file.exists()
        async with db.session() as s:
            service = SettingsService(s, config)
            policy = await service.policy(NODE)
            await service.enqueue(NODE, epoch, "cache-policy", policy.revision, policy.value)
            await s.commit()
        assert await deliver_batch(config) == 1
        await report_applied_worker(runtime, root, 1)
        # A first worker acknowledgement publishes the shared frontend capabilities.
        assert await deliver_batch(config) == 1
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
            async with db.session() as session, session.begin():
                outdated, created = await start_full_sync(session, epoch, NODE, target, uuid4())
                assert created and outdated.total == 1 and outdated.status == "queued"
            revision = await stage_receiver_settings(
                runtime,
                config,
                actor,
                1,
                {"receive_directory": CUSTOM_DIRECTORY, "public_prefix": CUSTOM_PREFIX},
            )
            assert (await deliver(config))["processed"] == 0
            assert await deliver_batch(config) == 1
            await report_applied_worker(runtime, root, revision)
            async with db.session() as session:
                receiver_binding = (await read_targets(session, config))[NODE]
            identity = CacheReceiverTarget(node_id=NODE, source_epoch=str(epoch))
            paths = await receiver_request(
                runtime,
                receiver_binding,
                identity,
                MediaMirrorReceiverPaths,
                operation="media-paths",
            )
            object_directory = uploads.with_suffix(".locations") / CUSTOM_DIRECTORY / ".objects"
            assert Path(paths.default_receive_directory or "") == uploads
            assert Path(paths.effective_receive_directory or "") == object_directory
            bare = await client.get(
                "/internal/plugins/core.media-mirror/v1/status",
                headers={
                    "Authorization": f"Bearer {target.token}",
                    "X-Everunfold-Node": NODE,
                    "X-Everunfold-Source-Epoch": str(epoch),
                },
            )
            assert bare.status_code == 200 and bare.json() == identity.model_dump(mode="json")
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
            async with db.session() as session:
                cancelled = (await full_sync_statuses(session, config, epoch, [NODE]))[NODE]
                assert cancelled.id == outdated.id and cancelled.status == "cancelled"
                assert cancelled.confirmed == cancelled.pending == 0 and cancelled.skipped == 1
                assert not await full_sync_statuses(
                    session,
                    config,
                    epoch,
                    [NODE],
                    target=Destination(target.origin, target.token, CUSTOM_DIRECTORY),
                )
            assert (await deliver(config))["processed"] == 0
            replica = object_directory / key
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
            await report_applied_worker(runtime, root, revision)
            assert (await deliver(config))["processed"] == 0  # URL-only change.
            assert (await client.get(f"{CUSTOM_PREFIX}/{key}")).status_code == 404
            assert (await client.get(f"{DEPLOYED_PREFIX}/{key}")).status_code == 404
            assert replica.read_bytes() == payload

            revision = await stage_receiver_settings(
                runtime, config, actor, revision, {"receive_directory": CUSTOM_DIRECTORY}
            )
            assert await deliver_batch(config) == 1
            await report_applied_worker(runtime, root, revision)
            assert (await deliver(config))["processed"] == 0
            inherited = await client.get(f"{DEPLOYED_PREFIX}/{key}")
            assert inherited.status_code == 200 and inherited.content == payload
            await exercise_full_sync(
                runtime, config, target, client, epoch, asset, replica, storage
            )
            await exercise_new_upload(runtime, config, client, epoch, actor.id)
            active_target = Destination(target.origin, target.token, CUSTOM_DIRECTORY)
            await exercise_upload_rollback(runtime, config, client, epoch, actor.id, active_target)
            await exercise_upload_continue(runtime, config, client, epoch, actor.id)
    finally:
        await runtime.close()


async def exercise_new_upload(
    runtime: Runtime, config: Settings, client: httpx.AsyncClient, epoch: UUID, actor: UUID
) -> None:
    payload = b"a new library upload, not an existing asset"
    upload = MediaUpload(filename="newly-uploaded.bin", upload_id=str(uuid4()))
    async with runtime.database.session() as session:
        service = MediaService(session, config)
        pending = await service.start_upload_media(upload, payload, actor)
        assert pending.status == "processing" and pending.item is None
        step = next(step for step in pending.steps if step.id == MIRROR_SENDER + ".mirror")
        assert step.completed == 0 and step.total == 1
    async with runtime.database.session() as session:
        asset = await session.get(MediaAsset, uuid5(actor, upload.upload_id))
        assert asset is not None and asset.status == "processing"
        key = asset.object_key
        row = await session.get(MediaMirrorDelivery, (NODE, epoch, key))
        assert row is not None and row.operation == "put"
        assert row.delivered_at is None and row.next_attempt_at <= now()
        status = await MediaService(session, config).upload_status(upload.upload_id, actor)
        assert status.status == "processing" and status.item is None
    assert (await client.get(f"{DEPLOYED_PREFIX}/{key}")).status_code == 404

    # No manual sync or history scan is needed for an asset uploaded with the hook enabled.
    result = await deliver(config)
    assert result["scanned"] == 0 and result["delivered"] == 1
    received = await client.get(f"{DEPLOYED_PREFIX}/{key}")
    assert received.status_code == 200 and received.content == payload
    await advance_uploads(config)
    async with runtime.database.session() as session:
        row = await session.get(MediaMirrorDelivery, (NODE, epoch, key))
        assert row is not None and row.delivered_at is not None
        status = await MediaService(session, config).upload_status(upload.upload_id, actor)
        assert status.status == "ready" and status.item is not None and not status.item.reused
        step = next(step for step in status.steps if step.id == MIRROR_SENDER + ".mirror")
        assert step.completed == step.total == 1 and step.status == "succeeded"

    # A fresh upload ID may reuse the object. Confirmed bytes must not be resent.
    reused = MediaUpload(filename=upload.filename, upload_id=str(uuid4()))
    async with runtime.database.session() as session:
        prior = await session.get(MediaMirrorDelivery, (NODE, epoch, key))
        assert prior is not None and prior.delivered_at is not None
        confirmed_at = prior.delivered_at
        ready = await MediaService(session, config).start_upload_media(reused, payload, actor)
        assert ready.status == "ready" and ready.item is not None and ready.item.reused
        mirror = next(step for step in ready.steps if step.id == MIRROR_SENDER + ".mirror")
        assert mirror.status == "skipped"
    async with runtime.database.session() as session, session.begin():
        row = await session.get(MediaMirrorDelivery, (NODE, epoch, key))
        assert row is not None and row.delivered_at == confirmed_at
        # Model an enabled receiver without a delivery for this pre-existing file.
        await session.delete(row)
    unconfirmed = MediaUpload(filename=upload.filename, upload_id=str(uuid4()))
    async with runtime.database.session() as session:
        waiting = await MediaService(session, config).start_upload_media(
            unconfirmed, payload, actor
        )
        assert waiting.status == "processing" and waiting.item is None
        mirror = next(step for step in waiting.steps if step.id == MIRROR_SENDER + ".mirror")
        assert mirror.status == "running" and mirror.completed == 0 and mirror.total == 1
        original = await session.get(MediaAsset, uuid5(actor, upload.upload_id))
        assert original is not None and original.status == "ready"
    assert (await deliver(config))["delivered"] == 1
    await advance_uploads(config)
    async with runtime.database.session() as session:
        final = await MediaService(session, config).upload_status(unconfirmed.upload_id, actor)
        assert final.status == "ready" and final.item is not None and final.item.reused
        mirror = next(step for step in final.steps if step.id == MIRROR_SENDER + ".mirror")
        assert mirror.status == "succeeded" and mirror.completed == mirror.total == 1


async def advance_uploads(config: Settings) -> None:
    # A workflow check is scheduled separately from the delivery acknowledgement.
    await asyncio.sleep(1.1)
    await reconcile_uploads(config)
    # Compensation is a separate committed transition after the last failed check.
    await reconcile_uploads(config)


async def exercise_upload_rollback(
    runtime: Runtime,
    config: Settings,
    client: httpx.AsyncClient,
    epoch: UUID,
    actor: UUID,
    target: Destination,
) -> None:
    config = config.model_copy(
        update={
            "media_mirror": config.media_mirror.model_copy(
                update={"upload_failure_policy": "rollback"}
            )
        }
    )
    storage = LocalObjectStorage(config.uploads_directory)
    upload = MediaUpload(filename="rollback.bin", upload_id=str(uuid4()))
    payload = b"an original to retract when its receiver acknowledgement is lost"
    async with runtime.database.session() as session:
        status = await MediaService(session, config).start_upload_media(upload, payload, actor)
        assert status.status == "processing" and status.item is None
    async with runtime.database.session() as session, session.begin():
        asset = await session.get(MediaAsset, uuid5(actor, upload.upload_id))
        assert asset is not None
        key = asset.object_key
        row = await session.get(MediaMirrorDelivery, (NODE, epoch, key))
        assert row is not None
        row.attempts = config.outbox.max_attempts - 1
    (leased,) = await claim(runtime.database, config, epoch, [NODE], 1)
    assert leased.object_key == key and leased.attempts == config.outbox.max_attempts
    assert await send(client, leased, target, storage, 5) is None
    assert (await client.get(f"{DEPLOYED_PREFIX}/{key}")).content == payload

    # A final in-flight attempt is not exhausted until the worker releases its lease.
    await advance_uploads(config)
    async with runtime.database.session() as session:
        status = await MediaService(session, config).upload_status(upload.upload_id, actor)
        assert status.status == "processing" and status.item is None
    assert await complete(runtime.database, config, leased, target, "receiver_timeout")
    await advance_uploads(config)
    async with runtime.database.session() as session:
        status = await MediaService(session, config).upload_status(upload.upload_id, actor)
        assert status.status == "failed" and status.item is None
        row = await session.get(MediaMirrorDelivery, (NODE, epoch, key))
        assert row and row.operation == "delete" and row.revision > leased.revision
        assert row.delivered_at is None
    assert not storage.path(key).exists()
    assert not await complete(runtime.database, config, leased, target, None)
    assert (await deliver(config))["delivered"] == 1
    assert (await client.get(f"{DEPLOYED_PREFIX}/{key}")).status_code == 404


async def exercise_upload_continue(
    runtime: Runtime, config: Settings, client: httpx.AsyncClient, epoch: UUID, actor: UUID
) -> None:
    payload = b"an original kept when the receiver exhausts its attempts"
    upload = MediaUpload(filename="retained.bin", upload_id=str(uuid4()))
    async with runtime.database.session() as session:
        status = await MediaService(session, config).start_upload_media(upload, payload, actor)
        assert status.status == "processing" and status.item is None
    async with runtime.database.session() as session, session.begin():
        asset = await session.get(MediaAsset, uuid5(actor, upload.upload_id))
        assert asset is not None
        key = asset.object_key
        row = await session.get(MediaMirrorDelivery, (NODE, epoch, key))
        assert row is not None and row.lease is None
        row.attempts, row.error = config.outbox.max_attempts, "receiver_timeout"
    await advance_uploads(config)
    async with runtime.database.session() as session, session.begin():
        status = await MediaService(session, config).upload_status(upload.upload_id, actor)
        assert status.status == "ready" and status.item is not None
        step = next(step for step in status.steps if step.id == MIRROR_SENDER + ".mirror")
        assert step.status == "warning" and step.completed == 0 and step.total == 1
        assert LocalObjectStorage(config.uploads_directory).path(key).read_bytes() == payload
        row = await session.get(MediaMirrorDelivery, (NODE, epoch, key))
        assert row is not None and row.operation == "put" and row.delivered_at is None
        row.attempts, row.next_attempt_at = 0, now()
    assert (await deliver(config))["delivered"] == 1
    assert (await client.get(f"{DEPLOYED_PREFIX}/{key}")).content == payload


async def exercise_full_sync(
    runtime: Runtime,
    config: Settings,
    old_target: Destination,
    client: httpx.AsyncClient,
    epoch: UUID,
    original: MediaAsset,
    replica: Path,
    storage: LocalObjectStorage,
) -> None:
    db = runtime.database
    target = Destination(old_target.origin, old_target.token, CUSTOM_DIRECTORY)

    def fixture_asset(filename: str, **attributes: object) -> MediaAsset:
        key = uuid4()
        payload = filename.encode()
        asset = MediaAsset(
            id=key,
            uploader_id=original.uploader_id,
            object_key=f"2026/11/{key}/{filename}",
            filename=filename,
            mime="application/octet-stream",
            size=len(payload),
            status="ready",
            sha256=hashlib.sha256(payload).hexdigest(),
            **attributes,
        )
        if filename != "missing.bin":
            storage.publish(asset.object_key, payload, asset.sha256)
        return asset

    variant = fixture_asset("variant.bin", source_id=original.id)
    removed = fixture_asset("removed.bin")
    deleted = fixture_asset("deleted.bin", deleted_at=now(), purged_at=now())
    foreign = fixture_asset("external.bin", storage_id="remote")
    async with db.session() as session, session.begin():
        row = await session.get(MediaMirrorDelivery, (NODE, epoch, original.object_key))
        assert row is not None and row.delivered_at is not None
        confirmed = row.delivered_at
        peer = delivery_values("other-node", epoch, original, "put")
        session.add(MediaMirrorDelivery(**{**peer, "delivered_at": confirmed}))
        row.delivered_at = None
        row.attempts = 0
        row.next_attempt_at = now()
        session.add_all([variant, removed, deleted, foreign])

    # A full sync should not attach to a normal delivery that is already in flight.
    (leased,) = await claim(db, config, epoch, [NODE], 1)
    request_id, same_job_request_id = uuid4(), uuid4()
    async with db.session() as session, session.begin():
        initial, created = await start_full_sync(session, epoch, NODE, target, request_id)
        alias, alias_created = await start_full_sync(
            session, epoch, NODE, target, same_job_request_id
        )
        assert created and not alias_created and alias.id == initial.id
        assert initial.status == "queued" and initial.total == 3 and initial.queued == 0
        assert initial.pending == 3 and not initial.confirmed

        late = fixture_asset("late.bin")
        session.add(late)
        await session.flush()
        assert await start_mirror_upload(session, late, config) is not None
        removed = await session.merge(removed)
        removed.deleted_at = now()
        removed.revision += 1
        await stage_media_change(session, removed, "visibility", config)

    async with db.session() as session, session.begin():
        assert await prepare_full_sync_page(session, config, epoch, NODE, old_target) == 0
        assert await prepare_full_sync_page(session, config, epoch, NODE, target) == 1
        status = (await full_sync_statuses(session, config, epoch, [NODE]))[NODE]
        assert status.id == initial.id and status.status == "running"
        assert status.total == 3 and status.queued == status.skipped == 1
        assert status.pending == 2 and status.confirmed == 0
        row = await session.get(MediaMirrorDelivery, (NODE, epoch, original.object_key))
        assert row is not None and row.lease == leased.lease
        plan = await session.get(TaskPlan, MIRROR_SENDER + ".deliver")
        assert plan is not None
        plan.enabled = False

    assert (await deliver(config))["processed"] == 0
    assert not await complete(db, config, leased, target, None, full_sync_id=initial.id)
    async with db.session() as session, session.begin():
        status = (await full_sync_statuses(session, config, epoch, [NODE], target=target))[NODE]
        assert status.id == initial.id and status.pending == 2 and status.confirmed == 0
        row = await session.get(MediaMirrorDelivery, (NODE, epoch, original.object_key))
        assert row is not None and row.lease is None and row.attempts == 0
        plan = await session.get(TaskPlan, MIRROR_SENDER + ".deliver")
        assert plan is not None
        plan.enabled = True

    (leased,) = await claim(db, config, epoch, [NODE], 1)
    assert leased.object_key == original.object_key
    assert await send(client, leased, target, storage, 5) is None
    assert await complete(db, config, leased, target, None)
    with pytest.MonkeyPatch.context() as pending_cap:
        pending_cap.setattr("app.plugins.media_mirror_sender.full_sync.SCAN_PAGE", 1)
        async with db.session() as session, session.begin():
            assert await prepare_full_sync_page(session, config, epoch, NODE, target) == 0
            status = (await full_sync_statuses(session, config, epoch, [NODE]))[NODE]
            assert status.queued == 1 and status.confirmed == 0 and status.pending == 2
            row = await session.get(MediaMirrorDelivery, (NODE, epoch, variant.object_key))
            assert row is not None and row.lease is None
            ordinary = await session.get(MediaMirrorDelivery, (NODE, epoch, late.object_key))
            assert ordinary is not None and ordinary.lease is None
            row.attempts = ordinary.attempts = 1
            await session.flush()
            assert await reset_deliveries(session, epoch, [NODE], include_delivered=False) == 1
            await session.refresh(row)
            await session.refresh(ordinary)
            assert row.attempts == 1 and ordinary.attempts == 0

    replica_contents = replica.read_bytes()
    replica.unlink()
    assert (await client.get(f"{DEPLOYED_PREFIX}/{original.object_key}")).status_code == 404
    metrics = await deliver(config)
    assert metrics["full_sync_queued"] == 1
    assert replica.read_bytes() == replica_contents
    assert (await client.get(f"{DEPLOYED_PREFIX}/{variant.object_key}")).content == b"variant.bin"
    assert (await client.get(f"{DEPLOYED_PREFIX}/{late.object_key}")).content == b"late.bin"
    async with db.session() as session, session.begin():
        reports = await full_sync_statuses(session, config, epoch, [NODE, "other-node"])
        assert list(reports) == [NODE]
        status = reports[NODE]
        assert status.id == initial.id and status.status == "completed" and status.finished_at
        assert status.total == 3 and status.queued == status.confirmed == 2
        assert status.skipped == 1 and status.pending == status.failed == 0
        previous = (await full_sync_statuses(session, config, epoch, [NODE], target=old_target))[
            NODE
        ]
        assert previous.id != initial.id and previous.status == "cancelled"
        for same in [request_id, same_job_request_id]:
            replayed, created = await start_full_sync(session, epoch, NODE, target, same)
            assert not created and replayed == status
        row = await session.get(MediaMirrorDelivery, ("other-node", epoch, original.object_key))
        assert row is not None and row.delivered_at == confirmed and row.attempts == 0
        session.add(fixture_asset("missing.bin"))

    one_try = config.model_copy(
        update={"outbox": config.outbox.model_copy(update={"max_attempts": 1})}
    )
    async with db.session() as session, session.begin():
        next_job, created = await start_full_sync(session, epoch, NODE, target, uuid4())
        assert created and next_job.id != initial.id and next_job.total == 4
    await deliver(one_try)
    async with db.session() as session:
        status = (await full_sync_statuses(session, config, epoch, [NODE]))[NODE]
        assert status.id == next_job.id and status.status == "partial" and status.finished_at
        assert status.total == status.queued == 4 and status.confirmed == 3
        assert status.pending == status.skipped == 0 and status.failed == 1
        assert status.errors == {"source_missing": 1}
        # Later cases restore the normal attempt budget. Keep this intentionally missing
        # full-sync fixture from becoming their next eligible delivery.
        missing_delivery = await session.scalar(
            select(MediaMirrorDelivery).where(MediaMirrorDelivery.filename == "missing.bin")
        )
        assert missing_delivery and missing_delivery.delivered_at is None
        missing_delivery.next_attempt_at = now() + timedelta(hours=1)
        await session.commit()
