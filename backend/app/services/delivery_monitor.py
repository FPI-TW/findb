"""Durable monitoring for canonical full snapshots that never arrived."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import cast, exists, false, func, select, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.execution_profiles import ExecutionProfile, execution_profile, scheduler_key
from app.models.registry import (
    DailyDeliveryPart,
    DailyDeliveryPlan,
    DatasetRegistry,
    FullMarketDatasetState,
    IngestionRun,
    MissingDeliveryAlert,
    SchedulerControl,
    UniverseRelease,
)
from app.services import hk_t3_status
from app.services.complement_backfill import FMP_PRIMARY, pending_complement_plans
from app.services.delivery_plan_summary import (
    correct_summary_drift,
    plan_complete_with_part,
    refresh_summaries_for_run,
    stored_counts,
    stored_plan_complete,
    stored_summary_response,
)
from app.services.delivery_policy import (
    delivery_run_coverage_condition,
    parse_delivery_expectation,
    resolve_expected_data_date,
)
from app.services.feed_scope import lock_feed_scope
from app.services.full_market import _calendar_market, _deadline, plan_complete, reconcile_plan
from app.services.ingress_contracts import DatasetContractDeclaration
from app.services.provider_metadata import calendar_required, universe_mode
from app.services.sequenced_snapshots import list_sequenced_snapshot_groups
from app.utils import ensure_utc, utc_now, uuid7

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DeliveryMonitorResult:
    created_or_refreshed: int = 0
    resolved: int = 0
    diagnostics: tuple[dict[str, Any], ...] = ()
    skipped_locked: bool = False
    audited: int = 0


# Where the rotating drift audit resumes; process-local, so a restart starts over.
_audit_cursor: UUID | None = None


def _terminal_success_condition():
    """SQL predicate for a run that may satisfy a delivery expectation."""
    return (
        IngestionRun.status == "completed",
        IngestionRun.total_records == IngestionRun.success_records,
        IngestionRun.failed_records == 0,
    )


def _bounded_diagnostic(dataset_key: str, source: str, reason: str) -> dict[str, str]:
    return {
        "dataset_key": dataset_key[:50],
        "source": source[:50],
        "reason": reason[:80],
    }


async def _calendar_wait_details(
    db: AsyncSession,
    *,
    dataset: DatasetRegistry,
    source: str,
    trade_date: date,
    deadline: datetime,
) -> dict[str, Any] | None:
    """Why a calendar-required feed has no plan: the date's calendar is unpublished."""
    from app.services.effective_calendar import effective_days

    if not calendar_required(source, dataset.dataset_key):
        return None
    market = _calendar_market(dataset)
    day = (await effective_days(db, market, trade_date, trade_date))[0]
    if day["calendar_source"] == "published":
        return None
    return {
        "code": "CALENDAR_UNPUBLISHED",
        "severity": "error",
        "calendar_market": market,
        "completion_deadline_at": deadline.isoformat(),
    }


async def _dated_universe_wait_details(
    db: AsyncSession,
    *,
    dataset_key: str,
    source: str,
    trade_date: date,
    deadline: datetime,
    evaluated_at: datetime,
) -> dict[str, Any] | None:
    if universe_mode(source, dataset_key) != "dated":
        return None
    exact_published = await db.scalar(
        select(UniverseRelease.release_id).where(
            UniverseRelease.dataset_key == dataset_key,
            UniverseRelease.provider == source,
            UniverseRelease.effective_date == trade_date,
            UniverseRelease.status == "published",
        )
    )
    if exact_published is not None:
        return None
    candidates = list(
        await db.scalars(
            select(UniverseRelease)
            .where(
                UniverseRelease.dataset_key == dataset_key,
                UniverseRelease.provider == source,
                UniverseRelease.effective_date == trade_date,
                UniverseRelease.status == "candidate",
            )
            .order_by(UniverseRelease.created_at.desc(), UniverseRelease.release_id.desc())
            .limit(20)
        )
    )
    if not candidates:
        return None
    candidate_stats = (
        await db.execute(
            select(func.count(), func.min(UniverseRelease.created_at)).where(
                UniverseRelease.dataset_key == dataset_key,
                UniverseRelease.provider == source,
                UniverseRelease.effective_date == trade_date,
                UniverseRelease.status == "candidate",
            )
        )
    ).one()
    candidate_count = int(candidate_stats[0])
    oldest_created_at = candidate_stats[1]
    if oldest_created_at is None:
        return None
    newest = candidates[0]
    return {
        "code": "DATED_UNIVERSE_PENDING",
        "severity": "error",
        "completion_deadline_at": deadline.isoformat(),
        "wait_age_seconds": max(0, (evaluated_at - deadline).total_seconds()),
        "candidate_age_seconds": max(0, (evaluated_at - oldest_created_at).total_seconds()),
        "candidate_count": candidate_count,
        "candidate_release_ids": [str(candidate.release_id) for candidate in candidates],
        "oldest_candidate_at": oldest_created_at.isoformat(),
        "latest_candidate": {
            "release_id": str(newest.release_id),
            "change_count": newest.change_count,
            "change_ratio": float(newest.change_ratio),
            "created_at": newest.created_at.isoformat(),
        },
    }


