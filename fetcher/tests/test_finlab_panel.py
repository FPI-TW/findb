"""FinLab panel tables: a table's recent dates fetched, mapped to the dictionary, delivered by reference."""

from __future__ import annotations

import dataclasses
import hashlib
import io
import json
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from findb_fetcher.execution_config import _IMPLEMENTED_ADAPTERS
from findb_fetcher.full_market_universe import official_snapshot_dataset
from findb_fetcher.provider_adapters import finlab as adapter_module
from findb_fetcher.provider_adapters.base import AcquisitionContext, FailureKind, UniverseContext
from findb_fetcher.provider_adapters.finlab import FinLabAdapter
from findb_fetcher.provider_process import ProviderProcessError
from findb_fetcher.providers import finlab_panel
from findb_fetcher.providers.finlab import (
    FinLabConfigError,
    FinLabNativeError,
    FinLabOperationalError,
    FinLabSdkError,
)
from findb_fetcher.providers.finlab_panel import (
    REVISION_INDEX_URL,
    FinLabPanelMappingError,
    FinLabPanelNotPublishedError,
    PanelWindow,
    blob_name,
    evidence_bytes,
    fetch_table,
    finished_without_date,
    load_panel_tables,
    map_window,
    native_panel,
    publication,
    verify_panel_contract,
)
from findb_fetcher.raw_storage import DEFAULT_MAX_OBJECT_BYTES, RawObject

pd = pytest.importorskip("pandas")
pq = pytest.importorskip("pyarrow.parquet")

CONTRACTS = Path(__file__).resolve().parents[2] / "contracts"
TABLES = load_panel_tables(CONTRACTS)
RATIOS = TABLES["price_earning_ratio"]
MARGIN = TABLES["margin_transactions"]
PRICE = TABLES["price"]
D1, D2, D3 = date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8)
FETCHED = datetime(2026, 12, 8, 12, 30, tzinfo=timezone.utc)


def frame(values: dict[date, dict[str, Any]]) -> Any:
    """A FinLab differential: a ``date`` column and one column per label."""
    labels = sorted({label for row in values.values() for label in row})
    return pd.DataFrame(
        {
            "date": [pd.Timestamp(day) for day in values],
            **{label: [values[day].get(label) for day in values] for label in labels},
        }
    )


def fields(table) -> list[dict[str, str]]:
    return [
        {
            "field": field.field,
            "source_key": field.source_key,
            "type": field.type,
            "differential": field.differential,
        }
        for field in table.fields
    ]


def mapped(table, frames: dict[str, Any], day: date = D3):
    days, rows = map_window(
        frames,
        column_kind=table.column_kind,
        label_format=table.label_format,
        fields=fields(table),
        columns=table.columns,
        trade_date=day,
    )
    return days, pq.read_table(io.BytesIO(rows))


def ratio_frames(pe: dict[date, dict[str, Any]], **others: dict[date, dict[str, Any]]):
    """The three keys of the ratio table; keys not given hold the same dates without values."""
    empty = {day: {label: None for label in row} for day, row in pe.items()}
    by_field = {"pe_ratio": pe, **others}
    return {field.source_key: frame(by_field.get(field.field, empty)) for field in RATIOS.fields}


def test_the_installed_dictionary_names_each_table_its_keys_and_its_layout() -> None:
    assert {
        "price",
        "price_earning_ratio",
        "margin_transactions",
        "foreign_investors_shareholding",
        "security_lending",
        "rotc_price",
        "futures_institutional_summary",
    } <= set(TABLES)
    assert (MARGIN.dataset_key, MARGIN.label_format, MARGIN.column_kind) == (
        "tw_market_panel_late",
        "code_name",
        "security",
    )
    assert MARGIN.fields[0].source_key == "margin_transactions:融資買進"
    assert [name for name, _ in MARGIN.columns[:4]] == [
        "data_date",
        "symbol",
        "source_label",
        "margin_buy",
    ]
    assert len(MARGIN.mapping_sha256) == 64
    assert [name for name, table in TABLES.items() if table.sparse_days] == [
        "esb_attention_disposal"
    ]
    # Both panel datasets are installed adapter paths.
    assert {("finlab", table.dataset_key) for table in TABLES.values()} <= _IMPLEMENTED_ADAPTERS


def test_a_missing_or_malformed_dictionary_fails_closed(tmp_path) -> None:
    with pytest.raises(FinLabConfigError):
        load_panel_tables(tmp_path)
    document = json.loads((CONTRACTS / "source" / "panel_dictionary.v1.json").read_text())
    document["tables"][0]["columns"].pop()
    (tmp_path / "source").mkdir()
    (tmp_path / "source" / "panel_dictionary.v1.json").write_text(json.dumps(document))
    with pytest.raises(FinLabConfigError):
        load_panel_tables(tmp_path)


def test_a_table_marked_sparse_is_read_as_such(tmp_path) -> None:
    document = json.loads((CONTRACTS / "source" / "panel_dictionary.v1.json").read_text())
    document["tables"][0]["sparse_days"] = True
    (tmp_path / "source").mkdir()
    (tmp_path / "source" / "panel_dictionary.v1.json").write_text(json.dumps(document))
    tables = load_panel_tables(tmp_path)
    assert document["tables"][0]["table"] in {
        name for name, table in tables.items() if table.sparse_days
    }


def test_each_date_of_the_differential_becomes_rows_in_the_dictionary_layout() -> None:
    days, rows = mapped(
        RATIOS,
        ratio_frames(
            {
                D1: {"2330 台積電": 25.1, "1101 台泥": 11.0},
                D2: {"2330 台積電": 25.4, "1101 台泥": 11.2},
                D3: {"2330 台積電": 26.3, "1101 台泥": None},
            },
            pb_ratio={
                D1: {"2330 台積電": 5.1, "1101 台泥": 0.9},
                D2: {"2330 台積電": 5.2, "1101 台泥": 0.9},
                D3: {"2330 台積電": 5.3, "1101 台泥": 0.9},
            },
        ),
    )

    assert days == [(D1.isoformat(), 2), (D2.isoformat(), 2), (D3.isoformat(), 2)]
    assert [(field.name, str(field.type)) for field in rows.schema] == list(RATIOS.columns)
    records = rows.to_pylist()
    # In date and symbol order; the code is the symbol and the label is kept beside it.
    assert [(row["data_date"], row["symbol"]) for row in records] == [
        (D1, "1101"),
        (D1, "2330"),
        (D2, "1101"),
        (D2, "2330"),
        (D3, "1101"),
        (D3, "2330"),
    ]
    assert records[1]["source_label"] == "2330 台積電"
    assert (records[5]["pe_ratio"], records[5]["pb_ratio"]) == (26.3, 5.3)
    # A security with a value in any key has a row; a key without one stays empty.
    assert (records[4]["pe_ratio"], records[4]["pb_ratio"]) == (None, 0.9)
    assert records[0]["dividend_yield_pct"] is None


