"""Contract tests for the current canonical Serve API."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from fastapi import HTTPException
from httpx import AsyncClient

from app.config import get_settings
from app.models.canonical import Instrument, InstrumentStats, MarketDataEOD, MarketDataMinute
from app.models.registry import DatasetRegistry
from app.services import serve as serve_service
from app.services.api_keys import create_api_key
from app.utils import utc_now, uuid7


def dataset(
    key: str,
    *,
    market: str,
    asset_class: str,
    schema_id: str,
    active: bool = True,
) -> DatasetRegistry:
    minute = schema_id == "market_minute"
    defaults = {"market": market, "asset_class": asset_class, "currency": "TWD"}
    if minute:
        defaults.update({"market_timezone": "Asia/Taipei", "price_adjustment": "none"})
    return DatasetRegistry(
        dataset_key=key,
        name=key,
        asset_class=asset_class,
        market=market,
        frequency="minute" if minute else "daily",
        is_active=active,
        config={
            "schema_id": schema_id,
            "accepted_schema_versions": [1],
            "current_schema_version": 1,
            "schema_enforcement": "enforce",
            "allowed_sources": ["secret_provider"],
            "defaults": defaults,
        },
    )


def instrument(
    instrument_id: UUID,
    symbol: str,
    *,
    market: str = "TW",
    asset_class: str = "equity",
    name: str | None = None,
) -> Instrument:
    return Instrument(
        instrument_id=instrument_id,
        market=market,
        asset_class=asset_class,
        symbol=symbol,
        name=name,
        currency="TWD" if market == "TW" else "USD",
        timezone="Asia/Taipei" if market == "TW" else "America/New_York",
        status="active",
        created_at=utc_now(),
        updated_at=utc_now(),
    )


def eod(instrument_id: UUID, trade_date: date, close: str = "100") -> MarketDataEOD:
    now = utc_now()
    return MarketDataEOD(
        instrument_id=instrument_id,
        trade_date=trade_date,
        open=Decimal(close),
        high=Decimal(close),
        low=Decimal(close),
        close=Decimal(close),
        volume=10,
        source="secret_provider",
        source_fetched_at=now,
        asof_ts=now,
        created_at=now,
        updated_at=now,
    )


def minute(instrument_id: UUID, start: datetime, close: str) -> MarketDataMinute:
    now = utc_now()
    return MarketDataMinute(
        instrument_id=instrument_id,
        trade_date=(start.astimezone(timezone(timedelta(hours=8)))).date(),
        bar_start_time=start,
        bar_end_time=start + timedelta(minutes=1),
        signal_time=start + timedelta(minutes=1),
        market_timezone="Asia/Taipei",
        open=Decimal(close),
        high=Decimal(close),
        low=Decimal(close),
        close=Decimal(close),
        volume=10,
        turnover=Decimal("1000"),
        trade_count=None,
        price_adjustment="none",
        source="secret_provider",
        source_fetched_at=now,
        asof_ts=now,
        created_at=now,
        updated_at=now,
    )


NO_COVERAGE = {
    "eod": None,
    "minute": None,
    "futures": None,
    "intraday_bars": None,
    "intraday_ticks": None,
    "exchange_quotes": None,
    "institutional_flows": None,
}


def assert_error(response, status: int, code: str) -> None:
    assert response.status_code == status
    assert response.json()["detail"]["code"] == code


@pytest.mark.asyncio
async def test_dataset_catalog_is_active_provider_free_and_reports_configured_empty(
    client: AsyncClient, test_session
):
    us_id = uuid7()
    test_session.add_all(
        [
            dataset("us_equity_eod", market="US", asset_class="equity", schema_id="market_eod"),
            dataset("hk_equity_eod", market="HK", asset_class="equity", schema_id="market_eod"),
            # The legacy minute bars are history only and left out of the catalog.
            dataset(
                "tw_equity_minute",
                market="TW",
                asset_class="equity",
                schema_id="market_minute",
            ),
            dataset(
                "inactive", market="HK", asset_class="equity", schema_id="market_eod", active=False
            ),
            instrument(us_id, "AAPL", market="US"),
            eod(us_id, date(2026, 9, 18), "250"),
            # Every EOD write maintains the read stats the catalog aggregates.
            InstrumentStats(
                instrument_id=us_id,
                eod_first_date=date(2026, 9, 18),
                eod_latest_date=date(2026, 9, 18),
            ),
        ]
    )
    await test_session.commit()

    response = await client.get("/api/v1/serve/datasets")
    assert response.status_code == 200
    payload = response.json()
    assert [item["dataset_key"] for item in payload["data"]] == [
        "hk_equity_eod",
        "us_equity_eod",
    ]
    assert payload["data"][0]["availability"] == "configured_empty"
    assert payload["data"][1]["coverage"] == {
        "coverage_start_date": "2026-09-18",
        "coverage_end_date": "2026-09-18",
        "instrument_count": 1,
    }
    serialized = response.text.lower()
    assert "secret_provider" not in serialized
    assert "credential" not in serialized


@pytest.mark.asyncio
async def test_futures_dataset_coverage_comes_from_the_read_stats(
    client: AsyncClient, test_session
):
    tx, mtx, stock = uuid7(), uuid7(), uuid7()
    test_session.add_all(
        [
            dataset("tw_futures_eod", market="TW", asset_class="future", schema_id="futures_eod"),
            instrument(tx, "TX", asset_class="future"),
            instrument(mtx, "MTX", asset_class="future"),
            instrument(stock, "2330"),
            InstrumentStats(
                instrument_id=tx,
                futures_first_date=date(1998, 7, 21),
                futures_latest_date=date(2026, 11, 30),
            ),
            InstrumentStats(
                instrument_id=mtx,
                futures_first_date=date(2001, 4, 9),
                futures_latest_date=date(2026, 11, 27),
            ),
            # An instrument of another scope is not counted.
            InstrumentStats(
                instrument_id=stock,
                futures_first_date=date(1990, 1, 4),
                futures_latest_date=date(2026, 12, 1),
            ),
        ]
    )
    await test_session.commit()

    response = await client.get("/api/v1/serve/datasets")

    assert response.status_code == 200, response.text
    (futures,) = [row for row in response.json()["data"] if row["dataset_key"] == "tw_futures_eod"]
    assert futures["coverage"] == {
        "coverage_start_date": "1998-07-21",
        "coverage_end_date": "2026-11-30",
        "instrument_count": 2,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("accepted", "current"), [([1, 2], 1), ([1, 2], 2), ([2], 2), ([2, 1], 2)])
async def test_eod_v2_opt_in_preserves_canonical_reads_and_unrelated_scopes(
    client: AsyncClient, test_session, accepted, current
):
    hk = dataset("hk_equity_eod", market="HK", asset_class="equity", schema_id="market_eod")
    hk.config.update(accepted_schema_versions=accepted, current_schema_version=current)
    hk_id, us_id = uuid7(), uuid7()
    test_session.add_all(
        [
            hk,
            dataset("us_equity_eod", market="US", asset_class="equity", schema_id="market_eod"),
            instrument(hk_id, "00700", market="HK"),
            instrument(us_id, "AAPL", market="US"),
            eod(hk_id, date(2026, 9, 18), "400"),
            eod(us_id, date(2026, 9, 18), "250"),
        ]
    )
    await test_session.commit()

    catalog = await client.get("/api/v1/serve/datasets")
    assert catalog.status_code == 200, catalog.text
    assert {row["dataset_key"] for row in catalog.json()["data"]} == {
        "hk_equity_eod",
        "us_equity_eod",
    }
    for instrument_id in (hk_id, us_id):
        response = await client.get(
            "/api/v1/serve/eod",
            params={"instruments": str(instrument_id)},
        )
        assert response.status_code == 200, response.text
        assert len(response.json()["data"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("schema_id", "accepted", "current"),
    [
        ("market_eod", [1, 99], 1),
        ("market_eod", [99], 99),
        ("market_eod", [1], 2),
        ("market_minute", [1, 2], 1),
        ("futures_eod", [1, 2], 2),
    ],
)
async def test_serve_rejects_versions_without_a_supported_read_model(
    client: AsyncClient, test_session, schema_id, accepted, current
):
    value = dataset(
        "version_check",
        market="TW",
        asset_class="future" if schema_id == "futures_eod" else "equity",
        schema_id=schema_id,
    )
    value.config.update(accepted_schema_versions=accepted, current_schema_version=current)
    test_session.add(value)
    await test_session.commit()
    response = await client.get("/api/v1/serve/datasets")
    assert_error(response, 503, "SERVE_CONFIGURATION_INVALID")


@pytest.mark.asyncio
async def test_unknown_or_mismatched_active_registry_config_fails_closed(
    client: AsyncClient, test_session
):
    invalid = dataset("bad", market="TW", asset_class="equity", schema_id="market_eod")
    invalid.config["defaults"]["market"] = "US"
    test_session.add(invalid)
    await test_session.commit()

    response = await client.get("/api/v1/serve/datasets")
    assert_error(response, 503, "SERVE_CONFIGURATION_INVALID")
    assert "US" not in response.text


def intraday_dataset(key: str, record_kind: str, *, asset_class: str = "equity") -> DatasetRegistry:
    value = dataset(key, market="TW", asset_class=asset_class, schema_id="market_minute")
    value.config.update(schema_id="intraday_partition")
    value.config["defaults"]["record_kind"] = record_kind
    value.frequency = {"bar_1m": "minute", "tick": "tick"}[record_kind]
    return value


@pytest.mark.asyncio
async def test_active_intraday_datasets_do_not_take_the_table_backed_reads_down(
    client: AsyncClient, test_session
):
    """Their rows are canonical objects, outside the scopes these endpoints serve."""
    instrument_id = uuid7()
    test_session.add_all(
        [
            dataset("tw_equity_eod", market="TW", asset_class="equity", schema_id="market_eod"),
            intraday_dataset("tw_equity_bar_1m", "bar_1m"),
            intraday_dataset("tw_etf_tick", "tick", asset_class="etf"),
            instrument(instrument_id, "2330", market="TW"),
            eod(instrument_id, date(2026, 9, 18), "1000"),
        ]
    )
    await test_session.commit()

    catalog = await client.get("/api/v1/serve/datasets")
    assert catalog.status_code == 200, catalog.text
    assert [
        (row["dataset_key"], row["frequency"], row["data_kind"], row["interval"])
        for row in catalog.json()["data"]
    ] == [
        ("tw_equity_bar_1m", "minute", "intraday_bars", "1m"),
        ("tw_equity_eod", "daily", "eod", "1d"),
        ("tw_etf_tick", "tick", "intraday_ticks", "tick"),
    ]
    response = await client.get("/api/v1/serve/eod", params={"instruments": str(instrument_id)})
    assert response.status_code == 200, response.text
    assert len(response.json()["data"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["frequency", "version", "scope", "enforcement"])
async def test_a_wrongly_declared_active_intraday_dataset_still_fails_closed(
    client: AsyncClient, test_session, fault
):
    value = intraday_dataset("tw_equity_tick", "tick")
    if fault == "frequency":
        value.frequency = "minute"  # a tick dataset registered as minute bars
    elif fault == "version":
        # Versions 1 and 2 (#731) are the intraday contract's; another is not.
        value.config.update(accepted_schema_versions=[1, 3], current_schema_version=1)
    elif fault == "scope":
        value.market = "US"
        value.config["defaults"]["market"] = "US"
    else:
        value.config["schema_enforcement"] = "audit"
    test_session.add(value)
    await test_session.commit()

    response = await client.get("/api/v1/serve/datasets")

    assert_error(response, 503, "SERVE_CONFIGURATION_INVALID")


def exchange_quote_dataset() -> DatasetRegistry:
    value = dataset(
        "hk_equity_official_eod", market="HK", asset_class="equity", schema_id="market_eod"
    )
    value.config.update(
        schema_id="exchange_daily_quote", accepted_schema_versions=[1], current_schema_version=1
    )
    return value


@pytest.mark.asyncio
async def test_an_active_exchange_quote_dataset_leaves_the_provider_rows_served(
    client: AsyncClient, test_session
):
    """Its quotes correct the HK EOD rows and are listed as a dataset of their own."""
    instrument_id = uuid7()
    test_session.add_all(
        [
            dataset("hk_equity_eod", market="HK", asset_class="equity", schema_id="market_eod"),
            exchange_quote_dataset(),
            instrument(instrument_id, "00700", market="HK"),
            eod(instrument_id, date(2026, 11, 20), "344"),
        ]
    )
    await test_session.commit()

    catalog = await client.get("/api/v1/serve/datasets")
    assert catalog.status_code == 200, catalog.text
    assert {row["dataset_key"] for row in catalog.json()["data"]} == {
        "hk_equity_eod",
        "hk_equity_official_eod",
    }
    response = await client.get("/api/v1/serve/eod", params={"instruments": str(instrument_id)})
    assert response.status_code == 200, response.text
    assert len(response.json()["data"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["frequency", "version", "scope"])
async def test_a_wrongly_declared_exchange_quote_dataset_still_fails_closed(
    client: AsyncClient, test_session, fault
):
    value = exchange_quote_dataset()
    if fault == "frequency":
        value.frequency = "minute"
    elif fault == "version":
        value.config.update(accepted_schema_versions=[1, 2])
    else:
        value.market = "TW"
        value.config["defaults"]["market"] = "TW"
    test_session.add(value)
    await test_session.commit()

    assert_error(await client.get("/api/v1/serve/datasets"), 503, "SERVE_CONFIGURATION_INVALID")


@pytest.mark.asyncio
async def test_the_official_tw_index_datasets_are_served(client: AsyncClient, test_session):
    """TWSE and TPEx publish one index each; both datasets share the TW index scope."""
    taiex = uuid7()
    test_session.add_all(
        [
            dataset("tw_twse_index_eod", market="TW", asset_class="index", schema_id="market_eod"),
            dataset("tw_tpex_index_eod", market="TW", asset_class="index", schema_id="market_eod"),
            instrument(taiex, "^TWII", asset_class="index"),
            eod(taiex, date(2026, 11, 20), "27000"),
        ]
    )
    await test_session.commit()

    catalog = await client.get("/api/v1/serve/datasets")
    assert catalog.status_code == 200, catalog.text
    assert {"tw_twse_index_eod", "tw_tpex_index_eod"} <= {
        row["dataset_key"] for row in catalog.json()["data"]
    }
    response = await client.get("/api/v1/serve/eod", params={"instruments": "TW:^TWII"})
    assert response.status_code == 200, response.text
    assert [row["close"] for row in response.json()["data"]] == ["27000.00000000"]


def index_reference_dataset(key: str, schema_id: str) -> DatasetRegistry:
    value = dataset(key, market="HK", asset_class="index", schema_id=schema_id)
    value.config.update(allowed_sources=["hkex"])
    value.config["defaults"]["currency"] = None
    return value


@pytest.mark.asyncio
async def test_active_index_reference_datasets_leave_the_other_scopes_served(
    client: AsyncClient, test_session
):
    """Their documents are read by the index endpoints, not by the EOD scopes."""
    taiex = uuid7()
    test_session.add_all(
        [
            index_reference_dataset("hk_index_constituents", "index_constituents"),
            index_reference_dataset("hk_index_changes", "index_constituent_changes"),
            dataset("tw_twse_index_eod", market="TW", asset_class="index", schema_id="market_eod"),
            instrument(taiex, "^TWII", asset_class="index"),
            eod(taiex, date(2026, 11, 20), "27000"),
        ]
    )
    await test_session.commit()

    response = await client.get("/api/v1/serve/eod", params={"instruments": "TW:^TWII"})
    assert response.status_code == 200, response.text
    assert (await client.get("/api/v1/serve/datasets")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["source", "market", "frequency", "version", "duplicate"])
async def test_a_wrongly_declared_index_reference_dataset_fails_closed(
    client: AsyncClient, test_session, fault
):
    value = index_reference_dataset("hk_index_constituents", "index_constituents")
    if fault == "source":
        value.config.update(allowed_sources=["fmp"])
    elif fault == "market":
        value.market = "TW"
        value.config["defaults"]["market"] = "TW"
    elif fault == "frequency":
        value.frequency = "minute"
    elif fault == "version":
        value.config.update(accepted_schema_versions=[1, 2])
    else:
        test_session.add(index_reference_dataset("hk_index_constituents_2", "index_constituents"))
    test_session.add(value)
    await test_session.commit()

    assert_error(await client.get("/api/v1/serve/datasets"), 503, "SERVE_CONFIGURATION_INVALID")


@pytest.mark.asyncio
async def test_internally_consistent_unsupported_active_scope_fails_closed(
    client: AsyncClient, test_session
):
    test_session.add(
        dataset("cn_equity_eod", market="CN", asset_class="equity", schema_id="market_eod")
    )
    await test_session.commit()

    response = await client.get("/api/v1/serve/datasets")

    assert_error(response, 503, "SERVE_CONFIGURATION_INVALID")
    assert "CN" not in response.text


@pytest.mark.asyncio
async def test_instruments_search_facets_sort_pagination_and_domain_coverage(
    client: AsyncClient, test_session
):
    first_id = UUID("11111111-1111-1111-1111-111111111111")
    second_id = UUID("22222222-2222-2222-2222-222222222222")
    etf_id = UUID("33333333-3333-3333-3333-333333333333")
    hidden_id = UUID("44444444-4444-4444-4444-444444444444")
    partial_id = UUID("55555555-5555-5555-5555-555555555555")
    test_session.add_all(
        [
            dataset("tw_equity_eod", market="TW", asset_class="equity", schema_id="market_eod"),
            dataset(
                "tw_equity_minute",
                market="TW",
                asset_class="equity",
                schema_id="market_minute",
            ),
            dataset("tw_etf_minute", market="TW", asset_class="etf", schema_id="market_minute"),
            instrument(first_id, "2330", name="台積電"),
            instrument(second_id, "2317", name="鴻海"),
            instrument(etf_id, "0050", asset_class="etf", name="元大台灣50"),
            instrument(hidden_id, "BTC", market="CRYPTO", asset_class="crypto"),
            instrument(partial_id, "PART", name="Partial stats"),
            InstrumentStats(
                instrument_id=first_id,
                eod_first_date=date(2020, 1, 2),
                eod_latest_date=date(2026, 9, 18),
                eod_latest_close=Decimal("1300"),
                minute_first_bar_at=datetime(2026, 9, 1, 1, tzinfo=timezone.utc),
                minute_latest_bar_at=datetime(2026, 9, 18, 5, 30, tzinfo=timezone.utc),
                minute_latest_close=Decimal("1301"),
                updated_at=utc_now(),
            ),
            InstrumentStats(
                instrument_id=etf_id,
                # Legacy EOD fields must not leak into an unsupported EOD domain.
                eod_first_date=date(2020, 1, 2),
                eod_latest_date=date(2026, 9, 18),
                eod_latest_close=Decimal("200"),
                minute_first_bar_at=datetime(2026, 9, 1, 1, tzinfo=timezone.utc),
                minute_latest_bar_at=datetime(2026, 9, 18, 5, 30, tzinfo=timezone.utc),
                minute_latest_close=Decimal("201"),
                updated_at=utc_now(),
            ),
            InstrumentStats(
                instrument_id=partial_id,
                eod_latest_date=date(2026, 9, 18),
                eod_latest_close=Decimal("150"),
                minute_latest_bar_at=datetime(2026, 9, 18, 5, 30, tzinfo=timezone.utc),
                minute_latest_close=Decimal("151"),
                updated_at=utc_now(),
            ),
        ]
    )
    await test_session.commit()

    response = await client.get(
        "/api/v1/serve/instruments?q=２３３０&has_eod=true&sort_by=eod_latest_close&sort_dir=desc&page=1&page_size=1"
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["pagination"]["total_records"] == 1
    assert payload["data"][0]["symbol"] == "2330"
    assert payload["data"][0]["coverage"]["eod"]["latest_close"] == "1300.00000000"
    assert payload["data"][0]["coverage"]["minute"]["latest_close"] == "1301.00000000"
    assert payload["facets"] == {
        "markets": ["TW"],
        "asset_classes": ["equity", "etf"],
        "statuses": ["active"],
    }

    sorted_response = await client.get(
        "/api/v1/serve/instruments?sort_by=eod_latest_close&sort_dir=asc&page_size=4"
    )
    assert [item["symbol"] for item in sorted_response.json()["data"]] == [
        "2330",
        "2317",
        "0050",
        "PART",
    ]
    assert sorted_response.json()["data"][2]["coverage"]["eod"] is None
    assert sorted_response.json()["data"][3]["coverage"] == NO_COVERAGE

    minute_sorted = await client.get(
        "/api/v1/serve/instruments?sort_by=minute_latest_close&sort_dir=asc&page_size=4"
    )
    assert [item["symbol"] for item in minute_sorted.json()["data"]] == [
        "0050",
        "2330",
        "2317",
        "PART",
    ]
    no_eod = await client.get("/api/v1/serve/instruments?has_eod=false&page_size=4")
    assert [item["symbol"] for item in no_eod.json()["data"]] == ["2317", "0050", "PART"]
    no_minute = await client.get("/api/v1/serve/instruments?has_minute=false&page_size=4")
    assert [item["symbol"] for item in no_minute.json()["data"]] == ["2317", "PART"]

    etf = await client.get(f"/api/v1/serve/instruments/{etf_id}")
    assert etf.json()["data"]["coverage"]["eod"] is None
    assert etf.json()["data"]["coverage"]["minute"] is not None
    assert_error(
        await client.get(f"/api/v1/serve/instruments/{hidden_id}"), 404, "INSTRUMENT_NOT_FOUND"
    )


@pytest.mark.asyncio
async def test_all_coverage_sorts_mask_inactive_partial_and_missing_stats(
    client: AsyncClient, test_session
):
    tw_equity_id = UUID("10000000-0000-0000-0000-000000000001")
    tw_etf_id = UUID("20000000-0000-0000-0000-000000000002")
    us_equity_id = UUID("30000000-0000-0000-0000-000000000003")
    partial_id = UUID("40000000-0000-0000-0000-000000000004")
    empty_id = UUID("50000000-0000-0000-0000-000000000005")
    test_session.add_all(
        [
            dataset("us_equity_eod", market="US", asset_class="equity", schema_id="market_eod"),
            dataset("tw_equity_eod", market="TW", asset_class="equity", schema_id="market_eod"),
            dataset(
                "tw_equity_minute",
                market="TW",
                asset_class="equity",
                schema_id="market_minute",
            ),
            dataset("tw_etf_minute", market="TW", asset_class="etf", schema_id="market_minute"),
            instrument(tw_equity_id, "TW_EQ"),
            instrument(tw_etf_id, "TW_ETF", asset_class="etf"),
            instrument(us_equity_id, "US_EQ", market="US"),
            instrument(partial_id, "PART"),
            instrument(empty_id, "EMPTY"),
            InstrumentStats(
                instrument_id=tw_equity_id,
                eod_first_date=date(2020, 1, 2),
                eod_latest_date=date(2026, 9, 18),
                eod_latest_close=Decimal("100"),
                minute_first_bar_at=datetime(2026, 9, 1, 1, tzinfo=timezone.utc),
                minute_latest_bar_at=datetime(2026, 9, 18, 5, 30, tzinfo=timezone.utc),
                minute_latest_close=Decimal("100"),
                updated_at=utc_now(),
            ),
            InstrumentStats(
                instrument_id=tw_etf_id,
                eod_first_date=date(2019, 1, 2),
                eod_latest_date=date(2026, 9, 19),
                eod_latest_close=Decimal("50"),
                minute_first_bar_at=datetime(2026, 9, 2, 1, tzinfo=timezone.utc),
                minute_latest_bar_at=datetime(2026, 9, 17, 5, 30, tzinfo=timezone.utc),
                minute_latest_close=Decimal("50"),
                updated_at=utc_now(),
            ),
            InstrumentStats(
                instrument_id=us_equity_id,
                eod_first_date=date(2021, 1, 2),
                eod_latest_date=date(2026, 9, 17),
                eod_latest_close=Decimal("75"),
                minute_first_bar_at=datetime(2026, 8, 1, 1, tzinfo=timezone.utc),
                minute_latest_bar_at=datetime(2026, 9, 19, 5, 30, tzinfo=timezone.utc),
                minute_latest_close=Decimal("25"),
                updated_at=utc_now(),
            ),
            InstrumentStats(
                instrument_id=partial_id,
                eod_latest_date=date(2026, 9, 20),
                eod_latest_close=Decimal("10"),
                minute_latest_bar_at=datetime(2026, 9, 20, 5, 30, tzinfo=timezone.utc),
                minute_latest_close=Decimal("10"),
                updated_at=utc_now(),
            ),
        ]
    )
    await test_session.commit()

    expected_orders = {
        "eod_first_date": {
            "asc": ["TW_EQ", "US_EQ", "TW_ETF", "PART", "EMPTY"],
            "desc": ["US_EQ", "TW_EQ", "TW_ETF", "PART", "EMPTY"],
        },
        "eod_latest_date": {
            "asc": ["US_EQ", "TW_EQ", "TW_ETF", "PART", "EMPTY"],
            "desc": ["TW_EQ", "US_EQ", "TW_ETF", "PART", "EMPTY"],
        },
        "eod_latest_close": {
            "asc": ["US_EQ", "TW_EQ", "TW_ETF", "PART", "EMPTY"],
            "desc": ["TW_EQ", "US_EQ", "TW_ETF", "PART", "EMPTY"],
        },
        "minute_first_bar_at": {
            "asc": ["TW_EQ", "TW_ETF", "US_EQ", "PART", "EMPTY"],
            "desc": ["TW_ETF", "TW_EQ", "US_EQ", "PART", "EMPTY"],
        },
        "minute_latest_bar_at": {
            "asc": ["TW_ETF", "TW_EQ", "US_EQ", "PART", "EMPTY"],
            "desc": ["TW_EQ", "TW_ETF", "US_EQ", "PART", "EMPTY"],
        },
        "minute_latest_close": {
            "asc": ["TW_ETF", "TW_EQ", "US_EQ", "PART", "EMPTY"],
            "desc": ["TW_EQ", "TW_ETF", "US_EQ", "PART", "EMPTY"],
        },
    }
    for sort_by, directions in expected_orders.items():
        for sort_dir, expected in directions.items():
            response = await client.get(
                "/api/v1/serve/instruments",
                params={"sort_by": sort_by, "sort_dir": sort_dir, "page_size": 5},
            )
            assert response.status_code == 200
            assert [item["symbol"] for item in response.json()["data"]] == expected

    payload = (await client.get("/api/v1/serve/instruments?sort_by=symbol&page_size=5")).json()[
        "data"
    ]
    by_symbol = {item["symbol"]: item["coverage"] for item in payload}
    assert by_symbol["TW_ETF"]["eod"] is None
    assert by_symbol["US_EQ"]["minute"] is None
    assert by_symbol["PART"] == NO_COVERAGE
    assert by_symbol["EMPTY"] == NO_COVERAGE


@pytest.mark.asyncio
async def test_eod_requires_scope_and_distinguishes_unsupported_from_empty(
    client: AsyncClient, test_session
):
    equity_id, etf_id = uuid7(), uuid7()
    test_session.add_all(
        [
            dataset("tw_equity_eod", market="TW", asset_class="equity", schema_id="market_eod"),
            dataset("tw_etf_minute", market="TW", asset_class="etf", schema_id="market_minute"),
            instrument(equity_id, "2330"),
            instrument(etf_id, "0050", asset_class="etf"),
        ]
    )
    await test_session.commit()

    assert_error(await client.get("/api/v1/serve/eod"), 422, "QUERY_SCOPE_REQUIRED")
    assert_error(
        await client.get(f"/api/v1/serve/eod?instruments={etf_id}"),
        422,
        "DATASET_NOT_AVAILABLE",
    )
    empty = await client.get(f"/api/v1/serve/eod?instruments={equity_id}")
    assert empty.status_code == 200
    assert empty.json()["data"] == []


@pytest.mark.asyncio
async def test_eod_cursor_is_stable_and_rejects_scope_changes(client: AsyncClient, test_session):
    instrument_id = uuid7()
    test_session.add_all(
        [
            dataset("us_equity_eod", market="US", asset_class="equity", schema_id="market_eod"),
            instrument(instrument_id, "AAPL", market="US"),
            eod(instrument_id, date(2026, 9, 18), "250"),
            eod(instrument_id, date(2026, 9, 17), "249"),
        ]
    )
    await test_session.commit()

    first = await client.get(f"/api/v1/serve/eod?instruments={instrument_id}&page_size=1")
    assert first.json()["data"][0]["trade_date"] == "2026-09-18"
    cursor = first.json()["pagination"]["next_cursor"]
    second = await client.get(
        f"/api/v1/serve/eod?instruments={instrument_id}&page_size=1&cursor={cursor}"
    )
    assert second.json()["data"][0]["trade_date"] == "2026-09-17"
    assert_error(
        await client.get(
            f"/api/v1/serve/eod?instruments={instrument_id}&start_date=2026-09-18&cursor={cursor}"
        ),
        422,
        "INVALID_CURSOR",
    )
    assert_error(
        await client.get(f"/api/v1/serve/eod?instruments={instrument_id}&cursor=%%%"),
        422,
        "INVALID_CURSOR",
    )


@pytest.mark.asyncio
async def test_eod_rows_carry_currency_and_name_no_other_field_source(
    client: AsyncClient, test_session
):
    """``field_sources`` is null unless a value is not the row source's own."""
    instrument_id = uuid7()
    stored_empty = eod(instrument_id, date(2026, 9, 17), "249")
    stored_empty.field_sources = {}
    test_session.add_all(
        [
            dataset("us_equity_eod", market="US", asset_class="equity", schema_id="market_eod"),
            instrument(instrument_id, "AAPL", market="US"),
            eod(instrument_id, date(2026, 9, 18), "250"),
            stored_empty,
        ]
    )
    await test_session.commit()

    response = await client.get(f"/api/v1/serve/eod?instruments={instrument_id}")
    assert response.status_code == 200, response.text
    assert [
        (row["trade_date"], row["currency"], row["source"], row["field_sources"])
        for row in response.json()["data"]
    ] == [
        ("2026-09-18", "USD", "secret_provider", None),
        ("2026-09-17", "USD", "secret_provider", None),
    ]


