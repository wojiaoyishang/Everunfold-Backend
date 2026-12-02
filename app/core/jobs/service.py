"""Short transactions for plan reconciliation and execution ownership."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.jobs.definitions import TaskDefinition, definitions
from app.core.jobs.models import TaskPlan, TaskRun
from app.core.jobs.progress_models import TaskProgressEventRecord
from app.core.plugins.loader import LoadedPlugin
from app.core.plugins.state import plugin_availability
from app.modules.content.models import SiteSettings


def now() -> datetime:
    return datetime.now(UTC)


async def active_plugins(session: AsyncSession) -> dict[str, LoadedPlugin]:
    from app.core.plugins.loader import plugin_catalog

    site = await session.get(SiteSettings, 1)
    data = site.data if site else {}
    return plugin_availability(data, plugin_catalog()).ready


async def available(session: AsyncSession) -> set[str]:
    return {"core", *(await active_plugins(session))}


async def active_definitions(session: AsyncSession) -> dict[str, tuple[str, TaskDefinition]]:
    return definitions((await active_plugins(session)).values())


async def reconcile(session: AsyncSession) -> None:
    catalog = await active_definitions(session)
    retired = TaskRun.task_id.not_in(catalog.keys())
    await session.execute(
        update(TaskRun)
        .where(retired, TaskRun.status == "queued")
        .values(status="cancelled", finished_at=now())
    )
    await session.execute(
        update(TaskRun)
        .where(retired, TaskRun.status == "running", TaskRun.lease_until < now())
        .values(status="unknown", error="execution_lease_expired", finished_at=now())
    )
    for identity, (plugin, spec) in catalog.items():
        await session.execute(
            insert(TaskPlan)
            .values(id=identity, enabled=spec.enabled, next_at=now(), checkpoint={})
            .on_conflict_do_nothing()
        )
        plan = await session.scalar(
            select(TaskPlan).where(TaskPlan.id == identity).with_for_update()
        )
        assert plan is not None
        active = list(
            await session.scalars(
                select(TaskRun)
                .where(TaskRun.task_id == identity, TaskRun.status.in_(["queued", "running"]))
                .with_for_update()
            )
        )
        for run in active:
            if run.status == "running" and run.lease_until and run.lease_until < now():
                run.status, run.error, run.finished_at = "unknown", "execution_lease_expired", now()
                if spec.kind == "resident":
                    history = list(
                        await session.scalars(
                            select(TaskRun.status)
                            .where(TaskRun.task_id == identity, TaskRun.id != run.id)
                            .order_by(TaskRun.planned_at.desc())
                            .limit(7)
                        )
                    )
                    failures = 1
                    for previous in history:
                        if previous not in {"failed", "unknown"}:
                            break
                        failures += 1
                    plan.next_at = now() + timedelta(seconds=min(300, 15 * 2 ** (failures - 1)))
                    if failures >= 8:
                        plan.enabled = False
                elif plugin != "core" and not spec.recover_interrupted:
                    plan.enabled = False
                else:
                    plan.next_at = max(plan.next_at, now() + timedelta(seconds=10))
            elif not plan.enabled:
                if run.status == "queued":
                    run.status, run.finished_at = "cancelled", now()
        if spec.manual_only or not plan.enabled or plan.next_at > now():
            continue
        # Registered executions recover; missed, unregistered ticks coalesce to one current scan.
        if not any(run.status in {"queued", "running"} for run in active):
            session.add(
                TaskRun(
                    task_id=identity, planned_at=now(), parameters=spec.default_parameters.copy()
                )
            )
        plan.next_at = now() + timedelta(seconds=spec.interval)
    # Compact routine no-op polling records; executions that changed data remain durable.
    expired = (
        select(TaskRun.id)
        .where(
            TaskRun.task_id.in_(
                [
                    "core.cache-events",
                    "core.notifications",
                    "core.settings",
                    "core.callbacks",
                    "core.publication",
                    "core.mail-test",
                    "core.ai-writing.generate",
                    "core.email-verification",
                    *(spec.id for _, spec in catalog.values() if spec.compact_noop),
                ]
            ),
            TaskRun.status == "succeeded",
            TaskRun.planned_at < now() - timedelta(hours=1),
            or_(
                TaskRun.result["completed"].as_integer() == 0,
                TaskRun.result["processed"].as_integer() == 0,
            ),
        )
        .limit(100)
    )
    expired_ids = list(await session.scalars(expired))
    await session.execute(
        delete(TaskProgressEventRecord).where(
            TaskProgressEventRecord.resource == "runtime",
            TaskProgressEventRecord.resource_id.in_(expired_ids),
        )
    )
    await session.execute(delete(TaskRun).where(TaskRun.id.in_(expired_ids)))
    await session.commit()


async def claim(
    session: AsyncSession, identity: UUID, owner: str
) -> tuple[TaskRun, TaskDefinition] | None:
    run = await session.scalar(select(TaskRun).where(TaskRun.id == identity).with_for_update())
    if run is None or run.status != "queued":
        return None
    entry = (await active_definitions(session)).get(run.task_id)
    plan = await session.get(TaskPlan, run.task_id)
    if not entry or not plan or not plan.enabled:
        run.status, run.finished_at = "cancelled", now()
        await session.commit()
        return None
    run.status, run.owner, run.started_at = "running", owner, now()
    run.lease_until = now() + timedelta(
        seconds=20 if entry[1].kind == "resident" else entry[1].timeout + 15
    )
    await session.commit()
    return run, entry[1]