def test_a_renamed_security_takes_the_label_that_has_a_value_on_the_date() -> None:
    days, rows = mapped(
        RATIOS,
        ratio_frames(
            {
                D2: {"2330 舊名": 25.4, "2330 新名": None},
                D3: {"2330 舊名": None, "2330 新名": 26.3},
            }
        ),
    )

    assert days == [(D2.isoformat(), 1), (D3.isoformat(), 1)]
    assert [(row["symbol"], row["source_label"], row["pe_ratio"]) for row in rows.to_pylist()] == [
        ("2330", "2330 舊名", 25.4),
        ("2330", "2330 新名", 26.3),
    ]


def test_two_labels_of_one_code_with_different_values_reject_the_table() -> None:
    with pytest.raises(FinLabPanelMappingError) as raised:
        mapped(RATIOS, ratio_frames({D3: {"2330 舊名": 25.4, "2330 新名": 26.3}}))
    assert raised.value.code == "label_conflict"

    # The same value under both labels is one observation.
    _, rows = mapped(RATIOS, ratio_frames({D3: {"2330 舊名": 25.4, "2330 新名": 25.4}}))
    assert rows.num_rows == 1


def test_a_date_published_without_values_is_listed_without_rows() -> None:
    days, rows = mapped(
        RATIOS, ratio_frames({D2: {"2330 台積電": 25.4}, D3: {"2330 台積電": None}})
    )

    assert days == [(D2.isoformat(), 1), (D3.isoformat(), 0)]
    assert rows.num_rows == 1


def test_a_key_that_does_not_reach_the_trade_date_is_not_published_yet() -> None:
    frames = ratio_frames({D2: {"2330 台積電": 25.4}, D3: {"2330 台積電": 26.3}})
    frames[RATIOS.fields[0].source_key] = frame({D2: {"2330 台積電": 3.1}})

    with pytest.raises(FinLabPanelNotPublishedError):
        mapped(RATIOS, frames)


def test_a_date_known_to_have_no_rows_ends_the_window_without_rows() -> None:
    # One key stops at D2: FinLab checked D3 and found nothing for it.
    frames = ratio_frames({D2: {"2330 台積電": 25.4}, D3: {"2330 台積電": 26.3}})
    frames[RATIOS.fields[0].source_key] = frame({D2: {"2330 台積電": 3.1}})
    days, rows = map_window(
        frames,
        column_kind=RATIOS.column_kind,
        label_format=RATIOS.label_format,
        fields=fields(RATIOS),
        columns=RATIOS.columns,
        trade_date=D3,
        empty_allowed=True,
    )
    table = pq.read_table(io.BytesIO(rows))
    assert days == [(D2.isoformat(), 1), (D3.isoformat(), 1)]
    assert table.column("dividend_yield_pct").to_pylist() == [3.1, None]

    # No key reaches the date at all: it is still delivered, without rows.
    stopped = {key: frame({D2: {"2330 台積電": 1.0}}) for key in frames}
    days, rows = map_window(
        stopped,
        column_kind=RATIOS.column_kind,
        label_format=RATIOS.label_format,
        fields=fields(RATIOS),
        columns=RATIOS.columns,
        trade_date=D3,
        empty_allowed=True,
    )
    assert days == [(D2.isoformat(), 1), (D3.isoformat(), 0)]


def test_later_dates_are_left_out_and_the_window_starts_where_every_key_overlaps() -> None:
    frames = ratio_frames(
        {D1: {"2330 台積電": 25.1}, D2: {"2330 台積電": 25.4}, D3: {"2330 台積電": 26.3}}
    )
    # One key's differential starts a day later; another already holds the next date.
    frames[RATIOS.fields[0].source_key] = frame(
        {D2: {"2330 台積電": 3.1}, D3: {"2330 台積電": 3.0}}
    )
    frames[RATIOS.fields[2].source_key] = frame(
        {
            D1: {"2330 台積電": 5.0},
            D2: {"2330 台積電": 5.1},
            D3: {"2330 台積電": 5.2},
            date(2026, 12, 9): {"2330 台積電": 5.3},
        }
    )

    days, _ = mapped(RATIOS, frames)

    assert [day for day, _ in days] == [D2.isoformat(), D3.isoformat()]


def test_integers_text_and_empty_values_take_the_dictionary_types() -> None:
    frames = {field.source_key: frame({D3: {"2330 台積電": None}}) for field in MARGIN.fields}
    by_field = {field.field: field.source_key for field in MARGIN.fields}
    frames[by_field["margin_buy"]] = frame({D3: {"2330 台積電": 12.0, "1101 台泥": float("nan")}})
    frames[by_field["note"]] = frame({D3: {"2330 台積電": " 停止融券 ", "1101 台泥": " "}})
    frames[by_field["margin_utilization_pct"]] = frame({D3: {"2330 台積電": 3.5}})

    days, rows = mapped(MARGIN, frames)

    assert days == [(D3.isoformat(), 1)]
    (row,) = rows.to_pylist()
    assert (row["margin_buy"], row["note"], row["margin_utilization_pct"]) == (12, "停止融券", 3.5)
    assert row["margin_sell"] is None
    assert str(rows.schema.field("margin_buy").type) == "int64"


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("margin_buy", 12.5, "value_type"),
        ("margin_buy", float("inf"), "value_type"),
        ("margin_buy", "many", "value_type"),
        ("margin_utilization_pct", float("-inf"), "value_type"),
    ],
)
def test_a_value_that_is_not_of_the_dictionary_type_rejects_the_table(field, value, code) -> None:
    frames = {item.source_key: frame({D3: {"2330 台積電": None}}) for item in MARGIN.fields}
    key = next(item.source_key for item in MARGIN.fields if item.field == field)
    frames[key] = frame({D3: {"2330 台積電": value}})

    with pytest.raises(FinLabPanelMappingError) as raised:
        mapped(MARGIN, frames)
    assert raised.value.code == code


