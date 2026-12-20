"""Serve reads of canonical panel tables: index first, one symbol over dates or one date."""

from __future__ import annotations

import copy
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from typing import Any

import pyarrow as pa
import pytest
from httpx import AsyncClient

from app.api.deps import reset_source_rate_limit_state
from app.config import get_settings
from app.models.canonical import PanelPartition
from app.panel_dictionary import load_panel_dictionary, parse_panel_dictionary
from app.services import intraday_reads, serve, serve_intraday, serve_panels
from app.services import panel_partitions as store
from app.services.api_keys import create_api_key
from app.services.intraday_partitions import delete_superseded
from app.services.object_storage import ObjectStorageConfigError
from app.utils import uuid7
from tests.intraday_support import Stores
from tests.test_serve_api import dataset, instrument

EARLY, LATE = "tw_market_panel_early", "tw_market_panel_late"
RATIOS = load_panel_dictionary().table("price_earning_ratio")
MARGIN = load_panel_dictionary().table("margin_transactions")
D1, D2, D3 = date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8)
N1, N2, N3 = date(2026, 11, 26), date(2026, 11, 27), date(2026, 11, 30)
FETCHED = datetime(2026, 12, 8, 12, 30, tzinfo=timezone.utc)
PUBLISHED = datetime(2026, 12, 8, 10, 15, tzinfo=timezone.utc)


@pytest.fixture
def stores(monkeypatch) -> Iterator[Stores]:
    stores = Stores()
    serve_intraday.reset_read_state()
    serve_panels.reset_read_state()
    monkeypatch.setattr(serve_panels, "canonical_reader", lambda: stores.canonical)
    yield stores
    serve_intraday.reset_read_state()
    serve_panels.reset_read_state()


@pytest.fixture
async def key(test_session) -> dict[str, str]:
    reset_source_rate_limit_state()
    _, plaintext = await create_api_key(
        test_session,
        owner="panel-test",
        tier="standard",
        scopes=["serve"],
        rate_limit_requests=100,
        rate_limit_window=60,
        page_size_limit=5000,
        kind="serve",
        name="panel-test",
        role=None,
        commit=False,
    )
    return {get_settings().API_KEY_HEADER: plaintext}


def panel_dataset(key: str, *, active: bool = True):
    value = dataset(key, market="TW", asset_class="equity", schema_id="panel_table", active=active)
    value.config["allowed_sources"] = ["finlab"]
    return value


@pytest.fixture
async def panels(test_session):
    """Both panel datasets active, with 2330 a known equity."""
    instrument_id = uuid7()
    test_session.add_all(
        [panel_dataset(EARLY), panel_dataset(LATE), instrument(instrument_id, "2330", name="TSMC")]
    )
    await test_session.commit()
    return instrument_id


def day_rows(table, data_date: date, values: dict[str, dict[str, Any]]) -> pa.Table:
    fields = [field.field for field in table.fields]
    columns: dict[str, list] = {
        "data_date": [data_date] * len(values),
        "symbol": list(values),
        "source_label": [f"{symbol} 名稱" for symbol in values],
        **{name: [row.get(name) for row in values.values()] for name in fields},
    }
    return pa.table(columns, schema=store.row_schema(table))


async def stored_date(
    session,
    stores: Stores,
    table,
    data_date: date,
    values: dict[str, dict[str, Any]],
    *,
    fetched_at: datetime = FETCHED,
) -> PanelPartition:
    """Store one table's date the way the Worker leaves it: a day object and its index row."""
    rows = day_rows(table, data_date, values)
    row = PanelPartition(
        dataset_key=table.dataset_key,
        table_name=table.table,
        data_date=data_date,
        row_count=rows.num_rows,
        source="finlab",
        rows_digest=store.rows_digest(rows),
        layout_sha256=table.layout_sha256(),
        mapping_sha256=table.mapping_sha256(),
        source_raw_sha256="a" * 64,
        source_rows_sha256="b" * 64,
        source_fetched_at=fetched_at,
        source_published_at=PUBLISHED,
    )
    if rows.num_rows:
        key = store.day_key(table.dataset_key, table.table, data_date)
        row.object_layout = "day"
        row.object_key = key
        row.object_etag = stores.canonical.write(
            key, store.encode_rows(rows), content_type=store.CONTENT_TYPE, expected_etag=None
        )
    session.add(row)
    await session.commit()
    return row


