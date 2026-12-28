"""PostgreSQL is the FIFO authority; callers retain the independent host flock.

Global transaction lock order: provider FIFO -> full-market environment/dataset/
calendar/control -> ingestion idempotency -> delivery policy -> run/job rows.
The provider FIFO is one lock per execution lane. The default lane keeps the
provider's original key; a provider-wide operation (``lock_provider``) takes the
default lane first and then every other lane in name order. A transaction that
holds only a non-default lane never takes another lane's lock.
No owner is relinquished by a clock. Recovery requires the same host lock inode,
which can only be acquired after every inheriting provider subprocess has exited.
"""

import hashlib
import json
import re
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    Row,
    Select,
    bindparam,
    cast,
    exists,
    func,
    insert,
    literal,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.config import get_settings
from app.models.provider_work import (
    DEFAULT_LANE,
    ProviderWork,
    ProviderWorkAttempt,
    ProviderWorkOwner,
    ProviderWorkPrepared,
    ProviderWorkReceipt,
)
from app.models.registry import (
    AdminAuditEvent,
    HistoricalBackfillItem,
    IngestionRun,
    SchedulerControl,
)
from app.services.daily_runtime import daily_window
from app.services.provider_metadata import (
    dataset_calendar_market,
    provider_catalog,
    provider_lanes,
    work_lane,
)
from app.utils import ensure_utc, utc_now, uuid7

HEARTBEAT_TTL = timedelta(minutes=2)
TERMINAL_RUNS = {"completed", "completed_with_errors", "failed", "cancelled"}


def run_in_flight() -> ColumnElement[bool]:
    """A run that is not terminal, in the exact form ``idx_run_active`` indexes.

    The statuses render as literals: a bound array hides the predicate from the
    planner, which then scans every run instead of the partial index (#791).
    """
    return IngestionRun.status.not_in(
        bindparam(
            "terminal_runs",
            sorted(TERMINAL_RUNS),
            expanding=True,
            literal_execute=True,
            unique=True,
        )
    )


# Same catalog projection as the generated deployment consumer inventory.
CUTOVER_PROVIDERS = tuple(p.provider for p in provider_catalog().providers if p.consumer_roles)
RETIRED_CUTOVER_PROVIDERS = ("shioaji",)


class ProviderWorkError(ValueError):
    code = "PROVIDER_WORK_CONFLICT"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class ProviderWorkDrainingError(ProviderWorkError):
    """Accepted normalization is still running; acquisition stays closed."""

    code = "PROVIDER_WORK_DRAINING"


class ProviderWorkPreparedDrainingError(ProviderWorkDrainingError):
    """Original preparation must drain or safely tail-retry."""

    code = "PROVIDER_WORK_PREPARED_DRAINING"


class ProviderWorkSuspendedError(ProviderWorkError):
    """Stop/cancel prohibits acquisition while retained preparation can drain."""


async def daily_readiness(db: AsyncSession, *, provider: str, values: dict) -> dict:
    """Freeze the first enqueue's published close before any provider I/O."""
    from app.models.registry import DatasetRegistry
    from app.services.effective_calendar import effective_days

    existing = await _existing_work(db, provider, values["stable_key"])
    if existing is None:
        await lock_lane(db, provider, work_lane(provider, values["dataset_key"]))
        existing = await _existing_work(db, provider, values["stable_key"])
    if existing is not None:
        # Enqueue replays cannot rewrite a previously frozen calendar or an
        # imported legacy scope. The ordinary immutable-scope check still runs.
        if "calendar_snapshot" in existing.scope:
            values["scope"] = {
                **values["scope"],
                "calendar_snapshot": existing.scope["calendar_snapshot"],
            }
        return values
    dataset = await db.get(DatasetRegistry, values["dataset_key"])
    if dataset is None:
        raise ProviderWorkError("unknown provider work dataset")
    day = values["trade_date"]
    snapshot = (
        await effective_days(
            db, dataset_calendar_market(dataset.dataset_key, dataset.market), day, day
        )
    )[0]
    from app.services.feed_schedule import data_ready_at

    ready = data_ready_at(provider, dataset.dataset_key, day, snapshot)
    requested = values["not_before"]
    if requested is not None and requested.tzinfo is None:
        raise ProviderWorkError("not_before must be timezone-aware")
    values["not_before"] = max(ready, requested) if requested else ready
    values["scope"] = {**values["scope"], "calendar_snapshot": snapshot}
    return values


class FenceIdentity(TypedDict):
    provider: str
    work_id: UUID
    generation: int
    token: UUID


def environment() -> str:
    return get_settings().APP_ENVIRONMENT


# Prepared bodies stay in PostgreSQL. Control paths read keys/descriptors only;
# bodies leave the database only for an explicit prepared lookup. Rows keep the
# original per-work JSONB key order (length, then bytes) for every caller.
def _prepared(*columns: Any, work_id: UUID) -> Select:
    return (
        select(*columns)
        .where(ProviderWorkPrepared.work_id == work_id)
        .order_by(
            func.octet_length(ProviderWorkPrepared.delivery_key),
            ProviderWorkPrepared.delivery_key.collate("C"),
        )
    )


async def prepared_keys(db: AsyncSession, work_id: UUID) -> list[str]:
    return list(await db.scalars(_prepared(ProviderWorkPrepared.delivery_key, work_id=work_id)))


async def prepared_identities(db: AsyncSession, work_id: UUID) -> dict[str, list[str]]:
    """Every member and job key a retained body can be restored by.

    A consumer reads this once and then asks for bodies only by an identity listed
    here, instead of asking Source about each member of the cohort in turn.
    """
    members = await db.scalars(
        select(func.jsonb_array_elements_text(ProviderWorkPrepared.descriptor["canonical_members"]))
        .where(
            ProviderWorkPrepared.work_id == work_id,
            func.jsonb_typeof(ProviderWorkPrepared.descriptor["canonical_members"]) == "array",
        )
        .distinct()
    )
    job_key = ProviderWorkPrepared.descriptor["job_key"].astext
    jobs = await db.scalars(
        select(job_key)
        .where(ProviderWorkPrepared.work_id == work_id, job_key.is_not(None))
        .distinct()
    )
    return {"member_keys": sorted(members), "job_keys": sorted(jobs)}


async def has_prepared(db: AsyncSession, work_id: UUID) -> bool:
    return bool(await db.scalar(select(exists().where(ProviderWorkPrepared.work_id == work_id))))


async def prepared_descriptors(
    db: AsyncSession, work_id: UUID, key: str | None = None, *, job_key: str | None = None
) -> dict[str, dict]:
    """Descriptors without bodies, optionally narrowed to one delivery or job key."""
    query = _prepared(
        ProviderWorkPrepared.delivery_key, ProviderWorkPrepared.descriptor, work_id=work_id
    )
    if key is not None:
        query = query.where(ProviderWorkPrepared.delivery_key == key)
    if job_key is not None:
        query = query.where(ProviderWorkPrepared.descriptor["job_key"].astext == job_key)
    return {row.delivery_key: row.descriptor for row in await db.execute(query)}


async def prepared_bodies(
    db: AsyncSession,
    work_id: UUID,
    *,
    delivery_key: str | None = None,
    job_key: str | None = None,
    member_key: str | None = None,
) -> list[str]:
    """Original bytes matching any given identity, or every body without one."""
    matches = [
        *([ProviderWorkPrepared.delivery_key == delivery_key] if delivery_key is not None else []),
        *(
            [ProviderWorkPrepared.descriptor["job_key"].astext == job_key]
            if job_key is not None
            else []
        ),
        *(
            [ProviderWorkPrepared.descriptor["canonical_members"].has_key(member_key)]
            if member_key is not None
            else []
        ),
    ]
    query = _prepared(ProviderWorkPrepared.body, work_id=work_id)
    if matches:
        query = query.where(or_(*matches))
    return list(await db.scalars(query))


async def prepared_map(db: AsyncSession, work_id: UUID) -> dict[str, dict]:
    """Complete retained preparation, including bodies, for evidence and tests."""
    rows = await db.execute(
        _prepared(
            ProviderWorkPrepared.delivery_key,
            ProviderWorkPrepared.descriptor,
            ProviderWorkPrepared.body,
            work_id=work_id,
        )
    )
    return {
        row.delivery_key: row.descriptor
        if row.body is None
        else {**row.descriptor, "body": row.body}
        for row in rows
    }


async def store_prepared(db: AsyncSession, work_id: UUID, key: str, row: dict) -> None:
    """Bind one immutable delivery as its own row; earlier bodies are never rewritten."""
    await db.execute(
        insert(ProviderWorkPrepared).values(
            work_id=work_id,
            delivery_key=key,
            descriptor={name: value for name, value in row.items() if name != "body"},
            body=row.get("body"),
        )
    )


async def confirm_prepared(db: AsyncSession, work_id: UUID, key: str) -> None:
    await db.execute(
        update(ProviderWorkPrepared)
        .where(ProviderWorkPrepared.work_id == work_id, ProviderWorkPrepared.delivery_key == key)
        .values(
            descriptor=ProviderWorkPrepared.descriptor.op("||")(literal({"confirmed": True}, JSONB))
        )
        .execution_options(synchronize_session=False)
    )


def _lane_lock_key(provider: str, lane: str) -> str:
    # The default lane keeps the provider's original key, so a provider without
    # other lanes serializes exactly as it did before lanes existed.
    key = f"provider-work:{environment()}:{provider}"
    return key if lane == DEFAULT_LANE else f"{key}:{lane}"