DATED_FIELDS = [
    {
        "field": "auction_date",
        "source_key": "k:date",
        "type": "date32[day]",
        "differential": "recent",
    },
    {
        "field": "updated_at",
        "source_key": "k:updated",
        "type": "timestamp[us, tz=UTC]",
        "differential": "recent",
    },
]
DATED_COLUMNS = [
    ("data_date", "date32[day]"),
    ("symbol", "string"),
    ("source_label", "string"),
    ("auction_date", "date32[day]"),
    ("updated_at", "timestamp[us, tz=UTC]"),
]


def mapped_dates(dates: dict[str, Any], updated: dict[str, Any]):
    days, rows = map_window(
        {"k:date": frame({D3: dates}), "k:updated": frame({D3: updated})},
        column_kind="security",
        label_format="code",
        fields=DATED_FIELDS,
        columns=DATED_COLUMNS,
        trade_date=D3,
    )
    return days, pq.read_table(io.BytesIO(rows))


def test_dates_and_instants_take_the_dictionary_types() -> None:
    # FinLab publishes some dates as midnight datetimes and others as text; a
    # missing date in a text key reads "None".
    days, rows = mapped_dates(
        {
            "2330": pd.Timestamp("2026-12-03"),
            "2317": "2026-12-02",
            "1101": "None",
            "2603": pd.NaT,
        },
        {
            "2330": "2026-12-08T17:30:00+08:00",
            "2317": pd.Timestamp("2026-12-08 09:30:00.123456789", tz="UTC"),
            "1101": None,
        },
    )

    # A code with no value in any key has no row.
    assert days == [(D3.isoformat(), 2)]
    assert {
        row["symbol"]: (row["auction_date"], row["updated_at"]) for row in rows.to_pylist()
    } == {
        "2317": (date(2026, 12, 2), datetime(2026, 12, 8, 9, 30, 0, 123456, tzinfo=timezone.utc)),
        "2330": (date(2026, 12, 3), datetime(2026, 12, 8, 9, 30, tzinfo=timezone.utc)),
    }
    assert [str(rows.schema.field(name).type) for name in ("auction_date", "updated_at")] == [
        "date32[day]",
        "timestamp[us, tz=UTC]",
    ]


@pytest.mark.parametrize(
    "value",
    [
        pd.Timestamp("2026-12-03 09:00"),  # a time of day is not a date
        pd.Timestamp("2026-12-03", tz="Asia/Taipei"),  # nor is an instant
        "2026/12/03",
        "2026-02-30",
        20261203,
        True,
    ],
)
def test_a_value_that_is_not_a_date_rejects_the_table(value) -> None:
    with pytest.raises(FinLabPanelMappingError) as raised:
        mapped_dates({"2330": value}, {"2330": None})
    assert raised.value.code == "value_type"


@pytest.mark.parametrize(
    "value",
    [
        pd.Timestamp("2026-12-08 17:30"),  # no zone: the instant is unknown
        "2026-12-08 17:30:00",
        "2026-12-08",
        "soon",
        1765186200,
    ],
)
def test_a_time_without_a_zone_or_not_a_time_rejects_the_table(value) -> None:
    with pytest.raises(FinLabPanelMappingError) as raised:
        mapped_dates({"2330": None}, {"2330": value})
    assert raised.value.code == "value_type"


def test_the_offline_check_covers_date_and_instant_fields(tmp_path) -> None:
    document = json.loads((CONTRACTS / "source" / "panel_dictionary.v1.json").read_text())
    table = document["tables"][0]
    for kind, field in zip(("date32[day]", "timestamp[us, tz=UTC]"), table["fields"], strict=False):
        field["type"] = kind
        next(column for column in table["columns"] if column["name"] == field["field"])["type"] = (
            kind
        )
    (tmp_path / "source").mkdir()
    (tmp_path / "source" / "panel_dictionary.v1.json").write_text(json.dumps(document))
    verify_panel_contract(tmp_path)


def test_a_label_that_is_not_a_security_code_rejects_the_table() -> None:
    frames = {field.source_key: frame({D3: {"2330": 1.0}}) for field in PRICE.fields}
    frames[PRICE.fields[0].source_key] = frame({D3: {"上市 合計": 1.0}})

    with pytest.raises(FinLabPanelMappingError) as raised:
        mapped(PRICE, frames)
    assert raised.value.code == "bad_label"


def test_index_names_are_kept_whole_as_series_and_whole_amounts_become_integers() -> None:
    indices, volumes = TABLES["stock_index_price"], TABLES["stock_index_vol"]
    # FinLab's index names hold spaces, colons and brackets; a series keeps all of them.
    names = ["上市低波動精選 30 報酬指數", "上櫃Quality 50指數:報酬指數", "上市發行量加權股價指數"]
    _, rows = mapped(
        indices,
        {
            "stock_index_price:收盤指數": frame({D3: dict(zip(names, (8123.4, 301.2, 38774.44)))}),
            "stock_index_price:漲跌百分比(%)": frame({D3: dict(zip(names, (0.5, -1.2, 1.38)))}),
        },
    )
    assert {row["symbol"]: row["close_index"] for row in rows.to_pylist()} == {
        "上市低波動精選 30 報酬指數": 8123.4,
        "上櫃Quality 50指數:報酬指數": 301.2,
        "上市發行量加權股價指數": 38774.44,
    }
    # The volume keys arrive as floats holding whole numbers.
    _, rows = mapped(
        volumes,
        {
            "stock_index_vol:成交股數": frame({D3: {"上市總計(1~15)": 8125323168.0}}),
            "stock_index_vol:成交金額": frame({D3: {"上市總計(1~15)": 545197991871.0}}),
            "stock_index_vol:成交筆數": frame({D3: {"上市總計(1~15)": 2999619.0}}),
        },
    )
    [record] = rows.to_pylist()
    assert record["symbol"] == "上市總計(1~15)"
    assert (record["traded_shares"], record["turnover"], record["trade_count"]) == (
        8125323168,
        545197991871,
        2999619,
    )
    assert {str(rows.schema.field(name).type) for name in ("traded_shares", "turnover")} == {
        "int64"
    }
    assert (indices.dataset_key, volumes.dataset_key) == ("tw_market_panel_late",) * 2