async def stored_again(
    session, stores: Stores, table, data_date: date, values: dict[str, dict[str, Any]]
) -> None:
    """Publish a stored date again the way the Worker does: a day object beside its month."""
    rows = day_rows(table, data_date, values)
    row = await session.get(PanelPartition, (table.dataset_key, table.table, data_date))
    row.row_count = rows.num_rows
    row.rows_digest = store.rows_digest(rows)
    row.object_layout = row.object_key = row.object_etag = None
    if rows.num_rows:
        row.object_layout = "day"
        row.object_key = store.day_key(table.dataset_key, table.table, data_date)
        row.object_etag = stores.canonical.write(
            row.object_key,
            store.encode_rows(rows),
            content_type=store.CONTENT_TYPE,
            expected_etag=None,
        )
    await session.commit()


async def merged(session, stores: Stores, table, *, year: int = 2026, month: int = 11) -> str:
    """Merge the table's month like the Worker's idle pass and return the month object's key."""
    superseded = await store.merge_month(
        session,
        stores.canonical,
        dataset_key=table.dataset_key,
        table=table.table,
        year=year,
        month=month,
    )
    await session.commit()
    delete_superseded(stores.canonical, superseded)
    return store.month_key(table.dataset_key, table.table, year, month)


async def november(session, stores: Stores) -> str:
    """Three November dates of two symbols in a month object, and one December day object."""
    for position, day in enumerate((N1, N2, N3)):
        await stored_date(
            session,
            stores,
            RATIOS,
            day,
            {"1101": ratios(11.0 + position), "2330": ratios(25.0 + position)},
        )
    key = await merged(session, stores, RATIOS)
    await stored_date(session, stores, RATIOS, D3, {"2330": ratios(26.3)})
    stores.r2.calls.clear()
    return key


def ratios(pe: float, pb: float | None = 1.5) -> dict[str, Any]:
    return {"pe_ratio": pe, "pb_ratio": pb, "dividend_yield_pct": 3.2}


async def get_rows(client: AsyncClient, key, table: str, **params):
    return await client.get(f"/api/v1/serve/panels/{table}", params=params, headers=key)


