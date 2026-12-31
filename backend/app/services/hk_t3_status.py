"""Member-level HK retry visibility. Only the monitor persists the aggregate."""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta
from typing import cast
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.registry import (
    DailyDeliveryPlan,
    DailyDeliveryPlanSummary,
    HistoricalBackfillRequest,
    UniverseMember,
)
from app.schemas.admin import HKT3Phase, HKT3Status
from app.schemas.full_market import DeliverySummaryResponse
from app.services import hk_t3
from app.services.effective_calendar import effective_days
from app.services.official_halts import HK_FMP

logger = logging.getLogger(__name__)
WAITING = {"scheduled", "reports_pending", "awaiting_dispatch", "queued", "running"}


def stored_status(raw: dict | None, *, gaps: int, now: datetime) -> HKT3Status | None:
    """Never defer a stale summary, a changed gap count or an expired window."""
    settings = get_settings()
    if not raw or settings.HK_T3_ALERT_MODE == "off":
        return None
    try:
        status = HKT3Status.model_validate(raw)
    except ValidationError:
        return None
    age = now - status.evaluated_at
    if (
        status.active != (settings.HK_T3_ALERT_MODE == "active")
        or status.pending_t3_count + status.actionable_gap_count != gaps
        or not timedelta(0) <= age <= timedelta(seconds=3 * settings.DELIVERY_MONITOR_SECONDS)
        or now >= status.expires_at
        or (status.phase == "scheduled" and now >= status.retry_at)
    ):
        return None
    return status


async def open_windows(db: AsyncSession, now: datetime) -> dict[date, list[date]]:
    """Read the published calendar once per scan, including the next open-day cutoff."""
    if get_settings().HK_T3_ALERT_MODE == "off" or not await hk_t3.enabled(db):
        return {}
    today = now.astimezone(hk_t3.HK).date()
    span = timedelta(days=28)
    calendar = await effective_days(db, "HK", today - span, today + span)
    windows: dict[date, list[date]] = {}
    sessions: list[date] = []
    for row in calendar:
        if row["calendar_source"] != "published":
            sessions.clear()
        elif row["is_open"]:
            sessions.append(date.fromisoformat(row["trade_date"]))
            if len(sessions) >= 5 and sessions[-5] <= today < sessions[-1]:
                windows[sessions[-5]] = sessions[-5:]
    return windows