async def lock_lane(db: AsyncSession, provider: str, lane: str) -> ProviderWorkOwner:
    """Serialize one lane's enqueue, claim, acceptance, close and settlement until commit."""
    env = environment()
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": _lane_lock_key(provider, lane)},
    )
    owner = await db.get(ProviderWorkOwner, (env, provider, lane), populate_existing=True)
    if owner is None:
        owner = ProviderWorkOwner(environment=env, provider=provider, lane=lane, generation=0)
        db.add(owner)
        await db.flush()
    return owner


async def lock_provider(db: AsyncSession, provider: str) -> ProviderWorkOwner:
    """Serialize every lane of the provider (start/stop, cutover); returns the default owner."""
    owner = await lock_lane(db, provider, DEFAULT_LANE)
    for lane in provider_lanes(provider):
        if lane != DEFAULT_LANE:
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": _lane_lock_key(provider, lane)},
            )
    return owner


async def lock_work_lane(db: AsyncSession, provider: str, work_id: UUID) -> ProviderWorkOwner:
    """Lock the lane a work was enqueued in; a lane never changes after enqueue."""
    try:
        work_id = work_id if isinstance(work_id, UUID) else UUID(str(work_id))
    except ValueError:
        return await lock_lane(db, provider, DEFAULT_LANE)
    lane = await db.scalar(
        select(ProviderWork.lane).where(
            ProviderWork.work_id == work_id,
            ProviderWork.environment == environment(),
            ProviderWork.provider == provider,
        )
    )
    return await lock_lane(db, provider, lane or DEFAULT_LANE)


async def provider_cooldown(db: AsyncSession, provider: str) -> datetime | None:
    """The account cooldown floor: the latest any lane of the provider recorded.

    Lanes share the provider account, so a cooldown one lane reports holds them all.
    """
    return await db.scalar(
        select(func.max(ProviderWorkOwner.acquisition_not_before)).where(
            ProviderWorkOwner.environment == environment(),
            ProviderWorkOwner.provider == provider,
        )
    )


def _lock_device(identity: str | None) -> str | None:
    """The shared mount's device in ``environment:device:inode``, else None."""
    parts = (identity or "").split(":")
    if len(parts) != 3 or parts[0] != environment() or not all(p.isdigit() for p in parts[1:]):
        return None
    return parts[1]


async def _register_first_host_lock(
    db: AsyncSession, owner: ProviderWorkOwner, host_lock_identity: str
) -> bool:
    """Bind a never-used provider's lock to the mount its environment's cutover proved.

    The Owner cutover proves the shared host mount and drains legacy work; a provider
    added to the catalog afterwards has no legacy state, so its first claim may bind
    its own lock file on that same device. Anything already used, any provider the
    catalog does not run, or any doubt about the device stays behind the cutover.
    """
    if (
        owner.provider not in CUTOVER_PROVIDERS
        or owner.lane not in provider_lanes(owner.provider)
        or owner.attempt_id is not None
        or owner.recovery_reason is not None
        or owner.generation != 0
    ):
        return False
    device = _lock_device(host_lock_identity)
    others = (
        await db.execute(
            select(
                ProviderWorkOwner.provider,
                ProviderWorkOwner.lane,
                ProviderWorkOwner.host_lock_identity,
                ProviderWorkOwner.recovery_reason,
            ).where(
                ProviderWorkOwner.environment == owner.environment,
                ProviderWorkOwner.host_lock_identity.is_not(None),
            )
        )
    ).all()
    attested = [
        row.host_lock_identity
        for row in others
        if (row.provider, row.lane) != (owner.provider, owner.lane)
    ]
    # Every attested lock shares one device; the new lock must be on it too.
    if device is None or not attested or {_lock_device(i) for i in attested} != {device}:
        return False
    if owner.lane == DEFAULT_LANE:
        # Work that ever ran, or legacy work imported before the cutover, needs the
        # cutover's drain proof. Queued work an Owner start enqueued before the first
        # consumer arrived is neither.
        unproven = or_(ProviderWork.state != "queued", ProviderWork.scope.has_key("legacy_id"))
    else:
        # A new lane of a provider whose default lane is already proven on this
        # device: its work may have run under the default owner before the lane
        # existed, but none may be open or recovering, and none may be legacy.
        if not any(
            (row.provider, row.lane, row.recovery_reason) == (owner.provider, DEFAULT_LANE, None)
            for row in others
        ):
            return False
        unproven = or_(
            ProviderWork.state.in_(("running", "recovery_blocked")),
            ProviderWork.scope.has_key("legacy_id"),
        )
    used = await db.scalar(
        select(
            exists().where(
                ProviderWork.environment == owner.environment,
                ProviderWork.provider == owner.provider,
                ProviderWork.lane == owner.lane,
                unproven,
            )
        )
    )
    if used:
        return False
    if any(i == host_lock_identity for i in attested):
        # Each provider lane has its own lock file; reusing another's would merge queues.
        return False
    owner.host_lock_identity = host_lock_identity
    db.add(
        AdminAuditEvent(
            actor_type="source_client",
            actor_id=str(db.info.get("source_client_id") or owner.provider)[:100],
            actor_display_name="Source provider work",
            action="register_host_lock",
            resource_type="provider_work",
            resource_id=f"{owner.environment}:{owner.provider}"
            + ("" if owner.lane == DEFAULT_LANE else f":{owner.lane}"),
            details={
                "provider": owner.provider,
                **({} if owner.lane == DEFAULT_LANE else {"lane": owner.lane}),
                "host_lock_identity": host_lock_identity,
            },
        )
    )
    await db.flush()
    return True


async def _existing_work(db: AsyncSession, provider: str, stable_key: str) -> ProviderWork | None:
    return await db.scalar(
        select(ProviderWork).where(
            ProviderWork.environment == environment(),
            ProviderWork.provider == provider,
            ProviderWork.stable_key == stable_key,
        )
    )


async def enqueue(
    db: AsyncSession,
    *,
    provider: str,
    stable_key: str,
    kind: str,
    dataset_key: str,
    trade_date: date | None,
    execution_profile: str | None = None,
    scope: dict | None = None,
    not_before: datetime | None = None,
) -> ProviderWork:
    if not_before is not None and not_before.tzinfo is None:
        raise ProviderWorkError("not_before must be timezone-aware")
    # Identity rows are immutable once created, so an idempotent replay needs
    # neither the provider FIFO lock nor any retained preparation bytes.
    lane = work_lane(provider, dataset_key)
    existing = await _existing_work(db, provider, stable_key)
    if existing is None:
        await lock_lane(db, provider, lane)
        existing = await _existing_work(db, provider, stable_key)
    immutable = (kind, dataset_key, trade_date, execution_profile, scope or {})
    if existing is not None:
        if (
            existing.scope.get("legacy_id")
            and (
                existing.kind,
                existing.dataset_key,
                existing.trade_date,
                existing.execution_profile,
            )
            == immutable[:4]
        ):
            return existing
        if (
            existing.kind,
            existing.dataset_key,
            existing.trade_date,
            existing.execution_profile,
            existing.scope,
        ) != immutable:
            # Daily clock publications can change between process starts. Report
            # the existing frozen feed distinctly, without replacing any scope,
            # calendar, plan, attempt or prepared evidence. Other identity/scope
            # conflicts retain their strict error semantics.
            incoming = scope or {}
            old_feed, new_feed = existing.scope.get("feed"), incoming.get("feed")
            frozen_feed = (
                kind == "daily"
                and (
                    existing.kind,
                    existing.dataset_key,
                    existing.trade_date,
                    existing.execution_profile,
                )
                == immutable[:4]
                and isinstance(old_feed, dict)
                and isinstance(new_feed, dict)
                and all(
                    old_feed.get(k) == new_feed.get(k)
                    for k in ("provider", "dataset_key", "market", "asset_class")
                )
                and {k: v for k, v in existing.scope.items() if k != "feed"}
                == {k: v for k, v in incoming.items() if k != "feed"}
            )
            raise ProviderWorkError(
                "stable work identity is already bound to another scope",
                code="PROVIDER_WORK_FROZEN_FEED" if frozen_feed else "PROVIDER_WORK_CONFLICT",
            )
        return existing
    work = ProviderWork(
        work_id=uuid7(),
        environment=environment(),
        provider=provider,
        lane=lane,
        stable_key=stable_key,
        kind=kind,
        dataset_key=dataset_key,
        trade_date=trade_date,
        execution_profile=execution_profile,
        scope=scope or {},
    )
    db.add(work)
    await db.flush()
    db.add(
        ProviderWorkAttempt(
            work_id=work.work_id, attempt_number=1, not_before=not_before or utc_now()
        )
    )
    await db.flush()
    return work


_UNACCEPTED_PREPARED = """EXISTS (
  SELECT 1 FROM provider_work_prepared prepared
  WHERE prepared.work_id=provider_work.work_id AND NOT EXISTS (
    SELECT 1 FROM provider_work_receipt receipt
    WHERE receipt.work_id=provider_work.work_id AND receipt.member_key=prepared.delivery_key)
)"""