def assert_error(response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.json()["detail"]["code"] == code


@pytest.mark.asyncio
async def test_the_table_list_describes_each_active_table_its_fields_and_stored_dates(
    client, test_session, stores, panels
) -> None:
    await stored_date(test_session, stores, RATIOS, D2, {"2330": ratios(25.4)})
    await stored_date(test_session, stores, RATIOS, D3, {})

    response = await client.get("/api/v1/serve/panels")

    assert response.status_code == 200, response.text
    tables = {item["table"]: item for item in response.json()["data"]}
    assert set(tables) == {table.table for table in load_panel_dictionary().tables}
    ratio = tables["price_earning_ratio"]
    assert (ratio["dataset_key"], ratio["column_kind"]) == (EARLY, "security")
    assert ratio["name_zh"] == "本益比、殖利率及股價淨值比"
    assert [field["field"] for field in ratio["fields"]] == [
        "dividend_yield_pct",
        "pe_ratio",
        "pb_ratio",
    ]
    assert ratio["fields"][0] | {"description_en": "", "description_zh": ""} == {
        "field": "dividend_yield_pct",
        "type": "double",
        "unit": "percent",
        "description_en": "",
        "description_zh": "",
    }
    # A date published without rows is a stored date too.
    assert ratio["coverage"] == {
        "first_date": D2.isoformat(),
        "latest_date": D3.isoformat(),
        "dates": 2,
    }
    assert tables["margin_transactions"]["coverage"] is None
    margin = {field["field"]: field["unit"] for field in tables["margin_transactions"]["fields"]}
    assert (margin["margin_buy"], margin["margin_utilization_pct"]) == ("lot", "percent")


@pytest.mark.asyncio
async def test_only_tables_of_active_datasets_are_listed_or_readable(
    client, test_session, stores, key
) -> None:
    test_session.add_all([panel_dataset(EARLY), panel_dataset(LATE, active=False)])
    await test_session.commit()

    listed = (await client.get("/api/v1/serve/panels")).json()["data"]

    assert {item["table"] for item in listed} == {
        table.table for table in load_panel_dictionary().tables_for(EARLY)
    }
    assert_error(
        await get_rows(client, key, "margin_transactions", symbol="2330"),
        404,
        "PANEL_TABLE_NOT_FOUND",
    )
    assert_error(
        await get_rows(client, key, "no_such_table", symbol="2330"), 404, "PANEL_TABLE_NOT_FOUND"
    )


@pytest.mark.asyncio
async def test_a_symbol_is_served_over_dates_oldest_first_with_units_and_its_instrument(
    client, test_session, stores, key, panels
) -> None:
    await stored_date(
        test_session, stores, RATIOS, D1, {"1101": ratios(11.0), "2330": ratios(25.1)}
    )
    await stored_date(
        test_session, stores, RATIOS, D2, {"1101": ratios(11.2), "2330": ratios(25.4, pb=None)}
    )
    # A date the security has no value on has no row for it.
    await stored_date(test_session, stores, RATIOS, D3, {"1101": ratios(11.3)})

    response = await get_rows(
        client,
        key,
        "price_earning_ratio",
        symbol="2330",
        start_date=D1.isoformat(),
        end_date=D3.isoformat(),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["table"]["table"] == "price_earning_ratio"
    assert body["units"] == {
        "dividend_yield_pct": "percent",
        "pe_ratio": "ratio",
        "pb_ratio": "ratio",
    }
    assert body["range"] == {
        "start_date": D1.isoformat(),
        "end_date": D3.isoformat(),
        "anchor": "explicit",
    }
    assert [(row["data_date"], row["values"]["pe_ratio"]) for row in body["data"]] == [
        (D1.isoformat(), 25.1),
        (D2.isoformat(), 25.4),
    ]
    first, second = body["data"]
    assert first == {
        "data_date": D1.isoformat(),
        "symbol": "2330",
        "source_label": "2330 名稱",
        "instrument_id": str(panels),
        "values": {"dividend_yield_pct": 3.2, "pe_ratio": 25.1, "pb_ratio": 1.5},
        "source": "finlab",
        "source_fetched_at": "2026-12-08T12:30:00Z",
    }
    assert second["values"]["pb_ratio"] is None
    assert body["pagination"]["next_cursor"] is None


@pytest.mark.asyncio
async def test_without_dates_a_symbol_query_returns_the_latest_stored_date(
    client, test_session, stores, key, panels
) -> None:
    await stored_date(test_session, stores, RATIOS, D1, {"2330": ratios(25.1)})
    await stored_date(test_session, stores, RATIOS, D2, {"2330": ratios(25.4)})

    body = (await get_rows(client, key, "price_earning_ratio", symbol="2330")).json()

    assert body["range"] == {
        "start_date": D2.isoformat(),
        "end_date": D2.isoformat(),
        "anchor": "latest_available",
    }
    assert [row["values"]["pe_ratio"] for row in body["data"]] == [25.4]

    # A table without data answers an empty page rather than an error.
    empty = (await get_rows(client, key, "price", symbol="2330")).json()
    assert (empty["data"], empty["range"]["start_date"]) == ([], None)


@pytest.mark.asyncio
async def test_one_date_is_served_across_symbols_in_symbol_order_page_by_page(
    client, test_session, stores, key, panels
) -> None:
    await stored_date(
        test_session,
        stores,
        RATIOS,
        D3,
        {"2330": ratios(26.3), "1101": ratios(11.3), "00400A": ratios(0.0), "2317": ratios(14.0)},
    )

    first = await get_rows(client, key, "price_earning_ratio", date=D3.isoformat(), page_size=3)

    assert first.status_code == 200, first.text
    page = first.json()
    assert [row["symbol"] for row in page["data"]] == ["00400A", "1101", "2317"]
    # Only a symbol that is exactly one TW equity or ETF names an instrument.
    assert [row["instrument_id"] for row in page["data"]] == [None, None, None]
    cursor = page["pagination"]["next_cursor"]
    assert cursor
    rest = (
        await get_rows(
            client, key, "price_earning_ratio", date=D3.isoformat(), page_size=3, cursor=cursor
        )
    ).json()
    assert [(row["symbol"], row["instrument_id"]) for row in rest["data"]] == [
        ("2330", str(panels))
    ]
    assert rest["pagination"]["next_cursor"] is None
    # A cursor belongs to the query it was issued for.
    assert_error(
        await get_rows(client, key, "price_earning_ratio", date=D2.isoformat(), cursor=cursor),
        422,
        "INVALID_CURSOR",
    )


@pytest.mark.asyncio
async def test_a_date_without_an_index_row_or_without_rows_is_an_empty_page(
    client, test_session, stores, key, panels
) -> None:
    await stored_date(test_session, stores, RATIOS, D3, {})

    for day in (D2, D3):
        body = (await get_rows(client, key, "price_earning_ratio", date=day.isoformat())).json()
        assert body["data"] == []
    # Nothing was read from the bucket for either.
    assert [name for name, _ in stores.r2.calls if name == "get"] == []


@pytest.mark.asyncio
async def test_fields_limit_the_returned_values_and_units(
    client, test_session, stores, key, panels
) -> None:
    await stored_date(
        test_session,
        stores,
        MARGIN,
        D3,
        {"2330": {"margin_buy": 520, "margin_balance": 27218, "note": "停止融券"}},
    )

    body = (
        await get_rows(
            client,
            key,
            "margin_transactions",
            date=D3.isoformat(),
            fields=["note", "margin_balance"],
        )
    ).json()

    # In the table's own field order, whatever order was asked.
    assert body["units"] == {"margin_balance": "lot", "note": "text"}
    assert body["data"][0]["values"] == {"margin_balance": 27218, "note": "停止融券"}

    unknown = await get_rows(
        client, key, "margin_transactions", date=D3.isoformat(), fields=["margin_balance", "nope"]
    )
    assert_error(unknown, 422, "INVALID_PARAMETER")
    assert "nope" in unknown.json()["detail"]["details"]["errors"][0]["reason"]


@pytest.mark.parametrize(
    ("params", "code"),
    [
        ({}, "QUERY_SCOPE_REQUIRED"),
        ({"symbol": "2330", "date": "2026-12-08"}, "QUERY_SCOPE_REQUIRED"),
        ({"symbol": "2330", "start_date": "2026-12-01"}, "INVALID_DATE_RANGE"),
        (
            {"date": "2026-12-08", "start_date": "2026-12-01", "end_date": "2026-12-08"},
            "INVALID_DATE_RANGE",
        ),
        (
            {"symbol": "2330", "start_date": "2026-12-08", "end_date": "2026-12-01"},
            "INVALID_DATE_RANGE",
        ),
        (
            {"symbol": "2330", "start_date": "2025-12-07", "end_date": "2026-12-08"},
            "INVALID_DATE_RANGE",
        ),
        ({"symbol": "2330", "cursor": "not-a-cursor!"}, "INVALID_CURSOR"),
    ],
)
@pytest.mark.asyncio
async def test_a_query_must_name_one_symbol_or_one_date_within_bounds(
    client, test_session, stores, key, panels, params, code
) -> None:
    await stored_date(test_session, stores, RATIOS, D3, {"2330": ratios(26.3)})

    assert_error(await get_rows(client, key, "price_earning_ratio", **params), 422, code)


@pytest.mark.asyncio
async def test_a_long_series_continues_with_a_cursor(
    client, test_session, stores, key, panels
) -> None:
    days = [date(2026, 11, 10) + timedelta(days=offset) for offset in range(5)]
    for position, day in enumerate(days):
        await stored_date(test_session, stores, RATIOS, day, {"2330": ratios(20.0 + position)})
    params = {"symbol": "2330", "start_date": days[0].isoformat(), "end_date": days[-1].isoformat()}

    first = (await get_rows(client, key, "price_earning_ratio", page_size=2, **params)).json()
    second = (
        await get_rows(
            client,
            key,
            "price_earning_ratio",
            page_size=2,
            cursor=first["pagination"]["next_cursor"],
            **params,
        )
    ).json()
    third = (
        await get_rows(
            client,
            key,
            "price_earning_ratio",
            page_size=2,
            cursor=second["pagination"]["next_cursor"],
            **params,
        )
    ).json()

    pages = [first, second, third]
    assert [[row["data_date"] for row in page["data"]] for page in pages] == [
        [days[0].isoformat(), days[1].isoformat()],
        [days[2].isoformat(), days[3].isoformat()],
        [days[4].isoformat()],
    ]
    assert third["pagination"]["next_cursor"] is None


@pytest.mark.asyncio
async def test_a_field_added_after_a_date_was_stored_is_null_for_that_date(
    client, test_session, stores, key, panels, monkeypatch
) -> None:
    await stored_date(test_session, stores, RATIOS, D3, {"2330": ratios(26.3)})
    # The dictionary gains a field; the stored date keeps its older columns.
    document = copy.deepcopy(load_panel_dictionary().model_dump(mode="json"))
    ratio = next(table for table in document["tables"] if table["table"] == "price_earning_ratio")
    ratio["fields"].append(
        {
            **ratio["fields"][0],
            "field": "forward_pe_ratio",
            "source_key": "price_earning_ratio:預估本益比",
        }
    )
    changed = parse_panel_dictionary(document)
    monkeypatch.setattr(serve_panels, "load_panel_dictionary", lambda: changed)
    monkeypatch.setattr(serve, "load_panel_dictionary", lambda: changed)

    body = (await get_rows(client, key, "price_earning_ratio", date=D3.isoformat())).json()

    assert body["data"][0]["values"] == {
        "dividend_yield_pct": 3.2,
        "pe_ratio": 26.3,
        "pb_ratio": 1.5,
        "forward_pe_ratio": None,
    }


@pytest.mark.asyncio
async def test_a_date_value_is_served_as_a_date_and_an_instant_in_utc(
    client, test_session, stores, key, panels, monkeypatch
) -> None:
    document = copy.deepcopy(load_panel_dictionary().model_dump(mode="json"))
    ratio = next(table for table in document["tables"] if table["table"] == "price_earning_ratio")
    template = ratio["fields"][0]
    ratio["fields"] += [
        {
            **template,
            "field": "auction_date",
            "source_key": "k:date",
            "type": "date32[day]",
            "unit": "date",
        },
        {
            **template,
            "field": "updated_at",
            "source_key": "k:updated",
            "type": "timestamp[us, tz=UTC]",
            "unit": "time",
        },
    ]
    changed = parse_panel_dictionary(document)
    monkeypatch.setattr(serve_panels, "load_panel_dictionary", lambda: changed)
    monkeypatch.setattr(serve, "load_panel_dictionary", lambda: changed)
    table = changed.table("price_earning_ratio")
    updated = datetime(2026, 12, 8, 9, 30, tzinfo=timezone.utc)
    values = {**ratios(26.3), "auction_date": date(2026, 12, 3), "updated_at": updated}
    await stored_date(test_session, stores, table, D3, {"2330": values})

    body = (
        await get_rows(
            client,
            key,
            "price_earning_ratio",
            date=D3.isoformat(),
            fields=["auction_date", "updated_at"],
        )
    ).json()

    # A date is not widened to a midnight without a zone.
    assert body["data"][0]["values"] == {
        "auction_date": "2026-12-03",
        "updated_at": "2026-12-08T09:30:00Z",
    }
    assert body["units"] == {"auction_date": "date", "updated_at": "time"}


@pytest.mark.asyncio
async def test_rows_always_need_a_key_and_the_table_list_follows_the_deployment(
    client, test_session, stores, panels
) -> None:
    response = await client.get(
        "/api/v1/serve/panels/price_earning_ratio", params={"symbol": "2330"}
    )

    assert_error(response, 401, "API_KEY_REQUIRED")
    assert (await client.get("/api/v1/serve/panels")).status_code == 200


@pytest.mark.asyncio
async def test_an_object_that_moved_under_the_index_is_a_temporary_error(
    client, test_session, stores, key, panels
) -> None:
    row = await stored_date(test_session, stores, RATIOS, D3, {"2330": ratios(26.3)})
    # A newer version is in the bucket but the index still names the old one.
    stores.canonical.write(
        row.object_key,
        store.encode_rows(day_rows(RATIOS, D3, {"2330": ratios(27.0)})),
        content_type=store.CONTENT_TYPE,
        expected_etag=row.object_etag,
    )

    response = await get_rows(client, key, "price_earning_ratio", date=D3.isoformat())

    assert_error(response, 503, "PANEL_DATA_CHANGING")
    assert response.headers["Retry-After"] == "5"


@pytest.mark.asyncio
async def test_storage_that_is_not_configured_is_reported_as_unavailable(
    client, test_session, stores, key, panels, monkeypatch
) -> None:
    await stored_date(test_session, stores, RATIOS, D3, {"2330": ratios(26.3)})

    def unconfigured():
        raise ObjectStorageConfigError("no canonical bucket")

    monkeypatch.setattr(serve_panels, "canonical_reader", unconfigured)

    assert_error(
        await get_rows(client, key, "price_earning_ratio", date=D3.isoformat()),
        503,
        "PANEL_STORAGE_UNAVAILABLE",
    )


@pytest.mark.asyncio
async def test_a_date_read_twice_comes_from_the_cache_of_its_version(
    client, test_session, stores, key, panels
) -> None:
    await stored_date(
        test_session, stores, RATIOS, D3, {"2330": ratios(26.3), "1101": ratios(11.3)}
    )

    for _ in range(2):
        response = await get_rows(client, key, "price_earning_ratio", date=D3.isoformat())
        assert response.status_code == 200

    assert len([name for name, _ in stores.r2.calls if name == "get"]) == 1


@pytest.mark.asyncio
async def test_an_active_panel_dataset_with_a_wrong_declaration_fails_closed(
    client, test_session, stores
) -> None:
    wrong = panel_dataset(EARLY)
    wrong.frequency = "minute"
    test_session.add(wrong)
    await test_session.commit()

    assert_error(await client.get("/api/v1/serve/panels"), 503, "SERVE_CONFIGURATION_INVALID")
    # Every Serve read depends on a consistent catalog.
    assert_error(await client.get("/api/v1/serve/datasets"), 503, "SERVE_CONFIGURATION_INVALID")


@pytest.mark.asyncio
async def test_an_active_panel_dataset_leaves_the_other_serve_reads_working(
    client, test_session, stores, panels
) -> None:
    response = await client.get("/api/v1/serve/datasets")

    assert response.status_code == 200, response.text
    # Panel tables are listed by their own endpoint, not as market datasets.
    assert all(item["dataset_key"] not in {EARLY, LATE} for item in response.json()["data"])


@pytest.mark.asyncio
async def test_a_symbol_is_served_from_month_objects_and_day_objects_alike(
    client, test_session, stores, key, panels
) -> None:
    month_key = await november(test_session, stores)
    params = {"symbol": "2330", "start_date": "2026-11-01", "end_date": D3.isoformat()}

    response = await get_rows(client, key, "price_earning_ratio", **params)

    assert response.status_code == 200, response.text
    body = response.json()
    assert [(row["data_date"], row["values"]["pe_ratio"]) for row in body["data"]] == [
        (N1.isoformat(), 25.0),
        (N2.isoformat(), 26.0),
        (N3.isoformat(), 27.0),
        (D3.isoformat(), 26.3),
    ]
    assert body["data"][0]["instrument_id"] == str(panels)
    assert body["pagination"]["next_cursor"] is None
    # The month object is read by ranges of the indexed version, never as a whole.
    month_reads = [
        arguments
        for name, arguments in stores.r2.calls
        if name == "get" and arguments["Key"] == month_key
    ]
    assert month_reads and all(
        "IfMatch" in arguments and "Range" in arguments for arguments in month_reads
    )

    stores.r2.calls.clear()
    again = await get_rows(client, key, "price_earning_ratio", **params)
    assert again.json()["data"] == body["data"]
    assert stores.r2.calls == []  # served from the cache of recently read rows


@pytest.mark.asyncio
async def test_a_symbol_is_fetched_from_a_month_object_without_the_other_symbols(
    client, test_session, stores, key, panels, monkeypatch
) -> None:
    monkeypatch.setattr(store, "MONTH_ROW_GROUP_ROWS", 256)
    # The smallest first read the Parquet reader accepts, so the object is larger than it.
    monkeypatch.setattr(intraday_reads, "TAIL_BYTES", 64 * 1024)
    symbols = [f"{code:04d}" for code in range(1000, 9000)]
    for position, day in enumerate((N1, N2)):
        await stored_date(
            test_session,
            stores,
            RATIOS,
            day,
            {
                symbol: ratios(int(symbol) / 100 + position, pb=int(symbol) * 1.37 % 11)
                for symbol in symbols
            },
        )
    month_key = await merged(test_session, stores, RATIOS)
    size = len(stores.canonical_objects()[month_key])
    stores.r2.calls.clear()

    response = await get_rows(
        client,
        key,
        "price_earning_ratio",
        symbol="1000",
        start_date=N1.isoformat(),
        end_date=N2.isoformat(),
    )

    assert [row["values"]["pe_ratio"] for row in response.json()["data"]] == [10.0, 11.0]
    # The end of the object with its footer, then the one row group that can hold
    # the symbol, of more than sixty.
    tail, group = (arguments["Range"] for _, arguments in stores.r2.calls)
    assert tail == "bytes=-65536" and size > 65536
    first, _, last = group.removeprefix("bytes=").partition("-")
    assert int(last) - int(first) + 1 < size / 10


@pytest.mark.asyncio
async def test_a_date_of_a_merged_month_is_served_across_symbols_page_by_page(
    client, test_session, stores, key, panels
) -> None:
    await november(test_session, stores)

    first = (
        await get_rows(client, key, "price_earning_ratio", date=N2.isoformat(), page_size=1)
    ).json()
    second = (
        await get_rows(
            client,
            key,
            "price_earning_ratio",
            date=N2.isoformat(),
            page_size=1,
            cursor=first["pagination"]["next_cursor"],
        )
    ).json()

    assert [(row["symbol"], row["values"]["pe_ratio"]) for row in first["data"]] == [("1101", 12.0)]
    assert [(row["symbol"], row["values"]["pe_ratio"]) for row in second["data"]] == [
        ("2330", 26.0)
    ]
    assert second["pagination"]["next_cursor"] is None
    # The date was taken out of the month object once and then served from the cache.
    assert len([name for name, _ in stores.r2.calls if name == "get"]) == 1


@pytest.mark.asyncio
async def test_a_date_published_again_is_not_read_from_its_month_object(
    client, test_session, stores, key, panels
) -> None:
    await november(test_session, stores)
    # After the merge N2 is corrected and N3 is published without rows; the month
    # object still holds the rows both dates had.
    await stored_again(test_session, stores, RATIOS, N2, {"2330": ratios(99.0)})
    await stored_again(test_session, stores, RATIOS, N3, {})

    series = await get_rows(
        client,
        key,
        "price_earning_ratio",
        symbol="2330",
        start_date=N1.isoformat(),
        end_date=N3.isoformat(),
    )
    corrected = await get_rows(client, key, "price_earning_ratio", date=N2.isoformat())
    emptied = await get_rows(client, key, "price_earning_ratio", date=N3.isoformat())

    assert [(row["data_date"], row["values"]["pe_ratio"]) for row in series.json()["data"]] == [
        (N1.isoformat(), 25.0),
        (N2.isoformat(), 99.0),
    ]
    assert [row["symbol"] for row in corrected.json()["data"]] == ["2330"]
    assert emptied.json()["data"] == []


@pytest.mark.asyncio
async def test_a_page_of_a_series_reads_a_bounded_number_of_objects(
    client, test_session, stores, key, panels, monkeypatch
) -> None:
    await november(test_session, stores)
    await stored_date(test_session, stores, RATIOS, D1, {"2330": ratios(26.1)})
    monkeypatch.setattr(serve_panels, "MAX_OBJECTS_PER_PAGE", 2)
    params = {"symbol": "2330", "start_date": "2026-11-01", "end_date": D3.isoformat()}

    first = (await get_rows(client, key, "price_earning_ratio", **params)).json()
    second = (
        await get_rows(
            client, key, "price_earning_ratio", cursor=first["pagination"]["next_cursor"], **params
        )
    ).json()

    # The month object and the first day object, then the second day object.
    assert [row["data_date"] for row in first["data"]] == [
        N1.isoformat(),
        N2.isoformat(),
        N3.isoformat(),
        D1.isoformat(),
    ]
    assert [row["data_date"] for row in second["data"]] == [D3.isoformat()]
    assert second["pagination"]["next_cursor"] is None


@pytest.mark.asyncio
async def test_a_series_may_span_a_year(client, test_session, stores, key, panels) -> None:
    await stored_date(test_session, stores, RATIOS, D3, {"2330": ratios(26.3)})

    response = await get_rows(
        client,
        key,
        "price_earning_ratio",
        symbol="2330",
        start_date="2025-12-08",
        end_date=D3.isoformat(),
    )

    assert response.status_code == 200, response.text
    assert [row["data_date"] for row in response.json()["data"]] == [D3.isoformat()]


@pytest.mark.asyncio
async def test_a_month_object_that_moved_under_the_index_is_a_temporary_error(
    client, test_session, stores, key, panels
) -> None:
    month_key = await november(test_session, stores)
    # A newer month object is in the bucket but the index still names the old one.
    stores.canonical.write(
        month_key,
        store.encode_month(day_rows(RATIOS, N1, {"2330": ratios(1.0)})),
        content_type=store.CONTENT_TYPE,
        expected_etag=stores.canonical.version(month_key),
    )

    for params in (
        {"symbol": "2330", "start_date": N1.isoformat(), "end_date": N3.isoformat()},
        {"date": N1.isoformat()},
    ):
        response = await get_rows(client, key, "price_earning_ratio", **params)
        assert_error(response, 503, "PANEL_DATA_CHANGING")