def test_cursor_decoder_rejects_non_urlsafe_base64_alphabet() -> None:
    with pytest.raises(HTTPException) as exc_info:
        serve_service._decode_cursor("abc+def")

    assert exc_info.value.status_code == 422
    assert exc_info.value.detail["code"] == "INVALID_CURSOR"


@pytest.mark.asyncio
async def test_eod_market_symbol_validation_is_atomic(client: AsyncClient, test_session):
    instrument_id = uuid7()
    test_session.add_all(
        [
            dataset("us_equity_eod", market="US", asset_class="equity", schema_id="market_eod"),
            instrument(instrument_id, "AAPL", market="US"),
        ]
    )
    await test_session.commit()

    assert_error(await client.get("/api/v1/serve/eod?market="), 422, "QUERY_SCOPE_REQUIRED")
    assert_error(await client.get("/api/v1/serve/eod?market=%20%20"), 422, "QUERY_SCOPE_REQUIRED")

    missing = await client.get("/api/v1/serve/eod?instruments=US:AAPL,US:MISSING")
    assert_error(missing, 404, "INSTRUMENT_NOT_FOUND")
    assert missing.json()["detail"]["details"] == {"inputs": ["US:MISSING"]}
    assert_error(
        await client.get(
            "/api/v1/serve/eod?instruments=" + ",".join(f"US:S{i}" for i in range(51))
        ),
        422,
        "INVALID_SYMBOLS",
    )
    assert_error(
        await client.get(f"/api/v1/serve/eod?instruments={instrument_id}&market=US"),
        422,
        "QUERY_SCOPE_REQUIRED",
    )
    assert_error(await client.get("/api/v1/serve/eod?instruments=AAPL"), 422, "INVALID_SYMBOLS")


