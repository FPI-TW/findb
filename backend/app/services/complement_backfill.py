"""Queue the complement feed's backfill of a primary feed's due dates (#852).

Twelve Data fills FMP gaps at 18:00 Taipei on the next calendar day. The monitor
queues due dates while the primary scheduler runs. Creating a plan catches up
earlier dates within the same lookback after a stop.

Each date has one fixed request key, so a date already queued is skipped without
classifying it again. The request selects the date's gaps when it is created; which
row stands when the primary still delivers a member afterwards is the datasets' source
precedence, and a date the primary feed completed holds no member and is skipped.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, timezone
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import Select, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.execution_profiles import scheduler_key
from app.models.registry import DailyDeliveryPlan, HistoricalBackfillRequest, SchedulerControl
from app.services.complement_feeds import COMPLEMENT_FEEDS, complement_of
from app.services.provider_metadata import acquisition_feed
from app.utils import utc_now

logger = logging.getLogger(__name__)

CREATED_BY = "system:complement-backfill"
# The primary feed's latest due plans each round looks back over.
LOOKBACK_PLANS = 7
_TAIPEI = ZoneInfo("Asia/Taipei")
_FILL_TIME = time(18)
FMP_PRIMARY = ("fmp", "us_equity_fmp_eod")


def _key_prefix(dataset_key: str) -> str:
    return f"complement:{dataset_key}:"


def request_key(dataset_key: str, trade_date: date) -> str:
    """The complement dataset's one request for a date."""
    return _key_prefix(dataset_key) + trade_date.isoformat()


def complement_at(day: date) -> datetime:
    """Earliest Twelve Data enqueue time for a US trading date, in UTC."""
    return datetime.combine(day + timedelta(days=1), _FILL_TIME, _TAIPEI).astimezone(timezone.utc)


def _due_through(now: datetime) -> date:
    local = now.astimezone(_TAIPEI)
    return local.date() - timedelta(days=1 if local.time() >= _FILL_TIME else 2)


def pending_complement_plans(now: datetime) -> Select[tuple[UUID]]:
    """Plan IDs waiting for the scheduled fill or its settlement, for bulk projections.

    An unqueued date outside the dispatcher's catch-up range cannot be filled
    automatically. Never suppress its alert. An active request can still settle.
    """
    plan = DailyDeliveryPlan
    request = HistoricalBackfillRequest
    primary = (
        plan.provider == FMP_PRIMARY[0],
        plan.dataset_key == FMP_PRIMARY[1],
        plan.execution_profile == "full_market",
    )
    through = _due_through(now)
    catch_up = (
        select(plan.trade_date)
        .where(*primary, plan.trade_date <= through)
        .order_by(plan.trade_date.desc())
        .limit(LOOKBACK_PLANS)
        .correlate(None)
    )
    key = _key_prefix(COMPLEMENT_FEEDS[FMP_PRIMARY].dataset_key) + func.to_char(
        plan.trade_date, "YYYY-MM-DD"
    )
    return (
        select(plan.plan_id)
        .outerjoin(request, request.request_key == key)
        .where(
            *primary,
            plan.deadline_at <= now,
            request.status.in_(("queued", "running"))
            | (
                request.request_id.is_(None)
                & ((plan.trade_date > through) | plan.trade_date.in_(catch_up))
            ),
        )
        .correlate(None)
    )


async def schedule_due_complement_backfills(
    db: AsyncSession, *, now: datetime | None = None
) -> list[HistoricalBackfillRequest]:
    """Queue every running primary feed's due complement dates; never raises a DB error.

    A stopped primary plans nothing, so its dates wait for the plan that restarts it.
    A feed the catalog no longer acquires plans nothing either: its dates were queued
    while it did.
    """
    requests: list[HistoricalBackfillRequest] = []
    for provider, dataset_key in sorted(COMPLEMENT_FEEDS):
        if acquisition_feed(provider, dataset_key) is None:
            continue
        try:
            control = await db.get(SchedulerControl, scheduler_key(provider))
            running = (
                control is not None
                and control.retired_at is None
                and control.desired_state == "running"
            )
        except SQLAlchemyError as exc:
            await db.rollback()
            logger.warning(
                "complement_backfill=failed dataset=%s reason=%s", dataset_key, type(exc).__name__
            )
            continue
        if running:
            requests += await schedule_complement_backfills(
                db, provider=provider, dataset_key=dataset_key, profile="full_market", now=now
            )
    return requests


async def schedule_complement_backfills(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    profile: str,
    now: datetime | None = None,
    before: date | None = None,
) -> list[HistoricalBackfillRequest]:
    """Queue the complement's backfill of each recent due date; never fails the caller.

    A new plan passes its own date as ``before`` because even a late plan has not fetched yet.
    Each date runs in its own transaction; a caller that holds ORM rows passes plain
    values, since a rollback expires them.
    """
    complement = complement_of(provider, dataset_key)
    if complement is None or profile != "full_market":
        return []
    complement_provider, complement_dataset = complement.feed
    from app.services.historical_backfill import HistoricalBackfillError, create_request

    evaluated_at = now or utc_now()
    due_condition = (
        DailyDeliveryPlan.trade_date <= _due_through(evaluated_at)
        if complement.lead is None
        else DailyDeliveryPlan.deadline_at <= evaluated_at + complement.lead
    )
    try:
        due = list(
            await db.scalars(
                select(DailyDeliveryPlan.trade_date)
                .where(
                    DailyDeliveryPlan.provider == provider,
                    DailyDeliveryPlan.dataset_key == dataset_key,
                    DailyDeliveryPlan.execution_profile == profile,
                    due_condition,
                    *([DailyDeliveryPlan.trade_date < before] if before else []),
                )
                .order_by(DailyDeliveryPlan.trade_date.desc())
                .limit(LOOKBACK_PLANS)
            )
        )
        keys = {request_key(complement_dataset, day): day for day in due}
        queued = set(
            await db.scalars(
                select(HistoricalBackfillRequest.request_key).where(
                    HistoricalBackfillRequest.request_key.in_(sorted(keys))
                )
            )
        )
    except SQLAlchemyError as exc:
        await db.rollback()
        logger.warning(
            "complement_backfill=failed dataset=%s reason=%s", dataset_key, type(exc).__name__
        )
        return []
    requests: list[HistoricalBackfillRequest] = []
    for key, day in sorted(keys.items(), key=lambda entry: entry[1]):
        if key in queued:
            continue
        try:
            request, _ = await create_request(
                db,
                provider=complement_provider,
                dataset_key=complement_dataset,
                start_date=day,
                end_date=day,
                request_key=key,
                created_by=CREATED_BY,
                member_scope="gaps",
            )
            request_id = request.request_id
            await db.commit()
        except (HistoricalBackfillError, SQLAlchemyError) as exc:
            await db.rollback()
            # Only bounded identifiers: the day's own delivery is unaffected.
            logger.warning(
                "complement_backfill=failed dataset=%s trade_date=%s reason=%s",
                complement_dataset,
                day.isoformat(),
                type(exc).__name__,
            )
            continue
        logger.info(
            "complement_backfill=queued dataset=%s trade_date=%s request=%s",
            complement_dataset,
            day.isoformat(),
            request_id,
        )
        requests.append(request)
    return requests