def _index(label_dates: dict[str, str | None], revision: float = 1_796_800_000.0) -> dict:
    """A publication index that says through which date each key is published."""
    profiles = [{"data_period": {"label_date": value}} for value in label_dates.values()]
    names = [blob_name(key) for key in label_dates]
    return {
        "version": 1,
        "datasets": {name: [revision + position, 0, 0] for position, name in enumerate(names)},
        "publications": {name: ["hash", position] for position, name in enumerate(names)},
        "publication_profiles": profiles,
    }


def test_the_public_index_says_whether_a_table_is_published_for_the_date() -> None:
    keys = [field.source_key for field in RATIOS.fields]

    ready, published_at = publication(_index(dict.fromkeys(keys, "2026-12-08")), RATIOS, D3)
    assert ready is True
    assert published_at == datetime.fromtimestamp(1_796_800_002.0, timezone.utc)

    late = _index({keys[0]: "2026-12-08", keys[1]: "2026-12-07", keys[2]: "2026-12-08"})
    assert publication(late, RATIOS, D3)[0] is False
    # The index does not say for one key: only its file can tell.
    unknown = _index({keys[0]: "2026-12-08", keys[1]: None, keys[2]: "2026-12-08"})
    assert publication(unknown, RATIOS, D3)[0] is None
    assert publication({"version": 1}, RATIOS, D3) == (None, None)
    assert publication(_index({keys[0]: "2026-12-08"}), RATIOS, D3) == (None, None)


def _checked_index(
    label_dates: dict[str, str],
    completed_at: str,
    schedule: str = "35 18 * * 1-6|35 21 * * 1-6",
) -> dict:
    """A publication index whose keys also say when FinLab last checked them."""
    index = _index(label_dates)
    for profile in index["publication_profiles"]:
        profile["evidence"] = {
            "sources": [
                {
                    "completed_at": completed_at,
                    "schedule": schedule,
                    "schedule_timezone": "Asia/Taipei",
                }
            ]
        }
    return index


def test_a_date_is_known_empty_once_finlab_has_checked_it_for_the_last_time() -> None:
    keys = [field.source_key for field in RATIOS.fields]
    # D3 is a Tuesday; the last check of the day is 21:35 Taipei (13:35 UTC).
    lagging = {keys[0]: "2026-12-07", keys[1]: "2026-12-08", keys[2]: "2026-12-07"}

    assert finished_without_date(_checked_index(lagging, "2026-12-08T13:35:25+00:00"), RATIOS, D3)
    # Only the 18:35 check has run: a later one may still publish the date.
    assert not finished_without_date(
        _checked_index(lagging, "2026-12-08T10:35:25+00:00"), RATIOS, D3
    )
    # The check of the day before says nothing about this one.
    assert not finished_without_date(
        _checked_index(lagging, "2026-12-07T13:35:25+00:00"), RATIOS, D3
    )
    # Several hours in one entry: the latest one counts.
    assert not finished_without_date(
        _checked_index(lagging, "2026-12-08T13:35:25+00:00", "32 15,16,18,22 * * *"), RATIOS, D3
    )
    # No check scheduled on the day, a schedule this does not read, no evidence at all.
    for schedule in ("35 21 * * 6", "*/5 21 * * *", "35 21 1 * *", "35 21 * * 1-9"):
        assert not finished_without_date(
            _checked_index(lagging, "2026-12-08T15:00:00+00:00", schedule), RATIOS, D3
        )
    assert not finished_without_date(_index(lagging), RATIOS, D3)
    # Sunday may be written 0 or 7.
    sunday = date(2026, 12, 6)
    assert finished_without_date(
        _checked_index(
            dict.fromkeys(keys, "2026-12-04"), "2026-12-06T13:00:00+00:00", "0 20 * * 7"
        ),
        RATIOS,
        sunday,
    )


class _Metadata:
    """The SDK's signing and download functions, answering from prepared frames."""

    def __init__(self, frames: dict[str, Any], *, failing: dict[str, Exception] | None = None):
        self.frames, self.failing = frames, failing or {}
        self.signed: list[str] = []

    def fetch_metadata_batch(self, request):
        (name,) = request
        self.signed.append(name)
        if isinstance(self.failing.get(name), Exception):
            raise self.failing[name]
        return {name: SimpleNamespace(quota=742.0, limit_size=5000.0)}

    def _download_result_dataframe(self, metadata, name):
        if name not in self.frames:
            raise FileNotFoundError(f"**Error: {name} not exists")
        return self.frames[name], f"file of {name}".encode()


class _QuotaError(Exception):
    pass


class _AuthError(Exception):
    pass


class _DataError(Exception):
    pass


def _worker(monkeypatch, metadata: _Metadata) -> list[str]:
    grants: list[str] = []
    monkeypatch.setattr(
        finlab_panel,
        "_panel_seams",
        lambda sdk: SimpleNamespace(
            metadata=metadata, quota_error=_QuotaError, auth_error=_AuthError, data_error=_DataError
        ),
    )
    monkeypatch.setattr(
        finlab_panel, "_select_api_token", lambda sdk, token: grants.append("token")
    )
    return grants


def _payload(table=RATIOS, day: date = D3) -> dict[str, Any]:
    return {
        "token": "token",
        "table": table.table,
        "column_kind": table.column_kind,
        "label_format": table.label_format,
        "fields": fields(table),
        "columns": [list(column) for column in table.columns],
        "trade_date": day.isoformat(),
    }