async def claim(
    db: AsyncSession,
    *,
    provider: str,
    datasets: list[str],
    host_lock_identity: str,
    require_cutover: bool = False,
    recover: bool = False,
    requested_work_id: UUID | None = None,
    accepted_kinds: list[str] | None = None,
    execution_profile: str | None = None,
    lane: str = DEFAULT_LANE,
    now: datetime | None = None,
) -> tuple[ProviderWork, ProviderWorkAttempt, ProviderWorkOwner] | None:
    now = now or utc_now()
    # A provider the catalog no longer lists (retired) keeps only its default lane.
    if lane not in (provider_lanes(provider) or (DEFAULT_LANE,)):
        raise ProviderWorkError("provider work lane is not in the catalog")
    owner = await lock_lane(db, provider, lane)
    cooldown = await provider_cooldown(db, provider)
    if (
        require_cutover
        and owner.host_lock_identity is None
        and not await _register_first_host_lock(db, owner, host_lock_identity)
    ):
        raise ProviderWorkError("provider work requires verified cutover preflight")
    if owner.host_lock_identity and owner.host_lock_identity != host_lock_identity:
        raise ProviderWorkError("provider shared host lock inode differs")
    if owner.recovery_reason and owner.attempt_id is None:
        raise ProviderWorkError("legacy provider work requires verified cutover drain")
    if owner.attempt_id is not None:
        attempt = await db.get(ProviderWorkAttempt, owner.attempt_id)
        assert attempt is not None
        work = await db.get(ProviderWork, attempt.work_id)
        assert work is not None
        if (
            accepted_kinds is not None
            and work.kind not in accepted_kinds
            or execution_profile is not None
            and work.kind == "daily"
            and work.execution_profile != execution_profile
        ):
            return None
        if requested_work_id is not None and work.work_id != requested_work_id:
            return None
        if work.dataset_key not in datasets:
            return None
        if not recover:
            if owner.expires_at is None or owner.expires_at <= now:
                owner.recovery_reason = "heartbeat_missing"
                if attempt.state == "open":
                    attempt.state = "recovery_blocked"
                work.state = "recovery_blocked"
            return None
        if owner.host_lock_identity != host_lock_identity:
            raise ProviderWorkError("recovery requires the original shared host lock inode")
        # Reacquiring the same OS lock proves descendants have released their
        # descriptors. Resume this owner, never skip to the next FIFO entry.
        attempt.state = "open" if attempt.state == "recovery_blocked" else attempt.state
        work.state = "running"
    else:
        # Historical work runs in its feed's lane, so each lane reconciles its own dates.
        from app.services.historical_backfill import reconcile_cancelled_queue

        await reconcile_cancelled_queue(db, provider=provider, lane=lane, now=now)
        from app.services.split_checks import SPLIT_CHECKED_DATASETS

        candidate = (
            await db.execute(
                select(ProviderWork, ProviderWorkAttempt)
                .join(ProviderWorkAttempt)
                .where(
                    ProviderWork.environment == environment(),
                    ProviderWork.provider == provider,
                    ProviderWork.lane == lane,
                    ProviderWork.state == "queued",
                    ProviderWorkAttempt.state == "queued",
                    ProviderWorkAttempt.not_before <= now,
                    or_(
                        ProviderWork.kind != "daily",
                        ProviderWorkAttempt.proof["source_error_pending"].as_boolean().is_(True),
                        literal(daily_window(provider, now)["open"]),
                        text(_UNACCEPTED_PREPARED),
                        exists(
                            select(ProviderWorkReceipt.run_id)
                            .join(IngestionRun)
                            .where(
                                ProviderWorkReceipt.work_id == ProviderWork.work_id,
                                run_in_flight(),
                            )
                        ),
                    ),
                    or_(
                        ProviderWork.kind == "rerun",
                        ProviderWorkAttempt.proof["source_error_pending"].as_boolean().is_(True),
                        text(_UNACCEPTED_PREPARED),
                        exists(
                            select(ProviderWorkReceipt.run_id)
                            .join(IngestionRun)
                            .where(
                                ProviderWorkReceipt.work_id == ProviderWork.work_id,
                                run_in_flight(),
                            )
                        ),
                        literal(cooldown is None or cooldown <= now),
                    ),
                    # A restored date anchors on the previous date's verified bars: it
                    # waits until every earlier date of its request has settled, even
                    # behind that date's delayed retry (#606).
                    or_(
                        ProviderWork.kind != "historical",
                        ProviderWork.dataset_key.not_in(
                            sorted(
                                key
                                for key, check in SPLIT_CHECKED_DATASETS.items()
                                if check.restore
                            )
                        ),
                        ~exists(
                            select(HistoricalBackfillItem.item_id).where(
                                HistoricalBackfillItem.request_id
                                == cast(ProviderWork.scope["request_id"].astext, PG_UUID),
                                HistoricalBackfillItem.trade_date < ProviderWork.trade_date,
                                HistoricalBackfillItem.status.in_(("pending", "running")),
                            )
                        ),
                    ),
                    or_(
                        ProviderWork.kind != "daily",
                        ProviderWorkAttempt.proof["source_error_pending"].as_boolean().is_(True),
                        text(_UNACCEPTED_PREPARED),
                        exists(
                            select(ProviderWorkReceipt.run_id)
                            .join(IngestionRun)
                            .where(
                                ProviderWorkReceipt.work_id == ProviderWork.work_id,
                                run_in_flight(),
                            )
                        ),
                        exists(
                            select(SchedulerControl.scheduler_key).where(
                                SchedulerControl.provider == ProviderWork.provider,
                                SchedulerControl.scheduler_key
                                == ProviderWork.execution_profile
                                + "_"
                                + ProviderWork.provider
                                + "_v1",
                                SchedulerControl.desired_state == "running",
                                SchedulerControl.retired_at.is_(None),
                            )
                        ),
                    ),
                )
                .order_by(ProviderWorkAttempt.queue_order)
                .limit(1)
            )
        ).first()
        if candidate is None:
            return None
        work, attempt = candidate
        if work.dataset_key not in datasets:
            return None
        if (
            accepted_kinds is not None
            and work.kind not in accepted_kinds
            or execution_profile is not None
            and work.kind == "daily"
            and work.execution_profile != execution_profile
        ):
            return None
        if requested_work_id is not None and work.work_id != requested_work_id:
            return None
        attempt.state, attempt.started_at, work.state = "open", now, "running"
        can_acquire = await acquisition_open(db, work)
        if work.kind in {"daily", "historical"} and attempt.drain_only and can_acquire:
            # A legal start may resume the original frozen remaining scope, but
            # only in a new round after the prior preparation/drain is terminal.
            accepted = (
                await db.execute(
                    select(ProviderWorkReceipt.member_key, IngestionRun.status)
                    .join(IngestionRun)
                    .where(ProviderWorkReceipt.work_id == work.work_id)
                )
            ).all()
            if set(await prepared_keys(db, work.work_id)) <= {
                row.member_key for row in accepted
            } and all(row.status in TERMINAL_RUNS for row in accepted):
                attempt.drain_only = False
        attempt.drain_only = (
            attempt.drain_only
            or not can_acquire
            or bool(work.kind != "rerun" and cooldown and cooldown > now)
        )
        owner.attempt_id = attempt.attempt_id
    if work.kind != "rerun" and cooldown and cooldown > now:
        # Recovery of an open round may follow a committed cooldown whose ACK
        # was lost. It can drain/close, never reacquire during that floor.
        attempt.drain_only = True
    owner.generation += 1
    owner.token = uuid7()
    owner.host_lock_identity = host_lock_identity
    owner.heartbeat_at, owner.expires_at = now, now + HEARTBEAT_TTL
    owner.recovery_reason = None
    attempt.generation = owner.generation
    attempt.token = owner.token
    await db.flush()
    return work, attempt, owner


async def fence(
    db: AsyncSession,
    *,
    provider: str,
    work_id: UUID,
    generation: int,
    token: UUID,
    acquisition: bool = False,
) -> tuple[ProviderWork, ProviderWorkAttempt, ProviderWorkOwner]:
    owner = await lock_work_lane(db, provider, work_id)
    attempt = await db.get(ProviderWorkAttempt, owner.attempt_id) if owner.attempt_id else None
    if (
        attempt is None
        or attempt.work_id != work_id
        or owner.generation != generation
        or owner.token != token
    ):
        raise ProviderWorkError(
            "provider work owner fence differs", code="PROVIDER_WORK_FENCE_MISMATCH"
        )
    work = await db.get(ProviderWork, work_id)
    assert work is not None
    if owner.recovery_reason or owner.expires_at is None or owner.expires_at <= utc_now():
        raise ProviderWorkError(
            "provider work requires host recovery", code="PROVIDER_WORK_RECOVERY_REQUIRED"
        )
    if acquisition and work.kind != "rerun":
        cooldown = await provider_cooldown(db, provider)
        if cooldown and cooldown > utc_now():
            raise ProviderWorkSuspendedError("provider account cooldown is pending")
    if acquisition and (attempt.state != "open" or work.state != "running" or attempt.drain_only):
        raise ProviderWorkError("provider work acquisition is closed")
    if (
        acquisition
        and work.kind in {"historical", "daily", "maintenance"}
        and not await acquisition_open(db, work)
    ):
        raise ProviderWorkSuspendedError("provider acquisition is stopped or expired")
    return work, attempt, owner


async def heartbeat(
    db: AsyncSession, *, acquisition_not_before: datetime | None = None, **identity
) -> None:
    _, _, owner = await fence(db, **identity)
    if acquisition_not_before is not None:
        if acquisition_not_before.tzinfo is None:
            raise ProviderWorkError("provider account cooldown requires UTC-aware time")
        owner.acquisition_not_before = max(
            owner.acquisition_not_before or acquisition_not_before, acquisition_not_before
        )
    owner.heartbeat_at = utc_now()
    owner.expires_at = owner.heartbeat_at + HEARTBEAT_TTL


