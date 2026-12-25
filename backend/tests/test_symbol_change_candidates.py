"""Listings that only changed their symbol are offered to the Owner (#919 D4)."""

from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from app.models.canonical import Instrument, SymbolChange, SymbolChangeCandidate
from app.models.registry import AdminAuditEvent, UniverseMemberName, UniverseRelease
from app.schemas.full_market import (
    UniverseMemberInput,
    UniversePublishRequest,
    UniverseSubmitRequest,
)
from app.services.full_market import publish_universe, submit_universe
from app.services.symbol_change_candidates import (
    _Listed,
    matched_pairs,
    name_identity,
    record_release_candidates,
)
from app.services.symbol_changes import create_symbol_change
from app.utils import utc_now
from tests.query_budget import assert_within_budget, count_statements
from tests.test_full_market import DAY, EVIDENCE, _dataset
from tests.test_symbol_changes import _headers

KEY = "us_equity_eod"
URL = "/api/v1/admin/symbol-change-candidates"
ACME = "Acme Widgets, Inc. - Common Stock"
FILING = "https://www.nasdaqtrader.com/TraderNews.aspx?id=ECA2026-0001"


def test_a_name_gives_its_issuer_and_kind_of_security():
    same = name_identity("Texas Capital Bancshares, Inc. Common Stock")
    assert same == ("texas capital bancshares", "common stock")
    assert name_identity("Texas Capital Bancshares Inc - Common Stock") == same
    # One issuer's unit and warrant are different securities.
    unit = name_identity("KRAKacquisition Corp - Unit")
    assert unit == ("krakacquisition", "unit")
    assert name_identity("KRAKacquisition Corp - Warrants") != unit
    assert name_identity("Inc. - Common Stock") is None


def test_a_blank_or_long_name_never_refuses_a_member():
    member = {
        "symbol": "AAA",
        "provider_symbol": "AAA",
        "exchange": "XNAS",
        "currency": "USD",
        "asset_class": "equity",
    }
    assert UniverseMemberInput(**member, name="   ").name is None
    long = UniverseMemberInput(**member, name="Acme  " + "x" * 300).name
    assert long is not None and len(long) == 200 and long.startswith("Acme x")


def _listed(symbol, name, exchange="XNAS", asset_class="equity"):
    return _Listed(symbol, exchange, asset_class, name)


def test_only_one_leaving_and_one_joining_symbol_under_a_name_are_paired():
    previous = {
        "OLD": _listed("OLD", ACME),
        "KRAQ": _listed("KRAQ", "KRAK Corp - Class A Ordinary Shares"),
        "KRAQW": _listed("KRAQW", "KRAK Corp - Warrants"),
        "TWIN1": _listed("TWIN1", "Twin Co - Common Stock"),
        "TWIN2": _listed("TWIN2", "Twin Co - Common Stock"),
        "AWAY": _listed("AWAY", "Moved Inc - Common Stock", exchange="XNYS"),
        "BLANK": _listed("BLANK", None),
        "STAY": _listed("STAY", "Stay Inc - Common Stock"),
    }
    current = {
        "NEW": _listed("NEW", "Acme Widgets Inc - Common Stock"),
        "NTAQ": _listed("NTAQ", "KRAK Corp - Class A Ordinary Shares"),
        "NTAQW": _listed("NTAQW", "KRAK Corp - Warrants"),
        "TWIN3": _listed("TWIN3", "Twin Co - Common Stock"),
        "MOVED": _listed("MOVED", "Moved Inc - Common Stock"),
        "BLANK2": _listed("BLANK2", None),
        "STAY": _listed("STAY", "Stay Inc - Common Stock"),
    }

    pairs = [(left.symbol, joined.symbol) for left, joined in matched_pairs(previous, current)]

    # Two leaving under one name pair with nothing; another exchange is another listing.
    assert pairs == [("KRAQ", "NTAQ"), ("KRAQW", "NTAQW"), ("OLD", "NEW")]


def _release(symbols: dict[str, str | None], day=DAY) -> UniverseSubmitRequest:
    return UniverseSubmitRequest(
        version=1,
        dataset_key=KEY,
        provider="twelve_data",
        effective_date=day,
        observed_at=utc_now(),
        source_timezone="America/New_York",
        evidence=[EVIDENCE],
        members=[
            {
                "symbol": symbol,
                "provider_symbol": symbol,
                "exchange": "XNAS",
                "currency": "USD",
                "asset_class": "equity",
                **({"name": name} if name else {}),
            }
            for symbol, name in symbols.items()
        ],
    )


# Enough steady members that one symbol changing stays under the auto-publish limit.
STEADY = {f"S{i:03d}": f"Steady {i} Inc - Common Stock" for i in range(100)}


async def _baseline(db, symbols: dict[str, str | None]):
    await _dataset(db, KEY)
    release = await submit_universe(db, _release(symbols), allowed_datasets=[KEY])
    await publish_universe(
        db,
        release.release_id,
        UniversePublishRequest(
            evidence_note="Verified first baseline.", first_baseline_approved=True
        ),
        actor="test-owner",
    )
    await db.commit()