def test_the_worker_downloads_each_key_under_its_own_grant_and_maps_the_table(
    monkeypatch,
) -> None:
    recent = {
        f"{key}.recent": value
        for key, value in ratio_frames(
            {D2: {"2330 台積電": 25.4}, D3: {"2330 台積電": 26.3}}
        ).items()
    }
    metadata = _Metadata(recent)
    tokens = _worker(monkeypatch, metadata)
    grants: list[int] = []

    days, row_count, rows, originals, usage = native_panel(_payload(), lambda: grants.append(1))

    names = [f"{field.source_key}.recent" for field in RATIOS.fields]
    assert metadata.signed == names
    # One grant per signed request; the token is selected once.
    assert (len(grants), tokens) == (3, ["token"])
    assert (days, row_count) == ([(D2.isoformat(), 1), (D3.isoformat(), 1)], 2)
    assert pq.read_table(io.BytesIO(rows)).num_rows == 2
    assert originals == [(name, f"file of {name}".encode()) for name in names]
    assert usage == {"used_mb": 742.0, "limit_mb": 5000.0}


def test_a_key_without_a_differential_is_read_whole(monkeypatch) -> None:
    frames = {
        f"{key}.recent": value
        for key, value in ratio_frames(
            {D2: {"2330 台積電": 25.4}, D3: {"2330 台積電": 26.3}}
        ).items()
    }
    whole = RATIOS.fields[1].source_key
    frames[whole] = frames.pop(f"{whole}.recent")
    metadata = _Metadata(frames)
    _worker(monkeypatch, metadata)
    grants: list[int] = []

    days, _, _, originals, _ = native_panel(_payload(), lambda: grants.append(1))

    assert metadata.signed.count(f"{whole}.recent") == 1 and whole in metadata.signed
    assert [name for name, _ in originals][1] == whole
    assert len(grants) == 4 and [day for day, _ in days] == [D2.isoformat(), D3.isoformat()]


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (_QuotaError(), "quota"),
        (_AuthError(), "auth"),
        (_DataError("https://signed.example/?sig=1"), "bad_response"),
    ],
)
def test_a_refusal_keeps_a_bounded_class_and_none_of_the_provider_words(
    monkeypatch, failure, code
) -> None:
    name = f"{RATIOS.fields[0].source_key}.recent"
    _worker(monkeypatch, _Metadata({}, failing={name: failure}))

    with pytest.raises(FinLabNativeError) as raised:
        native_panel(_payload(), lambda: None)

    assert raised.value.native_failure_code == code
    assert "signed.example" not in str(raised.value)


def test_the_worker_reports_an_unpublished_or_unmappable_table_by_its_class(monkeypatch) -> None:
    recent = {
        f"{key}.recent": value for key, value in ratio_frames({D2: {"2330 台積電": 25.4}}).items()
    }
    _worker(monkeypatch, _Metadata(recent))
    with pytest.raises(FinLabNativeError) as raised:
        native_panel(_payload(), lambda: None)
    assert raised.value.native_failure_code == "not_published"
    # Known to have nothing for the date: delivered without rows instead.
    days, row_count, _, _, _ = native_panel({**_payload(), "empty_allowed": True}, lambda: None)
    assert (days, row_count) == ([(D2.isoformat(), 1), (D3.isoformat(), 0)], 1)

    conflict = {
        f"{key}.recent": value
        for key, value in ratio_frames({D3: {"2330 舊名": 25.4, "2330 新名": 26.3}}).items()
    }
    _worker(monkeypatch, _Metadata(conflict))
    with pytest.raises(FinLabNativeError) as raised:
        native_panel(_payload(), lambda: None)
    assert raised.value.native_failure_code == "label_conflict"


@pytest.fixture
def ungoverned(monkeypatch):
    """The wrapper's own behaviour; the account governor has its own tests."""
    from findb_fetcher import acquisition, provider_process

    calls: list[tuple[str, dict[str, Any]]] = []
    answer: dict[str, Any] = {}
    usage: list[dict[str, Any]] = []

    @contextmanager
    def acquiring(provider, credential=None, lock_scope=None, units=1):
        answer["units"] = units
        yield SimpleNamespace(dispatch_checkpoint=lambda: 0.0, usage=usage.append)

    def call(operation, payload, **kwargs):
        calls.append((operation, payload))
        if isinstance(answer["value"], Exception):
            raise answer["value"]
        return answer["value"]

    monkeypatch.setattr(acquisition, "Acquisition", acquiring)
    monkeypatch.setattr(finlab_panel, "sdk_credential_scope", nullcontext)
    monkeypatch.setattr(provider_process, "supervised_call", call)
    return calls, answer, usage


def _gateway(observed: list[int] | None = None) -> Any:
    return SimpleNamespace(
        api_token="token",
        _identity_credential="token",
        on_response_bytes=None if observed is None else observed.append,
    )


def test_the_gateway_call_returns_the_window_and_accounts_the_provider_bytes(ungoverned) -> None:
    calls, answer, usage = ungoverned
    answer["value"] = (
        [(D2.isoformat(), 1), (D3.isoformat(), 2)],
        3,
        b"mapped rows",
        [("a.recent", b"12345"), ("b.recent", b"678")],
        {"used_mb": 742.0, "limit_mb": 5000.0},
    )
    observed: list[int] = []
    published = datetime(2026, 12, 8, 10, 15, tzinfo=timezone.utc)

    window = fetch_table(_gateway(observed), RATIOS, D3, published_at=published)

    ((operation, payload),) = calls
    assert operation == "finlab.panel"
    assert (payload["table"], payload["trade_date"]) == ("price_earning_ratio", D3.isoformat())
    assert payload["empty_allowed"] is False
    assert [field["source_key"] for field in payload["fields"]] == [
        field.source_key for field in RATIOS.fields
    ]
    # One governed unit per key.
    assert answer["units"] == 3
    assert window == PanelWindow(
        days=((D2.isoformat(), 1), (D3.isoformat(), 2)),
        row_count=3,
        rows=b"mapped rows",
        originals=(("a.recent", b"12345"), ("b.recent", b"678")),
        published_at=published,
    )
    assert observed == [8]
    assert usage and usage[0]["limit_bytes"] == 5000 * 1024 * 1024