async def freeze_manifest(db: AsyncSession, *, manifest: dict, **identity) -> None:
    work, _, _ = await fence(db, **identity)
    if work.manifest == manifest:
        return
    if work.manifest is not None:
        raise ProviderWorkError("expected scope is already frozen")
    await fence(db, acquisition=True, **identity)
    if work.kind == "daily" and not await acquisition_open(db, work):
        raise ProviderWorkSuspendedError("daily acquisition is stopped")
    if (
        not manifest
        or not isinstance(manifest.get("members"), list)
        or not 1 <= len(manifest["members"]) <= 100000
    ):
        raise ProviderWorkError("frozen expected member manifest is required")
    keys = [row.get("key") for row in manifest["members"] if isinstance(row, dict)]
    if (
        len(keys) != len(manifest["members"])
        or any(not isinstance(key, str) or not key or len(key) > 200 for key in keys)
        or len(set(keys)) != len(keys)
    ):
        raise ProviderWorkError("expected member identities must be unique")
    if work.manifest is not None and work.manifest != manifest:
        raise ProviderWorkError("expected scope is already frozen")
    if "contract" in manifest:
        from app.models.registry import DatasetRegistry
        from app.services.eod_completion import eod_contract
        from app.services.ingress_contracts import parse_dataset_contract_declaration

        dataset = await db.get(DatasetRegistry, work.dataset_key)
        declaration = parse_dataset_contract_declaration(dataset.config) if dataset else None
        # Daily and historical EOD work freeze the feed's current contract version.
        contract = eod_contract(work)
        if (
            contract is None
            or manifest["contract"] != contract
            or work.kind not in {"daily", "historical"}
            or declaration is None
            or declaration.schema_id != contract["schema_id"]
            or contract["schema_version"] not in declaration.accepted_schema_versions
            or work.provider not in declaration.provider_scope()
        ):
            raise ProviderWorkError("frozen EOD v2 contract is outside the dataset scope")
    if work.kind == "daily":
        from app.models.registry import (
            DailyDeliveryMember,
            DailyDeliveryPlan,
            DailyExecutionDecision,
        )

        if manifest.get("calendar_skip"):
            decision = await db.get(
                DailyExecutionDecision,
                (work.dataset_key, work.provider, work.trade_date, work.execution_profile),
            )
            if decision is None or decision.kind != "skipped_calendar" or keys != ["calendar_skip"]:
                raise ProviderWorkError("calendar skip lacks frozen Source decision")
        else:
            try:
                plan = await db.get(DailyDeliveryPlan, UUID(manifest["plan_id"]))
            except (ValueError, KeyError):
                plan = None
            expected = (
                set(
                    await db.scalars(
                        select(DailyDeliveryMember.member_key).where(
                            DailyDeliveryMember.plan_id == plan.plan_id
                        )
                    )
                )
                if plan
                else set()
            )
            if (
                plan is None
                or plan.provider != work.provider
                or plan.dataset_key != work.dataset_key
                or plan.trade_date != work.trade_date
                or plan.execution_profile != work.execution_profile
                or set(keys) != expected
            ):
                raise ProviderWorkError("daily manifest differs from frozen plan scope")
            if "supplementary" in manifest:
                from app.services.universe_supplement import plan_supplement

                frozen_supplement = {
                    symbol: row["provider_symbol"]
                    for symbol, row in (await plan_supplement(db, plan)).items()
                    if symbol not in expected
                }
                if {
                    row.get("key"): row.get("source_symbol") for row in manifest["supplementary"]
                } != frozen_supplement:
                    raise ProviderWorkError("daily manifest differs from the frozen supplement")
            if "contract" in manifest:
                frozen = {
                    member.member_key: member
                    for member in await db.scalars(
                        select(DailyDeliveryMember).where(
                            DailyDeliveryMember.plan_id == plan.plan_id
                        )
                    )
                }
                if any(
                    row.get("mapping_status") != frozen[row["key"]].mapping_status
                    or row.get("source_symbol") != frozen[row["key"]].provider_symbol
                    for row in manifest["members"]
                ):
                    raise ProviderWorkError("EOD manifest mapping differs from the frozen plan")
    elif work.kind == "historical" and "contract" in manifest:
        from sqlalchemy.orm import selectinload

        from app.models.registry import HistoricalBackfillItem
        from app.services.historical_backfill import HistoricalBackfillError, frozen_cohort

        try:
            item = await db.scalar(
                select(HistoricalBackfillItem)
                .options(selectinload(HistoricalBackfillItem.request))
                .where(HistoricalBackfillItem.item_id == UUID(work.scope["item_id"]))
            )
            snapshot = await frozen_cohort(db, item) if item else None
        except (ValueError, KeyError, HistoricalBackfillError):
            snapshot = None
        if not snapshot or manifest.get("universe_release_id") != snapshot["release_id"]:
            raise ProviderWorkError("EOD historical manifest lacks the request's frozen cohort")
        expected_rows = {
            row["member_key"]: (row["mapping_status"], row["provider_symbol"])
            for row in snapshot["members"]
        }
        observed_rows = {
            row["key"]: (row.get("mapping_status"), row.get("source_symbol"))
            for row in manifest["members"]
        }
        if observed_rows != expected_rows or {
            row.get("key"): row.get("source_symbol") for row in manifest.get("supplementary", [])
        } != {
            row["member_key"]: row["provider_symbol"] for row in snapshot.get("supplementary", [])
        }:
            raise ProviderWorkError("EOD historical manifest differs from the frozen cohort")
    work.manifest = manifest


async def acceptance(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    trade_date: date | None,
    within: tuple[date, date] | None = None,
) -> ProviderWork:
    """Lock before any other ingest locks, even on duplicate fast paths.

    A delivery names its work's date; a month of history (``within``) names the
    month that holds it instead.
    """
    identity = db.info.get("provider_work")
    if identity is None:
        raise ProviderWorkError("provider work protocol is required")
    owner = await lock_work_lane(db, provider, identity["work_id"])
    work = await db.get(ProviderWork, identity["work_id"])
    if (
        work is None
        or work.environment != environment()
        or work.provider != provider
        or work.dataset_key != dataset_key
        or (
            work.trade_date is None or not within[0] <= work.trade_date <= within[1]
            if within is not None
            else work.trade_date != trade_date
        )
    ):
        raise ProviderWorkError("provider work delivery scope differs")
    if work.state == "calendar_closed":
        raise ProviderWorkError("calendar-closed work cannot accept delivery")
    descriptor = (await prepared_descriptors(db, work.work_id, identity["member_key"])).get(
        identity["member_key"]
    )
    if descriptor and descriptor["body_sha256"] != db.info.get("provider_work_body_sha256"):
        raise ProviderWorkError("prepared delivery bytes differ from retained descriptor")
    if (
        work.state not in {"completed", "partial", "failed", "cancelled"}
        and (not await acquisition_open(db, work))
        and (descriptor is None)
    ):
        raise ProviderWorkError("stopped work only accepts previously registered prepared bytes")
    # Receipt replay is checked separately after exact idempotency lookup. A
    # closed/settled work may replay its own receipt but accept no new body.
    db.info["provider_work_locked_owner"] = owner
    return work


async def acquisition_open(
    db: AsyncSession, work: ProviderWork, *, check_window: bool = True
) -> bool:
    if work.state == "calendar_closed":
        return False
    if work.kind == "daily" and (work.manifest or {}).get("plan_id"):
        from app.models.registry import DailyExecutionDecision

        decision = await db.get(
            DailyExecutionDecision,
            (work.dataset_key, work.provider, work.trade_date, work.execution_profile),
        )
        if decision is not None and decision.kind == "skipped_calendar":
            return False
    if work.kind == "daily":
        if check_window and not daily_window(work.provider)["open"]:
            return False
        control = await db.get(SchedulerControl, f"{work.execution_profile}_{work.provider}_v1")
        return control is not None and control.desired_state == "running"
    if work.kind == "historical":
        from app.models.registry import HistoricalBackfillItem, HistoricalBackfillRequest
        from app.services.historical_backfill import expiry_cutoff

        try:
            item_id = UUID(work.scope.get("item_id", work.scope.get("legacy_id")))
        except (ValueError, TypeError):
            return False
        live = (
            await db.execute(
                select(
                    HistoricalBackfillRequest.dataset_key,
                    HistoricalBackfillItem.trade_date,
                    HistoricalBackfillRequest.universe_snapshot["granularity"].astext.label(
                        "granularity"
                    ),
                )
                .join(HistoricalBackfillRequest)
                .where(
                    HistoricalBackfillItem.item_id == item_id,
                    HistoricalBackfillItem.status.in_(("pending", "running")),
                    HistoricalBackfillRequest.status.in_(("queued", "running")),
                )
            )
        ).first()
        # A month backfill is not bound by the lookback window (#731).
        return live is not None and (
            live.granularity == "month"
            or live.trade_date >= expiry_cutoff(work.provider, live.dataset_key, utc_now())
        )
    return True


async def current_calendar_status(db: AsyncSession, work: ProviderWork) -> dict:
    """Compare a frozen daily decision with today's published calendar, without rewriting it."""
    if work.kind != "daily" or work.trade_date is None or work.execution_profile is None:
        raise ProviderWorkError("calendar status requires daily provider work")
    from app.models.registry import DailyExecutionDecision, DatasetRegistry
    from app.services.effective_calendar import execution_snapshot

    dataset = await db.get(DatasetRegistry, work.dataset_key)
    decision = await db.get(
        DailyExecutionDecision,
        (work.dataset_key, work.provider, work.trade_date, work.execution_profile),
    )
    if dataset is None or decision is None:
        raise ProviderWorkError("calendar status requires a frozen daily decision")
    current = await execution_snapshot(
        db,
        dataset_calendar_market(dataset.dataset_key, dataset.market),
        work.trade_date,
        work.provider,
    )
    frozen_source = decision.snapshot.get("calendar_source")
    frozen_revision_id = decision.snapshot.get("calendar_revision_id")
    repair_required = bool(
        (decision.kind == "skipped_calendar" and bool((work.manifest or {}).get("plan_id")))
        or (
            decision.kind == "planned"
            and current["calendar_source"] == "published"
            and not current["is_open"]
            and (
                frozen_source != "published"
                or current.get("calendar_revision_id") != frozen_revision_id
            )
        )
    )
    return {
        "work_id": str(work.work_id),
        "trade_date": work.trade_date.isoformat(),
        "frozen_kind": decision.kind,
        "frozen_calendar_source": frozen_source,
        "frozen_calendar_revision_id": frozen_revision_id,
        "current_is_open": current["is_open"],
        "current_calendar_source": current["calendar_source"],
        "current_calendar_revision_id": current.get("calendar_revision_id"),
        "repair_required": repair_required,
    }


