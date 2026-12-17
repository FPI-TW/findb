"""Ticker changes read from a provider's published list become records (#932)."""

from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.models.canonical import SymbolChange
from app.models.registry import AdminAuditEvent
from app.services import symbol_change_list
from app.services.full_market import SYMBOL_CHANGED_REASON
from app.services.symbol_change_list import LIST_ACTOR, apply_listed_changes, unambiguous
from app.services.symbol_changes import create_symbol_change, retire_symbol_change
from tests.test_member_historical import FIRST, NOW, SECOND, _eod_row, setup
from tests.test_symbol_change_completeness import NEW, _frozen, _instrument, _states

DAY = date(2026, 10, 19)
EVIDENCE = "fmp symbol change list https://example.test/symbol-change (sha256 0), observed now"


def test_only_one_listing_taking_one_new_symbol_is_read_as_a_change():
    chain = [("A", "B", DAY), ("B", "C", DAY + timedelta(days=30))]
    assert unambiguous(chain) == (chain, 0)
    # The same row listed twice is one change.
    assert unambiguous([("A", "B", DAY), ("A", "B", DAY)]) == ([("A", "B", DAY)], 0)
    for doubtful in (
        [("A", "C", DAY), ("B", "C", DAY)],  # two listings merged into one symbol
        [("A", "B", DAY), ("A", "C", DAY)],  # one symbol with two successors
        [("A", "B", DAY), ("B", "A", DAY)],  # symbols exchanged
        [("A", "B", DAY), ("B", "C", DAY), ("C", "A", DAY)],  # rotated on one day
        [("A", "B", DAY), ("B", "A", DAY + timedelta(days=1))],  # taken back the next day
        [("A", "A", DAY)],
    ):
        assert unambiguous(doubtful) == ([], len(doubtful))
    # A symbol given up before it is taken again is not a chain forward.
    reused = [("B", "C", DAY), ("A", "B", DAY + timedelta(days=1))]
    assert unambiguous(reused) == ([("B", "C", DAY)], 1)


async def _apply(db, *changes, dataset_key="us_equity_fmp_eod", provider="fmp"):
    result = await apply_listed_changes(
        db,
        provider=provider,
        dataset_key=dataset_key,
        market="US",
        changes=changes,
        evidence=EVIDENCE,
        observed_at=NOW,
    )
    await db.commit()
    return result


async def _live(db) -> list[SymbolChange]:
    return list(
        (await db.scalars(select(SymbolChange).where(SymbolChange.retired_at.is_(None)))).all()
    )


@pytest.mark.asyncio
async def test_a_listed_change_is_recorded_once_with_the_list_as_its_evidence(test_session):
    for symbol in ("OLDCO", "NEWCO"):
        await _instrument(test_session, symbol)

    result = await _apply(test_session, ("oldco", "newco", DAY))

    assert result == {
        "created": [{"old_symbol": "OLDCO", "new_symbol": "NEWCO", "effective_date": DAY}],
        "recorded": 0,
        "skipped": {},
    }
    (row,) = await _live(test_session)
    assert (row.effective_date, row.evidence, row.created_by) == (DAY, EVIDENCE, LIST_ACTOR)
    # Audited as the provider's system action, like the Owner's own record.
    (event,) = (
        await test_session.scalars(
            select(AdminAuditEvent).where(AdminAuditEvent.resource_type == "symbol_change")
        )
    ).all()
    assert (event.actor_type, event.actor_id, event.action) == ("system", "fmp", "create")
    assert event.resource_id == str(row.change_id)
    assert event.details["old_symbol"] == "OLDCO" and event.details["refreshed_plans"] == 0
    # The next refresh submits the same list again.
    again = await _apply(test_session, ("OLDCO", "NEWCO", DAY))
    assert again == {"created": [], "recorded": 1, "skipped": {}}
    assert len(await _live(test_session)) == 1


@pytest.mark.asyncio
async def test_a_new_symbol_is_recorded_once_it_has_a_listing(test_session):
    await _instrument(test_session, "OLDCO")
    listed = [("OLDCO", "NEWCO", DAY), ("LATE", "LATER", NOW.date() + timedelta(days=1))]

    first = await _apply(test_session, *listed)
    assert first["created"] == []
    assert first["skipped"] == {"not_effective": 1, "not_instrument": 1}

    # Its first row made the new symbol a listing; the same list now records it.
    await _instrument(test_session, "NEWCO")
    assert len((await _apply(test_session, *listed))["created"]) == 1


@pytest.mark.asyncio
async def test_doubtful_rows_are_left_for_the_owner(test_session):
    for symbol in ("A", "B", "C", "D", "E"):
        await _instrument(test_session, symbol)

    result = await _apply(
        test_session, ("A", "C", DAY), ("B", "C", DAY), ("D", "E", DAY), ("D", "E", DAY)
    )

    assert [row["old_symbol"] for row in result["created"]] == ["D"]
    assert result["skipped"] == {"ambiguous": 2}