@pytest.mark.parametrize(
    ("code", "error"),
    [
        ("not_published", FinLabPanelNotPublishedError),
        ("label_conflict", FinLabPanelMappingError),
        ("value_type", FinLabPanelMappingError),
        ("quota", FinLabOperationalError),
        ("process_timeout", FinLabOperationalError),
    ],
)
def test_a_worker_failure_becomes_a_waiting_a_mapping_or_an_operational_class(
    ungoverned, code, error
) -> None:
    _, answer, _ = ungoverned
    answer["value"] = ProviderProcessError("isolated provider SDK call failed", code)

    with pytest.raises(error) as raised:
        fetch_table(_gateway(), RATIOS, D3, published_at=None)

    if error is not FinLabPanelNotPublishedError:
        assert raised.value.code == code


class _Raw:
    def __init__(self) -> None:
        self.calls: list[tuple[bytes, str, str]] = []

    def __call__(self, raw: bytes, symbol: str, *, payload_format: str = "json") -> RawObject:
        self.calls.append((raw, symbol, payload_format))
        digest = hashlib.sha256(raw).hexdigest()
        return RawObject(
            f"r2://{'a' * 32}/findb-test-raw/finlab/tw_market_panel_early/0123456789abcdef/"
            f"{digest}.{payload_format}",
            digest,
            len(raw),
        )


def _context(dataset: str = "tw_market_panel_early", **changes: Any):
    raw = _Raw()
    values: dict[str, Any] = {
        "dataset_key": dataset,
        "trade_date": D3,
        "fetched_at": FETCHED,
        "feed": {"provider": "finlab", "dataset_key": dataset, "asset_class": "equity"},
        "delivery": {
            "slot_id": "taiwan_market_window",
            "scheduled_for": FETCHED.isoformat(),
            "target_data_date": D3.isoformat(),
            "work_item_id": "fp1:" + "0" * 32,
        },
        "contract": {"schema_id": "panel_table", "current_version": 1, "accepted_versions": [1]},
        "limits": {"max_response_bytes": 16 * 1024 * 1024},
        "http": httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(500))),
        "persist": raw,
        "observe_response": lambda size, declared=0: None,
        "rate_limited": lambda: None,
        "snapshot": lambda url, provider_response=False: pytest.fail("no snapshot expected"),
    }
    values.update(changes)
    return AcquisitionContext(**values), raw


def _adapter(monkeypatch, *, index: dict | Exception, window: PanelWindow | Exception | None):
    fetched: list[tuple[str, date, datetime | None]] = []
    reads: list[int] = []

    def read_index(gateway, client, on_observed_bytes=None):
        reads.append(1)
        if isinstance(index, Exception):
            raise index
        return index, b"{}"

    def fetch(gateway, table, trade_date, *, published_at, empty_allowed=False):
        fetched.append((table.table, trade_date, published_at))
        if isinstance(window, Exception):
            raise window
        return window

    monkeypatch.setenv("FETCHER_CONTRACTS_DIR", str(CONTRACTS))
    monkeypatch.setattr(adapter_module, "fetch_revision_index", read_index)
    monkeypatch.setattr(adapter_module, "fetch_table", fetch)
    adapter = FinLabAdapter()
    adapter.gateway = lambda observe: object()  # type: ignore[method-assign]
    return adapter, fetched, reads


MEMBER = {
    "member_key": "price_earning_ratio",
    "symbol": "price_earning_ratio",
    "provider_symbol": "price_earning_ratio",
    "mapping_status": "mapped",
}
PUBLISHED = datetime(2026, 12, 8, 10, 15, tzinfo=timezone.utc)
WINDOW = PanelWindow(
    days=((D2.isoformat(), 1), (D3.isoformat(), 2)),
    row_count=3,
    rows=b"mapped rows",
    originals=(("a.recent", b"file a"), ("b.recent", b"file b")),
    published_at=PUBLISHED,
)


def _ready_index() -> dict:
    return _index(dict.fromkeys([field.source_key for field in RATIOS.fields], "2026-12-08"))


def test_a_table_is_delivered_as_one_request_that_references_every_stored_file(
    monkeypatch,
) -> None:
    adapter, fetched, _ = _adapter(monkeypatch, index=_ready_index(), window=WINDOW)
    context, raw = _context()

    result = adapter.acquire(MEMBER, context)

    assert [(name, day) for name, day, _ in fetched] == [("price_earning_ratio", D3)]
    # The provider's files as served, the list of them, and the mapped rows.
    assert [(symbol, payload_format) for _, symbol, payload_format in raw.calls] == [
        ("price_earning_ratio", "feather"),
        ("price_earning_ratio", "feather"),
        ("price_earning_ratio", "json"),
        ("price_earning_ratio", "parquet"),
    ]
    evidence = json.loads(raw.calls[2][0])
    assert (evidence["table"], evidence["mapping_sha256"]) == (
        "price_earning_ratio",
        RATIOS.mapping_sha256,
    )
    assert [item["name"] for item in evidence["files"]] == ["a.recent", "b.recent"]
    assert evidence["files"][0]["sha256"] == hashlib.sha256(b"file a").hexdigest()
    assert (
        result.raw_object is not None
        and result.raw_object.sha256 == hashlib.sha256(raw.calls[2][0]).hexdigest()
    )
    request = result.request
    assert request is not None
    assert (request["dataset_key"], request["schema_id"], request["schema_version"]) == (
        "tw_market_panel_early",
        "panel_table",
        1,
    )
    assert request["delivery"]["work_item_id"] == "fp1:" + "0" * 32
    (table,) = request["payload"]["data"]
    assert table == {
        "symbol": "price_earning_ratio",
        "source_symbol": "price_earning_ratio",
        "trade_date": D3.isoformat(),
        "mapping_sha256": RATIOS.mapping_sha256,
        "days": [
            {"data_date": D2.isoformat(), "row_count": 1},
            {"data_date": D3.isoformat(), "row_count": 2},
        ],
        "row_count": 3,
        "rows_ref": table["rows_ref"],
        "rows_sha256": hashlib.sha256(b"mapped rows").hexdigest(),
        "rows_bytes": len(b"mapped rows"),
        "rows_format": "parquet",
        "source_published_at": "2026-12-08T10:15:00Z",
    }
    assert table["rows_ref"].endswith(".parquet")
    assert request["payload"]["batch"] == {
        "data_date": D3.isoformat(),
        "delivery_mode": "incremental",
        "declared_record_count": 1,
    }