async def _sequenced_snapshot_complete(
    db: AsyncSession,
    *,
    dataset_key: str,
    source: str,
    schema_id: str,
    schema_version: int,
    data_date: date,
) -> bool:
    """Return whether one successful, coherent minute sequence group is done."""
    groups = await list_sequenced_snapshot_groups(
        db,
        dataset_key=dataset_key,
        source=source,
        schema_id=schema_id,
        schema_version=schema_version,
        data_date=data_date,
    )
    # A stale complete snapshot cannot supersede a newer failed/partial
    # coherent group for the same expected date.
    return bool(groups and groups[0].complete)


async def scan_missing_deliveries(
    db: AsyncSession,
    *,
    now: datetime | None = None,
) -> DeliveryMonitorResult:
    """Resolve late arrivals and upsert one alert per missing identity/date."""
    evaluated_at = (now or utc_now()).astimezone(timezone.utc)
    datasets = list(
        (
            await db.execute(
                select(DatasetRegistry)
                .where(DatasetRegistry.is_active.is_(True))
                .order_by(DatasetRegistry.dataset_key)
            )
        )
        .scalars()
        .all()
    )
    await db.commit()
    diagnostics: list[dict[str, Any]] = []
    refreshed = 0
    resolved = 0
    skipped_locked = False
    for dataset in datasets:
        dataset_key = dataset.dataset_key
        dataset_config = dataset.config
        try:
            declaration = DatasetContractDeclaration.model_validate(dataset_config or {})
            expectation = parse_delivery_expectation(dataset_config)
        except ValueError:
            logger.warning(
                "Skipping invalid delivery monitor config for dataset=%s",
                dataset_key[:50],
            )
            diagnostics.append(_bounded_diagnostic(dataset_key, "", "invalid_dataset_contract"))
            continue
        profile_states = list(
            await db.scalars(
                select(FullMarketDatasetState).where(
                    FullMarketDatasetState.dataset_key == dataset_key
                )
            )
        )
        if profile_states or ((dataset_config or {}).get("full_market") or {}).get("enabled"):
            profiles: list[ExecutionProfile] = [
                execution_profile(state.execution_profile) for state in profile_states
            ] or ["full_market"]
            for profile in profiles:
                for source in declaration.provider_scope():
                    created, closed = await _scan_full_market_feed(
                        db,
                        dataset=dataset,
                        source=source,
                        schema_id=declaration.schema_id,
                        schema_version=declaration.current_schema_version,
                        evaluated_at=evaluated_at,
                        profile=profile,
                    )
                    refreshed += created
                    resolved += closed
            await db.commit()
            continue
        if expectation is None or expectation.missing_delivery.action == "disabled":
            continue
        latest = expectation.latest_date
        if latest is None:
            diagnostics.append(
                _bounded_diagnostic(dataset_key, "", "latest_date_policy_not_configured")
            )
            continue

        for source in expectation.missing_delivery.expected_sources:
            acquired = await lock_feed_scope(
                db,
                dataset_key=dataset_key,
                source=source,
                schema_id=declaration.schema_id,
                schema_version=declaration.current_schema_version,
                wait=False,
            )
            if not acquired:
                skipped_locked = True
                await db.rollback()
                diagnostics.append(_bounded_diagnostic(dataset_key, source, "feed_scope_locked"))
                continue

            delivery_mode = expectation.delivery_mode.value
            resolved += await _resolve_open_alerts_for_feed(
                db,
                dataset_key=dataset_key,
                source=source,
                schema_id=declaration.schema_id,
                schema_version=declaration.current_schema_version,
                resolved_at=evaluated_at,
                delivery_mode=delivery_mode,
            )
            deadline = expectation.missing_delivery.deadline_local_time
            if delivery_mode == "sequenced_snapshot" or deadline is not None:
                resolver_kwargs: dict[str, Any] = {
                    "strict_current_session": True,
                }
                if deadline is not None:
                    resolver_kwargs["current_session_deadline"] = deadline
                    policy = expectation.missing_delivery
                    resolver_kwargs["operational_deadline_timezone"] = policy.deadline_timezone or (
                        expectation.schedule.timezone if expectation.schedule else None
                    )
                    resolver_kwargs["target_date_lag_days"] = (
                        policy.deadline_day_offset
                        if policy.deadline_timezone is not None
                        else (
                            expectation.schedule.target_date_lag_days if expectation.schedule else 0
                        )
                    )
                expected_date, reason = await resolve_expected_data_date(
                    db,
                    latest,
                    evaluated_at,
                    **resolver_kwargs,
                )
            else:
                # Keep the legacy call shape for downstream test/fixture
                # adapters that wrap the resolver positionally.
                expected_date, reason = await resolve_expected_data_date(
                    db,
                    latest,
                    evaluated_at,
                )
            if expected_date is None:
                item = _bounded_diagnostic(dataset_key, source, reason or "calendar_unavailable")
                diagnostics.append(item)
                logger.warning("Missing delivery scan skipped: %s", item)
                await db.commit()
                continue

            if delivery_mode == "sequenced_snapshot":
                present = await _sequenced_snapshot_complete(
                    db,
                    dataset_key=dataset_key,
                    source=source,
                    schema_id=declaration.schema_id,
                    schema_version=declaration.current_schema_version,
                    data_date=expected_date,
                )
            else:
                present = bool(
                    await db.scalar(
                        select(
                            exists().where(
                                IngestionRun.dataset_key == dataset_key,
                                IngestionRun.source == source,
                                IngestionRun.schema_id == declaration.schema_id,
                                IngestionRun.schema_version == declaration.current_schema_version,
                                delivery_run_coverage_condition(delivery_mode, expected_date),
                                IngestionRun.is_rerun.is_(False),
                                *_terminal_success_condition(),
                            )
                        )
                    )
                )
            if present:
                await db.commit()
                continue
            details = {
                "code": "DATASET_DELIVERY_MISSING",
                "feed": f"{source}:{dataset_key}",
                "calendar_market": latest.calendar_market,
                "evaluated_at": evaluated_at.isoformat(),
            }
            statement = (
                insert(MissingDeliveryAlert)
                .values(
                    alert_id=uuid7(),
                    dataset_key=dataset_key,
                    source=source,
                    schema_id=declaration.schema_id,
                    schema_version=declaration.current_schema_version,
                    expected_data_date=expected_date,
                    execution_profile="full_market",
                    status="open",
                    first_detected_at=evaluated_at,
                    last_detected_at=evaluated_at,
                    details=details,
                )
                .on_conflict_do_update(
                    constraint="uq_missing_delivery_identity_date",
                    set_={
                        "last_detected_at": evaluated_at,
                        "details": details,
                    },
                    where=MissingDeliveryAlert.status == "open",
                )
            )
            await db.execute(statement)
            refreshed += 1
            await db.commit()

    audited = await audit_plan_summaries(
        db, now=evaluated_at, limit=get_settings().DELIVERY_MONITOR_AUDIT_PLANS
    )
    return DeliveryMonitorResult(
        created_or_refreshed=refreshed,
        resolved=resolved,
        diagnostics=tuple(diagnostics[:100]),
        skipped_locked=skipped_locked,
        audited=audited,
    )


