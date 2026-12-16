"""Queue the complement feed's backfill of a primary feed's due dates (#852).

The primary feed retries a member until its last no-data round, which starts
``FULL_WORK_NO_DATA_FINAL_ROUND_LEAD_SECONDS`` (30 minutes) before the plan's
completion deadline; Twelve Data's ended within 12 minutes on every production date
of 2026-12. The complement follows that round, its pair's ``lead`` before the
deadline, so the gaps it fills are settled before the deadline makes the date overdue
and alarms. The delivery monitor's loop queues due dates every minute while the
primary scheduler runs; creating a primary plan also queues them, so a catch-up after
a stop reaches every due date within the lookback.

Each date has one fixed request key, so a date already queued is skipped without
classifying it again. The request selects the date's gaps when it is created; which
row stands when the primary still delivers a member afterwards is the datasets' source
precedence, and a date the primary feed completed holds no member and is skipped.
"""

from __future__ import annotations

import logging
from datetime import date, datetime

from sqlalchemy import select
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


def request_key(dataset_key: str, trade_date) -> str:
    """The complement dataset's one request for a date."""
    return f"complement:{dataset_key}:{trade_date.isoformat()}"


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

    A date is due the pair's ``lead`` before its plan's deadline. A new plan passes its
    own date as ``before``: a plan created past its deadline has not been fetched yet.
    Each date runs in its own transaction; a caller that holds ORM rows passes plain
    values, since a rollback expires them.
    """
    complement = complement_of(provider, dataset_key)
    if complement is None or profile != "full_market":
        return []
    complement_provider, complement_dataset = complement.feed
    from app.services.historical_backfill import HistoricalBackfillError, create_request

    due_by = (now or utc_now()) + complement.lead
    try:
        due = list(
            await db.scalars(
                select(DailyDeliveryPlan.trade_date)
                .where(
                    DailyDeliveryPlan.provider == provider,
                    DailyDeliveryPlan.dataset_key == dataset_key,
                    DailyDeliveryPlan.execution_profile == profile,
                    DailyDeliveryPlan.deadline_at <= due_by,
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
