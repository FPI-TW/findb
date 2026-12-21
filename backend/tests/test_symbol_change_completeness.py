"""A member whose row is under the symbol it changed to has its data (#919)."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models.canonical import Instrument
from app.models.registry import DailyDeliveryMember
from app.services import historical_backfill
from app.services.delivery_plan_summary import stored_plan_complete
from app.services.full_market import (
    DELISTED_REASON,
    SYMBOL_CHANGED_REASON,
    classify_plan,
    plan_complete,
    reconcile_plan,
)
from app.services.symbol_changes import (
    create_symbol_change,
    refresh_affected_plans,
    retire_symbol_change,
    symbols_on,
)
from app.utils import uuid7
from tests.test_member_historical import FIRST, SECOND, _eod_row, _plan, setup

NEW = "NEWCO"
LATER = "LATERCO"


async def _states(db, plan) -> dict[str, tuple[str, str | None]]:
    return {
        item.member.member_key: (item.state, item.reason) for item in await classify_plan(db, plan)
    }


async def _instrument(db, symbol: str) -> None:
    db.add(
        Instrument(
            instrument_id=uuid7(),
            asset_class="equity",
            market="US",
            symbol=symbol,
            status="active",
        )
    )
    await db.flush()


async def _frozen(db, monkeypatch):
    """FIRST's plan: ``old`` blocked, ``stays`` proven no-data; ``old`` is an instrument."""
    _, body, release = await setup(db, monkeypatch, "twelve_data")
    old, stays = body.members[0], body.members[1]
    plan = await _plan(db, "twelve_data", release.release_id, FIRST, [old, stays])
    for member in await db.scalars(
        select(DailyDeliveryMember).where(DailyDeliveryMember.plan_id == plan.plan_id)
    ):
        if member.member_key == old.symbol:
            member.outcome, member.outcome_reason = "blocked", "source_error"
        else:
            member.outcome, member.outcome_reason = "no_data", "no_trade"
    await _instrument(db, old.symbol)
    await db.commit()
    return plan, release, old.symbol, stays


async def _change(db, old: str, new: str, effective):
    row = await create_symbol_change(
        db,
        market="US",
        asset_class="equity",
        old_symbol=old,
        new_symbol=new,
        effective_date=effective,
        evidence="10-Q",
        actor="test-owner",
    )
    await db.commit()
    return row


@pytest.mark.asyncio
async def test_a_member_traded_under_its_new_symbol_has_data(test_session, monkeypatch):
    plan, _, old, _ = await _frozen(test_session, monkeypatch)
    await _eod_row(test_session, "twelve_data", NEW, FIRST, "twelve_data")
    await test_session.commit()
    assert (await _states(test_session, plan))[old] == ("blocked", "source_error")

    change = await _change(test_session, old, NEW, FIRST)
    assert (await _states(test_session, plan))[old] == ("data", SYMBOL_CHANGED_REASON)
    assert plan_complete(await reconcile_plan(test_session, plan, gap_limit=None))
    # The member's own outcome stays as the provider recorded it.
    member = await test_session.scalar(
        select(DailyDeliveryMember).where(
            DailyDeliveryMember.plan_id == plan.plan_id, DailyDeliveryMember.member_key == old
        )
    )
    assert member is not None and member.outcome == "blocked"

    await retire_symbol_change(test_session, change.change_id, reason="wrong", actor="test-owner")
    await test_session.commit()
    assert (await _states(test_session, plan))[old] == ("blocked", "source_error")


@pytest.mark.asyncio
async def test_a_change_counts_only_from_its_date_and_with_the_new_symbols_row(
    test_session, monkeypatch
):
    plan, _, old, _ = await _frozen(test_session, monkeypatch)
    await _instrument(test_session, NEW)
    change = await _change(test_session, old, NEW, FIRST)
    # No row under the new symbol on the date: still a gap.
    assert (await _states(test_session, plan))[old] == ("blocked", "source_error")

    await _eod_row(test_session, "twelve_data", NEW, FIRST, "fmp")
    await retire_symbol_change(test_session, change.change_id, reason="date", actor="test-owner")
    await _change(test_session, old, NEW, SECOND)
    # The change took effect after the trade date.
    assert (await _states(test_session, plan))[old] == ("blocked", "source_error")