async def audit_plan_summaries(db: AsyncSession, *, now: datetime, limit: int) -> int:
    """Fully classify a bounded, rotating batch of overdue plans and correct drift.

    Alerts read the stored counts, which every write path maintains in its own
    transaction; this audit catches what bypassed them (direct repairs, a
    rolled-back release) without classifying every plan on every scan.
    """
    global _audit_cursor
    if limit <= 0:
        return 0
    query = (
        select(DailyDeliveryPlan)
        .where(DailyDeliveryPlan.deadline_at <= now)
        .order_by(DailyDeliveryPlan.plan_id)
        .limit(limit)
    )
    if _audit_cursor is not None:
        query = query.where(DailyDeliveryPlan.plan_id > _audit_cursor)
    plans = list((await db.scalars(query)).all())
    for plan in plans:
        before = await stored_counts(db, plan.plan_id)
        summary = await reconcile_plan(db, plan, now=now, gap_limit=0)
        await correct_summary_drift(db, plan.plan_id, before, summary)
    await db.commit()
    # A short batch reached the end; the next scan starts from the first plan.
    _audit_cursor = plans[-1].plan_id if len(plans) == limit else None
    return len(plans)


async def _scan_full_market_feed(
    db: AsyncSession,
    *,
    dataset: DatasetRegistry,
    source: str,
    schema_id: str,
    schema_version: int,
    evaluated_at: datetime,
    profile: ExecutionProfile = "full_market",
) -> tuple[int, int]:
    from app.services.full_market_governance import feed_schedule, is_execution_feed

    hk_fmp = dataset.dataset_key == "hk_equity_fmp_eod" and source == "fmp"
    if not is_execution_feed(dataset.dataset_key, source):
        if hk_fmp:
            await hk_t3_status.clear_inactive(db, set())
        # Fetcher never plans a pair outside the execution manifest, so its
        # gaps cannot close through delivery even while the provider scheduler
        # runs other feeds. Registry scope alone does not keep it monitored.
        return 0, await _close_open_feed_alerts(
            db,
            dataset_key=dataset.dataset_key,
            source=source,
            profile=profile,
            resolved_at=evaluated_at,
            resolution={"code": "FEED_RETIRED", "execution_profile": profile},
        )
    control = await db.get(SchedulerControl, scheduler_key(source, profile))
    if control is None or control.retired_at is not None or control.desired_state != "running":
        if hk_fmp:
            await hk_t3_status.clear_inactive(db, set())
        return 0, await _close_open_feed_alerts(
            db,
            dataset_key=dataset.dataset_key,
            source=source,
            profile=profile,
            resolved_at=evaluated_at,
            resolution={"code": "SCHEDULER_STOPPED", "execution_profile": profile},
        )
    governance = (dataset.config or {}).get("full_market") or {}
    state = await db.get(
        FullMarketDatasetState, {"dataset_key": dataset.dataset_key, "execution_profile": profile}
    )
    start_value = (
        state.first_start_date.isoformat()
        if state
        else (governance.get("activation_date") if profile == "full_market" else None)
    )
    if not start_value:
        return 0, 0
    start_date = date.fromisoformat(start_value)
    from zoneinfo import ZoneInfo

    from app.services.effective_calendar import acquisition_dates, unwritten_closed_plans

    zone, _ = feed_schedule(dataset.dataset_key)
    through = evaluated_at.astimezone(ZoneInfo(zone)).date()
    if through < start_date:
        return 0, 0
    dates = await acquisition_dates(
        db,
        market=_calendar_market(dataset),
        dataset_key=dataset.dataset_key,
        provider=source,
        profile=profile,
        start=start_date,
        end=through,
    )
    rows = (
        await db.execute(
            select(
                DailyDeliveryPlan,
                DailyDeliveryPlan.plan_id.in_(pending_complement_plans(evaluated_at))
                if (source, dataset.dataset_key) == FMP_PRIMARY
                else false(),
            ).where(
                DailyDeliveryPlan.dataset_key == dataset.dataset_key,
                DailyDeliveryPlan.provider == source,
                DailyDeliveryPlan.execution_profile == profile,
                DailyDeliveryPlan.trade_date >= start_date,
            )
        )
    ).all()
    by_date = {plan.trade_date: plan for plan, _ in rows}
    awaiting_fill = {plan.trade_date for plan, pending in rows if pending}
    created = 0
    retired_resolved = 0
    for retired_date, retired in (
        await unwritten_closed_plans(
            db,
            market=_calendar_market(dataset),
            dataset_key=dataset.dataset_key,
            provider=source,
            profile=profile,
            start=start_date,
            end=through,
        )
    ).items():
        # A plan frozen on a day the published calendar now closes, never written.
        closed = await db.execute(
            update(MissingDeliveryAlert)
            .where(
                MissingDeliveryAlert.dataset_key == dataset.dataset_key,
                MissingDeliveryAlert.source == source,
                MissingDeliveryAlert.execution_profile == profile,
                MissingDeliveryAlert.status == "open",
                MissingDeliveryAlert.expected_data_date == retired_date,
            )
            .values(
                status="resolved",
                resolved_at=evaluated_at,
                details={
                    "code": "SKIPPED_CALENDAR",
                    "reason": "closed_day_unwritten_plan",
                    **retired,
                },
            )
            .returning(MissingDeliveryAlert.alert_id)
        )
        retired_resolved += len(closed.scalars().all())
    policy_resolved = await db.execute(
        update(MissingDeliveryAlert)
        .where(
            MissingDeliveryAlert.dataset_key == dataset.dataset_key,
            MissingDeliveryAlert.source == source,
            MissingDeliveryAlert.execution_profile == profile,
            MissingDeliveryAlert.status == "open",
            MissingDeliveryAlert.expected_data_date >= start_date,
            MissingDeliveryAlert.expected_data_date <= through,
            MissingDeliveryAlert.expected_data_date.not_in(dates),
        )
        .values(
            status="resolved",
            resolved_at=evaluated_at,
            details={"code": "SKIPPED_CALENDAR", "reason": "provider_policy"},
        )
        .returning(MissingDeliveryAlert.alert_id)
    )
    resolved = retired_resolved + len(policy_resolved.scalars().all())
    long_gap_feed = (
        source == "factset" or dataset.dataset_key == "hk_equity_fmp_eod"
    ) and schema_id == "market_eod"
    windows = await hk_t3_status.open_windows(db, evaluated_at) if hk_fmp else {}
    projected: set[UUID] = set()
    gap_streaks: dict[str, int] = {}
    unplanned_streak = 0
    for trade_date in dates:
        plan = by_date.get(trade_date)
        deadline = ensure_utc(plan.deadline_at) if plan else _deadline(dataset, trade_date)
        if evaluated_at < deadline:
            continue
        # The stored counts decide completeness; HK streaks need the
        # incomplete plan's member gaps. Drift is caught by the rotating audit.
        summary = await stored_summary_response(db, plan, now=evaluated_at) if plan else None
        if plan and summary and long_gap_feed and not plan_complete(summary):
            summary = await reconcile_plan(db, plan, now=evaluated_at, gap_limit=None)
        retry = (
            await hk_t3_status.project(db, plan, summary, evaluated_at, windows=windows)
            if plan and summary and trade_date in windows
            else None
        )
        if retry and plan:
            projected.add(plan.plan_id)
        gaps = summary.gaps if summary else []
        if retry and retry.active:
            gaps = [gap for gap in gaps if not gap.get("t3_pending")]
        # Only exchange-expected dates enter this loop. Data or durable no_data
        # removes that member from gaps and therefore resets its streak. Without
        # a frozen plan, escalate the feed gap without inventing member scope.
        gap_streaks = advance_gap_streaks(gap_streaks, gaps)
        # A date no daily plan froze (before the provider's first plan, e.g. after a
        # provider switch) is settled by the historical delivery that filled it. Run
        # acceptance already resolves the alert; without this the scan reopened it.
        backfilled = plan is None and await _historical_delivery_complete(
            db,
            dataset=dataset,
            source=source,
            schema_id=schema_id,
            schema_version=schema_version,
            data_date=trade_date,
        )
        unplanned_streak = 0 if plan or backfilled else unplanned_streak + 1
        complete = backfilled or bool(summary and plan_complete(summary))
        if complete or trade_date in awaiting_fill or (retry and retry.defer):
            resolution = await db.execute(
                update(MissingDeliveryAlert)
                .where(
                    MissingDeliveryAlert.dataset_key == dataset.dataset_key,
                    MissingDeliveryAlert.source == source,
                    MissingDeliveryAlert.execution_profile == profile,
                    MissingDeliveryAlert.schema_id == schema_id,
                    MissingDeliveryAlert.schema_version == schema_version,
                    MissingDeliveryAlert.expected_data_date == trade_date,
                    MissingDeliveryAlert.status == "open",
                )
                .values(status="resolved", resolved_at=evaluated_at)
                .returning(MissingDeliveryAlert.alert_id)
            )
            resolved += len(resolution.scalars().all())
            continue
        if summary and summary.gap_tolerated:
            # Gaps within the feed's accepted share (`gap_tolerance`) stay recorded on
            # the plan's members; an alert raised before they settled there closes
            # with the counts it was resolved at.
            tolerated = await db.execute(
                update(MissingDeliveryAlert)
                .where(
                    MissingDeliveryAlert.dataset_key == dataset.dataset_key,
                    MissingDeliveryAlert.source == source,
                    MissingDeliveryAlert.execution_profile == profile,
                    MissingDeliveryAlert.schema_id == schema_id,
                    MissingDeliveryAlert.schema_version == schema_version,
                    MissingDeliveryAlert.expected_data_date == trade_date,
                    MissingDeliveryAlert.status == "open",
                )
                .values(
                    status="resolved",
                    resolved_at=evaluated_at,
                    details={
                        "code": "WITHIN_GAP_TOLERANCE",
                        "execution_profile": profile,
                        "plan_id": str(plan.plan_id) if plan else None,
                        "expected": summary.expected,
                        "missing": summary.missing,
                        "blocked": summary.blocked,
                    },
                )
                .returning(MissingDeliveryAlert.alert_id)
            )
            resolved += len(tolerated.scalars().all())
            continue
        details: dict[str, Any] = {
            "code": "FULL_MARKET_INCOMPLETE",
            "execution_profile": profile,
            "plan_id": str(plan.plan_id) if plan else None,
            "expected": summary.expected if summary else None,
            "data": summary.data if summary else 0,
            "no_data": summary.no_data if summary else 0,
            "missing": summary.missing if summary else None,
            "blocked": summary.blocked if summary else None,
            "unavailable": summary.unavailable if summary else None,
            "deadline_at": deadline.isoformat(),
        }
        if retry:
            details["hk_t3"] = retry.model_dump(mode="json")
        if plan is None:
            calendar_wait = await _calendar_wait_details(
                db,
                dataset=dataset,
                source=source,
                trade_date=trade_date,
                deadline=deadline,
            )
            if calendar_wait is not None:
                details.update(calendar_wait)
            dated_wait = await _dated_universe_wait_details(
                db,
                dataset_key=dataset.dataset_key,
                source=source,
                trade_date=trade_date,
                deadline=deadline,
                evaluated_at=evaluated_at,
            )
            if dated_wait is not None:
                details.update(dated_wait)
        if long_gap_feed:
            threshold = get_settings().EOD_LONG_GAP_TRADING_DAYS
            long_gaps = [
                {"member_key": key, "consecutive_trading_days": count}
                for key, count in sorted(gap_streaks.items())
                if count >= threshold
            ]
            details.update(
                severity="error" if long_gaps or unplanned_streak >= threshold else "warning",
                long_gap_threshold=threshold,
                long_gap_members=long_gaps,
                consecutive_unplanned_days=unplanned_streak,
            )
        await db.execute(
            insert(MissingDeliveryAlert)
            .values(
                alert_id=uuid7(),
                dataset_key=dataset.dataset_key,
                source=source,
                execution_profile=profile,
                schema_id=schema_id,
                schema_version=schema_version,
                expected_data_date=trade_date,
                status="open",
                first_detected_at=evaluated_at,
                last_detected_at=evaluated_at,
                details=details,
            )
            .on_conflict_do_update(
                constraint="uq_missing_delivery_identity_date",
                set_={
                    "status": "open",
                    "resolved_at": None,
                    "last_detected_at": evaluated_at,
                    "details": details,
                },
            )
        )
        created += 1
    if hk_fmp:
        await hk_t3_status.clear_inactive(db, projected)
    return created, resolved


