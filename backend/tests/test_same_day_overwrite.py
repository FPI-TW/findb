"""A feed that fetches before its provider settles queues one later pass over the same date."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.models.provider_work import ProviderWork, ProviderWorkAttempt
from app.models.registry import HistoricalBackfillRequest
from app.services import historical_backfill, same_day_overwrite
from tests.test_full_market import DAY, _activated_plan
from tests.test_previous_day_refetch import NEXT, _created, _next_plan, _today

FEED = ("fmp", "us_index_eod")
NEW_YORK = ZoneInfo("America/New_York")
DELAY = timedelta(hours=4)
# The feed's daily starts at 17:00 New York; the close is 16:00.
PLANNED = datetime(NEXT.year, NEXT.month, NEXT.day, 17, 30, tzinfo=NEW_YORK)
SETTLED = datetime(NEXT.year, NEXT.month, NEXT.day, 20, tzinfo=NEW_YORK)


def _listed(monkeypatch, now=PLANNED) -> None:
    monkeypatch.setattr(same_day_overwrite, "OVERWRITE_FEEDS", {FEED: DELAY})
    monkeypatch.setattr(same_day_overwrite, "utc_now", lambda: now)
    _today(monkeypatch)


async def _overwrites(db) -> list[HistoricalBackfillRequest]:
    return list(
        await db.scalars(
            select(HistoricalBackfillRequest).where(
                HistoricalBackfillRequest.created_by == same_day_overwrite.CREATED_BY
            )
        )
    )


async def _first_plan(db):
    """The feed's first day, planned days later: old enough that nothing refetches it."""
    _, body, first = await _activated_plan(db, FEED[1], open_dates=[DAY, NEXT])
    await _created(db, first.plan_id, 24 * 3)
    return body


def test_us_equities_are_acquired_again_four_hours_after_the_close():
    """FMP's first fetch is 1.5 hours after the close, before its values settle (#932)."""
    from app.services.provider_metadata import acquisition_feed

    assert same_day_overwrite.OVERWRITE_FEEDS == {("fmp", "us_equity_fmp_eod"): DELAY}
    feed = acquisition_feed("fmp", "us_equity_fmp_eod")
    # The later pass is an ordinary backfill of the feed, one request for the date.
    assert feed.capabilities.historical == "executable"
    assert (feed.historical_cohort, feed.historical_requests_per_date) == ("dated_release", 1)
    assert feed.schedule.local_time == "17:30"


async def test_a_new_plan_queues_its_own_date_for_every_member_after_the_delay(
    test_session, monkeypatch
):
    body = await _first_plan(test_session)
    _listed(monkeypatch)

    await _next_plan(test_session, FEED[1], body)

    [request] = await _overwrites(test_session)
    assert (request.provider, request.dataset_key) == FEED
    assert (request.start_date, request.end_date) == (NEXT, NEXT)
    assert request.request_key == f"same-day-overwrite:{FEED[1]}:{NEXT.isoformat()}"
    # The pass replaces stored values, so it never narrows to the date's gaps.
    assert "selection" not in request.universe_snapshot
    await test_session.refresh(request, ["items"])
    [item] = request.items
    assert (item.trade_date, item.status) == (NEXT, "pending")
    # The date's work waits until four hours after the close, not the feed's own start.
    not_before = await test_session.scalar(
        select(ProviderWorkAttempt.not_before)
        .join(ProviderWork, ProviderWork.work_id == ProviderWorkAttempt.work_id)
        .where(ProviderWork.stable_key == f"historical:{item.item_id}")
    )
    assert not_before == SETTLED

    # The key is fixed per date: queuing again returns the same request.
    again = await same_day_overwrite.schedule_same_day_overwrite(
        test_session,
        provider=FEED[0],
        dataset_key=FEED[1],
        profile="full_market",
        trade_date=NEXT,
    )
    assert again is not None and again.request_id == request.request_id
    assert len(await _overwrites(test_session)) == 1


async def test_a_catch_up_plan_and_an_unlisted_feed_queue_nothing(test_session, monkeypatch):
    body = await _first_plan(test_session)
    # A feed that is not listed queues nothing.
    monkeypatch.setattr(same_day_overwrite, "utc_now", lambda: PLANNED)
    _today(monkeypatch)
    identity = {
        "provider": FEED[0],
        "dataset_key": FEED[1],
        "profile": "full_market",
        "trade_date": NEXT,
    }
    assert await same_day_overwrite.schedule_same_day_overwrite(test_session, **identity) is None

    # A plan created once the values have settled already fetches them.
    _listed(monkeypatch, now=SETTLED)
    await _next_plan(test_session, FEED[1], body)
    assert await _overwrites(test_session) == []
    # Neither another profile nor another feed.
    _listed(monkeypatch)
    for other in ({"profile": "pilot"}, {"provider": "fmp", "dataset_key": "hk_index_eod"}):
        assert (
            await same_day_overwrite.schedule_same_day_overwrite(
                test_session, **{**identity, **other}
            )
            is None
        )
    assert await _overwrites(test_session) == []


async def test_a_refused_overwrite_never_fails_the_daily_plan(test_session, monkeypatch, caplog):
    body = await _first_plan(test_session)
    _listed(monkeypatch)

    async def refused(*_args, **_kwargs):
        raise historical_backfill.HistoricalBackfillError("outside the backfill window")

    monkeypatch.setattr(historical_backfill, "create_request", refused)
    plan = await _next_plan(test_session, FEED[1], body)

    assert plan.trade_date == NEXT
    assert await _overwrites(test_session) == []
    assert f"same_day_overwrite=failed dataset={FEED[1]}" in caplog.text
    assert "outside the backfill window" not in caplog.text


async def test_a_hold_needs_a_timezone_and_a_date_request(test_session):
    for refused in (
        {"not_before": datetime(2026, 7, 22, 20)},
        {"not_before": SETTLED, "granularity": "month"},
    ):
        with pytest.raises(historical_backfill.HistoricalBackfillError, match="not_before"):
            await historical_backfill.create_request(
                test_session,
                provider=FEED[0],
                dataset_key=FEED[1],
                start_date=NEXT,
                end_date=NEXT,
                request_key="held",
                created_by="owner",
                **refused,
            )