@pytest.mark.asyncio
async def test_minute_default_range_and_cursor_freeze_latest_available_window(
    client: AsyncClient, test_session
):
    instrument_id = uuid7()
    test_session.add_all(
        [
            dataset(
                "tw_equity_minute",
                market="TW",
                asset_class="equity",
                schema_id="market_minute",
            ),
            instrument(instrument_id, "2330"),
            minute(instrument_id, datetime(2026, 3, 31, 5, 30, tzinfo=timezone.utc), "1301"),
            minute(instrument_id, datetime(2026, 3, 31, 5, 29, tzinfo=timezone.utc), "1300"),
        ]
    )
    await test_session.commit()

    first = await client.get(f"/api/v1/serve/minute?instrument_id={instrument_id}&page_size=1")
    payload = first.json()
    assert payload["range"] == {
        "start_date": "2026-02-28",
        "end_date": "2026-03-31",
        "anchor": "latest_available",
    }
    assert payload["data"][0]["bar_start_time"].endswith("Z")
    cursor = payload["pagination"]["next_cursor"]
    second = await client.get(
        f"/api/v1/serve/minute?instrument_id={instrument_id}&page_size=1&cursor={cursor}"
    )
    assert second.json()["range"] == payload["range"]
    assert second.json()["data"][0]["close"] == "1300.00000000"