async def _historical_delivery_complete(
    db: AsyncSession,
    *,
    dataset: DatasetRegistry,
    source: str,
    schema_id: str,
    schema_version: int,
    data_date: date,
) -> bool:
    """Whether a completed delivery outside any daily plan covers this date.

    Uses the run test of ``resolve_missing_delivery_for_run`` for part-less runs,
    so a date that acceptance resolves also stays resolved in the scan.
    """
    expectation = parse_delivery_expectation(dataset.config)
    if expectation and expectation.delivery_mode.value == "sequenced_snapshot":
        return await _sequenced_snapshot_complete(
            db,
            dataset_key=dataset.dataset_key,
            source=source,
            schema_id=schema_id,
            schema_version=schema_version,
            data_date=data_date,
        )
    # Leading columns of idx_run_minute_sequence_group; one matching run ends it.
    return bool(
        await db.scalar(
            select(
                exists().where(
                    IngestionRun.dataset_key == dataset.dataset_key,
                    IngestionRun.source == source,
                    IngestionRun.schema_id == schema_id,
                    IngestionRun.schema_version == schema_version,
                    IngestionRun.batch_data_date == data_date,
                    IngestionRun.delivery_part_id.is_(None),
                    IngestionRun.is_rerun.is_(False),
                    IngestionRun.status == "completed",
                    IngestionRun.total_records == IngestionRun.success_records,
                    IngestionRun.failed_records == 0,
                )
            )
        )
    )


