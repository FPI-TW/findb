"""Re-acquire a feed's trade date once its provider's values have settled.

A provider can publish a date within minutes of the close and keep revising it for
hours. FMP's whole-market US equity file is one: on 2026-12-11, 87.7% of listings
held their final open, high, low and close 1.5 hours after the close, and 97.6% after
3 hours (#926). A daily plan fetches each member once, so a feed that fetches early
also needs one later pass (#932).

Creating the daily plan therefore queues an ordinary historical backfill of the same
date for every member, held until the feed's delay after the session's close. The
historical consumer acquires it like any backfill: the newer fetch replaces each row
and adds the members the early file lacked. Nothing fetches the date again afterwards.

A plan created after that moment is a catch-up whose own fetch already reads settled
values, so it queues nothing.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.registry import HistoricalBackfillRequest
from app.services.effective_calendar import effective_days
from app.services.feed_schedule import regular_close_at
from app.services.provider_metadata import catalog_feed
from app.utils import utc_now

logger = logging.getLogger(__name__)

# (provider, dataset_key) of feeds whose trade date is acquired again, and how long
# after the session's close. FMP's US equities are first fetched 1.5 hours after it.
OVERWRITE_FEEDS: dict[tuple[str, str], timedelta] = {
    ("fmp", "us_equity_fmp_eod"): timedelta(hours=4),
}
CREATED_BY = "system:same-day-overwrite"


def request_key(dataset_key: str, trade_date: date) -> str:
    return f"same-day-overwrite:{dataset_key}:{trade_date.isoformat()}"


async def schedule_same_day_overwrite(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    profile: str,
    trade_date: date,
    now: datetime | None = None,
) -> HistoricalBackfillRequest | None:
    """Queue the plan's own date for a full refetch; never fails the daily plan.

    Runs after the plan is committed, in its own transaction, and takes plain values:
    a rollback expires the plan. The request key is fixed per date, so a repeated call
    returns the existing request.
    """
    delay = OVERWRITE_FEEDS.get((provider, dataset_key))
    feed = catalog_feed(provider, dataset_key)
    if delay is None or feed is None or profile != "full_market":
        return None
    from app.services.historical_backfill import HistoricalBackfillError, create_request

    try:
        [day] = await effective_days(db, feed.calendar_market, trade_date, trade_date)
        settled_at = regular_close_at(trade_date, day) + delay
        if (now or utc_now()) >= settled_at:
            return None
        request, duplicate = await create_request(
            db,
            provider=provider,
            dataset_key=dataset_key,
            start_date=trade_date,
            end_date=trade_date,
            request_key=request_key(dataset_key, trade_date),
            created_by=CREATED_BY,
            # The pass replaces the early values, so it fetches every member rather
            # than the date's gaps (#827).
            member_scope="all",
            not_before=settled_at,
        )
        request_id = request.request_id
        await db.commit()
    except (HistoricalBackfillError, SQLAlchemyError) as exc:
        await db.rollback()
        # Only bounded identifiers: the day's own delivery is unaffected.
        logger.warning(
            "same_day_overwrite=failed dataset=%s trade_date=%s reason=%s",
            dataset_key,
            trade_date.isoformat(),
            type(exc).__name__,
        )
        return None
    if not duplicate:
        logger.info(
            "same_day_overwrite=queued dataset=%s trade_date=%s request=%s not_before=%s",
            dataset_key,
            trade_date.isoformat(),
            request_id,
            settled_at.isoformat(),
        )
    return request