def supplementary_keys(work: ProviderWork) -> set[str]:
    """Later-release members a historical date requests without expecting them."""
    return {row["key"] for row in (work.manifest or {}).get("supplementary", [])}


async def _unlisted_scope(db: AsyncSession, work: ProviderWork, symbols: set[str]) -> bool:
    """Daily and historical EOD work may also write served symbols outside its list."""
    from app.services.unlisted_symbols import unlisted_allowed

    manifest = work.manifest or {}
    # EOD work freezes its contract; a canonical daily plan manifest names its plan.
    return (
        work.kind in {"daily", "historical"}
        and (
            "contract" in manifest
            or work.kind == "daily"
            and manifest.get("mode") == "canonical"
            and bool(manifest.get("plan_id"))
        )
        and (
            symbols <= supplementary_keys(work)
            or await unlisted_allowed(
                db,
                provider=work.provider,
                dataset_key=work.dataset_key,
                symbols=symbols - supplementary_keys(work),
            )
        )
    )


async def register_prepared(
    db: AsyncSession, *, body: str, stage: str, job_key: str | None, **identity
) -> list[str]:
    """Bind immutable bytes before stop/cancel, under the cancellation lock.

    Returns the members the body delivers: with ``prepared_identities`` it lets the
    consumer know every identity that has a retained body without asking per member.
    """
    from app.schemas.ingress import delivered_members
    from app.services.ingestion import _month_window, payload_sha256
    from app.services.ingress_contracts import validate_ingress_request

    work, attempt, _ = await fence(db, **identity)
    try:
        request = validate_ingress_request(json.loads(body))
    except ValueError as exc:
        raise ProviderWorkError("prepared contract is invalid") from exc
    payload = request.payload.model_dump(mode="json")
    members = delivered_members(request.schema_id, payload)
    expected = {row["key"] for row in (work.manifest or {}).get("members", [])}
    # A month of history is dated by its month's end; its work, by a day inside it.
    window = _month_window(request)
    if (
        request.source != work.provider
        or request.dataset_key != work.dataset_key
        or (
            work.trade_date is None or not window[0] <= work.trade_date <= window[1]
            if window is not None
            else request.payload.batch.data_date != work.trade_date
        )
        or not members
        or not (members <= expected or await _unlisted_scope(db, work, members - expected))
    ):
        raise ProviderWorkError("prepared delivery is outside frozen expected scope")
    canonical = sorted(members)
    descriptor = {
        "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
        "payload_sha256": payload_sha256(payload),
        "canonical_members": canonical,
    }
    previous = (await prepared_descriptors(db, work.work_id, request.idempotency_key)).get(
        request.idempotency_key
    )
    if previous is not None:
        if any(previous[key] != value for key, value in descriptor.items()) or (
            job_key is not None and previous.get("job_key") != job_key
        ):
            raise ProviderWorkError("prepared delivery descriptor cannot change")
        if stage == "confirm" and not previous.get("confirmed"):
            await confirm_prepared(db, work.work_id, request.idempotency_key)
        return canonical
    if stage != "intent":
        raise ProviderWorkError("durable preparation intent is required before local save")
    if job_key is not None and await prepared_descriptors(db, work.work_id, job_key=job_key):
        raise ProviderWorkError("prepared job identity is already bound")
    if attempt.state != "open" or attempt.drain_only:
        raise ProviderWorkError("closed work cannot create a preparation intent")
    # A call dispatched inside the window may finish after closure. Binding its
    # response is persistence, not permission for another provider acquisition.
    # Keep control/cancellation checks; only the daily clock is excluded here.
    if not await acquisition_open(db, work, check_window=False):
        # Imported accepted receipts may bind their original local prepared
        # bytes; this never creates a new run or permits new provider I/O.
        accepted = await db.scalar(
            select(ProviderWorkReceipt)
            .join(IngestionRun)
            .where(
                ProviderWorkReceipt.work_id == work.work_id,
                ProviderWorkReceipt.member_key == request.idempotency_key,
                ProviderWorkReceipt.payload_sha256 == descriptor["payload_sha256"],
            )
        )
        if accepted is None:
            raise ProviderWorkError("new preparation is stopped")
    await store_prepared(
        db,
        work.work_id,
        request.idempotency_key,
        {**descriptor, "body": body, "job_key": job_key, "confirmed": False},
    )
    return canonical


async def associate_receipt(
    db: AsyncSession,
    *,
    work: ProviderWork | None,
    run_id: UUID,
    payload_sha256: str,
    replay: bool = False,
    canonical_members: set[str] | None = None,
) -> None:
    if work is None:
        return
    identity = db.info["provider_work"]
    existing = await db.get(ProviderWorkReceipt, run_id)
    if replay:
        if (
            existing is None
            or existing.work_id != work.work_id
            or existing.member_key != identity["member_key"]
            or existing.payload_sha256 != payload_sha256
        ):
            raise ProviderWorkError("receipt replay belongs to another stable work")
        return
    _, attempt, _ = await fence(
        db,
        provider=work.provider,
        work_id=work.work_id,
        generation=identity["generation"],
        token=identity["token"],
    )
    if work.state == "calendar_closed":
        raise ProviderWorkError("calendar-closed work cannot accept delivery")
    descriptor = (await prepared_descriptors(db, work.work_id, identity["member_key"])).get(
        identity["member_key"]
    )
    retained = descriptor and descriptor["body_sha256"] == db.info.get("provider_work_body_sha256")
    if (attempt.state != "open" or attempt.drain_only or work.state != "running") and not retained:
        raise ProviderWorkError("provider work acceptance is closed")
    members = {row["key"]: row for row in (work.manifest or {}).get("members", [])}
    member = members.get(identity["member_key"])
    canonical_mode = (work.manifest or {}).get("mode") == "canonical"
    if canonical_mode:
        if not canonical_members or not (
            canonical_members <= set(members)
            or await _unlisted_scope(db, work, canonical_members - set(members))
        ):
            raise ProviderWorkError("delivery is outside frozen canonical scope")
    elif member is None or (
        member.get("payload_sha256") and member["payload_sha256"] != payload_sha256
    ):
        raise ProviderWorkError("delivery is outside frozen expected manifest")
    db.add(
        ProviderWorkReceipt(
            run_id=run_id,
            work_id=work.work_id,
            attempt_id=attempt.attempt_id,
            member_key=identity["member_key"],
            payload_sha256=payload_sha256,
        )
    )


async def close(db: AsyncSession, **identity) -> None:
    _, attempt, _ = await fence(db, **identity)
    if attempt.state == "open":
        attempt.state = "closed"


# Deferral reasons a round settles with on schedule, not on a failure (#731).
LANE_YIELD_DEFERRALS = ("month_yield",)
_DEFERRAL_REASON = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_DEFERRAL_CATEGORY = re.compile(r"^[a-z][a-z0-9_]{0,39}(:[A-Za-z][A-Za-z0-9_]{0,59})?$")


def valid_deferral(outcome: str, deferral: Any) -> bool:
    """A retry's bounded wait class: reason, provider class, statuses; never free text."""
    if outcome != "retry" or not isinstance(deferral, dict):
        return False
    if not set(deferral) <= {"reason", "category", "http_status", "provider_code", "dispatched"}:
        return False
    reason, category = deferral.get("reason"), deferral.get("category")
    return (
        isinstance(reason, str)
        and bool(_DEFERRAL_REASON.fullmatch(reason))
        and (
            "category" not in deferral
            or isinstance(category, str)
            and bool(_DEFERRAL_CATEGORY.fullmatch(category))
        )
        and all(
            type(deferral[name]) is int and 0 <= deferral[name] <= 999
            for name in ("http_status", "provider_code")
            if name in deferral
        )
        and ("dispatched" not in deferral or isinstance(deferral["dispatched"], bool))
    )


async def validate_mapping_gap_partial(db: AsyncSession, work: ProviderWork, proof: dict) -> None:
    """A per-member daily plan may end partial only when mapping gaps are all it lacks.

    Every other member already has data or no-data evidence in the plan, and the
    proof names exactly the plan's mapping-gap members. Such a plan is now complete,
    so a current Fetcher settles it completed; this accepts the partial settlement
    a Fetcher sent from the summary it read before mapping gaps became unavailable.
    """
    from app.services.full_market import get_plan

    manifest = work.manifest or {}
    plan = await get_plan(
        db,
        UUID(manifest["plan_id"]),
        provider=work.provider,
        allowed_datasets=[work.dataset_key],
    )
    summary = plan.summary
    claimed = proof.get("mapping_gaps")
    if (
        plan.trade_date != work.trade_date
        or plan.execution_profile != work.execution_profile
        or summary.missing
        or summary.blocked
        or not summary.mapping_gap
        or summary.unavailable != summary.mapping_gap
        # The summary lists a bounded number of gaps; a longer list cannot be compared.
        or len(summary.gaps) != summary.unavailable
        or not isinstance(claimed, list)
        or any(not isinstance(key, str) for key in claimed)
        or len(claimed) != len(set(claimed))
        or set(claimed) != {gap["member_key"] for gap in summary.gaps}
        or not set(claimed) <= {row["key"] for row in manifest.get("members", [])}
    ):
        raise ProviderWorkError(
            "partial daily settlement requires mapping gaps to be the only unresolved members",
            code="PROVIDER_WORK_INVALID_PROOF",
        )