async def _close_open_feed_alerts(
    db: AsyncSession,
    *,
    dataset_key: str,
    source: str,
    profile: ExecutionProfile,
    resolved_at: datetime,
    resolution: dict[str, Any],
) -> int:
    """Resolve one feed/profile's open alerts, keeping their original details."""
    closed = await db.execute(
        update(MissingDeliveryAlert)
        .where(
            MissingDeliveryAlert.dataset_key == dataset_key,
            MissingDeliveryAlert.source == source,
            MissingDeliveryAlert.execution_profile == profile,
            MissingDeliveryAlert.status == "open",
        )
        .values(
            status="resolved",
            resolved_at=resolved_at,
            details=func.coalesce(MissingDeliveryAlert.details, cast({}, JSONB)).op("||")(
                cast({"resolution": resolution}, JSONB)
            ),
        )
        .returning(MissingDeliveryAlert.alert_id)
    )
    return len(closed.scalars().all())


def advance_gap_streaks(previous: dict[str, int], gaps: list[dict]) -> dict[str, int]:
    """A valid observation or authoritative no-data breaks a member's streak.

    A known unavailable member is not a gap the provider owes.
    """
    return {
        row["member_key"]: previous.get(row["member_key"], 0) + 1
        for row in gaps
        if row["status"] != "unavailable"
    }


