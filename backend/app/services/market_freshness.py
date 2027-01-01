"""Read-only market freshness projection.

Catalog owns feed clocks; SchedulerControl owns lifecycle state. Dataset
delivery blocks are used only to evaluate a mapped feed's own date policy; an
invalid or missing block never removes the scheduler card from this view.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Literal, cast
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import Date, String, and_, case, column, func, select, tuple_, values
from sqlalchemy import cast as sql_cast
from sqlalchemy.ext.asyncio import AsyncSession

from app.execution_profiles import ExecutionProfile, unified_scheduler
from app.models.raw import RawMarketPayload
from app.models.registry import (
    DailyDeliveryPlan,
    DailyDeliveryPlanSummary,
    DatasetRegistry,
    IngestionRun,
    MissingDeliveryAlert,
    SchedulerControl,
)
from app.schemas.admin import HKT3Status
from app.schemas.execution_config import FeedScheduleView
from app.services.complement_backfill import complement_at, pending_complement_plans
from app.services.delivery_policy import (
    DeliveryExpectation,
    delivery_run_coverage_condition,
    delivery_run_covers_date,
    delivery_run_mode_condition,
    resolve_expected_data_date,
)
from app.services.feed_schedule import feed_schedule_view
from app.services.full_market_governance import (
    full_market_configuration as _full_market_configuration,
)
from app.services.gap_tolerance import within_gap_tolerance
from app.services.hk_t3_status import stored_status
from app.services.provider_metadata import acquisition_feed, catalog_feed
from app.services.scheduler_control import (
    list_scheduler_controls,
    scheduler_dataset_keys,
)
from app.services.sequenced_snapshots import list_sequenced_snapshot_groups
from app.services.slot_identity import normalize_slot_id
from app.utils import ensure_utc, utc_now

FreshnessStatus = Literal[
    "not_due", "fresh", "partial", "pending_complement", "late", "failed", "never_received"
]


@dataclass(frozen=True)
class FreshnessFeed:
    dataset_key: str
    source: str
    schema_id: str | None
    schema_version: int | None
    expected_data_date: date | None
    latest_successful_data_date: date | None
    last_fetched_at: datetime | None
    last_completed_at: datetime | None
    last_run_id: UUID | None
    total_records: int | None
    success_records: int | None
    failed_records: int | None
    policy_outcome: str | None
    open_missing_delivery_alert: bool
    last_failure_code: str | None
    configuration_error: str | None
    status: FreshnessStatus
    # Whether the feed is not fresh past its completion deadline. A daily that is
    # still delivering shows ``partial`` before the deadline without being overdue.
    overdue: bool = False
    hk_t3: HKT3Status | None = None
    complement_at: datetime | None = None
    schedule: FeedScheduleView | None = None
    runtime_eligible: bool = True
    activation_blockers: tuple[str, ...] = ()


@dataclass(frozen=True)
class PendingFeed:
    dataset_key: str
    blockers: tuple[str, ...]


@dataclass(frozen=True)
class MarketFreshness:
    # The first feed's market; ``markets`` lists every market a control covers.
    market: str
    scheduler_key: str
    provider: str
    dataset_keys: tuple[str, ...]
    # The control's own slot; ``slot_ids`` lists every slot of its feeds.
    slot_id: str
    scheduled_local_time: time
    timezone: str
    desired_state: Literal["running", "stopped"]
    observed_state: Literal["running", "stopped"]
    revision: int
    last_heartbeat_at: datetime | None
    last_cycle_started_at: datetime | None
    last_cycle_completed_at: datetime | None
    last_error: str | None
    heartbeat_age_seconds: float | None
    configuration_status: Literal["ready", "error"]
    configuration_errors: tuple[str, ...]
    status: FreshnessStatus
    expected_data_date: date | None
    coverage_data_date: date | None
    last_fetched_at: datetime | None
    last_successful_update_at: datetime | None
    last_complete_at: datetime | None
    next_scheduled_at: datetime
    feed_count: int
    fresh_feed_count: int
    late_feed_count: int
    feeds: tuple[FreshnessFeed, ...]
    # Whether any runtime feed is overdue; alarms read this instead of ``status``,
    # which also reports a daily still delivering before its deadline.
    overdue: bool
    monitor_kind: Literal["bounded", "full_market"]
    execution_profile: ExecutionProfile
    activation_state: Literal["not_activated", "activated", "deactivated"] | None
    active_dataset_keys: tuple[str, ...]
    pending_feeds: tuple[PendingFeed, ...]
    markets: tuple[str, ...] = ()
    slot_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class _ConfiguredFeed:
    dataset: DatasetRegistry
    source: str
    schema_id: str | None
    schema_version: int | None
    expectation: DeliveryExpectation | None
    configuration_errors: tuple[str, ...]


@dataclass(frozen=True)
class _SchedulerDefinition:
    scheduler_key: str
    provider: str
    providers: tuple[str, ...]
    dataset_keys: tuple[str, ...]
    slot_id: str
    scheduled_local_time: time
    timezone: str
    desired_state: Literal["running", "stopped"]
    observed_state: Literal["running", "stopped"]
    revision: int
    last_heartbeat_at: datetime | None
    last_cycle_started_at: datetime | None
    last_cycle_completed_at: datetime | None
    last_error: str | None
    created_at: datetime | None
    updated_at: datetime | None


def _next_scheduled_at(now: datetime, local_time: time, timezone_name: str) -> datetime:
    """Compatibility clock for retired controls without a published feed schedule."""
    try:
        zone = ZoneInfo(timezone_name)
    except (TypeError, ZoneInfoNotFoundError, ValueError):
        return ensure_utc(now)
    local_now = now.astimezone(zone)
    candidate = datetime.combine(local_now.date(), local_time, tzinfo=zone)
    if candidate <= local_now:
        candidate += timedelta(days=1)
    return candidate.astimezone(timezone.utc)


def _heartbeat_age(now: datetime, heartbeat: datetime | None) -> float | None:
    if heartbeat is None:
        return None
    return max(0.0, (now - ensure_utc(heartbeat)).total_seconds())


def _run_is_newer(candidate: IngestionRun, reference: IngestionRun) -> bool:
    """Compare run recency using the same ordering as freshness queries."""
    if candidate.created_at != reference.created_at:
        return candidate.created_at > reference.created_at
    return candidate.run_id.int > reference.run_id.int


async def _runs_for_feed(
    db: AsyncSession,
    feed: _ConfiguredFeed,
    expected: date | None = None,
):
    criteria = [
        IngestionRun.dataset_key == feed.dataset.dataset_key,
        IngestionRun.source == feed.source,
        IngestionRun.is_rerun.is_(False),
    ]
    if feed.schema_id is not None:
        criteria.append(IngestionRun.schema_id == feed.schema_id)
    if feed.schema_version is not None:
        criteria.append(IngestionRun.schema_version == feed.schema_version)
    delivery_mode = feed.expectation.delivery_mode.value if feed.expectation else None
    if delivery_mode is not None:
        criteria.append(delivery_run_mode_condition(delivery_mode))

    latest_group = None
    expected_success = None
    last_criteria = list(criteria)
    if delivery_mode == "sequenced_snapshot" and expected is not None:
        # A strict minute session may evaluate the prior trading date before
        # today's 17:00 cutoff; future current-session attempts must not alter
        # that status.
        last_criteria.append(IngestionRun.batch_data_date <= expected)
    last_row = (
        await db.execute(
            select(IngestionRun, RawMarketPayload.fetched_at)
            .outerjoin(
                RawMarketPayload,
                (RawMarketPayload.raw_payload_id == IngestionRun.raw_payload_id)
                | (RawMarketPayload.run_id == IngestionRun.run_id),
            )
            .where(*last_criteria)
            .order_by(IngestionRun.created_at.desc(), IngestionRun.run_id.desc())
            .limit(1)
        )
    ).first()
    if delivery_mode == "sequenced_snapshot":
        latest_success = None
        latest_group = None
        if feed.schema_id is not None and feed.schema_version is not None:
            groups = await list_sequenced_snapshot_groups(
                db,
                dataset_key=feed.dataset.dataset_key,
                source=feed.source,
                schema_id=feed.schema_id,
                schema_version=feed.schema_version,
            )
            eligible_groups = (
                [group for group in groups if group.data_date <= expected]
                if expected is not None
                else groups
            )
            latest_group = eligible_groups[0] if eligible_groups else None
            latest_complete = next((group for group in eligible_groups if group.complete), None)
            if latest_complete is not None:
                latest_success = await db.scalar(
                    select(IngestionRun)
                    .where(
                        *criteria,
                        IngestionRun.batch_data_date == latest_complete.data_date,
                        IngestionRun.snapshot_id == latest_complete.snapshot_id,
                        IngestionRun.daily_update_id == latest_complete.daily_update_id,
                        IngestionRun.status == "completed",
                    )
                    .order_by(
                        IngestionRun.completed_at.desc().nullslast(),
                        IngestionRun.created_at.desc(),
                        IngestionRun.run_id.desc(),
                    )
                    .limit(1)
                )
    else:
        latest_success = await db.scalar(
            select(IngestionRun)
            .where(
                *criteria,
                IngestionRun.status == "completed",
                IngestionRun.batch_data_date.is_not(None),
            )
            .order_by(
                IngestionRun.batch_data_date.desc(),
                IngestionRun.completed_at.desc(),
                IngestionRun.created_at.desc(),
            )
            .limit(1)
        )
        if delivery_mode == "incremental" and expected is not None:
            expected_success = await db.scalar(
                select(IngestionRun)
                .where(
                    *criteria,
                    IngestionRun.status == "completed",
                    delivery_run_coverage_condition(delivery_mode, expected),
                )
                .order_by(
                    IngestionRun.completed_at.desc().nullslast(),
                    IngestionRun.created_at.desc(),
                    IngestionRun.run_id.desc(),
                )
                .limit(1)
            )
    failure_criteria = list(criteria)
    if delivery_mode == "sequenced_snapshot" and expected is not None:
        failure_criteria.append(IngestionRun.batch_data_date <= expected)
    elif expected is not None and delivery_mode is not None:
        failure_criteria.append(delivery_run_coverage_condition(delivery_mode, expected))
    if latest_group is not None and latest_group.failed:
        failure_criteria.extend(
            [
                IngestionRun.batch_data_date == latest_group.data_date,
                IngestionRun.snapshot_id == latest_group.snapshot_id,
                IngestionRun.daily_update_id == latest_group.daily_update_id,
            ]
        )
    failed_group = bool(latest_group is not None and latest_group.failed)
    latest_failure = None
    if delivery_mode != "sequenced_snapshot" or failed_group:
        if delivery_mode == "sequenced_snapshot":
            latest_sequence_attempt = (
                select(
                    IngestionRun.run_id.label("run_id"),
                    func.row_number()
                    .over(
                        partition_by=IngestionRun.sequence,
                        order_by=(IngestionRun.created_at.desc(), IngestionRun.run_id.desc()),
                    )
                    .label("attempt_rank"),
                )
                .where(*failure_criteria)
                .subquery("latest_sequence_attempt")
            )
            latest_failure = await db.scalar(
                select(IngestionRun)
                .join(
                    latest_sequence_attempt,
                    latest_sequence_attempt.c.run_id == IngestionRun.run_id,
                )
                .where(
                    latest_sequence_attempt.c.attempt_rank == 1,
                    IngestionRun.status == "failed",
                )
                .order_by(IngestionRun.created_at.desc(), IngestionRun.run_id.desc())
                .limit(1)
            )
        else:
            latest_failure = await db.scalar(
                select(IngestionRun)
                .where(*failure_criteria, IngestionRun.status == "failed")
                .order_by(IngestionRun.created_at.desc(), IngestionRun.run_id.desc())
                .limit(1)
            )
    if latest_failure is not None and delivery_mode != "sequenced_snapshot":
        latest_recovery_success = await db.scalar(
            select(IngestionRun)
            .where(*failure_criteria, IngestionRun.status == "completed")
            .order_by(IngestionRun.created_at.desc(), IngestionRun.run_id.desc())
            .limit(1)
        )
        if latest_recovery_success is not None and _run_is_newer(
            latest_recovery_success, latest_failure
        ):
            latest_failure = None
    last_run, last_fetched_at = last_row if last_row else (None, None)
    partial_group = bool(
        latest_group is not None and not latest_group.complete and not latest_group.failed
    )
    return (
        last_run,
        last_fetched_at,
        latest_success,
        latest_failure,
        expected_success,
        partial_group,
        failed_group,
    )


async def _open_alert_exists(
    db: AsyncSession, feed: _ConfiguredFeed, expected: date | None
) -> bool:
    if expected is None or feed.schema_id is None or feed.schema_version is None:
        return False
    return bool(
        await db.scalar(
            select(MissingDeliveryAlert.alert_id)
            .where(
                MissingDeliveryAlert.dataset_key == feed.dataset.dataset_key,
                MissingDeliveryAlert.source == feed.source,
                MissingDeliveryAlert.schema_id == feed.schema_id,
                MissingDeliveryAlert.schema_version == feed.schema_version,
                MissingDeliveryAlert.expected_data_date == expected,
                MissingDeliveryAlert.status == "open",
            )
            .limit(1)
        )
    )


async def _feed_freshness(
    db: AsyncSession,
    feed: _ConfiguredFeed,
    expected: date | None,
) -> FreshnessFeed:
    (
        last_run,
        last_fetched_at,
        latest,
        failure,
        expected_success,
        partial_group,
        failed_group,
    ) = await _runs_for_feed(db, feed, expected)
    alert_open = await _open_alert_exists(db, feed, expected)
    config_error = "; ".join(feed.configuration_errors) if feed.configuration_errors else None

    incremental_mode = bool(
        feed.expectation and feed.expectation.delivery_mode.value == "incremental"
    )
    failed_expected = bool(
        last_run is not None
        and last_run.status == "failed"
        and (
            delivery_run_covers_date(last_run, "incremental", expected)
            if incremental_mode and expected is not None
            else last_run.batch_data_date is None
            or (expected is not None and last_run.batch_data_date >= expected)
        )
    )

    if config_error:
        # A malformed policy is not evidence that a feed is late or fresh.
        state: FreshnessStatus = "not_due"
    elif last_run is None:
        state = "never_received"
    elif expected is None:
        state = "not_due"
    elif failed_group or failed_expected:
        state = "failed"
    elif (
        expected_success is not None
        if incremental_mode
        else latest is not None and latest.batch_data_date >= expected
    ):
        state = "fresh"
    elif partial_group:
        state = "partial"
    else:
        state = "late"

    return FreshnessFeed(
        dataset_key=feed.dataset.dataset_key,
        source=feed.source,
        schema_id=feed.schema_id,
        schema_version=feed.schema_version,
        expected_data_date=expected,
        latest_successful_data_date=latest.batch_data_date if latest else None,
        last_fetched_at=ensure_utc(last_fetched_at) if last_fetched_at else None,
        last_completed_at=ensure_utc(latest.completed_at)
        if latest and latest.completed_at
        else None,
        last_run_id=last_run.run_id if last_run else None,
        total_records=last_run.total_records if last_run else None,
        success_records=last_run.success_records if last_run else None,
        failed_records=last_run.failed_records if last_run else None,
        policy_outcome=last_run.policy_outcome if last_run else None,
        open_missing_delivery_alert=alert_open,
        last_failure_code=failure.failure_code if failure else None,
        configuration_error=config_error,
        status=state,
        # This path has no completion deadline: a feed becomes expected once due.
        overdue=state not in {"fresh", "not_due"},
    )


_SNAPSHOT_DEFAULTS: dict[str, Any] = {
    "latest_complete": None,
    "last_successful_update": None,
    "pending": 0,
    "expected_count": None,
    "data_count": None,
    "no_data_count": None,
    "blocked_count": None,
    "unavailable_count": None,
    "deadline_at": None,
    "latest_run_id": None,
    "last_fetched_at": None,
    "last_failure_code": None,
    "policy_outcome": None,
}


async def _feed_snapshots(
    db: AsyncSession,
    profile: ExecutionProfile,
    feeds: list[tuple[str, str, date, date | None]],
    evaluated_at: datetime,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Counts, coverage and latest-run metadata of every feed's plans, in three reads.

    `feeds` holds (dataset_key, provider, latest due date, expected date).
    """
    if not feeds:
        return {}
    pairs = sorted({(key, provider) for key, provider, _, _ in feeds})
    plans = (
        select(
            *DailyDeliveryPlanSummary.__table__.columns,
            DailyDeliveryPlan.dataset_key.label("feed_dataset_key"),
            DailyDeliveryPlan.provider.label("feed_provider"),
            DailyDeliveryPlan.trade_date,
            DailyDeliveryPlan.deadline_at,
        )
        .select_from(DailyDeliveryPlan)
        .outerjoin(
            DailyDeliveryPlanSummary, DailyDeliveryPlanSummary.plan_id == DailyDeliveryPlan.plan_id
        )
        .where(
            DailyDeliveryPlan.execution_profile == profile,
            tuple_(DailyDeliveryPlan.dataset_key, DailyDeliveryPlan.provider).in_(pairs),
        )
        .cte("feed_plan_summaries")
    )
    targets = values(
        column("dataset_key", String),
        column("provider", String),
        column("through", Date),
        column("expected", Date),
        name="feed_targets",
    ).data(feeds)
    # A VALUES column of only NULLs has no type, so the dates are cast explicitly.
    through = sql_cast(targets.c.through, Date)
    expected_date = sql_cast(targets.c.expected, Date)
    same_feed = and_(
        plans.c.feed_dataset_key == targets.c.dataset_key,
        plans.c.feed_provider == targets.c.provider,
    )
    snapshots = {(key, provider): dict(_SNAPSHOT_DEFAULTS) for key, provider in pairs}
    totals = (
        select(
            targets.c.dataset_key,
            targets.c.provider,
            func.max(
                case(
                    (
                        (plans.c.trade_date <= through)
                        & (
                            plans.c.data_count + plans.c.no_data_count + plans.c.unavailable_count
                            == plans.c.expected_count
                        ),
                        plans.c.trade_date,
                    )
                )
            ).label("latest_complete"),
            func.max(plans.c.last_completed_at).label("last_successful_update"),
            func.count(plans.c.trade_date)
            .filter((plans.c.trade_date <= through) & plans.c.plan_id.is_(None))
            .label("pending"),
        )
        .select_from(targets.outerjoin(plans, same_feed))
        .group_by(targets.c.dataset_key, targets.c.provider)
    )
    for row in (await db.execute(totals)).mappings():
        snapshots[(row["dataset_key"], row["provider"])].update(
            latest_complete=row["latest_complete"],
            last_successful_update=row["last_successful_update"],
            pending=row["pending"],
        )
    current = select(
        targets.c.dataset_key,
        targets.c.provider,
        plans.c.expected_count,
        plans.c.data_count,
        plans.c.no_data_count,
        plans.c.hk_t3,
        plans.c.missing_count,
        plans.c.blocked_count,
        plans.c.unavailable_count,
        plans.c.deadline_at,
        plans.c.plan_id.in_(pending_complement_plans(evaluated_at)).label("pending_complement"),
    ).select_from(targets.join(plans, and_(same_feed, plans.c.trade_date == expected_date)))
    for row in (await db.execute(current)).mappings():
        snapshots[(row["dataset_key"], row["provider"])].update(
            {key: row[key] for key in row if key not in {"dataset_key", "provider"}}
        )
    latest = (
        select(
            plans.c.feed_dataset_key,
            plans.c.feed_provider,
            plans.c.latest_run_id,
            plans.c.last_fetched_at,
            plans.c.last_failure_code,
            plans.c.policy_outcome,
        )
        .where(plans.c.latest_run_id.is_not(None))
        .order_by(
            plans.c.feed_dataset_key,
            plans.c.feed_provider,
            plans.c.latest_run_created_at.desc(),
            plans.c.latest_run_id.desc(),
        )
        .distinct(plans.c.feed_dataset_key, plans.c.feed_provider)
    )
    for row in (await db.execute(latest)).mappings():
        snapshots[(row["feed_dataset_key"], row["feed_provider"])].update(
            latest_run_id=row["latest_run_id"],
            last_fetched_at=row["last_fetched_at"],
            last_failure_code=row["last_failure_code"],
            policy_outcome=row["policy_outcome"],
        )
    return snapshots