async def validate_daily_partial(db: AsyncSession, work: ProviderWork, proof: dict) -> None:
    """A per-member daily plan may end partial once its whole cohort has a result.

    Every member has data, proof of no data, is a known unavailable case or carries
    the reason it is blocked, so the members still lacking data are gaps of the
    date, which a later fetch of the date may fill, and not unfinished work. A
    member without any result keeps the work from ending this way. A proof naming
    ``mapping_gaps`` is the older claim and is held to its own rule.
    """
    if "mapping_gaps" in proof:
        await validate_mapping_gap_partial(db, work, proof)
        return
    from app.services.full_market import get_plan

    manifest = work.manifest or {}
    plan = await get_plan(
        db,
        UUID(manifest["plan_id"]),
        provider=work.provider,
        allowed_datasets=[work.dataset_key],
    )
    if (
        plan.trade_date != work.trade_date
        or plan.execution_profile != work.execution_profile
        or plan.summary.missing
    ):
        raise ProviderWorkError(
            "partial daily settlement requires a result for every member",
            code="PROVIDER_WORK_INVALID_PROOF",
        )


async def settle(
    db: AsyncSession,
    *,
    outcome: str,
    proof: dict,
    retry_at: datetime | None = None,
    failure_code: str | None = None,
    **identity,
) -> None:
    work, attempt, owner = await fence(db, **identity)
    if attempt.state not in {"closed", "draining"}:
        raise ProviderWorkError(
            "close acquisition before settling provider work", code="PROVIDER_WORK_NOT_CLOSED"
        )
    receipts = (
        await db.execute(
            select(ProviderWorkReceipt, IngestionRun)
            .join(IngestionRun)
            .where(ProviderWorkReceipt.work_id == work.work_id)
        )
    ).all()
    prepared = set(await prepared_keys(db, work.work_id))
    pending = prepared - {receipt.member_key for receipt, _ in receipts}
    if pending and work.kind in {"daily", "historical"}:
        # Source may refuse an unlisted or supplement row after its intent; that
        # refusal is its outcome, never a delivery the members wait for.
        members = {row["key"] for row in (work.manifest or {}).get("members", [])}
        descriptors = await prepared_descriptors(db, work.work_id)
        pending = {
            key
            for key in pending
            if not (descriptor := descriptors.get(key, {})).get("canonical_members")
            or set(descriptor["canonical_members"]) & members
        }
    if pending and outcome != "retry":
        manual = (
            outcome == "failed"
            and failure_code
            and pending <= set(proof.get("manual_pending_prepared", [])) <= prepared
        )
        if not manual:
            attempt.state = "draining"
            raise ProviderWorkPreparedDrainingError(
                "original prepared deliveries remain unaccepted"
            )
    if any(run.status not in TERMINAL_RUNS for _, run in receipts):
        attempt.state = "draining"
        raise ProviderWorkDrainingError("accepted runs have not all reached terminal state")
    if (
        work.kind == "rerun"
        and outcome == "completed"
        and any(
            run.status != "completed"
            or run.failed_records
            or run.success_records != run.total_records
            for _, run in receipts
        )
    ):
        outcome, failure_code = "failed", "NORMALIZATION_FAILED"
    from app.services.eod_completion import eod_contract

    frozen_contract = (work.manifest or {}).get("contract")
    eod_v2 = frozen_contract is not None and frozen_contract == eod_contract(work)
    if (
        outcome == "partial"
        and work.kind == "daily"
        and (work.manifest or {}).get("plan_id")
        and "contract" not in (work.manifest or {})
    ):
        await validate_daily_partial(db, work, proof)
    elif outcome == "partial" or outcome == "completed" and eod_v2:
        from app.schemas.eod_completion import EODCompletionEvidence
        from app.services.eod_completion import validate_eod_completion

        try:
            evidence = EODCompletionEvidence.model_validate(proof.get("eod"))
            await validate_eod_completion(
                db, work, [run for _, run in receipts], evidence, outcome=outcome
            )
        except ValueError as exc:
            raise ProviderWorkError(
                "EOD v2 completion evidence is invalid", code="PROVIDER_WORK_INVALID_PROOF"
            ) from exc
        if (
            work.kind == "historical"
            and db.info.get("historical_completion_validated") != work.work_id
        ):
            raise ProviderWorkError("historical completion requires its domain evidence validator")
        # Preserve the exact validated client proof for acknowledgement replay.
        # Actual writes remain queryable in permanent receipt/member evidence.
    elif outcome == "completed":
        expected = {row["key"] for row in (work.manifest or {}).get("members", [])}
        completed = {
            receipt.member_key
            for receipt, run in receipts
            if run.status == "completed"
            and run.failed_records == 0
            and run.total_records == run.success_records
        }
        if (work.manifest or {}).get("mode") == "canonical":
            from app.models.registry import DeliveryMemberEvidence

            good_runs = [
                run
                for _, run in receipts
                if run.status == "completed"
                and run.failed_records == 0
                and run.total_records == run.success_records
            ]
            groups: dict[tuple, list[IngestionRun]] = {}
            for run in good_runs:
                if run.sequence_count is not None:
                    groups.setdefault((run.snapshot_id, run.daily_update_id), []).append(run)
            complete_runs = {run.run_id for run in good_runs if run.sequence_count is None}
            for group in groups.values():
                counts = {run.sequence_count for run in group}
                sequence_count = group[0].sequence_count
                assert sequence_count is not None
                if len(counts) == 1 and {run.sequence for run in group} == set(
                    range(1, sequence_count + 1)
                ):
                    complete_runs.update(run.run_id for run in group)
            # Unlisted writes are evidence too, but only frozen members settle the scope.
            completed = (
                set(
                    await db.scalars(
                        select(DeliveryMemberEvidence.member_key).where(
                            DeliveryMemberEvidence.run_id.in_(complete_runs)
                        )
                    )
                )
                & expected
            )
        no_data = set(proof.get("no_data", []))
        if work.kind == "daily" and (work.manifest or {}).get("calendar_skip"):
            completed = expected
            no_data = set()
        if work.kind == "daily" and (work.manifest or {}).get("plan_id"):
            from app.services.full_market import get_plan

            plan = await get_plan(
                db,
                UUID((work.manifest or {})["plan_id"]),
                provider=work.provider,
                allowed_datasets=[work.dataset_key],
            )
            if (
                plan.trade_date != work.trade_date
                or plan.execution_profile != work.execution_profile
                or plan.status != "complete"
            ):
                raise ProviderWorkError(
                    "frozen daily plan has not completed its expected scope",
                    code="PROVIDER_WORK_INVALID_PROOF",
                )
            no_data = expected - completed
        if (
            not expected
            or completed | no_data != expected
            or (
                work.kind != "daily"
                and no_data - set((work.manifest or {}).get("no_data_evidence", {}))
            )
        ):
            raise ProviderWorkError(
                "complete expected scope lacks durable terminal evidence",
                code="PROVIDER_WORK_INVALID_PROOF",
            )
        if (
            work.kind == "historical"
            and db.info.get("historical_completion_validated") != work.work_id
        ):
            raise ProviderWorkError(
                "historical completion requires the historical evidence validator"
            )
    if outcome not in {"completed", "partial", "failed", "cancelled", "retry"}:
        raise ProviderWorkError("invalid provider work outcome")
    pending_errors = proof.get("pending_source_errors", [])
    if "pending_source_errors" in proof:
        members = {row["key"] for row in (work.manifest or {}).get("members", [])}
        if (
            outcome != "retry"
            or work.kind != "daily"
            or not (work.manifest or {}).get("plan_id")
            or not isinstance(pending_errors, list)
            or not pending_errors
            or any(not isinstance(key, str) for key in pending_errors)
            or len(pending_errors) != len(set(pending_errors))
            or not set(pending_errors) <= members
        ):
            raise ProviderWorkError(
                "pending Source outcomes differ from frozen daily scope",
                code="PROVIDER_WORK_INVALID_PROOF",
            )
    if "deferral" in proof and not valid_deferral(outcome, proof["deferral"]):
        raise ProviderWorkError(
            "deferral proof must be a bounded retry class",
            code="PROVIDER_WORK_INVALID_PROOF",
        )
    settled_at = utc_now()
    if outcome == "retry":
        if retry_at is None or retry_at.tzinfo is None:
            raise ProviderWorkError(
                "retry requires timezone-aware not_before", code="PROVIDER_WORK_INVALID_RETRY"
            )
        # not_before is an eligibility floor, not an expiring authorization.
        # Network, FIFO lock and receipt drain may outlast a one-second batch
        # yield. Keep later window/cooldown floors; elapsed ones tail-retry with
        # a small server-side delay instead of quarantining a valid owner.
        retry_at = max(retry_at, settled_at + timedelta(seconds=1))
    attempt.state, attempt.outcome, attempt.settled_at = "settled", outcome, settled_at
    attempt.proof, attempt.failure_code = proof, failure_code
    if outcome == "retry":
        # Retry budget belongs to frozen scope, not this queue attempt.
        work.state = "queued"
        db.add(
            ProviderWorkAttempt(
                work_id=work.work_id,
                attempt_number=attempt.attempt_number + 1,
                not_before=retry_at,
                drain_only=attempt.drain_only or not await acquisition_open(db, work),
                proof={"source_error_pending": True, "pending_source_errors": pending_errors}
                if pending_errors
                else {},
            )
        )
    else:
        work.state, work.completed_at = outcome, utc_now()
    owner.attempt_id, owner.token, owner.heartbeat_at, owner.expires_at = None, None, None, None
    await db.flush()