async def _candidates(db) -> list[SymbolChangeCandidate]:
    return list(
        (
            await db.scalars(
                select(SymbolChangeCandidate).order_by(SymbolChangeCandidate.old_symbol)
            )
        ).all()
    )


@pytest.mark.asyncio
async def test_a_published_release_offers_a_listing_that_only_changed_its_symbol(test_session):
    await _baseline(test_session, {**STEADY, "OLDCO": ACME})
    later = DAY + timedelta(days=1)

    release = await submit_universe(
        test_session,
        _release({**STEADY, "NEWCO": "Acme Widgets Inc - Common Stock"}, later),
        allowed_datasets=[KEY],
    )

    assert release.status == "published"
    (row,) = await _candidates(test_session)
    assert (row.market, row.exchange, row.old_symbol, row.new_symbol) == (
        "US",
        "XNAS",
        "OLDCO",
        "NEWCO",
    )
    assert (row.old_name, row.new_name) == (ACME, "Acme Widgets Inc - Common Stock")
    assert (row.effective_date, row.status, row.release_id) == (later, "open", release.release_id)
    # Nothing is recorded until the Owner confirms.
    assert await test_session.scalar(select(func.count()).select_from(SymbolChange)) == 0
    names = await test_session.scalar(select(func.count()).select_from(UniverseMemberName))
    assert names == 2 * len(STEADY) + 2


@pytest.mark.asyncio
async def test_names_stay_out_of_the_release_digest(test_session):
    await _dataset(test_session, KEY)
    unnamed = await submit_universe(
        test_session, _release(dict.fromkeys(STEADY)), allowed_datasets=[KEY]
    )

    named = await submit_universe(test_session, _release(STEADY), allowed_datasets=[KEY])

    # The same members, named or not, are the same release.
    assert named.release_id == unnamed.release_id
    assert await test_session.scalar(select(func.count()).select_from(UniverseRelease)) == 1


@pytest.mark.asyncio
async def test_a_candidate_comes_from_an_owner_publication_too(test_session):
    await _baseline(test_session, {"OLDCO": ACME, "KEEP": "Keep Inc - Common Stock"})
    later = DAY + timedelta(days=1)
    # Half the list changed: over the limit, so the release waits for the Owner.
    release = await submit_universe(
        test_session,
        _release({"NEWCO": ACME, "KEEP": "Keep Inc - Common Stock"}, later),
        allowed_datasets=[KEY],
    )
    assert release.status == "candidate"
    assert await _candidates(test_session) == []

    await publish_universe(
        test_session,
        release.release_id,
        UniversePublishRequest(
            evidence_note="Checked the directory.", threshold_exception_approved=True
        ),
        actor="test-owner",
    )
    await test_session.commit()

    assert [row.new_symbol for row in await _candidates(test_session)] == ["NEWCO"]


@pytest.mark.asyncio
async def test_a_pair_already_linked_or_without_names_is_not_offered(test_session):
    for symbol in ("OLDCO", "NEWCO"):
        test_session.add(Instrument(asset_class="equity", market="US", symbol=symbol))
    await test_session.flush()
    await create_symbol_change(
        test_session,
        market="US",
        asset_class="equity",
        old_symbol="OLDCO",
        new_symbol="NEWCO",
        effective_date=DAY + timedelta(days=1),
        evidence=FILING,
        actor="owner",
    )
    await _baseline(test_session, {**STEADY, "OLDCO": ACME, "UNNAMED": None})
    await submit_universe(
        test_session,
        _release({**STEADY, "NEWCO": ACME, "UNNAMED2": None}, DAY + timedelta(days=1)),
        allowed_datasets=[KEY],
    )

    assert await _candidates(test_session) == []


async def _offered(db) -> SymbolChangeCandidate:
    await _baseline(db, {**STEADY, "OLDCO": ACME})
    await submit_universe(
        db, _release({**STEADY, "NEWCO": ACME}, DAY + timedelta(days=1)), allowed_datasets=[KEY]
    )
    (row,) = await _candidates(db)
    return row


