"""A member that left the market after its plan froze is unavailable, not a gap."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models.registry import DailyDeliveryMember
from app.services.full_market import DELISTED_REASON, classify_plan, plan_complete, reconcile_plan
from tests.test_member_historical import FIRST, SECOND, _eod_row, _plan, setup


async def _states(db, plan) -> dict[str, tuple[str, str | None]]:
    return {
        item.member.member_key: (item.state, item.reason) for item in await classify_plan(db, plan)
    }


async def _frozen(db, monkeypatch):
    """FIRST's plan: one member blocked, one with a no-data result."""
    _, body, release = await setup(db, monkeypatch, "twelve_data")
    gone, stays = body.members[0], body.members[1]
    plan = await _plan(db, "twelve_data", release.release_id, FIRST, [gone, stays])
    for member in await db.scalars(
        select(DailyDeliveryMember).where(DailyDeliveryMember.plan_id == plan.plan_id)
    ):
        if member.member_key == gone.symbol:
            member.outcome, member.outcome_reason = "blocked", "source_error"
        else:
            member.outcome, member.outcome_reason = "no_data", "no_trade"
    await db.commit()
    return plan, release, gone, stays


@pytest.mark.asyncio
async def test_a_member_the_next_universe_dropped_and_no_source_traded_is_delisted(
    test_session, monkeypatch
):
    plan, release, gone, stays = await _frozen(test_session, monkeypatch)
    # Without a later plan nothing says the listing is gone.
    assert (await _states(test_session, plan))[gone.symbol] == ("blocked", "source_error")

    await _plan(test_session, "twelve_data", release.release_id, SECOND, [stays])
    assert (await _states(test_session, plan))[gone.symbol] == ("unavailable", DELISTED_REASON)
    assert plan_complete(await reconcile_plan(test_session, plan, gap_limit=None))


@pytest.mark.asyncio
async def test_a_later_row_from_any_source_keeps_the_member_a_gap(test_session, monkeypatch):
    plan, release, gone, stays = await _frozen(test_session, monkeypatch)
    await _plan(test_session, "twelve_data", release.release_id, SECOND, [stays])
    await _eod_row(test_session, "twelve_data", gone.symbol, SECOND + timedelta(days=3), "fmp")
    await test_session.commit()

    assert (await _states(test_session, plan))[gone.symbol] == ("blocked", "source_error")


@pytest.mark.asyncio
async def test_a_member_the_latest_plan_still_holds_stays_a_gap(test_session, monkeypatch):
    plan, release, gone, stays = await _frozen(test_session, monkeypatch)
    # An intermediate plan without the member does not decide; the latest one does.
    await _plan(test_session, "twelve_data", release.release_id, SECOND, [stays])
    await _plan(
        test_session, "twelve_data", release.release_id, SECOND + timedelta(days=3), [gone, stays]
    )

    assert (await _states(test_session, plan))[gone.symbol] == ("blocked", "source_error")