async def _projection_acquisition_states(
    db: AsyncSession,
    rows: Sequence[Row[Any]],
    controls: dict[str, str],
    now: datetime,
) -> dict[UUID, bool]:
    """Batch the read-only acquisition checks used for drain classification.

    This mirrors acquisition_open without loading work bodies, scopes or one
    historical request per row. It grants no ownership or acquisition authority.
    """
    from app.models.registry import (
        HistoricalBackfillItem,
        HistoricalBackfillRequest,
    )
    from app.services.historical_backfill import expiry_cutoff

    relevant = [
        row for row in rows if not row.drain_only and (row.has_prepared or row.source_error_pending)
    ]
    item_ids = {}
    for row in relevant:
        if row.kind == "historical":
            value = row.item_id if row.has_item_id else row.legacy_id
            try:
                item_ids[row.work_id] = UUID(value)
            except (ValueError, TypeError, AttributeError):
                pass
    historical_dates = (
        {
            row.item_id: (row.dataset_key, row.trade_date, row.granularity)
            for row in (
                await db.execute(
                    select(
                        HistoricalBackfillItem.item_id,
                        HistoricalBackfillRequest.dataset_key,
                        HistoricalBackfillItem.trade_date,
                        HistoricalBackfillRequest.universe_snapshot["granularity"].astext.label(
                            "granularity"
                        ),
                    )
                    .join(HistoricalBackfillRequest)
                    .where(
                        HistoricalBackfillItem.item_id.in_(item_ids.values()),
                        HistoricalBackfillItem.status.in_(("pending", "running")),
                        HistoricalBackfillRequest.status.in_(("queued", "running")),
                    )
                )
            ).all()
        }
        if item_ids
        else {}
    )
    result = {}
    for row in relevant:
        allowed = True
        if row.kind == "daily":
            allowed = (
                allowed
                and daily_window(row.provider, now)["open"]
                and controls.get(f"{row.execution_profile}_{row.provider}_v1") == "running"
            )
        elif row.kind == "historical":
            item = historical_dates.get(item_ids.get(row.work_id))
            allowed = (
                allowed
                and item is not None
                and (item[2] == "month" or item[1] >= expiry_cutoff(row.provider, item[0], now))
            )
        result[row.work_id] = allowed
    return result


async def closed_works(
    db: AsyncSession,
    *,
    provider: str,
    datasets: list[str],
    work_ids: list[UUID],
    stable_keys: list[str],
) -> list[dict]:
    """Report which of a provider's works Source has closed, and when.

    Fetcher uses this read-only lookup to retire local checkpoints; a work that is
    open, queued, out of scope or unknown is simply absent from the answer.
    """
    rows = await db.execute(
        select(
            ProviderWork.work_id,
            ProviderWork.stable_key,
            ProviderWork.state,
            ProviderWork.completed_at,
        ).where(
            ProviderWork.environment == environment(),
            ProviderWork.provider == provider,
            ProviderWork.dataset_key.in_(datasets),
            or_(ProviderWork.work_id.in_(work_ids), ProviderWork.stable_key.in_(stable_keys)),
            ProviderWork.completed_at.is_not(None),
        )
    )
    return [
        {
            "work_id": str(work_id),
            "stable_key": key,
            "state": state,
            "completed_at": ensure_utc(completed_at).isoformat(),
        }
        for work_id, key, state, completed_at in rows
    ]


async def deployment_work_pending(db: AsyncSession, provider: str) -> bool:
    """Check all lanes, including historical work, without reading retained bodies."""
    env = environment()
    owner = (
        select(ProviderWorkOwner.provider)
        .where(
            ProviderWorkOwner.environment == env,
            ProviderWorkOwner.provider == provider,
            ProviderWorkOwner.attempt_id.is_not(None)
            | ProviderWorkOwner.recovery_reason.is_not(None),
        )
        .exists()
    )
    prepared = ProviderWorkPrepared
    accepted = (
        select(ProviderWorkReceipt.run_id)
        .where(
            ProviderWorkReceipt.work_id == prepared.work_id,
            ProviderWorkReceipt.member_key == prepared.delivery_key,
        )
        .correlate(prepared)
        .exists()
    )
    pending_body = (
        select(prepared.delivery_key)
        .where(
            prepared.work_id == ProviderWork.work_id,
            ~accepted,
        )
        .correlate(ProviderWork)
        .exists()
    )
    pending_run = (
        select(ProviderWorkReceipt.run_id)
        .join(IngestionRun)
        .where(
            ProviderWorkReceipt.work_id == ProviderWork.work_id,
            run_in_flight(),
        )
        .correlate(ProviderWork)
        .exists()
    )
    # settle() carries drain_only into the next round when acquisition stops.
    # Once delivery is drained, claim() leaves that daily retry suspended until
    # Owner start. Keep the flag intact and check outstanding delivery below.
    previous = aliased(ProviderWorkAttempt)
    daily_retry = (
        (ProviderWork.kind == "daily")
        & (ProviderWork.state == "queued")
        & (ProviderWorkAttempt.attempt_number > 1)
        & exists(
            select(previous.attempt_id).where(
                previous.work_id == ProviderWork.work_id,
                previous.attempt_number == ProviderWorkAttempt.attempt_number - 1,
                previous.state == "settled",
                previous.outcome == "retry",
            )
        )
    )
    pending = (
        select(ProviderWork.work_id)
        .join(ProviderWorkAttempt)
        .where(
            ProviderWork.environment == env,
            ProviderWork.provider == provider,
            ProviderWorkAttempt.state != "settled",
            ProviderWork.state != "calendar_closed",
            (ProviderWork.kind == "historical")
            | (ProviderWorkAttempt.state != "queued")
            | (ProviderWorkAttempt.drain_only & ~daily_retry)
            | pending_body
            | pending_run
            | ProviderWorkAttempt.proof["source_error_pending"].as_boolean().is_(True),
        )
        .exists()
    )
    return bool(await db.scalar(select(owner | pending)))


