"""Database control-plane operations for provider-owned schedulers."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import inspect, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import AdminPrincipal
from app.config import get_settings
from app.execution_profiles import unified_scheduler
from app.models.registry import (
    AdminAuditEvent,
    DatasetRegistry,
    FullMarketAdmission,
    HistoricalBackfillRequest,
    SchedulerControl,
    SchedulerControlLane,
    SchedulerDataset,
)
from app.provider_catalog import DEFAULT_LANE
from app.services.admin_audit import record_admin_audit
from app.services.feed_schedule import feed_schedule_view
from app.services.provider_metadata import provider_lanes
from app.services.scheduler_start import scheduler_start_blockers, scheduler_start_datasets
from app.utils import ensure_utc, utc_now


class SchedulerControlError(Exception):
    """Base error for scheduler control-plane operations."""


class SchedulerControlNotFoundError(SchedulerControlError):
    """The requested scheduler key is not registered."""


class SchedulerControlRevisionConflictError(SchedulerControlError):
    """The caller attempted to mutate an outdated scheduler revision."""


class SchedulerControlScopeError(SchedulerControlError):
    """The authenticated Source credential is outside the scheduler scope."""


class SchedulerControlLaneError(SchedulerControlError):
    """The reported execution lane is not one of the provider's catalog lanes."""


class SchedulerControlStartBlockedError(SchedulerControlError):
    """Governed start prerequisites are unmet; reason codes contain no configuration."""

    def __init__(self, blockers: list[str]):
        super().__init__("Scheduler start is blocked")
        self.blockers = blockers


# Compatibility aliases for callers that use shorter names.
SchedulerNotFoundError = SchedulerControlNotFoundError
SchedulerRevisionConflictError = SchedulerControlRevisionConflictError
SchedulerScopeError = SchedulerControlScopeError


def _normalize_timestamp(value: datetime | None) -> datetime | None:
    return ensure_utc(value) if value is not None else None


async def list_scheduler_controls(db: AsyncSession) -> list[SchedulerControl]:
    """Return all registered schedulers in stable key order."""
    result = await db.execute(
        select(SchedulerControl)
        .where(SchedulerControl.retired_at.is_(None))
        .options(
            selectinload(SchedulerControl.scheduler_datasets),
            selectinload(SchedulerControl.lanes),
        )
        .order_by(SchedulerControl.scheduler_key)
    )
    return list(result.scalars().all())