async def _profile_feeds_freshness(
    db: AsyncSession,
    items: list[tuple[_ConfiguredFeed, str | None]],
    profile: ExecutionProfile,
    evaluated_at: datetime,
) -> dict[tuple[str, str], FreshnessFeed]:
    """Freshness of every full-market feed with a fixed number of reads.

    `items` pairs each feed with its first start date; the statement count does
    not depend on the number of feeds, days since first start, plans or alerts.
    """
    from app.services.effective_calendar import AcquisitionRequest, acquisition_dates_many
    from app.services.feed_schedule import completion_deadline_at, latest_due_date
    from app.services.provider_metadata import dataset_calendar_market

    throughs = [latest_due_date(feed.dataset.dataset_key, evaluated_at) for feed, _ in items]
    dated = [
        (index, feed, first_date)
        for index, (feed, first_date) in enumerate(items)
        if first_date is not None
    ]
    projected = await acquisition_dates_many(
        db,
        [
            AcquisitionRequest(
                market=dataset_calendar_market(feed.dataset.dataset_key, feed.dataset.market),
                dataset_key=feed.dataset.dataset_key,
                provider=feed.source,
                profile=profile,
                start=date.fromisoformat(first_date),
                end=throughs[index],
            )
            for index, feed, first_date in dated
        ],
    )
    expected_by_index: dict[int, date | None] = {
        index: (max(dates) if dates else None)
        for (index, _, _), dates in zip(dated, projected, strict=True)
    }
    expected = [expected_by_index.get(index) for index in range(len(items))]
    snapshots = await _feed_snapshots(
        db,
        profile,
        [
            (feed.dataset.dataset_key, feed.source, throughs[index], expected[index])
            for index, (feed, _) in enumerate(items)
        ],
        evaluated_at,
    )
    wanted_alerts = [
        (feed.dataset.dataset_key, feed.source, expected[index])
        for index, (feed, _) in enumerate(items)
        if expected[index] is not None
    ]
    open_alerts = (
        set(
            (
                await db.execute(
                    select(
                        MissingDeliveryAlert.dataset_key,
                        MissingDeliveryAlert.source,
                        MissingDeliveryAlert.expected_data_date,
                    ).where(
                        MissingDeliveryAlert.execution_profile == profile,
                        MissingDeliveryAlert.status == "open",
                        tuple_(
                            MissingDeliveryAlert.dataset_key,
                            MissingDeliveryAlert.source,
                            MissingDeliveryAlert.expected_data_date,
                        ).in_(wanted_alerts),
                    )
                )
            ).tuples()
        )
        if wanted_alerts
        else set()
    )
    rows: dict[tuple[str, str], FreshnessFeed] = {}
    for index, (feed, _) in enumerate(items):
        key = (feed.dataset.dataset_key, feed.source)
        rows[key] = _profile_feed_row(
            feed,
            evaluated_at,
            expected[index],
            snapshots.get(key, _SNAPSHOT_DEFAULTS),
            (feed.dataset.dataset_key, feed.source, expected[index]) in open_alerts,
            completion_deadline_at,
        )
    return rows