@pytest.mark.asyncio
async def test_the_owners_records_and_retirements_stand(test_session):
    for symbol in ("UUU", "DCM", "OLD", "MID", "NEW", "GONE", "BACK"):
        await _instrument(test_session, symbol)

    async def owner(old, new, day):
        return await create_symbol_change(
            test_session,
            market="US",
            asset_class="equity",
            old_symbol=old,
            new_symbol=new,
            effective_date=day,
            evidence="10-Q",
            actor="test-owner",
        )

    kept = await owner("UUU", "DCM", DAY + timedelta(days=1))
    await owner("OLD", "MID", DAY)
    wrong = await owner("GONE", "BACK", DAY)
    await retire_symbol_change(test_session, wrong.change_id, reason="wrong", actor="test-owner")
    await test_session.commit()

    result = await _apply(
        test_session,
        ("UUU", "DCM", DAY),  # the Owner recorded it with the date of a filing
        ("OLD", "NEW", DAY),  # the Owner says OLD became MID
        ("GONE", "BACK", DAY),  # the Owner retired this record
    )

    assert result == {"created": [], "recorded": 1, "skipped": {"conflict": 2}}
    await test_session.refresh(kept)
    assert (kept.effective_date, kept.created_by) == (DAY + timedelta(days=1), "test-owner")
    assert len(await _live(test_session)) == 2


@pytest.mark.asyncio
async def test_an_old_symbol_the_universe_still_lists_is_not_a_change(test_session, monkeypatch):
    _, _, old, _ = await _frozen(test_session, monkeypatch)
    await _instrument(test_session, NEW)
    await test_session.commit()

    # The submitting feed's current universe still has the old symbol as a member.
    result = await _apply(
        test_session, (old, NEW, FIRST), dataset_key="us_equity_eod", provider="twelve_data"
    )

    assert result == {"created": [], "recorded": 0, "skipped": {"still_listed": 1}}


@pytest.mark.asyncio
async def test_one_submission_adds_a_bounded_number_of_records(test_session, monkeypatch):
    monkeypatch.setattr(symbol_change_list, "MAX_NEW_RECORDS", 1)
    for symbol in ("A", "B", "C", "D"):
        await _instrument(test_session, symbol)
    listed = [("A", "B", DAY), ("C", "D", DAY)]

    assert (await _apply(test_session, *listed))["skipped"] == {"deferred": 1}
    # The rest follow with the next refresh.
    assert await _apply(test_session, *listed) == {
        "created": [{"old_symbol": "C", "new_symbol": "D", "effective_date": DAY}],
        "recorded": 1,
        "skipped": {},
    }


@pytest.mark.asyncio
async def test_a_recorded_change_resolves_the_plans_that_froze_the_old_symbol(
    test_session, monkeypatch
):
    """Another feed's plan kept the old symbol; the new one has the date's row."""
    plan, _, old, _ = await _frozen(test_session, monkeypatch)
    await _eod_row(test_session, "twelve_data", NEW, FIRST, "fmp")
    await test_session.commit()
    assert (await _states(test_session, plan))[old] == ("blocked", "source_error")

    result = await _apply(test_session, (old, NEW, FIRST))

    assert len(result["created"]) == 1
    assert (await _states(test_session, plan))[old] == ("data", SYMBOL_CHANGED_REASON)


def _body(*changes, provider="twelve_data", dataset_key="us_equity_eod") -> dict:
    return {
        "version": 1,
        "dataset_key": dataset_key,
        "provider": provider,
        "observed_at": NOW.isoformat(),
        "evidence": {"url": "https://example.test/stable/symbol-change", "sha256": "0" * 64},
        "changes": [
            {"old_symbol": old, "new_symbol": new, "effective_date": day.isoformat()}
            for old, new, day in changes
        ],
    }


@pytest.mark.asyncio
async def test_a_source_client_submits_the_list_for_its_own_listing_feed(
    client, test_session, monkeypatch
):
    headers, _, _ = await setup(test_session, monkeypatch, "twelve_data")
    for symbol in ("OLDCO", "NEWCO"):
        await _instrument(test_session, symbol)
    await test_session.commit()
    url = "/api/v1/source/symbol-changes"

    response = await client.post(url, headers=headers, json=_body(("OLDCO", "NEWCO", SECOND)))

    assert response.status_code == 200, response.text
    assert response.json() == {
        "created": [
            {"old_symbol": "OLDCO", "new_symbol": "NEWCO", "effective_date": SECOND.isoformat()}
        ],
        "recorded": 0,
        "skipped": {},
    }
    (row,) = await _live(test_session)
    assert row.created_by == LIST_ACTOR
    assert row.evidence.startswith(
        "twelve_data symbol change list https://example.test/stable/symbol-change (sha256 "
    )
    # Without a key, for another provider, or for a dataset outside the key's scope.
    assert (await client.post(url, json=_body())).status_code in {401, 403}
    assert (await client.post(url, headers=headers, json=_body(provider="fmp"))).status_code == 403
    outside = await client.post(url, headers=headers, json=_body(dataset_key="us_equity_fmp_eod"))
    assert outside.status_code == 403