def test_a_table_the_index_shows_unpublished_waits_without_any_download(monkeypatch) -> None:
    keys = [field.source_key for field in RATIOS.fields]
    late = _index({keys[0]: "2026-12-08", keys[1]: "2026-12-07", keys[2]: "2026-12-08"})
    adapter, fetched, _ = _adapter(monkeypatch, index=late, window=WINDOW)
    context, raw = _context()

    with pytest.raises(FinLabPanelNotPublishedError) as raised:
        adapter.acquire(MEMBER, context)

    assert fetched == [] and raw.calls == []
    # Only this table waits; the round goes on with the others.
    failure = adapter.classify(raised.value, "member")
    assert (failure.kind, failure.reason, failure.no_data, failure.code) == (
        FailureKind.MEMBER,
        "empty_response",
        True,
        "finlab_panel_not_published",
    )


@pytest.mark.parametrize(
    ("sparse", "completed_at", "delivered"),
    [
        (True, "2026-12-08T13:40:00+00:00", True),
        (True, "2026-12-08T10:40:00+00:00", False),
        (False, "2026-12-08T13:40:00+00:00", False),
    ],
)
def test_a_sparse_table_checked_for_the_last_time_is_delivered_without_the_date(
    monkeypatch, sparse, completed_at, delivered
) -> None:
    keys = [field.source_key for field in RATIOS.fields]
    index = _checked_index(dict.fromkeys(keys, "2026-12-07"), completed_at)
    adapter, _, _ = _adapter(monkeypatch, index=index, window=WINDOW)
    adapter.panel = {"price_earning_ratio": dataclasses.replace(RATIOS, sparse_days=sparse)}
    asked: list[bool] = []

    def fetch(gateway, table, trade_date, *, published_at, empty_allowed=False):
        asked.append(empty_allowed)
        return WINDOW

    monkeypatch.setattr(adapter_module, "fetch_table", fetch)
    if delivered:
        assert adapter.acquire(MEMBER, _context()[0]).request is not None
        assert asked == [True]
    else:
        with pytest.raises(FinLabPanelNotPublishedError):
            adapter.acquire(MEMBER, _context()[0])
        assert asked == []


def test_one_read_of_the_index_serves_the_tables_of_a_round(monkeypatch) -> None:
    index = _ready_index()
    index["datasets"].update({blob_name(field.source_key): [1.0, 0, 0] for field in PRICE.fields})
    adapter, fetched, reads = _adapter(monkeypatch, index=index, window=WINDOW)

    adapter.acquire(MEMBER, _context()[0])
    adapter.acquire({**MEMBER, "symbol": "price"}, _context()[0])

    assert [name for name, _, _ in fetched] == ["price_earning_ratio", "price"]
    assert len(reads) == 1
    # A new round asks again.
    adapter.reset()
    adapter.acquire(MEMBER, _context()[0])
    assert len(reads) == 2


@pytest.mark.parametrize(
    ("error", "kind", "code"),
    [
        (
            FinLabPanelMappingError("label_conflict"),
            FailureKind.MEMBER,
            "finlab_panel_label_conflict",
        ),
        (FinLabOperationalError("failed", "network"), FailureKind.ROUND_RETRY, "finlab_network"),
        (FinLabOperationalError("failed", "auth"), FailureKind.WORK_FAILED, "finlab_auth"),
    ],
)
def test_a_panel_failure_is_scoped_to_the_table_the_plan_or_the_work(
    monkeypatch, error, kind, code
) -> None:
    adapter, _, _ = _adapter(monkeypatch, index=_ready_index(), window=error)

    with pytest.raises(type(error)) as raised:
        adapter.acquire(MEMBER, _context()[0])

    failure = adapter.classify(raised.value, "member")
    assert (failure.kind, failure.code) == (kind, code)


def test_an_unavailable_index_is_an_outage_not_a_table_failure(monkeypatch) -> None:
    adapter, fetched, _ = _adapter(
        monkeypatch, index=FinLabOperationalError("unavailable", "network"), window=WINDOW
    )

    with pytest.raises(FinLabOperationalError) as raised:
        adapter.acquire(MEMBER, _context()[0])

    assert fetched == []
    failure = adapter.classify(raised.value, "member")
    assert (failure.kind, failure.wait) == (FailureKind.ROUND_RETRY, "outage")


def test_a_table_of_another_dataset_or_contract_is_a_configuration_error(monkeypatch) -> None:
    adapter, _, _ = _adapter(monkeypatch, index=_ready_index(), window=WINDOW)

    with pytest.raises(FinLabConfigError):
        adapter.acquire({**MEMBER, "symbol": "margin_transactions"}, _context()[0])
    with pytest.raises(FinLabConfigError):
        adapter.acquire(
            MEMBER, _context(contract={"schema_id": "market_eod", "current_version": 1})[0]
        )


def test_panel_tables_share_no_table_fetch_and_leave_the_other_datasets_alone(monkeypatch) -> None:
    adapter, _, _ = _adapter(monkeypatch, index=_ready_index(), window=WINDOW)

    assert adapter.pending_shared_fetch("tw_market_panel_early", D3) is False
    assert adapter.batch_limit("tw_market_panel_early") == 0
    assert adapter.pending_shared_fetch("tw_equity_eod", D3) is True
    assert adapter.member_outcome(FinLabPanelMappingError("value_type")) == (
        "invalid",
        "row_structure_invalid",
    )
    # An image without the dictionary still serves the daily and intraday datasets.
    monkeypatch.setenv("FETCHER_CONTRACTS_DIR", "/nonexistent")
    bare = FinLabAdapter()
    assert bare.panel_tables() == {}
    assert bare.pending_shared_fetch("tw_equity_eod", D3) is True
    assert bare.batch_limit("tw_equity_bar_1m") == 2