def _profile_feed_row(
    feed: _ConfiguredFeed,
    evaluated_at: datetime,
    expected: date | None,
    snapshot: dict[str, Any],
    alert_open: bool,
    completion_deadline_at: Any,
) -> FreshnessFeed:
    state: FreshnessStatus = "not_due" if expected is None else "never_received"
    deadline: datetime | None = None
    if expected is not None:
        deadline = (
            ensure_utc(snapshot["deadline_at"])
            if snapshot["deadline_at"] is not None
            else completion_deadline_at(feed.dataset.dataset_key, expected)
        )
        if evaluated_at < deadline:
            state = "not_due"
    has_current = snapshot["expected_count"] is not None
    if has_current:
        state = (
            "fresh"
            # A known unavailable member never holds a feed back from fresh.
            if snapshot["data_count"] + snapshot["no_data_count"] + snapshot["unavailable_count"]
            == snapshot["expected_count"]
            else "partial"
            if snapshot["data_count"] or snapshot["no_data_count"]
            else "late"
            if evaluated_at > ensure_utc(snapshot["deadline_at"])
            else "not_due"
        )
    if snapshot["deadline_at"] is not None:
        deadline = ensure_utc(snapshot["deadline_at"])
    retry = stored_status(
        snapshot.get("hk_t3"),
        gaps=(snapshot.get("missing_count") or 0) + (snapshot.get("blocked_count") or 0),
        now=evaluated_at,
    )
    if state != "fresh" and (snapshot.get("pending_complement") or (retry and retry.defer)):
        state = "pending_complement"
    # Gaps within the feed's accepted share stay ``partial`` without being overdue.
    tolerated = has_current and within_gap_tolerance(
        feed.source,
        feed.dataset.dataset_key,
        expected=snapshot["expected_count"],
        gaps=(snapshot.get("missing_count") or 0) + (snapshot.get("blocked_count") or 0),
    )
    # ``partial`` also covers a daily still delivering; it is overdue only once the
    # deadline passes. ``late`` and ``never_received`` already imply a passed deadline.
    overdue = state in {"late", "never_received", "failed"} or (
        state == "partial" and not tolerated and (deadline is None or evaluated_at >= deadline)
    )
    return FreshnessFeed(
        dataset_key=feed.dataset.dataset_key,
        source=feed.source,
        schema_id=feed.schema_id,
        schema_version=feed.schema_version,
        expected_data_date=expected,
        latest_successful_data_date=snapshot["latest_complete"],
        last_fetched_at=ensure_utc(snapshot["last_fetched_at"])
        if snapshot["last_fetched_at"]
        else None,
        last_completed_at=ensure_utc(snapshot["last_successful_update"])
        if snapshot["last_successful_update"]
        else None,
        last_run_id=snapshot["latest_run_id"],
        total_records=snapshot["expected_count"],
        success_records=snapshot["data_count"],
        failed_records=snapshot["blocked_count"],
        policy_outcome=snapshot["policy_outcome"],
        open_missing_delivery_alert=alert_open,
        last_failure_code=snapshot["last_failure_code"],
        configuration_error="; ".join(
            (
                *feed.configuration_errors,
                *(("delivery_summary_pending",) if snapshot["pending"] else ()),
            )
        )
        or None,
        status=state,
        overdue=overdue,
        hk_t3=retry,
        complement_at=retry.retry_at
        if retry and retry.defer
        else complement_at(expected)
        if expected and state == "pending_complement"
        else None,
    )