async def get_scheduler_control(db: AsyncSession, scheduler_key: str) -> SchedulerControl | None:
    """Load one scheduler without acquiring a mutation lock."""
    result = await db.execute(
        select(SchedulerControl)
        .options(
            selectinload(SchedulerControl.scheduler_datasets),
            selectinload(SchedulerControl.lanes),
        )
        .where(SchedulerControl.scheduler_key == scheduler_key)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def update_scheduler_desired_state(
    db: AsyncSession,
    *,
    scheduler_key: str,
    desired_state: str,
    expected_revision: int,
    principal: AdminPrincipal,
    commit: bool = True,
) -> SchedulerControl:
    """Atomically update desired state and append its Admin audit event."""
    from app.services.full_market_admission import (
        eligibility,
        freeze_admission,
        lock_calendars,
        lock_environment,
    )

    datasets = None

    from app.services.provider_work import lock_provider

    provider = await db.scalar(
        select(SchedulerControl.provider).where(SchedulerControl.scheduler_key == scheduler_key)
    )
    if provider is not None:
        await lock_provider(db, provider)
    if unified_scheduler(scheduler_key):
        await lock_environment(db)
    if desired_state == "running" and unified_scheduler(scheduler_key):
        datasets = await scheduler_start_datasets(db, scheduler_key, lock=True)
        await lock_calendars(db, datasets)
    result = await db.execute(
        select(SchedulerControl)
        .options(
            selectinload(SchedulerControl.scheduler_datasets),
            selectinload(SchedulerControl.lanes),
        )
        .where(SchedulerControl.scheduler_key == scheduler_key)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    row = result.scalar_one_or_none()
    if row is None:
        raise SchedulerControlNotFoundError(scheduler_key)
    if row.revision != expected_revision:
        raise SchedulerControlRevisionConflictError(
            f"scheduler revision is {row.revision}, expected {expected_revision}"
        )

    if desired_state == "running" and row.retired_at is not None:
        raise SchedulerControlStartBlockedError(["scheduler_retired"])

    if row.desired_state == desired_state:
        return row

    if desired_state == "running":
        blockers = await scheduler_start_blockers(db, row, scheduler_dataset_keys(row), datasets)
        if blockers:
            raise SchedulerControlStartBlockedError(blockers)
        if datasets is not None:
            await freeze_admission(
                db,
                row,
                await eligibility(db, row.provider, datasets),
            )

    row.desired_state = desired_state
    row.revision += 1
    row.updated_at = utc_now()
    await record_admin_audit(
        db,
        principal,
        action="update",
        resource_type="scheduler_control",
        resource_id=row.scheduler_key,
        details={
            "desired_state": row.desired_state,
            "expected_revision": expected_revision,
            "revision": row.revision,
        },
        commit=False,
    )
    if commit:
        await db.commit()
        refreshed = await get_scheduler_control(db, scheduler_key)
        if refreshed is not None:
            row = refreshed
    return row


async def emergency_stop_controls(
    db: AsyncSession, *, actor: str, reason: str, apply: bool
) -> list[dict[str, Any]]:
    """Stop every active control without Dashboard or Admin API dependencies.

    Locks follow the Owner mutation order: providers, environment, then controls.
    Replaces the retired FULL_MARKET_ENABLED kill switch; nothing is started.
    """
    from app.services.full_market_admission import lock_environment
    from app.services.provider_work import lock_provider

    providers = sorted(
        set(
            await db.scalars(
                select(SchedulerControl.provider).where(SchedulerControl.retired_at.is_(None))
            )
        )
    )
    for provider in providers:
        await lock_provider(db, provider)
    await lock_environment(db)
    rows = (
        await db.scalars(
            select(SchedulerControl)
            .where(
                SchedulerControl.retired_at.is_(None),
                SchedulerControl.desired_state != "stopped",
            )
            .order_by(SchedulerControl.scheduler_key)
            .execution_options(populate_existing=True)
            .with_for_update()
        )
    ).all()
    stopped = []
    for row in rows:
        stopped.append(
            {
                "scheduler_key": row.scheduler_key,
                "provider": row.provider,
                "observed_state": row.observed_state,
                "revision": row.revision + 1 if apply else row.revision,
            }
        )
        if not apply:
            continue
        row.desired_state = "stopped"
        row.revision += 1
        row.updated_at = utc_now()
        db.add(
            AdminAuditEvent(
                actor_type="deployment",
                actor_id=actor,
                actor_display_name=actor,
                action="stop",
                resource_type="scheduler_control",
                resource_id=row.scheduler_key,
                details={
                    "reason": "emergency_stop",
                    "note": reason,
                    "revision": row.revision,
                },
            )
        )
    if apply:
        await db.commit()
    else:
        await db.rollback()
    return stopped


def _source_scope(db: AsyncSession) -> tuple[str | None, list[str] | None]:
    info: dict[str, Any] = db.info if isinstance(db.info, dict) else {}
    source_name = info.get("source_name")
    allowed_datasets = info.get("allowed_datasets")
    if source_name is not None and not isinstance(source_name, str):
        source_name = str(source_name)
    if allowed_datasets is not None and not isinstance(allowed_datasets, list):
        # A malformed credential scope must fail closed rather than becoming
        # equivalent to a provider-wide (NULL) scope.
        return source_name, ["__invalid_scope__"]
    return source_name, allowed_datasets


def _loaded_scheduler_dataset_keys(row: SchedulerControl) -> list[str]:
    """Return normalized mappings without triggering an async lazy load."""
    try:
        loaded = inspect(row).attrs.scheduler_datasets.loaded_value
    except (AttributeError, KeyError):
        return []
    if not isinstance(loaded, (list, tuple)):
        return []
    return [
        item.dataset_key for item in loaded if isinstance(getattr(item, "dataset_key", None), str)
    ]


def _loaded_lanes(row: SchedulerControl) -> list[SchedulerControlLane]:
    """Return eagerly loaded lane reports without triggering an async lazy load."""
    try:
        loaded = inspect(row).attrs.lanes.loaded_value
    except (AttributeError, KeyError):
        return []
    if not isinstance(loaded, (list, tuple)):
        return []
    return [item for item in loaded if isinstance(item, SchedulerControlLane)]


def scheduler_dataset_keys(row: SchedulerControl) -> list[str]:
    """Return only eagerly loaded scheduler-to-dataset associations.

    ``SchedulerDataset`` is the sole source of scheduler dataset scope.  Missing
    or empty associations intentionally produce an empty list so Source scope
    checks and response projections fail closed without triggering async lazy
    loading.
    """

    return _loaded_scheduler_dataset_keys(row)


def _check_source_scope(db: AsyncSession, row: SchedulerControl) -> None:
    source_name, allowed_datasets = _source_scope(db)
    provider_matches = (
        isinstance(source_name, str) and source_name.strip().lower() == row.provider.strip().lower()
    )
    normalized_datasets = scheduler_dataset_keys(row)
    datasets_match = bool(normalized_datasets) and (
        allowed_datasets is None
        or (
            bool(set(normalized_datasets) & set(allowed_datasets))
            if unified_scheduler(row.scheduler_key)
            else all(dataset_key in allowed_datasets for dataset_key in normalized_datasets)
        )
    )
    if not provider_matches or not datasets_match:
        raise SchedulerControlScopeError("Source credential is not authorized for this scheduler")


async def deployment_ready(db: AsyncSession, row: SchedulerControl) -> bool:
    """Do not poll, acknowledge or mutate a control on behalf of a running consumer."""
    from app.services.provider_work import deployment_work_pending

    _check_source_scope(db, row)
    if row.retired_at is not None or row.desired_state != "stopped":
        return False
    lanes = {report.lane: report for report in row.lanes}
    if {DEFAULT_LANE, *lanes} != set(provider_lanes(row.provider)):
        return False
    now = utc_now()
    limit = 3 * get_settings().SCHEDULER_EXPECTED_CYCLE_INTERVAL_SECONDS
    reports: list[SchedulerControl | SchedulerControlLane] = [row, *lanes.values()]
    for report in reports:
        heartbeat = report.last_heartbeat_at
        if (
            report.observed_state != "stopped"
            or heartbeat is None
            or not 0 <= (now - ensure_utc(heartbeat)).total_seconds() <= limit
        ):
            return False
    historical = (
        select(HistoricalBackfillRequest.request_id)
        .where(
            HistoricalBackfillRequest.provider == row.provider,
            HistoricalBackfillRequest.status.in_(("running", "queued")),
        )
        .exists()
    )
    if await db.scalar(select(historical)):
        return False
    return not await deployment_work_pending(db, row.provider)


async def poll_scheduler_control(
    db: AsyncSession,
    *,
    scheduler_key: str,
    observed_state: str,
    cycle_started_at: datetime | None = None,
    cycle_completed_at: datetime | None = None,
    last_error: str | None = None,
    lane: str | None = None,
    commit: bool = True,
) -> tuple[SchedulerControl, datetime]:
    """Validate provider scope and persist one Source heartbeat report.

    The default lane's consumer (no ``lane``) reports on the control row. Every
    lane of a provider shares that control, so another lane's consumer reports on
    its own ``scheduler_control_lane`` row and leaves the control row untouched.
    """
    row = await get_scheduler_control(db, scheduler_key)
    if row is None:
        raise SchedulerControlNotFoundError(scheduler_key)
    _check_source_scope(db, row)

    server_time = utc_now()
    if lane is not None and lane != DEFAULT_LANE:
        if lane not in provider_lanes(row.provider):
            raise SchedulerControlLaneError("scheduler control lane is not in the catalog")
        await _record_lane_poll(
            db,
            scheduler_key=scheduler_key,
            lane=lane,
            observed_state=observed_state,
            server_time=server_time,
            cycle_started_at=cycle_started_at,
            cycle_completed_at=cycle_completed_at,
            last_error=last_error,
        )
        if commit:
            await db.commit()
            refreshed = await get_scheduler_control(db, scheduler_key)
            if refreshed is not None:
                row = refreshed
        return row, server_time

    row.observed_state = observed_state
    row.last_heartbeat_at = server_time
    if cycle_started_at is not None:
        row.last_cycle_started_at = _normalize_timestamp(cycle_started_at)
    if cycle_completed_at is not None:
        row.last_cycle_completed_at = _normalize_timestamp(cycle_completed_at)
        # A completed cycle with no error is the explicit success signal that
        # clears an older failure. Idle/long-cycle heartbeats preserve it.
        row.last_error = last_error
    elif last_error is not None:
        row.last_error = last_error
    row.updated_at = server_time
    if commit:
        await db.commit()
        refreshed = await get_scheduler_control(db, scheduler_key)
        if refreshed is not None:
            row = refreshed
    return row, server_time


async def _record_lane_poll(
    db: AsyncSession,
    *,
    scheduler_key: str,
    lane: str,
    observed_state: str,
    server_time: datetime,
    cycle_started_at: datetime | None,
    cycle_completed_at: datetime | None,
    last_error: str | None,
) -> None:
    """Upsert one lane's report with the control row's field rules."""
    values: dict[str, Any] = {
        "observed_state": observed_state,
        "last_heartbeat_at": server_time,
        "updated_at": server_time,
    }
    if cycle_started_at is not None:
        values["last_cycle_started_at"] = _normalize_timestamp(cycle_started_at)
    if cycle_completed_at is not None:
        values["last_cycle_completed_at"] = _normalize_timestamp(cycle_completed_at)
        # As on the control row, a completed cycle without an error clears an older one.
        values["last_error"] = last_error
    elif last_error is not None:
        values["last_error"] = last_error
    statement = insert(SchedulerControlLane).values(
        scheduler_key=scheduler_key, lane=lane, **values
    )
    await db.execute(
        statement.on_conflict_do_update(
            index_elements=[SchedulerControlLane.scheduler_key, SchedulerControlLane.lane],
            set_={key: statement.excluded[key] for key in values},
        )
    )


def _heartbeat_age(heartbeat: datetime | None, reference: datetime) -> float | None:
    return max(0.0, (reference - heartbeat).total_seconds()) if heartbeat else None


def present_scheduler_control(
    row: SchedulerControl, *, now: datetime | None = None
) -> dict[str, Any]:
    """Shape a scheduler ORM row for the Admin API, including heartbeat age.

    ``observed_state`` and the heartbeat fields are the default lane consumer's;
    ``lanes`` lists every other lane consumer's latest report.
    """
    reference = ensure_utc(now) if now is not None else utc_now()
    heartbeat = _normalize_timestamp(row.last_heartbeat_at)
    heartbeat_age = _heartbeat_age(heartbeat, reference)
    return {
        "scheduler_key": row.scheduler_key,
        "execution_profile": "full_market",
        "provider": row.provider,
        "dataset_keys": scheduler_dataset_keys(row),
        "feed_schedules": [
            schedule.model_dump()
            for key in scheduler_dataset_keys(row)
            if (schedule := feed_schedule_view(row.provider, key, reference)) is not None
        ],
        "slot_id": row.slot_id,
        "scheduled_local_time": row.scheduled_local_time,
        "timezone": row.timezone,
        "desired_state": row.desired_state,
        "observed_state": row.observed_state,
        "revision": row.revision,
        "last_heartbeat_at": heartbeat,
        "last_cycle_started_at": _normalize_timestamp(row.last_cycle_started_at),
        "last_cycle_completed_at": _normalize_timestamp(row.last_cycle_completed_at),
        "last_error": row.last_error,
        "created_at": _normalize_timestamp(row.created_at),
        "updated_at": _normalize_timestamp(row.updated_at),
        "heartbeat_age_seconds": heartbeat_age,
        "lanes": [_present_lane(item, reference) for item in _loaded_lanes(row)],
    }


def _present_lane(item: SchedulerControlLane, reference: datetime) -> dict[str, Any]:
    heartbeat = _normalize_timestamp(item.last_heartbeat_at)
    return {
        "lane": item.lane,
        "observed_state": item.observed_state,
        "last_heartbeat_at": heartbeat,
        "last_cycle_started_at": _normalize_timestamp(item.last_cycle_started_at),
        "last_cycle_completed_at": _normalize_timestamp(item.last_cycle_completed_at),
        "last_error": item.last_error,
        "heartbeat_age_seconds": _heartbeat_age(heartbeat, reference),
    }


async def present_admin_scheduler_control(
    db: AsyncSession,
    row: SchedulerControl,
    *,
    datasets: list[DatasetRegistry] | None = None,
    running_since: datetime | None = None,
    running_since_known: bool = False,
) -> dict[str, Any]:
    """Add current authoritative start eligibility without changing Source poll shape.

    A list read passes `datasets` and `running_since` it loaded for every row at
    once; a single read loads them itself.
    """
    if datasets is None:
        datasets = await scheduler_start_datasets(db, row.scheduler_key)
    blockers = await scheduler_start_blockers(db, row, scheduler_dataset_keys(row), datasets)
    from app.services.full_market_admission import admission_projection, eligibility

    projection: dict[str, Any] = {}
    if unified_scheduler(row.scheduler_key):
        # The admission frozen by the current stopped-to-running revision marks
        # when the Owner started it; Dashboard uses it as the first-cycle grace.
        if not running_since_known:
            running_since = (
                await db.scalar(
                    select(FullMarketAdmission.created_at).where(
                        FullMarketAdmission.scheduler_key == row.scheduler_key,
                        FullMarketAdmission.control_revision == row.revision,
                    )
                )
                if row.desired_state == "running"
                else None
            )
        result = await eligibility(db, row.provider, datasets)
        projection = {
            **await admission_projection(db, row.provider),
            "feed_readiness": result["feeds"],
            "capacity": result["capacity"],
            "running_since": _normalize_timestamp(running_since),
        }
    return {
        **present_scheduler_control(row),
        **projection,
        "start_allowed": not blockers,
        "start_blockers": blockers,
        "expected_cycle_interval_seconds": get_settings().SCHEDULER_EXPECTED_CYCLE_INTERVAL_SECONDS,
    }


async def present_admin_scheduler_controls(
    db: AsyncSession, rows: list[SchedulerControl]
) -> list[dict[str, Any]]:
    """Shape every scheduler with a fixed number of reads, however many there are."""
    from app.services.full_market_admission import admission_read_cache, prefetch_admission

    keys = [row.scheduler_key for row in rows]
    datasets: dict[str, list[DatasetRegistry]] = {key: [] for key in keys}
    if keys:
        for scheduler_key, dataset in (
            await db.execute(
                select(SchedulerDataset.scheduler_key, DatasetRegistry)
                .join(DatasetRegistry, DatasetRegistry.dataset_key == SchedulerDataset.dataset_key)
                .where(SchedulerDataset.scheduler_key.in_(keys))
                .order_by(SchedulerDataset.scheduler_key, DatasetRegistry.dataset_key)
                .execution_options(populate_existing=True)
            )
        ).all():
            datasets[scheduler_key].append(dataset)
    running = [
        row
        for row in rows
        if unified_scheduler(row.scheduler_key) and row.desired_state == "running"
    ]
    started: dict[tuple[str, int], datetime] = {}
    if running:
        started = {
            (key, revision): created_at
            for key, revision, created_at in (
                await db.execute(
                    select(
                        FullMarketAdmission.scheduler_key,
                        FullMarketAdmission.control_revision,
                        FullMarketAdmission.created_at,
                    ).where(
                        tuple_(
                            FullMarketAdmission.scheduler_key, FullMarketAdmission.control_revision
                        ).in_([(row.scheduler_key, row.revision) for row in running])
                    )
                )
            ).all()
        }
    with admission_read_cache(db):
        await prefetch_admission(
            db, (row.provider for row in rows if unified_scheduler(row.scheduler_key))
        )
        return [
            await present_admin_scheduler_control(
                db,
                row,
                datasets=datasets[row.scheduler_key],
                running_since=started.get((row.scheduler_key, row.revision)),
                running_since_known=True,
            )
            for row in rows
        ]


__all__ = [
    "SchedulerControlError",
    "SchedulerControlLaneError",
    "SchedulerControlNotFoundError",
    "SchedulerControlRevisionConflictError",
    "SchedulerControlStartBlockedError",
    "SchedulerControlScopeError",
    "SchedulerNotFoundError",
    "SchedulerRevisionConflictError",
    "SchedulerScopeError",
    "get_scheduler_control",
    "list_scheduler_controls",
    "poll_scheduler_control",
    "present_scheduler_control",
    "present_admin_scheduler_control",
    "present_admin_scheduler_controls",
    "scheduler_dataset_keys",
    "update_scheduler_desired_state",
]
