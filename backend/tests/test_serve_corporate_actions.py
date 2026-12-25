"""Serve reads of US equity splits and dividends."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient

from app.models.canonical import CorporateAction, CorporateActionPublication
from app.models.registry import DatasetRegistry
from app.utils import uuid7
from tests.test_serve_api import assert_error, instrument

FETCHED = datetime(2026, 12, 21, 13, 0, tzinfo=timezone.utc)
SEEN = datetime(2026, 12, 1, 13, 0, tzinfo=timezone.utc)
URL = "/api/v1/serve/corporate-actions"
DATASET = "us_corporate_action"


def action_dataset(*, sources=("fmp",), market="US") -> DatasetRegistry:
    return DatasetRegistry(
        dataset_key=DATASET,
        name=DATASET,
        asset_class="equity",
        market=market,
        frequency="daily",
        is_active=True,
        config={
            "schema_id": "corporate_action_calendar",
            "accepted_schema_versions": [1],
            "current_schema_version": 1,
            "schema_enforcement": "enforce",
            "allowed_sources": list(sources),
            "defaults": {"market": market, "asset_class": "equity", "currency": "USD"},
        },
    )


def event(instrument_id, ex_date: date, action_type: str, **values: Any) -> CorporateAction:
    return CorporateAction(
        action_id=uuid7(),
        instrument_id=instrument_id,
        action_type=action_type,
        ex_date=ex_date,
        source="fmp",
        source_fetched_at=FETCHED,
        asof_ts=FETCHED,
        first_seen_at=SEEN,
        currency="USD",
        **values,
    )


def split(instrument_id, ex_date: date, numerator: int, denominator: int, **values: Any):
    return event(
        instrument_id,
        ex_date,
        "split",
        action_subtype="forward_split" if numerator > denominator else "reverse_split",
        split_numerator=numerator,
        split_denominator=denominator,
        ratio=(Decimal(numerator) / Decimal(denominator)).quantize(Decimal("0.00000001")),
        extra={"provider_type": "stock-split"},
        **values,
    )


def dividend(instrument_id, ex_date: date, amount: str, frequency="Quarterly", **values: Any):
    return event(
        instrument_id,
        ex_date,
        "special_cash_dividend" if frequency == "Special" else "cash_dividend",
        cash_amount=Decimal(amount),
        record_date=ex_date,
        pay_date=date(2027, 1, 15),
        declaration_date=date(2026, 11, 20),
        extra={"frequency": frequency},
        **values,
    )


@pytest.fixture
async def seeded(test_session) -> dict[str, Any]:
    nvda, ko, tsmc = uuid7(), uuid7(), uuid7()
    test_session.add_all(
        [
            action_dataset(),
            instrument(nvda, "NVDA", market="US", name="NVIDIA"),
            instrument(ko, "KO", market="US", name="Coca-Cola"),
            instrument(tsmc, "2330"),
        ]
    )
    await test_session.flush()
    test_session.add_all(
        [
            split(nvda, date(2026, 12, 22), 10, 1),
            dividend(nvda, date(2026, 12, 22), "0.01"),
            dividend(ko, date(2026, 12, 1), "0.51"),
            dividend(ko, date(2026, 12, 1), "1.25", frequency="Special"),
            split(ko, date(2027, 2, 1), 1, 20, withdrawn_at=FETCHED),
            # A row of a TW instrument is not a US corporate action.
            event(tsmc, date(2026, 12, 2), "cash_dividend", cash_amount=Decimal("5")),
            CorporateActionPublication(
                publication_id=uuid7(),
                table_name="splits",
                trade_date=date(2026, 12, 21),
                window_start=date(2026, 9, 22),
                window_end=date(2027, 3, 21),
                dataset_key=DATASET,
                source="fmp",
                source_fetched_at=FETCHED,
                source_raw_sha256="c" * 64,
                rows_sha256="d" * 64,
                row_count=2,
                created_at=FETCHED,
                updated_at=FETCHED,
            ),
        ]
    )
    await test_session.commit()
    return {"nvda": nvda, "ko": ko}


@pytest.mark.asyncio
async def test_the_calendars_are_listed_as_a_dataset(client: AsyncClient, seeded) -> None:
    response = await client.get("/api/v1/serve/datasets")
    assert response.status_code == 200, response.text
    (row,) = [row for row in response.json()["data"] if row["dataset_key"] == DATASET]
    assert (row["data_kind"], row["operation_id"], row["availability"]) == (
        "corporate_actions",
        "list_corporate_actions",
        "available",
    )
    # The stored calendar dates, and the instruments with a listed event of this source.
    assert row["coverage"] == {
        "coverage_start_date": "2026-12-21",
        "coverage_end_date": "2026-12-21",
        "instrument_count": 2,
    }


@pytest.mark.asyncio
async def test_instruments_events_newest_first_without_withdrawn(
    client: AsyncClient, seeded
) -> None:
    response = await client.get(URL, params={"instruments": "US:NVDA,US:KO"})
    assert response.status_code == 200, response.text
    rows = response.json()["data"]
    assert [(r["ex_date"], r["instrument"]["symbol"], r["action_type"]) for r in rows] == [
        ("2026-12-22", "NVDA", "cash_dividend"),
        ("2026-12-22", "NVDA", "split"),
        ("2026-12-01", "KO", "cash_dividend"),
        ("2026-12-01", "KO", "special_cash_dividend"),
    ]
    split_row = rows[1]
    assert {
        key: split_row[key]
        for key in (
            "action_subtype",
            "split_numerator",
            "split_denominator",
            "ratio",
            "cash_amount",
            "frequency",
            "source",
            "withdrawn_at",
        )
    } == {
        "action_subtype": "forward_split",
        "split_numerator": 10,
        "split_denominator": 1,
        "ratio": "10.00000000",
        "cash_amount": None,
        "frequency": None,
        "source": "fmp",
        "withdrawn_at": None,
    }
    special = rows[3]
    assert (special["cash_amount"], special["frequency"], special["ratio"]) == (
        "1.25000000",
        "Special",
        None,
    )
    assert special["first_seen_at"] == "2026-12-01T13:00:00Z"
    assert special["pay_date"] == "2027-01-15"


@pytest.mark.asyncio
async def test_withdrawn_events_type_filter_and_date_range(client: AsyncClient, seeded) -> None:
    response = await client.get(
        URL, params={"instruments": "US:KO", "include_withdrawn": "true", "action_type": "split"}
    )
    assert response.status_code == 200, response.text
    (row,) = response.json()["data"]
    assert (row["ex_date"], row["ratio"], row["action_subtype"]) == (
        "2027-02-01",
        "0.05000000",
        "reverse_split",
    )
    assert row["withdrawn_at"] == "2026-12-21T13:00:00Z"
    # Every event of a range, oldest first, without naming instruments.
    response = await client.get(
        URL, params={"start_date": "2026-12-01", "end_date": "2026-12-31", "order": "asc"}
    )
    assert response.status_code == 200, response.text
    assert [(r["ex_date"], r["instrument"]["symbol"]) for r in response.json()["data"]] == [
        ("2026-12-01", "KO"),
        ("2026-12-01", "KO"),
        ("2026-12-22", "NVDA"),
        ("2026-12-22", "NVDA"),
    ]


@pytest.mark.asyncio
async def test_subtype_filter(client: AsyncClient, seeded) -> None:
    params = {"start_date": "2026-01-01", "end_date": "2027-12-31", "include_withdrawn": "true"}

    async def rows(**extra: str) -> list[tuple[str, str, str | None]]:
        response = await client.get(URL, params={**params, **extra})
        assert response.status_code == 200, response.text
        return [
            (r["ex_date"], r["instrument"]["symbol"], r["action_subtype"])
            for r in response.json()["data"]
        ]

    assert await rows(action_subtype="reverse_split") == [("2027-02-01", "KO", "reverse_split")]
    assert await rows(action_subtype="forward_split", action_type="split") == [
        ("2026-12-22", "NVDA", "forward_split")
    ]
    # Dividends have no subtype.
    assert await rows(action_subtype="forward_split", action_type="cash_dividend") == []
    assert await rows(action_subtype="spin_off") == []
    invalid = await client.get(URL, params={**params, "action_subtype": "merger"})
    assert invalid.status_code == 422


@pytest.mark.asyncio
async def test_a_cursor_keeps_its_subtype(client: AsyncClient, seeded) -> None:
    params = {"instruments": "US:NVDA,US:KO", "include_withdrawn": "true", "page_size": 1}
    first = await client.get(URL, params={**params, "action_type": "split"})
    cursor = first.json()["pagination"]["next_cursor"]
    assert cursor is not None
    # A cursor of the unfiltered query does not continue a filtered one, nor the reverse.
    filtered = {**params, "action_type": "split", "action_subtype": "reverse_split"}
    assert_error(
        await client.get(URL, params={**filtered, "cursor": cursor}), 422, "INVALID_CURSOR"
    )
    response = await client.get(URL, params={**params, "action_type": "split", "cursor": cursor})
    assert response.status_code == 200, response.text
    assert [r["action_subtype"] for r in response.json()["data"]] == ["forward_split"]


@pytest.mark.asyncio
async def test_pages_follow_the_order_and_keep_their_query(client: AsyncClient, seeded) -> None:
    params = {"start_date": "2026-01-01", "end_date": "2027-12-31", "page_size": 1}
    seen: list[tuple[str, str, str]] = []
    cursor = None
    while True:
        response = await client.get(
            URL, params={**params, **({"cursor": cursor} if cursor else {})}
        )
        assert response.status_code == 200, response.text
        body = response.json()
        seen += [(r["ex_date"], r["instrument"]["symbol"], r["action_type"]) for r in body["data"]]
        cursor = body["pagination"]["next_cursor"]
        if cursor is None:
            break
    assert seen == [
        ("2026-12-22", "NVDA", "cash_dividend"),
        ("2026-12-22", "NVDA", "split"),
        ("2026-12-01", "KO", "cash_dividend"),
        ("2026-12-01", "KO", "special_cash_dividend"),
    ]
    first = (await client.get(URL, params=params)).json()["pagination"]["next_cursor"]
    changed = await client.get(URL, params={**params, "order": "asc", "cursor": first})
    assert_error(changed, 422, "INVALID_CURSOR")


@pytest.mark.asyncio
async def test_a_query_needs_instruments_or_a_whole_range(client: AsyncClient, seeded) -> None:
    assert_error(await client.get(URL), 422, "QUERY_SCOPE_REQUIRED")
    assert_error(
        await client.get(URL, params={"start_date": "2026-12-01"}), 422, "QUERY_SCOPE_REQUIRED"
    )
    assert_error(
        await client.get(URL, params={"start_date": "2026-12-31", "end_date": "2026-12-01"}),
        422,
        "INVALID_DATE_RANGE",
    )
    # A TW instrument has no US corporate actions to serve.
    assert_error(
        await client.get(URL, params={"instruments": "TW:2330"}), 422, "DATASET_NOT_AVAILABLE"
    )
    assert_error(
        await client.get(URL, params={"instruments": "US:ZZZZ"}), 404, "INSTRUMENT_NOT_FOUND"
    )


@pytest.mark.asyncio
async def test_without_an_active_dataset_nothing_is_served(client: AsyncClient) -> None:
    assert_error(
        await client.get(URL, params={"instruments": "US:NVDA"}), 422, "DATASET_NOT_AVAILABLE"
    )


@pytest.mark.asyncio
async def test_a_wrong_declaration_fails_closed(client: AsyncClient, test_session) -> None:
    test_session.add(action_dataset(sources=("twelve_data",)))
    await test_session.commit()
    assert_error(
        await client.get(URL, params={"instruments": "US:NVDA"}), 503, "SERVE_CONFIGURATION_INVALID"
    )