async def _profile_feed_freshness(
    db: AsyncSession,
    feed: _ConfiguredFeed,
    profile: ExecutionProfile,
    evaluated_at: datetime,
    first_date: str | None,
) -> FreshnessFeed:
    rows = await _profile_feeds_freshness(db, [(feed, first_date)], profile, evaluated_at)
    return rows[(feed.dataset.dataset_key, feed.source)]


def _definition_from_control(row: SchedulerControl) -> _SchedulerDefinition:
    keys = tuple(scheduler_dataset_keys(row))
    return _SchedulerDefinition(
        scheduler_key=row.scheduler_key,
        provider=row.provider,
        providers=(row.provider,),
        dataset_keys=keys,
        slot_id=normalize_slot_id(row.slot_id),
        scheduled_local_time=row.scheduled_local_time,
        timezone=row.timezone,
        desired_state=cast(Literal["running", "stopped"], row.desired_state),
        observed_state=cast(Literal["running", "stopped"], row.observed_state),
        revision=row.revision,
        last_heartbeat_at=row.last_heartbeat_at,
        last_cycle_started_at=row.last_cycle_started_at,
        last_cycle_completed_at=row.last_cycle_completed_at,
        last_error=row.last_error,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _feed_configuration(
    dataset: DatasetRegistry, providers: tuple[str, ...]
) -> list[_ConfiguredFeed]:
    config = dataset.config if isinstance(dataset.config, dict) else {}
    errors: list[str] = []
    schema_id_value = config.get("schema_id")
    schema_version_value = config.get("current_schema_version")
    schema_id = schema_id_value if isinstance(schema_id_value, str) and schema_id_value else None
    schema_version = (
        schema_version_value
        if type(schema_version_value) is int and schema_version_value > 0
        else None
    )
    if schema_id is None:
        errors.append("schema_id_missing")
    if schema_version is None:
        errors.append("schema_version_missing")

    expectation: DeliveryExpectation | None = None
    raw_expectation = config.get("delivery_expectation")
    if raw_expectation is None:
        errors.append("delivery_expectation_missing")
    elif not isinstance(raw_expectation, dict):
        errors.append("delivery_expectation_invalid")
    else:
        try:
            expectation = DeliveryExpectation.model_validate(raw_expectation)
        except ValueError:
            errors.append("delivery_expectation_invalid")
    feeds: list[_ConfiguredFeed] = []
    for source in providers:
        source_errors = list(errors)
        effective = expectation.for_source(source) if expectation is not None else None
        if effective is not None and effective.latest_date is None:
            source_errors.append("latest_date_policy_not_configured")
        feeds.append(
            _ConfiguredFeed(
                dataset=dataset,
                source=source,
                schema_id=schema_id,
                schema_version=schema_version,
                expectation=effective,
                configuration_errors=tuple(source_errors),
            )
        )
    return feeds


def _historical_only(provider: str, dataset_key: str) -> bool:
    """Whether the provider's feed of this dataset accepts deliveries but is not daily."""
    feed = catalog_feed(provider, dataset_key)
    return feed is not None and not feed.capabilities.acquisition


async def _build_scheduler_freshness(
    db: AsyncSession,
    definition: _SchedulerDefinition,
    datasets: dict[str, DatasetRegistry],
    evaluated_at: datetime,
    profile_rows: dict[tuple[str, str], FreshnessFeed] | None = None,
) -> MarketFreshness:
    full_market = unified_scheduler(definition.scheduler_key)
    profile: ExecutionProfile = "full_market"
    configuration_errors: list[str] = []
    if not definition.dataset_keys:
        configuration_errors.append("scheduler_dataset_mapping_missing")
    try:
        ZoneInfo(definition.timezone)
    except (TypeError, ZoneInfoNotFoundError, ValueError):
        configuration_errors.append("scheduler_timezone_invalid")

    from app.services.full_market_admission import admission_projection, eligibility

    projection = (
        await admission_projection(db, definition.provider, profile=profile)
        if full_market
        else None
    )
    # A feed the catalog no longer acquires daily (its provider now only fills another
    # feed's gaps, #932) stays bound to the control and has nothing due.
    acquired = [
        key
        for key in definition.dataset_keys
        if not (full_market and _historical_only(definition.provider, key))
    ]
    readiness = (
        await eligibility(
            db,
            definition.provider,
            [datasets[key] for key in acquired if key in datasets],
            profile=profile,
        )
        if full_market
        else None
    )
    feed_configs: list[_ConfiguredFeed] = []
    active_keys: list[str] = []
    previously_activated = False
    activation_blockers: dict[str, list[str]] = {}
    markets: list[str] = []
    for dataset_key in definition.dataset_keys:
        dataset = datasets.get(dataset_key)
        if dataset is None:
            configuration_errors.append(f"dataset_not_found:{dataset_key}")
            continue
        markets.append(dataset.market)
        if dataset_key not in acquired:
            continue
        if full_market:
            enabled, previous, errors, blockers = _full_market_configuration(
                dataset, definition.provider
            )
            previous = bool(projection and projection["first_start_dates"].get(dataset_key))
            previously_activated = previously_activated or previous
            enabled = bool(
                projection
                and definition.desired_state == "running"
                and dataset_key in projection["admitted_dataset_keys"]
            )
            if enabled:
                active_keys.append(dataset_key)
            if readiness:
                blockers = next(
                    (
                        feed["blockers"]
                        for feed in readiness["feeds"]
                        if feed["dataset_key"] == dataset_key
                    ),
                    [],
                )
                blockers = [*blockers, *readiness["blockers"]]
            activation_blockers[dataset_key] = blockers
            configuration_errors.extend(f"{dataset_key}:{error}" for error in errors)
        elif not dataset.is_active:
            configuration_errors.append(f"dataset_inactive:{dataset_key}")
        feed_configs.extend(_feed_configuration(dataset, definition.providers))

    if full_market and definition.desired_state == "running" and acquired and not active_keys:
        configuration_errors.append("full_market_no_enabled_datasets")

    expected_by_feed: list[date | None] = []
    feed_rows: list[FreshnessFeed] = []
    for feed in feed_configs:
        eligible = not full_market or feed.dataset.dataset_key in active_keys
        if full_market:
            precomputed = (profile_rows or {}).get((feed.dataset.dataset_key, feed.source))
            row = precomputed or await _profile_feed_freshness(
                db,
                feed,
                profile,
                evaluated_at,
                projection["first_start_dates"].get(feed.dataset.dataset_key)
                if projection
                else None,
            )
            if row.configuration_error:
                for error in row.configuration_error.split("; "):
                    if not eligible and error == "calendar_does_not_cover_evaluation_date":
                        activation_blockers[feed.dataset.dataset_key].append(error)
                    else:
                        configuration_errors.append(f"{feed.dataset.dataset_key}:{error}")
            feed_rows.append(
                replace(
                    row,
                    runtime_eligible=eligible,
                    activation_blockers=tuple(
                        activation_blockers.get(feed.dataset.dataset_key, [])
                    ),
                )
            )
            if eligible:
                expected_by_feed.append(row.expected_data_date)
            continue
        expected: date | None = None
        feed_errors = list(feed.configuration_errors)
        effective_expectation = (
            feed.expectation.for_source(feed.source) if feed.expectation is not None else None
        )
        if effective_expectation is not None and effective_expectation.latest_date is not None:
            try:
                deadline = effective_expectation.missing_delivery.deadline_local_time
                resolver_kwargs: dict[str, Any] = {
                    "strict_current_session": (
                        effective_expectation.delivery_mode.value == "sequenced_snapshot"
                        or deadline is not None
                    )
                }
                if deadline is not None:
                    resolver_kwargs["current_session_deadline"] = deadline
                    policy = effective_expectation.missing_delivery
                    resolver_kwargs["operational_deadline_timezone"] = policy.deadline_timezone or (
                        effective_expectation.schedule.timezone
                        if effective_expectation.schedule
                        else None
                    )
                    resolver_kwargs["target_date_lag_days"] = (
                        policy.deadline_day_offset
                        if policy.deadline_timezone is not None
                        else (
                            effective_expectation.schedule.target_date_lag_days
                            if effective_expectation.schedule
                            else 0
                        )
                    )
                expected, reason = await resolve_expected_data_date(
                    db,
                    effective_expectation.latest_date,
                    evaluated_at,
                    **resolver_kwargs,
                )
            except (ValueError, ZoneInfoNotFoundError):
                reason = "latest_date_policy_invalid"
            if expected is None:
                error = reason or "latest_date_policy_unavailable"
                if (
                    full_market
                    and not eligible
                    and error
                    in {
                        "calendar_does_not_cover_evaluation_date",
                        "no_closed_open_session_in_calendar_window",
                    }
                ):
                    activation_blockers[feed.dataset.dataset_key].append(error)
                else:
                    feed_errors.append(error)
        configured = _ConfiguredFeed(
            dataset=feed.dataset,
            source=feed.source,
            schema_id=feed.schema_id,
            schema_version=feed.schema_version,
            expectation=effective_expectation,
            configuration_errors=tuple(feed_errors),
        )
        if eligible:
            expected_by_feed.append(expected)
        feed_rows.append(
            replace(
                await _feed_freshness(db, configured, expected),
                runtime_eligible=eligible,
                activation_blockers=tuple(activation_blockers.get(feed.dataset.dataset_key, [])),
            )
        )
        configuration_errors.extend(f"{feed.dataset.dataset_key}:{error}" for error in feed_errors)

    feed_rows = [
        replace(feed, schedule=feed_schedule_view(feed.source, feed.dataset_key, evaluated_at))
        for feed in feed_rows
    ]
    runtime_feeds = [feed for feed in feed_rows if feed.runtime_eligible]
    states = [feed.status for feed in runtime_feeds]
    fresh_count = states.count("fresh")
    late_count = sum(value in {"late", "partial", "never_received"} for value in states)
    configured_errors = [
        feed.configuration_error for feed in runtime_feeds if feed.configuration_error
    ]
    if not runtime_feeds:
        group_status: FreshnessStatus = "not_due"
    elif configured_errors and not any(
        feed.status in {"fresh", "late", "failed"} for feed in runtime_feeds
    ):
        group_status = "not_due"
    elif states and all(value == "never_received" for value in states):
        group_status = "never_received"
    elif all(value == "not_due" for value in states):
        group_status = "not_due"
    elif "failed" in states:
        group_status = "failed"
    elif "pending_complement" in states and all(
        value in {"fresh", "not_due", "pending_complement"} for value in states
    ):
        group_status = "pending_complement"
    elif "partial" in states:
        group_status = "partial"
    elif fresh_count == len(runtime_feeds):
        group_status = "fresh"
    elif fresh_count:
        group_status = "partial"
    else:
        group_status = "late"

    coverage_dates = [
        feed.latest_successful_data_date
        for feed in runtime_feeds
        if feed.latest_successful_data_date is not None
    ]
    coverage = (
        min(coverage_dates) if len(coverage_dates) == len(runtime_feeds) and runtime_feeds else None
    )
    expected_dates = [value for value in expected_by_feed if value is not None]
    expected_data_date = min(expected_dates) if expected_dates else None
    last_completed = [feed.last_completed_at for feed in feed_rows if feed.last_completed_at]
    runtime_completed = [feed.last_completed_at for feed in runtime_feeds if feed.last_completed_at]
    last_fetched = [feed.last_fetched_at for feed in feed_rows if feed.last_fetched_at]
    all_current = bool(
        runtime_feeds
        and expected_dates
        and all(
            feed.configuration_error is None
            and feed.expected_data_date is not None
            and feed.latest_successful_data_date is not None
            and feed.latest_successful_data_date >= feed.expected_data_date
            for feed in runtime_feeds
        )
    )
    card_errors = tuple(dict.fromkeys(configuration_errors))
    market = markets[0] if markets else "UNKNOWN"
    return MarketFreshness(
        market=market,
        markets=tuple(sorted(set(markets))),
        scheduler_key=definition.scheduler_key,
        provider=definition.provider,
        dataset_keys=definition.dataset_keys,
        slot_id=definition.slot_id,
        slot_ids=tuple(sorted(_feed_slots(definition))),
        scheduled_local_time=definition.scheduled_local_time,
        timezone=definition.timezone,
        desired_state=definition.desired_state,
        observed_state=definition.observed_state,
        revision=definition.revision,
        last_heartbeat_at=ensure_utc(definition.last_heartbeat_at)
        if definition.last_heartbeat_at
        else None,
        last_cycle_started_at=ensure_utc(definition.last_cycle_started_at)
        if definition.last_cycle_started_at
        else None,
        last_cycle_completed_at=ensure_utc(definition.last_cycle_completed_at)
        if definition.last_cycle_completed_at
        else None,
        last_error=definition.last_error,
        heartbeat_age_seconds=_heartbeat_age(evaluated_at, definition.last_heartbeat_at),
        configuration_status="error" if card_errors else "ready",
        configuration_errors=card_errors,
        status=group_status,
        expected_data_date=expected_data_date,
        coverage_data_date=coverage,
        last_fetched_at=max(last_fetched, default=None),
        last_successful_update_at=max(last_completed, default=None),
        last_complete_at=max(runtime_completed, default=None) if all_current else None,
        next_scheduled_at=min(
            (row.schedule.next_scheduled_at for row in feed_rows if row.schedule),
            default=_next_scheduled_at(
                evaluated_at, definition.scheduled_local_time, definition.timezone
            ),
        ),
        feed_count=len(runtime_feeds),
        overdue=any(feed.overdue for feed in runtime_feeds),
        fresh_feed_count=fresh_count,
        late_feed_count=late_count,
        feeds=tuple(feed_rows),
        monitor_kind="full_market" if full_market else "bounded",
        execution_profile=profile,
        activation_state=(
            "activated"
            if active_keys
            else "deactivated"
            if previously_activated
            else "not_activated"
        )
        if full_market
        else None,
        active_dataset_keys=tuple(active_keys) if full_market else definition.dataset_keys,
        pending_feeds=tuple(
            PendingFeed(dataset_key=key, blockers=tuple(dict.fromkeys(blockers)))
            for key, blockers in activation_blockers.items()
            if key not in active_keys
        ),
    )


def _feed_slots(definition: _SchedulerDefinition) -> set[str]:
    """Slots of a control's feeds; one control may group feeds of different slots."""
    slots: set[str] = {
        feed.delivery.slot_id
        for key in definition.dataset_keys
        if (feed := acquisition_feed(definition.provider, key)) is not None
    }
    return slots or {definition.slot_id}


async def list_market_freshness(
    db: AsyncSession,
    *,
    market: str | None = None,
    slot_id: str | None = None,
    status: FreshnessStatus | None = None,
    now: datetime | None = None,
    profile: ExecutionProfile | None = None,
) -> list[MarketFreshness]:
    """Build a scheduler-backed projection without mutating registry state."""
    evaluated_at = ensure_utc(now or utc_now())
    validated_slot_filter = normalize_slot_id(slot_id) if slot_id else None
    controls = await list_scheduler_controls(db)
    if not controls:
        return []
    definitions = [_definition_from_control(row) for row in controls]
    all_keys = sorted({key for definition in definitions for key in definition.dataset_keys})
    datasets: dict[str, DatasetRegistry] = {}
    if all_keys:
        datasets = {
            row.dataset_key: row
            for row in (
                await db.execute(
                    select(DatasetRegistry).where(DatasetRegistry.dataset_key.in_(all_keys))
                )
            )
            .scalars()
            .all()
        }

    selected: list[_SchedulerDefinition] = []
    for definition in definitions:
        if profile is not None and not unified_scheduler(definition.scheduler_key):
            continue
        if validated_slot_filter and validated_slot_filter not in _feed_slots(definition):
            continue
        mapped_markets = {
            datasets[key].market.upper() for key in definition.dataset_keys if key in datasets
        }
        if market and mapped_markets and market.upper() not in mapped_markets:
            continue
        if market and not mapped_markets and controls:
            # An invalid scheduler still appears for an unfiltered view, but a
            # market filter cannot safely infer its market.
            continue
        selected.append(definition)

    from app.services.full_market_admission import (
        admission_projection,
        admission_read_cache,
        prefetch_admission,
    )

    results: list[MarketFreshness] = []
    with admission_read_cache(db):
        full_market = [item for item in selected if unified_scheduler(item.scheduler_key)]
        await prefetch_admission(db, (item.provider for item in full_market))
        # Every full-market feed is evaluated together so a request costs the
        # same statements for one scheduler as for all of them.
        items: list[tuple[_ConfiguredFeed, str | None]] = []
        for definition in full_market:
            first_dates = (await admission_projection(db, definition.provider))["first_start_dates"]
            for key in definition.dataset_keys:
                if key in datasets and not _historical_only(definition.provider, key):
                    items.extend(
                        (feed, first_dates.get(key))
                        for feed in _feed_configuration(datasets[key], definition.providers)
                    )
        profile_rows = await _profile_feeds_freshness(db, items, "full_market", evaluated_at)
        for definition in selected:
            row = await _build_scheduler_freshness(
                db, definition, datasets, evaluated_at, profile_rows
            )
            if status and row.status != status:
                continue
            results.append(row)
    return sorted(
        results,
        key=lambda item: (
            item.market,
            item.timezone,
            item.scheduled_local_time,
            item.scheduler_key,
        ),
    )