async def projection(db: AsyncSession, *, provider: str | None = None) -> list[dict]:
    # Prepared rows can hold many MB of immutable delivery bodies. Never select
    # them (or repeat them for historical retry rounds) for a monitoring page:
    # return only booleans computed beside the durable records.
    prepared = aliased(ProviderWorkPrepared, name="prepared")
    accepted = (
        select(ProviderWorkReceipt.run_id)
        .where(
            ProviderWorkReceipt.work_id == ProviderWork.work_id,
            ProviderWorkReceipt.member_key == prepared.delivery_key,
        )
        .correlate(ProviderWork, prepared)
        .exists()
    )
    previous = (
        select(ProviderWorkAttempt.proof["scheduling"])
        .where(
            ProviderWorkAttempt.work_id == ProviderWork.work_id,
            ProviderWorkAttempt.state == "settled",
        )
        .order_by(ProviderWorkAttempt.attempt_number.desc())
        .limit(1)
        .correlate(ProviderWork)
        .scalar_subquery()
    )
    member_failure = ProviderWorkAttempt.proof["scheduling"]["failures"][0]["reason"].as_string()
    deferral_reason = ProviderWorkAttempt.proof["deferral"]["reason"].as_string()
    failed_attempt = (
        ProviderWorkAttempt.work_id == ProviderWork.work_id,
        or_(ProviderWorkAttempt.failure_code.is_not(None), member_failure.is_not(None)),
        # A month that yields its lane on schedule settles DEFERRED but did not fail.
        or_(deferral_reason.is_(None), deferral_reason.not_in(LANE_YIELD_DEFERRALS)),
    )
    last_failure = (
        select(func.coalesce(ProviderWorkAttempt.failure_code, member_failure))
        .where(*failed_attempt)
        .order_by(ProviderWorkAttempt.attempt_number.desc())
        .limit(1)
        .correlate(ProviderWork)
        .scalar_subquery()
    )
    # The same attempt's bounded deferral reason, provider failure class and HTTP status.
    last_failure_detail = (
        select(ProviderWorkAttempt.proof["deferral"])
        .where(*failed_attempt)
        .order_by(ProviderWorkAttempt.attempt_number.desc())
        .limit(1)
        .correlate(ProviderWork)
        .scalar_subquery()
    )
    stmt = (
        select(
            ProviderWork.work_id,
            ProviderWork.provider,
            ProviderWork.lane,
            ProviderWork.dataset_key,
            ProviderWork.kind,
            ProviderWork.stable_key,
            ProviderWork.trade_date,
            ProviderWork.execution_profile,
            ProviderWork.scope["item_id"].label("item_id"),
            ProviderWork.scope["legacy_id"].label("legacy_id"),
            ProviderWork.scope.bool_op("?")("item_id").label("has_item_id"),
            ProviderWorkAttempt.attempt_id,
            ProviderWorkAttempt.state,
            ProviderWorkAttempt.queue_order,
            ProviderWorkAttempt.attempt_number,
            ProviderWorkAttempt.drain_only,
            ProviderWorkAttempt.not_before,
            ProviderWorkAttempt.started_at,
            ProviderWorkAttempt.proof["source_error_pending"].label("source_error_pending"),
            select(literal(1))
            .where(prepared.work_id == ProviderWork.work_id)
            .correlate(ProviderWork)
            .exists()
            .label("has_prepared"),
            select(literal(1))
            .where(prepared.work_id == ProviderWork.work_id, ~accepted)
            .correlate(ProviderWork)
            .exists()
            .label("pending_prepared"),
            select(ProviderWorkReceipt.run_id)
            .join(IngestionRun)
            .where(
                ProviderWorkReceipt.work_id == ProviderWork.work_id,
                run_in_flight(),
            )
            .correlate(ProviderWork)
            .exists()
            .label("pending_run"),
            previous.label("last_batch"),
            last_failure.label("last_failure_code"),
            last_failure_detail.label("last_failure_detail"),
        )
        .join(ProviderWorkAttempt)
        .where(
            ProviderWork.environment == environment(),
            ProviderWorkAttempt.state != "settled",
            ProviderWork.state != "calendar_closed",
        )
        .order_by(ProviderWork.provider, ProviderWorkAttempt.queue_order)
    )
    if provider:
        stmt = stmt.where(ProviderWork.provider == provider)
    owners = {
        (row.provider, row.lane): row
        for row in (
            await db.execute(
                select(
                    ProviderWorkOwner.provider,
                    ProviderWorkOwner.lane,
                    ProviderWorkOwner.attempt_id,
                    ProviderWorkOwner.heartbeat_at,
                    ProviderWorkOwner.expires_at,
                    ProviderWorkOwner.recovery_reason,
                    ProviderWorkOwner.acquisition_not_before,
                ).where(ProviderWorkOwner.environment == environment())
            )
        ).all()
    }
    control_rows = (
        await db.execute(
            select(
                SchedulerControl.scheduler_key,
                SchedulerControl.desired_state,
                SchedulerControl.retired_at,
            )
        )
    ).all()
    controls = {
        row.scheduler_key: row.desired_state for row in control_rows if row.retired_at is None
    }
    # Lanes share the provider account: any lane's cooldown holds them all.
    cooldowns: dict[str, datetime] = {}
    for owner_row in owners.values():
        if owner_row.acquisition_not_before is not None:
            cooldowns[owner_row.provider] = max(
                cooldowns.get(owner_row.provider, owner_row.acquisition_not_before),
                owner_row.acquisition_not_before,
            )
    rows = []
    positions: dict[tuple[str, str], int] = {}
    now = utc_now()
    pending = (await db.execute(stmt)).all()
    acquisition_states = await _projection_acquisition_states(
        db,
        pending,
        {row.scheduler_key: row.desired_state for row in control_rows},
        now,
    )
    for work in pending:
        drain_only = work.drain_only or (
            bool(work.has_prepared or work.source_error_pending)
            and not acquisition_states[work.work_id]
        )
        owner = owners.get((work.provider, work.lane))
        active = owner is not None and owner.attempt_id == work.attempt_id
        needs_drain = work.pending_prepared or work.pending_run or bool(work.source_error_pending)
        runtime_window = daily_window(work.provider, now) if work.kind == "daily" else None
        window_closed = bool(runtime_window and not runtime_window["open"] and not needs_drain)
        last_batch = work.last_batch
        suspended = (
            work.kind == "daily"
            and controls.get(f"{work.execution_profile}_{work.provider}_v1") != "running"
            and not needs_drain
        )
        cooldown = cooldowns.get(work.provider)
        cooling = bool(cooldown and cooldown > now)
        cooldown_blocked = cooling and not needs_drain and work.kind != "rerun"
        drain_only = drain_only or bool(cooling and needs_drain)
        runnable = (
            work.state == "queued"
            and work.not_before <= now
            and not suspended
            and not cooldown_blocked
            and not window_closed
        )
        lane_key = (work.provider, work.lane)
        if runnable:
            positions[lane_key] = positions.get(lane_key, 0) + 1
        rows.append(
            {
                "work_id": str(work.work_id),
                "provider": work.provider,
                "dataset_key": work.dataset_key,
                "kind": work.kind,
                "stable_key": work.stable_key,
                "trade_date": work.trade_date,
                "execution_profile": work.execution_profile,
                "state": work.state,
                "queue_order": work.queue_order,
                "position": positions[lane_key] if runnable else None,
                "active": active,
                "attempt_number": work.attempt_number,
                "drain_only": drain_only,
                # This attempt's eligibility floor and, once claimed, when it began;
                # a queued attempt has not started.
                "not_before": work.not_before,
                "started_at": work.started_at,
                "heartbeat_at": owner.heartbeat_at if active and owner else None,
                "daily_runtime_window": runtime_window,
                "last_batch": last_batch,
                "last_failure_detail": work.last_failure_detail
                if isinstance(work.last_failure_detail, dict)
                else None,
                "last_failure_code": work.last_failure_code
                or (
                    last_batch["failures"][0]["reason"]
                    if last_batch and last_batch.get("failures")
                    else None
                ),
                "wait_reason": (
                    "recovery_required"
                    if active
                    and owner
                    and (owner.recovery_reason or not owner.expires_at or owner.expires_at <= now)
                    else "provider_active"
                    if runnable and owner and owner.attempt_id
                    else "acquisition_window_closed"
                    if window_closed and not active
                    else "account_cooldown"
                    if cooldown_blocked and not active
                    else "batch_yield"
                    if last_batch
                    and last_batch.get("reason") == "batch_yield"
                    and not active
                    and runnable
                    else "not_before"
                    if work.not_before > now
                    else "account_cooldown"
                    if cooldown_blocked and not active
                    else "suspended"
                    if suspended and not active
                    else "prepared_drain"
                    if drain_only
                    else None
                ),
            }
        )
    return rows


async def apply_cutover(db: AsyncSession, proof: dict) -> None:
    """Owner-attested host proof plus DB drain; never infer death from TTL."""
    checked = datetime.fromisoformat(proof["checked_at"])
    providers = CUTOVER_PROVIDERS
    if (
        checked.tzinfo is None
        or not timedelta(0) <= utc_now() - checked <= timedelta(minutes=5)
        or proof["environment"] != environment()
        or set(proof["host_lock_identities"]) != set(providers)
    ):
        raise ProviderWorkError("cutover host inventory is stale or outside environment scope")
    # Retained owners are evidence, not current host inventory. Do not create,
    # re-attest or rewrite them, but still fail closed if an old attempt is active.
    owners = {}
    retired_owners = []
    for provider in sorted((*providers, *RETIRED_CUTOVER_PROVIDERS)):
        if provider in providers:
            owners[provider] = await lock_provider(db, provider)
        else:
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"provider-work:{environment()}:{provider}"},
            )
            retired_owner = await db.get(
                ProviderWorkOwner, (environment(), provider, DEFAULT_LANE), populate_existing=True
            )
            if retired_owner is not None:
                retired_owners.append(retired_owner)
    if any(owner.attempt_id is not None for owner in [*owners.values(), *retired_owners]) or (
        await db.scalar(
            select(
                exists().where(
                    ProviderWorkOwner.environment == environment(),
                    ProviderWorkOwner.provider.in_(providers),
                    ProviderWorkOwner.attempt_id.is_not(None),
                )
            )
        )
    ):
        raise ProviderWorkError("provider work is already active")
    if await db.scalar(
        select(IngestionRun.run_id)
        .where(
            IngestionRun.source.in_((*providers, *RETIRED_CUTOVER_PROVIDERS)),
            run_in_flight(),
        )
        .limit(1)
    ):
        raise ProviderWorkError("legacy accepted normalization must drain before cutover")
    from app.models.registry import HistoricalBackfillItem, HistoricalBackfillRequest

    if await db.scalar(
        select(HistoricalBackfillItem.item_id)
        .join(HistoricalBackfillRequest)
        .where(
            HistoricalBackfillItem.status == "running",
            HistoricalBackfillRequest.status.in_(("queued", "running")),
        )
        .limit(1)
    ):
        raise ProviderWorkError("legacy historical work must finish or be cancelled before cutover")
    for provider, owner in owners.items():
        inode = proof["host_lock_identities"][provider]
        if not inode.startswith(environment() + ":") or len(inode.split(":")) != 3:
            raise ProviderWorkError("shared host lock identity is invalid")
        owner.host_lock_identity, owner.recovery_reason = inode, None
    # Imported legacy requests that finished during the drain remain immutable;
    # close only their queue projections, never rewrite their receipts/bodies.
    imported = await db.scalars(
        select(ProviderWork).where(
            ProviderWork.environment == environment(),
            ProviderWork.provider.in_(providers),
            ProviderWork.kind == "historical",
            ProviderWork.state == "queued",
        )
    )
    for work in imported:
        item = await db.get(
            HistoricalBackfillItem, UUID(work.scope.get("item_id", work.scope.get("legacy_id")))
        )
        if item and item.status in {
            "completed",
            "partial",
            "failed",
            "cancelled",
            "skipped_calendar",
        }:
            retained_transition = item.status == "cancelled" or (
                item.status == "failed" and item.failure_code == "BACKFILL_EXPIRED"
            )
            if retained_transition and (
                await has_prepared(db, work.work_id)
                or await db.scalar(
                    select(ProviderWorkReceipt.run_id)
                    .where(ProviderWorkReceipt.work_id == work.work_id)
                    .limit(1)
                )
            ):
                for attempt in await db.scalars(
                    select(ProviderWorkAttempt).where(
                        ProviderWorkAttempt.work_id == work.work_id,
                        ProviderWorkAttempt.state == "queued",
                    )
                ):
                    attempt.drain_only = True
                continue
            work.state = "completed" if item.status == "skipped_calendar" else item.status
            work.completed_at = item.completed_at
            for attempt in await db.scalars(
                select(ProviderWorkAttempt).where(
                    ProviderWorkAttempt.work_id == work.work_id,
                    ProviderWorkAttempt.state == "queued",
                )
            ):
                attempt.state, attempt.outcome, attempt.settled_at = (
                    "settled",
                    work.state,
                    utc_now(),
                )