@pytest.mark.asyncio
async def test_a_renamed_member_is_not_taken_for_delisted(test_session, monkeypatch):
    plan, release, old, stays = await _frozen(test_session, monkeypatch)
    # The next universe lists the new symbol instead, and the old one never trades again.
    await _plan(test_session, "twelve_data", release.release_id, SECOND, [stays])
    assert (await _states(test_session, plan))[old] == ("unavailable", DELISTED_REASON)

    await _eod_row(test_session, "twelve_data", NEW, FIRST, "twelve_data")
    await _change(test_session, old, NEW, FIRST)
    assert (await _states(test_session, plan))[old] == ("data", SYMBOL_CHANGED_REASON)


@pytest.mark.asyncio
async def test_a_chain_resolves_to_the_symbol_of_the_date(test_session, monkeypatch):
    plan, _, old, _ = await _frozen(test_session, monkeypatch)
    for symbol in (NEW, LATER):
        await _instrument(test_session, symbol)
    await _change(test_session, old, NEW, FIRST - timedelta(days=5))
    await _change(test_session, NEW, LATER, SECOND)

    def resolve(on):
        return symbols_on(test_session, market="US", asset_class="equity", symbols=[old], on=on)

    assert await resolve(FIRST - timedelta(days=6)) == {}
    assert await resolve(FIRST) == {old: NEW}
    assert await resolve(SECOND) == {old: LATER}

    await _eod_row(test_session, "twelve_data", LATER, FIRST, "twelve_data")
    await test_session.commit()
    # On FIRST the listing traded as NEW, so LATER's row of that date does not count.
    assert (await _states(test_session, plan))[old] == ("blocked", "source_error")


@pytest.mark.asyncio
async def test_recording_a_change_refreshes_the_plans_and_backfill_gaps(test_session, monkeypatch):
    plan, _, old, _ = await _frozen(test_session, monkeypatch)
    await _eod_row(test_session, "twelve_data", NEW, FIRST, "twelve_data")
    await test_session.commit()
    candidates = [{"symbol": old, "member_key": old}]

    async def resolved(with_plan: bool) -> set[str]:
        return await historical_backfill._resolved_eod_members(
            test_session,
            provider="twelve_data",
            dataset_key="us_equity_eod",
            day=FIRST,
            plan=plan if with_plan else None,
            candidates=candidates,
        )

    async def previewed() -> set[str]:
        # A preview reads stored rows and renamed symbols once for its range (#963).
        stored = await historical_backfill._range_stored(
            test_session,
            provider="twelve_data",
            dataset_key="us_equity_eod",
            candidates={FIRST: candidates, SECOND: candidates},
        )
        return await historical_backfill._resolved_eod_members(
            test_session,
            provider="twelve_data",
            dataset_key="us_equity_eod",
            day=FIRST,
            plan=None,
            candidates=candidates,
            range_stored=stored,
        )

    assert old not in await resolved(True) and old not in await resolved(False)
    assert old not in await previewed()

    change = await _change(test_session, old, NEW, FIRST)
    assert await refresh_affected_plans(test_session, change) == 1
    await test_session.commit()
    assert await stored_plan_complete(test_session, plan.plan_id)
    # Gap backfills no longer ask for the old symbol, with or without the plan.
    assert old in await resolved(True) and old in await resolved(False)
    assert old in await previewed()
    # Neither does the complement feed.
    assert old in await historical_backfill._complement_resolved(
        test_session,
        primary=("twelve_data", "us_equity_eod"),
        day=FIRST,
        plan=None,
        candidates=candidates,
    )