async def _resolve_open_alerts_for_feed(
    db: AsyncSession,
    *,
    dataset_key: str,
    source: str,
    schema_id: str,
    schema_version: int,
    resolved_at: datetime,
    delivery_mode: str = "full_snapshot",
) -> int:
    if delivery_mode == "sequenced_snapshot":
        alerts = (
            await db.execute(
                select(
                    MissingDeliveryAlert.alert_id,
                    MissingDeliveryAlert.expected_data_date,
                ).where(
                    MissingDeliveryAlert.status == "open",
                    MissingDeliveryAlert.dataset_key == dataset_key,
                    MissingDeliveryAlert.source == source,
                    MissingDeliveryAlert.execution_profile == "full_market",
                    MissingDeliveryAlert.schema_id == schema_id,
                    MissingDeliveryAlert.schema_version == schema_version,
                )
            )
        ).all()
        resolved_alert_ids = []
        for alert_id, expected_data_date in alerts:
            if await _sequenced_snapshot_complete(
                db,
                dataset_key=dataset_key,
                source=source,
                schema_id=schema_id,
                schema_version=schema_version,
                data_date=expected_data_date,
            ):
                resolved_alert_ids.append(alert_id)
        if not resolved_alert_ids:
            return 0
        resolution = await db.execute(
            update(MissingDeliveryAlert)
            .where(MissingDeliveryAlert.alert_id.in_(resolved_alert_ids))
            .values(status="resolved", resolved_at=resolved_at)
            .returning(MissingDeliveryAlert.alert_id)
        )
        return len(resolution.scalars().all())
    else:
        delivered = exists(
            select(IngestionRun.run_id).where(
                IngestionRun.dataset_key == dataset_key,
                IngestionRun.source == source,
                IngestionRun.schema_id == schema_id,
                IngestionRun.schema_version == schema_version,
                delivery_run_coverage_condition(
                    delivery_mode,
                    MissingDeliveryAlert.expected_data_date,
                ),
                IngestionRun.is_rerun.is_(False),
                IngestionRun.delivery_part_id.is_(None),
                *_terminal_success_condition(),
            )
        )
    resolution = await db.execute(
        update(MissingDeliveryAlert)
        .where(
            MissingDeliveryAlert.status == "open",
            MissingDeliveryAlert.dataset_key == dataset_key,
            MissingDeliveryAlert.source == source,
            MissingDeliveryAlert.execution_profile == "full_market",
            MissingDeliveryAlert.schema_id == schema_id,
            MissingDeliveryAlert.schema_version == schema_version,
            delivered,
        )
        .values(status="resolved", resolved_at=resolved_at)
        .returning(MissingDeliveryAlert.alert_id)
    )
    return len(resolution.scalars().all())


