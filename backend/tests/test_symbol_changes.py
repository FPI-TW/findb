"""Owner-confirmed ticker changes through the Admin API (#919)."""

from datetime import date

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.canonical import Instrument
from app.models.registry import AdminAuditEvent
from app.services.api_keys import create_api_key

URL = "/api/v1/admin/symbol-changes"
EVIDENCE = "https://www.sec.gov/Archives/edgar/data/102109/000110465926131101/R23.htm"


async def _headers(db: AsyncSession, role: str) -> dict[str, str]:
    _, api_key = await create_api_key(
        db,
        owner="symbol-change-tests",
        tier="standard",
        scopes=["admin"],
        rate_limit_requests=100,
        rate_limit_window=60,
        page_size_limit=1000,
        kind="admin",
        name=f"symbol-change-{role}",
        role=role,
        commit=False,
    )
    return {get_settings().API_KEY_HEADER: api_key}


async def _setup(db: AsyncSession, *symbols: str) -> tuple[dict[str, str], dict[str, str]]:
    for symbol in symbols:
        db.add(Instrument(asset_class="equity", market="US", symbol=symbol))
    owner = await _headers(db, "owner")
    viewer = await _headers(db, "viewer")
    # A refused request rolls the shared session back; setup must survive it.
    await db.commit()
    return owner, viewer


def _change(old: str, new: str, effective: str = "2026-10-20") -> dict:
    return {
        "market": "us",
        "old_symbol": old,
        "new_symbol": new,
        "effective_date": effective,
        "evidence": EVIDENCE,
    }


@pytest.mark.asyncio
async def test_a_recorded_change_is_listed_until_retired(
    client: AsyncClient, test_session: AsyncSession
):
    owner, viewer = await _setup(test_session, "UUU", "DCM")

    created = await client.post(URL, headers=owner, json=_change("uuu", " dcm "))
    assert created.status_code == 201, created.text
    record = created.json()
    assert (record["market"], record["old_symbol"], record["new_symbol"]) == ("US", "UUU", "DCM")
    assert record["effective_date"] == "2026-10-20"
    assert record["retired_at"] is None

    listed = await client.get(URL, headers=viewer, params={"symbol": "DCM"})
    assert listed.status_code == 200
    assert [row["change_id"] for row in listed.json()["data"]] == [record["change_id"]]

    retired = await client.post(
        f"{URL}/{record['change_id']}/retire",
        headers=owner,
        json={"reason": "recorded against the wrong company"},
    )
    assert retired.status_code == 200, retired.text
    assert retired.json()["retired_reason"] == "recorded against the wrong company"

    assert (await client.get(URL, headers=viewer)).json()["data"] == []
    history = await client.get(URL, headers=viewer, params={"include_retired": True})
    assert [row["change_id"] for row in history.json()["data"]] == [record["change_id"]]

    again = await client.post(
        f"{URL}/{record['change_id']}/retire", headers=owner, json={"reason": "x"}
    )
    assert again.status_code == 409
    # Once retired, the same instruments may be linked again.
    assert (await client.post(URL, headers=owner, json=_change("UUU", "DCM"))).status_code == 201

    actions = (
        await test_session.scalars(
            select(AdminAuditEvent.action)
            .where(AdminAuditEvent.resource_type == "symbol_change")
            .order_by(AdminAuditEvent.created_at)
        )
    ).all()
    assert actions == ["create", "retire", "create"]


@pytest.mark.asyncio
async def test_only_the_owner_records_or_retires(client: AsyncClient, test_session: AsyncSession):
    _, viewer = await _setup(test_session, "UUU", "DCM")

    assert (await client.post(URL, headers=viewer, json=_change("UUU", "DCM"))).status_code == 403


@pytest.mark.asyncio
async def test_a_change_needs_two_distinct_instruments_and_evidence(
    client: AsyncClient, test_session: AsyncSession
):
    owner, _ = await _setup(test_session, "UUU", "DCM")

    unknown = await client.post(URL, headers=owner, json=_change("UUU", "NOPE"))
    assert unknown.status_code == 404
    same = await client.post(URL, headers=owner, json=_change("UUU", "uuu"))
    assert same.status_code == 422
    blank = await client.post(URL, headers=owner, json={**_change("UUU", "DCM"), "evidence": "  "})
    assert blank.status_code == 422
    missing = await client.post(
        f"{URL}/{'0' * 8}-0000-0000-0000-{'0' * 12}/retire", headers=owner, json={"reason": "x"}
    )
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_an_instrument_has_one_live_successor_and_predecessor(
    client: AsyncClient, test_session: AsyncSession
):
    owner, _ = await _setup(test_session, "AAA", "BBB", "CCC")

    assert (await client.post(URL, headers=owner, json=_change("AAA", "BBB"))).status_code == 201
    assert (await client.post(URL, headers=owner, json=_change("AAA", "CCC"))).status_code == 409
    assert (await client.post(URL, headers=owner, json=_change("CCC", "BBB"))).status_code == 409


@pytest.mark.asyncio
async def test_a_chain_runs_forward_in_time_and_never_closes(
    client: AsyncClient, test_session: AsyncSession
):
    owner, _ = await _setup(test_session, "AAA", "BBB", "CCC")

    first = _change("AAA", "BBB", "2026-10-20")
    assert (await client.post(URL, headers=owner, json=first)).status_code == 201
    early = await client.post(URL, headers=owner, json=_change("BBB", "CCC", "2026-10-20"))
    assert early.status_code == 422
    later = await client.post(URL, headers=owner, json=_change("BBB", "CCC", "2026-11-20"))
    assert later.status_code == 201
    # CCC back to AAA would close a cycle; AAA already changed before that date.
    cycle = await client.post(URL, headers=owner, json=_change("CCC", "AAA", "2026-12-01"))
    assert cycle.status_code == 422

    chain = (await client.get(URL, headers=owner, params={"market": "US"})).json()["data"]
    assert [(row["old_symbol"], row["new_symbol"]) for row in chain] == [
        ("BBB", "CCC"),
        ("AAA", "BBB"),
    ]
    assert date.fromisoformat(chain[0]["effective_date"]) == date(2026, 11, 20)