@pytest.mark.asyncio
async def test_the_owner_confirms_a_candidate_into_a_record(client: AsyncClient, test_session):
    row = await _offered(test_session)
    candidate_id = row.candidate_id
    owner = await _headers(test_session, "owner")
    viewer = await _headers(test_session, "viewer")
    await test_session.commit()

    listed = await client.get(URL, headers=viewer)
    assert listed.status_code == 200, listed.text
    (item,) = listed.json()["data"]
    assert item["old_symbol"] == "OLDCO" and item["new_instrument_id"] is None
    assert "OLDCO (Acme Widgets, Inc. - Common Stock) left" in item["suggested_evidence"]
    confirm = f"{URL}/{candidate_id}/confirm"
    assert (
        await client.post(confirm, headers=viewer, json={"evidence": FILING})
    ).status_code == 403
    # The new symbol has no instrument until its first row is stored.
    missing = await client.post(confirm, headers=owner, json={"evidence": FILING})
    assert missing.status_code == 404, missing.text

    for symbol in ("OLDCO", "NEWCO"):
        test_session.add(Instrument(asset_class="equity", market="US", symbol=symbol))
    await test_session.commit()
    confirmed = await client.post(confirm, headers=owner, json={"evidence": FILING})

    assert confirmed.status_code == 200, confirmed.text
    body = confirmed.json()
    assert body["candidate"]["status"] == "confirmed"
    assert body["candidate"]["change_id"] == body["change"]["change_id"]
    assert (body["change"]["old_symbol"], body["change"]["new_symbol"]) == ("OLDCO", "NEWCO")
    assert body["change"]["effective_date"] == (DAY + timedelta(days=1)).isoformat()
    assert body["change"]["evidence"] == FILING
    event = await test_session.scalar(
        select(AdminAuditEvent).where(AdminAuditEvent.resource_type == "symbol_change")
    )
    assert event.details["candidate_id"] == str(candidate_id)
    assert (await client.get(URL, headers=viewer)).json()["data"] == []
    again = await client.post(confirm, headers=owner, json={"evidence": FILING})
    assert again.status_code == 409


@pytest.mark.asyncio
async def test_a_dismissed_pair_is_not_offered_again(client: AsyncClient, test_session):
    row = await _offered(test_session)
    candidate_id = row.candidate_id
    owner = await _headers(test_session, "owner")
    await test_session.commit()

    dismissed = await client.post(
        f"{URL}/{candidate_id}/dismiss", headers=owner, json={"reason": "Two different funds."}
    )

    assert dismissed.status_code == 200, dismissed.text
    assert dismissed.json()["status"] == "dismissed"
    assert dismissed.json()["decision_note"] == "Two different funds."
    # The same pair found again keeps the decision.
    release = await test_session.get(UniverseRelease, row.release_id)
    assert await record_release_candidates(test_session, release) == 0
    await test_session.commit()
    (kept,) = await _candidates(test_session)
    assert kept.status == "dismissed"
    assert (await client.get(URL, headers=owner)).json()["data"] == []
    listed = await client.get(URL, headers=owner, params={"status": "dismissed"})
    assert [item["candidate_id"] for item in listed.json()["data"]] == [str(candidate_id)]


@pytest.mark.asyncio
async def test_an_open_candidate_recorded_meanwhile_is_left_out(client: AsyncClient, test_session):
    await _offered(test_session)
    for symbol in ("OLDCO", "NEWCO"):
        test_session.add(Instrument(asset_class="equity", market="US", symbol=symbol))
    await test_session.flush()
    change = await create_symbol_change(
        test_session,
        market="US",
        asset_class="equity",
        old_symbol="OLDCO",
        new_symbol="NEWCO",
        effective_date=DAY + timedelta(days=1),
        evidence=FILING,
        actor="system:symbol-change-list",
    )
    viewer = await _headers(test_session, "viewer")
    await test_session.commit()

    assert (await client.get(URL, headers=viewer)).json()["data"] == []
    listed = await client.get(URL, headers=viewer, params={"include_recorded": "true"})
    (item,) = listed.json()["data"]
    assert item["recorded_change_id"] == str(change.change_id)


@pytest.mark.asyncio
async def test_listing_candidates_costs_the_same_for_one_and_many(
    client: AsyncClient, test_session
):
    viewer = await _headers(test_session, "viewer")
    await _offered(test_session)
    await test_session.commit()
    with count_statements(test_session) as small:
        assert (await client.get(URL, headers=viewer)).status_code == 200

    release_id = (await _candidates(test_session))[0].release_id
    for index in range(30):
        test_session.add(
            SymbolChangeCandidate(
                market="US",
                asset_class="equity",
                exchange="XNAS",
                old_symbol=f"OLD{index}",
                new_symbol=f"NEW{index}",
                old_name=ACME,
                new_name=ACME,
                effective_date=DAY,
                provider="twelve_data",
                dataset_key=KEY,
                previous_release_id=release_id,
                release_id=release_id,
                status="open",
            )
        )
        test_session.add(Instrument(asset_class="equity", market="US", symbol=f"OLD{index}"))
    await test_session.commit()
    with count_statements(test_session) as large:
        response = await client.get(URL, headers=viewer)
    assert response.status_code == 200 and len(response.json()["data"]) == 31

    assert_within_budget(small, large, ceiling=8)


@pytest.mark.asyncio
async def test_a_failed_comparison_leaves_the_publication_as_it_is(test_session, monkeypatch):
    from sqlalchemy.exc import OperationalError

    from app.services import symbol_change_candidates

    async def broken(db, release):
        raise OperationalError("SELECT 1", {}, Exception("lost"))

    monkeypatch.setattr(symbol_change_candidates, "_record", broken)
    await _baseline(test_session, {**STEADY, "OLDCO": ACME})

    release = await submit_universe(
        test_session,
        _release({**STEADY, "NEWCO": ACME}, DAY + timedelta(days=1)),
        allowed_datasets=[KEY],
    )

    assert release.status == "published"
    assert await _candidates(test_session) == []