def test_the_universe_of_a_panel_dataset_is_its_tables_from_the_dictionary(monkeypatch) -> None:
    adapter, _, _ = _adapter(monkeypatch, index=_ready_index(), window=WINDOW)
    published = {
        blob_name(field.source_key): [1.0, 0, 0]
        for table in TABLES.values()
        for field in table.fields
        if table.table != "security_lending"
    }
    raw = json.dumps({"version": 1, "datasets": published}).encode()
    asked: list[str] = []

    def snapshot(url, provider_response=False):
        asked.append(url)
        return raw

    zone = ZoneInfo("Asia/Taipei")
    context = UniverseContext(
        dataset_keys=("tw_market_panel_early", "tw_market_panel_late"),
        observed_at=datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc),
        zones={"tw_market_panel_early": zone, "tw_market_panel_late": zone},
        snapshot=snapshot,
        catalogue=lambda **kwargs: pytest.fail("no catalogue expected"),
        catalogue_evidence=lambda dataset: {},
        persist=lambda *args, **kwargs: pytest.fail("no persist expected"),
        observe_response=lambda size, declared=0: None,
        snapshot_objects={},
        refresh_limits=lambda: None,
        pace=lambda: None,
    )

    groups = adapter.build_universe([], context)

    assert asked == [REVISION_INDEX_URL]
    early, late = groups["tw_market_panel_early"], groups["tw_market_panel_late"]
    assert early.effective_date == date(2026, 12, 8)
    assert [member["symbol"] for member in early.members] == [
        name for name, table in TABLES.items() if table.dataset_key == "tw_market_panel_early"
    ]
    assert early.members[0] == {
        "symbol": "price",
        "provider_symbol": "price",
        "exchange": "TW",
        "currency": "TWD",
        "asset_class": "equity",
        "mapping_status": "mapped",
    }
    # A table FinLab does not publish every key of is a gap, not a missing member.
    assert {member["symbol"]: member["mapping_status"] for member in late.members} == {
        name: "gap" if name == "security_lending" else "mapped"
        for name, table in TABLES.items()
        if table.dataset_key == "tw_market_panel_late"
    }
    assert early.evidence == {REVISION_INDEX_URL: raw}
    # The index is stored with the panel datasets' own evidence.
    assert official_snapshot_dataset(REVISION_INDEX_URL, ["tw_market_panel_late"]) == (
        "tw_market_panel_late"
    )


def test_the_evidence_lists_every_provider_file_in_a_stable_form() -> None:
    files = [
        ("a.recent", "a" * 64, 5, [RawObject("r2://x/a", "a" * 64, 5)]),
        ("b.recent", "b" * 64, 3, [RawObject("r2://x/b", "b" * 64, 3)]),
    ]

    first, again = evidence_bytes(RATIOS, D3, files), evidence_bytes(RATIOS, D3, files)

    assert first == again
    # A file kept as one object is listed exactly as before parts existed, so a
    # table already delivered keeps the same evidence bytes.
    assert (
        first
        == json.dumps(
            {
                "provider": "finlab",
                "table": RATIOS.table,
                "trade_date": D3.isoformat(),
                "mapping_sha256": RATIOS.mapping_sha256,
                "files": [
                    {"name": "a.recent", "ref": "r2://x/a", "sha256": "a" * 64, "bytes": 5},
                    {"name": "b.recent", "ref": "r2://x/b", "sha256": "b" * 64, "bytes": 3},
                ],
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode()
    )


def test_a_file_larger_than_one_raw_object_is_kept_as_ordered_parts(monkeypatch) -> None:
    # A key FinLab publishes no differential for is read whole: tens of MB, more
    # than one raw object holds.
    whole = b"".join(hashlib.sha256(b"%d" % i).digest() for i in range(320)) + b"tail"
    window = dataclasses.replace(WINDOW, originals=(("a.recent", b"file a"), ("b", whole)))
    adapter, _, _ = _adapter(monkeypatch, index=_ready_index(), window=window)
    context, raw = _context(max_object_bytes=4096)

    result = adapter.acquire(MEMBER, context)

    # Files are uploaded together, so only the evidence fixes their order.
    stored = {hashlib.sha256(body).hexdigest(): (body, kind) for body, _, kind in raw.calls}
    assert sorted(kind for _, kind in stored.values()) == [
        "feather",
        *["feather_part"] * 3,
        "json",
        "parquet",
    ]
    (evidence,) = [json.loads(body) for body, kind in stored.values() if kind == "json"]
    small, large = evidence["files"]
    assert small["ref"].endswith(".feather") and "parts" not in small
    assert "ref" not in large
    assert (large["name"], large["sha256"], large["bytes"]) == (
        "b",
        hashlib.sha256(whole).hexdigest(),
        len(whole),
    )
    parts = [stored[part["sha256"]] for part in large["parts"]]
    assert [(len(body), kind) for body, kind in parts] == [
        (4096, "feather_part"),
        (4096, "feather_part"),
        (len(whole) - 8192, "feather_part"),
    ]
    assert [part["bytes"] for part in large["parts"]] == [4096, 4096, len(whole) - 8192]
    assert all(part["ref"].endswith(part["sha256"] + ".feather_part") for part in large["parts"])
    assert b"".join(body for body, _ in parts) == whole
    assert result.raw_object is not None
    assert (
        result.raw_object.sha256
        == hashlib.sha256(
            json.dumps(evidence, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
        ).hexdigest()
    )


def test_without_a_store_limit_a_file_is_cut_at_the_default_object_size(monkeypatch) -> None:
    whole = b"x" * (DEFAULT_MAX_OBJECT_BYTES + 1)
    window = dataclasses.replace(WINDOW, originals=(("b", whole),))
    adapter, _, _ = _adapter(monkeypatch, index=_ready_index(), window=window)
    context, raw = _context()

    adapter.acquire(MEMBER, context)

    assert sorted((len(body), kind) for body, _, kind in raw.calls if kind == "feather_part") == [
        (1, "feather_part"),
        (DEFAULT_MAX_OBJECT_BYTES, "feather_part"),
    ]


def test_the_offline_check_maps_a_sample_of_every_table_to_the_installed_dictionary() -> None:
    verify_panel_contract(CONTRACTS)


def test_an_sdk_without_the_reviewed_download_names_fails_closed(monkeypatch) -> None:
    def broken(sdk):
        raise FinLabNativeError("sdk_contract")

    monkeypatch.setattr(finlab_panel, "_panel_seams", broken)

    with pytest.raises(FinLabSdkError):
        verify_panel_contract(CONTRACTS)