@pytest.mark.asyncio
async def test_minute_range_semantics_include_leap_day_boundary(client: AsyncClient, test_session):
    instrument_id = uuid7()
    test_session.add_all(
        [
            dataset(
                "tw_equity_minute",
                market="TW",
                asset_class="equity",
                schema_id="market_minute",
            ),
            instrument(instrument_id, "2330"),
        ]
    )
    await test_session.commit()

    accepted = await client.get(
        f"/api/v1/serve/minute?instrument_id={instrument_id}&start_date=2024-02-29&end_date=2029-02-28"
    )
    assert accepted.status_code == 200
    assert accepted.json()["range"] == {
        "start_date": None,
        "end_date": None,
        "anchor": "explicit",
    }
    assert_error(
        await client.get(
            f"/api/v1/serve/minute?instrument_id={instrument_id}&start_date=2024-02-29&end_date=2029-03-01"
        ),
        422,
        "INVALID_DATE_RANGE",
    )
    assert_error(
        await client.get(
            f"/api/v1/serve/minute?instrument_id={instrument_id}&start_date=2026-01-01"
        ),
        422,
        "INVALID_DATE_RANGE",
    )

    upper_bound = await client.get(
        f"/api/v1/serve/minute?instrument_id={instrument_id}&start_date=9999-01-01&end_date=9999-01-01"
    )
    assert upper_bound.status_code == 200
    assert upper_bound.json()["range"] == {
        "start_date": None,
        "end_date": None,
        "anchor": "explicit",
    }

    for forged_start, forged_end in (
        ("2000-01-01", "2026-01-01"),
        ("2026-01-02", "2026-01-01"),
    ):
        forged_cursor = serve_service._encode_cursor(
            {
                "v": 1,
                "kind": "minute",
                "instrument_id": str(instrument_id),
                "start_date": forged_start,
                "end_date": forged_end,
                "anchor": "explicit",
                "last_bar_start_time": "2026-01-01T00:00:00+00:00",
            }
        )
        assert_error(
            await client.get(
                f"/api/v1/serve/minute?instrument_id={instrument_id}&cursor={forged_cursor}"
            ),
            422,
            "INVALID_CURSOR",
        )