async def resolve_missing_delivery_for_run(
    db: AsyncSession,
    *,
    run_id: UUID | None = None,
    dataset_key: str,
    source: str,
    schema_id: str,
    schema_version: int,
    data_date: date,
    resolved_at: datetime | None = None,
    delivery_mode: str | None = None,
    summary_current: bool = False,
) -> int:
    """Resolve the exact alert inside the accepting ingress transaction.

    ``summary_current`` means the caller refreshed the run's plan summary in
    this transaction, so completeness reads the stored counts instead of
    classifying the run's part a second time.
    """
    run = await db.get(IngestionRun, run_id) if run_id is not None else None
    if (
        run is None
        or run.is_rerun
        or run.status != "completed"
        or run.dataset_key != dataset_key
        or run.source != source
        or run.schema_id != schema_id
        or run.schema_version != schema_version
        or run.batch_data_date != data_date
        or run.total_records != run.success_records
        or run.failed_records != 0
    ):
        return 0
    profile = "full_market"
    if run.delivery_part_id is not None:
        part = await db.get(DailyDeliveryPart, run.delivery_part_id)
        plan = await db.get(DailyDeliveryPlan, part.plan_id) if part else None
        if plan is None:
            return 0
        profile = plan.execution_profile
        # Only this run's part changed; the stored summary covers the others.
        complete = (
            await stored_plan_complete(db, plan.plan_id)
            if summary_current
            else await plan_complete_with_part(db, plan, run.delivery_part_id)
        )
        if not complete:
            return 0
    if delivery_mode is None:
        dataset = await db.get(DatasetRegistry, dataset_key)
        expectation = parse_delivery_expectation(dataset.config if dataset else None)
        delivery_mode = expectation.delivery_mode.value if expectation else "full_snapshot"

    if (
        run.delivery_part_id is None
        and delivery_mode == "sequenced_snapshot"
        and not await _sequenced_snapshot_complete(
            db,
            dataset_key=dataset_key,
            source=source,
            schema_id=schema_id,
            schema_version=schema_version,
            data_date=data_date,
        )
    ):
        return 0

    resolution = await db.execute(
        update(MissingDeliveryAlert)
        .where(
            MissingDeliveryAlert.status == "open",
            MissingDeliveryAlert.dataset_key == dataset_key,
            MissingDeliveryAlert.source == source,
            MissingDeliveryAlert.execution_profile == profile,
            MissingDeliveryAlert.schema_id == schema_id,
            MissingDeliveryAlert.schema_version == schema_version,
            MissingDeliveryAlert.expected_data_date == data_date,
        )
        .values(status="resolved", resolved_at=resolved_at or utc_now())
        .returning(MissingDeliveryAlert.alert_id)
    )
    return len(resolution.scalars().all())