async def assess(
    db: AsyncSession,
    plan: DailyDeliveryPlan,
    summary: DeliverySummaryResponse,
    now: datetime,
    *,
    windows: dict[date, list[date]] | None = None,
) -> HKT3Status | None:
    """Annotate a fully reconciled, unpaged summary without writing any evidence."""
    if (
        plan.dataset_key != HK_FMP
        or plan.provider != "fmp"
        or get_settings().HK_T3_ALERT_MODE == "off"
        or now < plan.deadline_at
        or summary.blocked == 0
    ):
        return None
    today = now.astimezone(hk_t3.HK).date()
    if not 0 <= (today - plan.trade_date).days <= 28:
        return None
    if windows is None:
        windows = await open_windows(db, now)
    days = windows.get(plan.trade_date)
    if not days:
        return None
    due = datetime.combine(days[3], hk_t3.RETRY_AT, hk_t3.HK)
    expires = datetime.combine(days[4], time.min, hk_t3.HK)
    candidates = {
        g["member_key"]
        for g in summary.gaps
        if g["status"] == "blocked" and g["reason"] == "no_source_row"
    }
    if not candidates:
        return None
    from app.services.historical_backfill import current_release

    release = await current_release(db, provider="fmp", dataset_key=HK_FMP, today=today)
    if release is None:
        return None
    members = (
        await db.execute(
            select(
                UniverseMember.member_key,
                UniverseMember.provider_symbol,
                UniverseMember.mapping_status,
                UniverseMember.currency,
            ).where(
                UniverseMember.release_id == release.release_id,
                UniverseMember.member_key.in_(sorted(candidates)),
            )
        )
    ).mappings()
    reasons, _ = await hk_t3.candidate_reasons(
        db, [day for day in days[:4] if day <= today], [dict(m) for m in members]
    )
    request = HistoricalBackfillRequest
    result = (
        await db.execute(
            select(
                request.status,
                request.universe_snapshot["dates"][plan.trade_date.isoformat()]["selected"],
            ).where(
                request.request_key == hk_t3.request_key(plan.trade_date),
                request.created_by == hk_t3.CREATED_BY,
                request.provider == "fmp",
                request.dataset_key == HK_FMP,
            )
        )
    ).one_or_none()
    request_status, selected_keys = result if result else (None, [])
    selected = set(selected_keys or [])
    pending = 0
    phase = "settled"
    for gap in summary.gaps:
        if gap["status"] == "unavailable":
            continue
        key = gap["member_key"]
        reason = reasons.get(key, "ineligible") if key in candidates else "ineligible"
        if reason in {"eligible", "reports_pending"}:
            if request_status:
                if key not in selected:
                    reason = "not_selected"
                elif request_status in {"queued", "running"}:
                    reason = request_status
                else:
                    reason = "retry_finished"
            elif now < due:
                reason = "scheduled"
            elif reason == "eligible":
                reason = "awaiting_dispatch"
        gap["t3_reason"] = reason
        gap["t3_pending"] = reason in WAITING
        if gap["t3_pending"]:
            pending += 1
            phase = reason
    return HKT3Status(
        active=get_settings().HK_T3_ALERT_MODE == "active",
        pending_t3_count=pending,
        actionable_gap_count=summary.missing + summary.blocked - pending,
        phase=cast(HKT3Phase, phase),
        retry_at=due,
        expires_at=expires,
        evaluated_at=now,
        request_status=request_status,
    )


async def clear_inactive(db: AsyncSession, keep: set[UUID]) -> None:
    """Drop old HK projections after a control stop, calendar change or settlement."""
    table = DailyDeliveryPlanSummary
    await db.execute(
        update(table)
        .where(
            table.hk_t3.is_not(None),
            table.plan_id.not_in(keep),
            table.plan_id.in_(
                select(DailyDeliveryPlan.plan_id).where(
                    DailyDeliveryPlan.provider == "fmp",
                    DailyDeliveryPlan.dataset_key == HK_FMP,
                    DailyDeliveryPlan.execution_profile == "full_market",
                )
            ),
        )
        .values(hk_t3=None)
        .execution_options(synchronize_session=False)
    )


async def project(
    db: AsyncSession,
    plan: DailyDeliveryPlan,
    summary: DeliverySummaryResponse,
    now: datetime,
    *,
    windows: dict[date, list[date]] | None = None,
) -> HKT3Status | None:
    status = await assess(db, plan, summary, now, windows=windows)
    if not status:
        return None
    table = DailyDeliveryPlanSummary
    if status.phase == "awaiting_dispatch":
        previous = await db.scalar(select(table.hk_t3).where(table.plan_id == plan.plan_id))
        prior = stored_status(previous, gaps=summary.blocked + summary.missing, now=now)
        status.dispatch_wait_scans = 1 + (prior.dispatch_wait_scans if prior else 0)
        if status.dispatch_wait_scans == 5:
            logger.warning(
                "HK T+3 dispatch delayed: trade_date=%s pending=%s",
                plan.trade_date,
                status.pending_t3_count,
            )
    saved = await db.scalar(
        update(table)
        .where(
            table.plan_id == plan.plan_id,
            table.missing_count == summary.missing,
            table.blocked_count == summary.blocked,
        )
        .values(hk_t3=status.model_dump(mode="json"))
        .returning(table.plan_id)
    )
    # Counts changed under us: keep the normal alert until the next scan.
    if saved is None:
        for gap in summary.gaps:
            gap.pop("t3_pending", None)
            gap.pop("t3_reason", None)
        return None
    return status
