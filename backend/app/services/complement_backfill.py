"""Queue the complement feed's backfill of a primary feed's closed dates (#852).

A primary date's gaps are known only once its daily plan passed its completion
deadline: until then its members are still being retried. The primary feed's next
plan is created after that deadline (Twelve Data: 17:00 New York time, the previous
date closed at 05:00), so creating a plan queues the complement's backfill of the
feed's recent closed dates, as ``previous_day_refetch`` does for FMP indices (#680).

Each date has one fixed request key, so a date already queued is skipped without
classifying it again; a catch-up of several plans after a stop still reaches every
closed date within the lookback. The request selects the date's gaps; a date the
primary feed completed holds no member and is skipped.
"""

from __future__ import annotations

import logging
from datetime import date

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.registry import DailyDeliveryPlan, HistoricalBackfillRequest
from app.services.complement_feeds import complement_of
from app.utils import utc_now

logger = logging.getLogger(__name__)

CREATED_BY = "system:complement-backfill"
# The primary feed's latest closed plans a new plan looks back over.
LOOKBACK_PLANS = 7


def request_key(dataset_key: str, trade_date) -> str:
    """The complement dataset's one request for a date."""
    return f"complement:{dataset_key}:{trade_date.isoformat()}"


async def schedule_complement_backfills(
    db: AsyncSession, *, provider: str, dataset_key: str, profile: str, trade_date: date
) -> list[HistoricalBackfillRequest]:
    """Queue the complement's backfill of each recent closed date; never fails the plan.

    Runs after the new plan of ``trade_date`` is committed, each date in its own
    transaction. The caller passes the plan's identity: a rollback expires its rows.
    """
    complement = complement_of(provider, dataset_key)
    if complement is None or profile != "full_market":
        return []
    complement_provider, complement_dataset = complement
    from app.services.historical_backfill import HistoricalBackfillError, create_request

    try:
        closed = list(
            await db.scalars(
                select(DailyDeliveryPlan.trade_date)
                .where(
                    DailyDeliveryPlan.provider == provider,
                    DailyDeliveryPlan.dataset_key == dataset_key,
                    DailyDeliveryPlan.execution_profile == profile,
                    DailyDeliveryPlan.trade_date < trade_date,
                    DailyDeliveryPlan.deadline_at <= utc_now(),
                )
                .order_by(DailyDeliveryPlan.trade_date.desc())
                .limit(LOOKBACK_PLANS)
            )
        )
        keys = {request_key(complement_dataset, day): day for day in closed}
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
            "complement_backfill=failed dataset=%s trade_date=%s reason=%s",
            dataset_key,
            trade_date.isoformat(),
            type(exc).__name__,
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