async def settle_run_summaries(db: AsyncSession, run: IngestionRun) -> None:
    """Publish a terminal run's plan summary, then resolve its alert from it.

    The refresh classifies the run's part under the plan lock; the alert check
    reuses the counts it stored, so a run classifies its part once.
    """
    await refresh_summaries_for_run(db, run)
    if run.status == "completed" and run.source and run.schema_id and run.schema_version:
        await resolve_missing_delivery_for_run(
            db,
            run_id=run.run_id,
            dataset_key=run.dataset_key,
            source=run.source,
            schema_id=run.schema_id,
            schema_version=run.schema_version,
            data_date=run.batch_data_date or run.created_at.date(),
            delivery_mode=run.delivery_mode,
            summary_current=True,
        )


async def list_missing_delivery_alerts(
    db: AsyncSession,
    *,
    status: str | None,
    dataset_key: str | None,
    source: str | None,
    page: int,
    page_size: int,
    profile: ExecutionProfile | None = None,
) -> tuple[list[MissingDeliveryAlert], int]:
    conditions = []
    if profile is not None:
        conditions.append(MissingDeliveryAlert.execution_profile == profile)
    if status:
        conditions.append(MissingDeliveryAlert.status == status)
    if dataset_key:
        conditions.append(MissingDeliveryAlert.dataset_key == dataset_key)
    if source:
        conditions.append(MissingDeliveryAlert.source == source.strip().lower())
    statement = select(MissingDeliveryAlert).where(*conditions)
    count_statement = select(func.count()).select_from(MissingDeliveryAlert).where(*conditions)
    total = int((await db.scalar(count_statement)) or 0)
    rows = list(
        (
            await db.execute(
                statement.order_by(
                    MissingDeliveryAlert.first_detected_at.desc(),
                    MissingDeliveryAlert.alert_id.desc(),
                )
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        )
        .scalars()
        .all()
    )
    return rows, total