@pytest.mark.asyncio
async def test_minute_no_data_has_empty_resolved_range(client: AsyncClient, test_session):
    instrument_id = uuid7()
    test_session.add_all(
        [
            dataset("tw_etf_minute", market="TW", asset_class="etf", schema_id="market_minute"),
            instrument(instrument_id, "0050", asset_class="etf"),
        ]
    )
    await test_session.commit()

    response = await client.get(f"/api/v1/serve/minute?instrument_id={instrument_id}")
    assert response.status_code == 200
    assert response.json()["data"] == []
    assert response.json()["range"] == {
        "start_date": None,
        "end_date": None,
        "anchor": "latest_available",
    }


SERVE_ROUTE_URLS = {
    "/api/v1/serve/datasets": "/api/v1/serve/datasets",
    "/api/v1/serve/instruments": "/api/v1/serve/instruments",
    "/api/v1/serve/instruments/resolve": "/api/v1/serve/instruments/resolve?symbols=TW:2330",
    "/api/v1/serve/instruments/{instrument_id}": (
        "/api/v1/serve/instruments/11111111-1111-1111-1111-111111111111"
    ),
    "/api/v1/serve/eod": "/api/v1/serve/eod?instruments=11111111-1111-1111-1111-111111111111",
    "/api/v1/serve/eod/latest": (
        "/api/v1/serve/eod/latest?instruments=11111111-1111-1111-1111-111111111111"
    ),
    "/api/v1/serve/eod/bias-ratios": "/api/v1/serve/eod/bias-ratios?instruments=TW:2330",
    "/api/v1/serve/minute": (
        "/api/v1/serve/minute?instrument_id=11111111-1111-1111-1111-111111111111"
    ),
    "/api/v1/serve/futures/eod": "/api/v1/serve/futures/eod",
    "/api/v1/serve/futures/contracts": "/api/v1/serve/futures/contracts",
    "/api/v1/serve/exchange-quotes": "/api/v1/serve/exchange-quotes?instruments=HK:700",
    "/api/v1/serve/institutional-flows": "/api/v1/serve/institutional-flows?symbols=2330",
    "/api/v1/serve/institutional-flows/summary": "/api/v1/serve/institutional-flows/summary",
    "/api/v1/serve/corporate-actions": "/api/v1/serve/corporate-actions?instruments=US:NVDA",
    "/api/v1/serve/institutional-flows/rankings": (
        "/api/v1/serve/institutional-flows/rankings?trade_date=2026-11-20"
    ),
    "/api/v1/serve/indexes": "/api/v1/serve/indexes",
    "/api/v1/serve/indexes/{code}/constituents": "/api/v1/serve/indexes/00001.00/constituents",
    "/api/v1/serve/indexes/{code}/changes": "/api/v1/serve/indexes/00001.00/changes",
    "/api/v1/serve/classifications/hsics": "/api/v1/serve/classifications/hsics",
    "/api/v1/serve/intraday/bars": (
        "/api/v1/serve/intraday/bars?instrument_id=11111111-1111-1111-1111-111111111111"
    ),
    "/api/v1/serve/intraday/ticks": (
        "/api/v1/serve/intraday/ticks?instrument_id=11111111-1111-1111-1111-111111111111"
    ),
    "/api/v1/serve/intraday/downloads": (
        "/api/v1/serve/intraday/downloads?instrument_id=11111111-1111-1111-1111-111111111111"
        "&month=2026-07"
    ),
    "/api/v1/serve/panels": "/api/v1/serve/panels",
    "/api/v1/serve/panels/{table}": "/api/v1/serve/panels/margin_transactions?symbol=2330",
    "/api/v1/serve/calendar": "/api/v1/serve/calendar?market=TW",
    "/api/v1/serve/calendar/years/{market}/{year}": "/api/v1/serve/calendar/years/TW/2026",
    "/api/v1/serve/market-freshness": "/api/v1/serve/market-freshness",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("url", sorted(SERVE_ROUTE_URLS.values()))
async def test_serve_routes_require_key_when_auth_enabled(
    client: AsyncClient, test_session, monkeypatch, url
):
    settings = get_settings()
    monkeypatch.setattr(settings, "SERVE_REQUIRE_AUTH", True)
    _, key = await create_api_key(
        test_session,
        owner="serve-test",
        tier="standard",
        scopes=["serve"],
        rate_limit_requests=100,
        rate_limit_window=60,
        page_size_limit=1000,
        kind="serve",
        name="serve-test",
        role=None,
        commit=False,
    )
    assert (await client.get(url)).status_code == 401
    authorized = await client.get(url, headers={settings.API_KEY_HEADER: key})
    if url.startswith("/api/v1/serve/intraday/downloads"):
        # Downloads also need their own scope, which a plain Serve key lacks.
        assert authorized.status_code == 403
    else:
        assert authorized.status_code not in {401, 403, 500}


@pytest.mark.asyncio
@pytest.mark.parametrize("require_auth", [True, False])
async def test_serve_rejects_an_invalid_key_even_when_auth_is_optional(
    client: AsyncClient, monkeypatch, require_auth
):
    settings = get_settings()
    monkeypatch.setattr(settings, "SERVE_REQUIRE_AUTH", require_auth)
    response = await client.get(
        "/api/v1/serve/instruments",
        headers={settings.API_KEY_HEADER: "anything"},
    )
    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "API_KEY_INVALID"


@pytest.mark.asyncio
async def test_serve_page_size_limit_uses_each_route_effective_default(
    client: AsyncClient, test_session, monkeypatch
):
    settings = get_settings()
    monkeypatch.setattr(settings, "SERVE_REQUIRE_AUTH", True)
    _, key = await create_api_key(
        test_session,
        owner="serve-page-size-test",
        tier="standard",
        scopes=["serve"],
        rate_limit_requests=100,
        rate_limit_window=60,
        page_size_limit=50,
        kind="serve",
        name="serve-page-size-test",
        role=None,
        commit=False,
    )
    headers = {settings.API_KEY_HEADER: key}

    assert (await client.get("/api/v1/serve/instruments", headers=headers)).status_code == 200
    for path in (
        "/api/v1/serve/eod",
        "/api/v1/serve/minute?instrument_id=11111111-1111-1111-1111-111111111111",
        "/api/v1/serve/futures/eod",
        "/api/v1/serve/calendar?market=TW",
    ):
        response = await client.get(path, headers=headers)
        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "PAGE_SIZE_EXCEEDS_KEY_LIMIT"
        assert response.json()["detail"]["details"]["limit"] == 50
        allowed = await client.get(
            f"{path}{'&' if '?' in path else '?'}page_size=50", headers=headers
        )
        assert allowed.status_code != 400


@pytest.mark.asyncio
async def test_unpaginated_serve_routes_ignore_page_size_limit(
    client: AsyncClient, test_session, monkeypatch
):
    settings = get_settings()
    monkeypatch.setattr(settings, "SERVE_REQUIRE_AUTH", True)
    _, key = await create_api_key(
        test_session,
        owner="serve-unpaginated-test",
        tier="standard",
        scopes=["serve"],
        rate_limit_requests=100,
        rate_limit_window=60,
        page_size_limit=1,
        kind="serve",
        name="serve-unpaginated-test",
        role=None,
        commit=False,
    )
    headers = {settings.API_KEY_HEADER: key}
    responses = [
        await client.get("/api/v1/serve/datasets", headers=headers),
        await client.get(
            "/api/v1/serve/instruments/11111111-1111-1111-1111-111111111111",
            headers=headers,
        ),
        await client.get("/api/v1/serve/calendar/years/TW/2026", headers=headers),
        await client.get("/api/v1/serve/market-freshness", headers=headers),
    ]
    assert all(response.status_code != 400 for response in responses)


@pytest.mark.asyncio
async def test_openapi_publishes_exactly_the_current_serve_routes(client: AsyncClient):
    paths = (await client.get("/openapi.json")).json()["paths"]
    serve_paths = {path for path in paths if path.startswith("/api/v1/serve/")}
    assert serve_paths == set(SERVE_ROUTE_URLS)


@pytest.mark.asyncio
async def test_two_datasets_may_share_a_canonical_scope_and_count_their_own_writes(
    client: AsyncClient, test_session
):
    from app.models.registry import IngestionRun, UniverseMember, UniverseRelease

    # Index groups fetched at different times write the same market and asset class.
    test_session.add(
        dataset("us_index_eod", market="US", asset_class="index", schema_id="market_eod")
    )
    test_session.add(
        dataset("us_dollar_index_eod", market="US", asset_class="index", schema_id="market_eod")
    )
    await test_session.flush()
    gspc, dxy = uuid7(), uuid7()
    test_session.add(instrument(gspc, "^GSPC", market="US", asset_class="index"))
    test_session.add(instrument(dxy, "DX-Y.NYB", market="US", asset_class="index"))
    # Each dataset writes the members its releases list.
    for key, symbol in (("us_index_eod", "^GSPC"), ("us_dollar_index_eod", "DX-Y.NYB")):
        release = UniverseRelease(
            dataset_key=key,
            provider="fmp",
            effective_date=date(2026, 11, 20),
            observed_at=utc_now(),
            source_timezone="America/New_York",
            evidence=[{"url": "https://example.test/universe", "sha256": "a" * 64}],
            member_sha256="b" * 64,
            semantic_member_sha256="b" * 64,
            member_count=1,
            change_count=0,
            change_ratio=Decimal(0),
            status="published",
        )
        test_session.add(release)
        await test_session.flush()
        test_session.add(
            UniverseMember(
                release_id=release.release_id,
                member_key=symbol,
                symbol=symbol,
                provider_symbol=symbol,
                exchange="INDEX",
                currency="USD",
                asset_class="index",
                mapping_status="mapped",
            )
        )
    runs = {}
    for key in ("us_index_eod", "us_dollar_index_eod"):
        run = IngestionRun(
            run_id=uuid7(),
            dataset_key=key,
            source="secret_provider",
            status="completed",
            raw_records=1,
            total_records=1,
            success_records=1,
            failed_records=0,
        )
        test_session.add(run)
        runs[key] = run.run_id
    await test_session.flush()
    rows = [
        eod(gspc, date(2026, 11, 20)),
        eod(gspc, date(2026, 11, 23)),
        eod(dxy, date(2026, 11, 23)),
    ]
    for row, key in zip(rows, ("us_index_eod", "us_index_eod", "us_dollar_index_eod")):
        row.run_id = runs[key]
        test_session.add(row)
    await test_session.commit()

    response = await client.get("/api/v1/serve/datasets")

    assert response.status_code == 200
    coverage = {
        item["dataset_key"]: item["coverage"]
        for item in response.json()["data"]
        if item["asset_class"] == "index"
    }
    assert coverage == {
        "us_index_eod": {
            "coverage_start_date": "2026-11-20",
            "coverage_end_date": "2026-11-23",
            "instrument_count": 1,
        },
        "us_dollar_index_eod": {
            "coverage_start_date": "2026-11-23",
            "coverage_end_date": "2026-11-23",
            "instrument_count": 1,
        },
    }
    # Reads go by market and asset class: both datasets' rows are served alike.
    bars = await client.get("/api/v1/serve/eod", params={"instruments": "US:^GSPC,US:DX-Y.NYB"})
    assert bars.status_code == 200
    assert {row["symbol"] for row in bars.json()["data"]} == {"^GSPC", "DX-Y.NYB"}
