"""FMP's split and dividend calendars: contract, storage, withdrawal and warnings."""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.models.canonical import (
    CorporateAction,
    CorporateActionPublication,
    Instrument,
    InstrumentStats,
    MarketDataEOD,
)
from app.models.registry import DatasetRegistry, DeliveryMemberEvidence, DQIssue, IngestionRun
from app.schemas.ingress import CORPORATE_ACTION_COLUMNS
from app.services.delivery_evidence import record_delivery_evidence
from app.services.dq.validators import DQValidator
from app.services.historical_backfill import _written_symbols
from app.services.ingestion import CONTRACT_NORMALIZER_MAP, IngestionService
from app.services.ingress_contracts import get_contract_json_schema, validate_ingress_request
from app.services.normalize import intraday
from app.services.normalize.corporate_action import (
    DIVIDEND_LARGE,
    EVENT_REPEATED,
    EX_DATE_CLOSED,
    SPLIT_RATIO_ONE,
    TABLE_REJECTED,
    TABLE_STALE,
    CorporateActionCalendarNormalizer,
    findb_symbol,
    split_ratio,
    split_subtype,
)
from app.services.normalize.types import MappedRecord
from app.utils import utc_now
from tests.intraday_support import ACCOUNT, RAW_BUCKET, Stores

DAY = date(2026, 12, 21)
WINDOW = (date(2026, 9, 22), date(2027, 3, 21))
FETCHED = datetime(2026, 12, 21, 13, 0, tzinfo=timezone.utc)
SHA = "c" * 64
DATASET = "us_corporate_action"
SCHEMA = "corporate_action_calendar"
FIRST_PRICE = date(2026, 5, 13)


def _config() -> dict[str, Any]:
    return {
        "schema_id": SCHEMA,
        "accepted_schema_versions": [1],
        "current_schema_version": 1,
        "schema_enforcement": "enforce",
        "allowed_sources": ["fmp"],
        "defaults": {"market": "US", "asset_class": "equity", "currency": "USD"},
    }


def _rows_object(table: str, rows: list[list[Any]]) -> bytes:
    columns = [column.name for column in CORPORATE_ACTION_COLUMNS[table]]
    return json.dumps({"columns": columns, "rows": rows}, separators=(",", ":")).encode()


def _table(table: str, body: bytes, *, row_count: int, window=WINDOW, day=DAY) -> dict:
    digest = hashlib.sha256(body).hexdigest()
    return {
        "symbol": table,
        "trade_date": day.isoformat(),
        "window_start": window[0].isoformat(),
        "window_end": window[1].isoformat(),
        "row_count": row_count,
        "rows_ref": f"r2://{ACCOUNT}/{RAW_BUCKET}/fmp/{DATASET}/{digest}.rows.json",
        "rows_sha256": digest,
        "rows_bytes": len(body),
        "rows_format": "json",
    }


def _payload(table: str, body: bytes, *, row_count: int, window=WINDOW, day=DAY) -> dict:
    return {
        "batch": {
            "data_date": day.isoformat(),
            "delivery_mode": "incremental",
            "declared_record_count": 1,
            "source_raw_ref": f"r2://{ACCOUNT}/{RAW_BUCKET}/fmp/x/{SHA}.json",
            "source_raw_sha256": SHA,
        },
        "data": [_table(table, body, row_count=row_count, window=window, day=day)],
    }


def _request(payload: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {
        "dataset_key": DATASET,
        "schema_id": SCHEMA,
        "schema_version": 1,
        "source": "fmp",
        "request_key": "full:x",
        "idempotency_key": "full:x",
        "fetched_at": FETCHED.isoformat(),
        "payload": payload,
        **changes,
    }


def split(symbol: str, ex_date: str, numerator: int, denominator: int, kind="stock-split"):
    return [symbol, ex_date, numerator, denominator, kind]


def dividend(symbol: str, ex_date: str, amount: str, frequency: str | None = "Quarterly"):
    return [symbol, ex_date, amount, None, None, None, frequency]


@pytest.fixture
def stores(monkeypatch) -> Stores:
    stores = Stores()
    monkeypatch.setattr(intraday, "raw_reader", lambda: stores.raw)
    return stores


@pytest.fixture
async def dataset(test_session) -> None:
    test_session.add(
        DatasetRegistry(
            dataset_key=DATASET,
            name=DATASET,
            asset_class="equity",
            market="US",
            frequency="daily",
            is_active=True,
            config=_config(),
        )
    )
    await test_session.commit()


async def listed(test_session, symbol: str, *, first=FIRST_PRICE, close="10") -> UUID:
    """A US equity with stored prices from ``first`` to four days before DAY."""
    instrument = Instrument(asset_class="equity", market="US", symbol=symbol)
    test_session.add(instrument)
    await test_session.flush()
    instrument_id = instrument.instrument_id
    # Every EOD write keeps the listing's stats; the history's start is read from them.
    test_session.add(
        InstrumentStats(
            instrument_id=instrument_id,
            eod_first_date=first,
            eod_latest_date=DAY - timedelta(days=4),
        )
    )
    for day in (first, DAY - timedelta(days=4)):
        test_session.add(
            MarketDataEOD(
                instrument_id=instrument_id,
                trade_date=day,
                open=Decimal(close),
                high=Decimal(close),
                low=Decimal(close),
                close=Decimal(close),
                volume=1000,
                source="fmp",
                asof_ts=utc_now(),
            )
        )
    await test_session.commit()
    return instrument_id


async def deliver(
    test_session,
    stores: Stores,
    table: str,
    rows: list[list[Any]] | bytes,
    *,
    fetched_at=FETCHED,
    row_count: int | None = None,
    window=WINDOW,
):
    body = rows if isinstance(rows, bytes) else _rows_object(table, rows)
    digest = hashlib.sha256(body).hexdigest()
    stores.r2.objects[(RAW_BUCKET, f"fmp/{DATASET}/{digest}.rows.json")] = body
    count = row_count if row_count is not None else (0 if isinstance(rows, bytes) else len(rows))
    run = await IngestionService(test_session).create_ingestion_run(
        DATASET,
        source="fmp",
        raw_records=1,
        schema_id=SCHEMA,
        schema_version=1,
        batch_data_date=DAY,
        delivery_mode="incremental",
    )
    await test_session.commit()
    normalizer = CorporateActionCalendarNormalizer(
        test_session, {**_config(), "_ingest_source": "fmp", "_ingest_fetched_at": fetched_at}
    )
    result = await normalizer.process(
        _payload(table, body, row_count=count, window=window), run.run_id
    )
    return run.run_id, result


async def _issues(test_session, run_id) -> list[DQIssue]:
    return list(await test_session.scalars(select(DQIssue).where(DQIssue.run_id == run_id)))


async def _events(test_session) -> list[CorporateAction]:
    test_session.expire_all()
    return list(
        await test_session.scalars(
            select(CorporateAction).order_by(CorporateAction.ex_date, CorporateAction.action_type)
        )
    )


# --- Contract ------------------------------------------------------------------------


def test_contract_is_registered_with_both_table_layouts():
    assert (SCHEMA, 1) in CONTRACT_NORMALIZER_MAP
    schema = get_contract_json_schema(SCHEMA, 1)
    layouts = schema["x-findb-row-layouts"]
    assert [column["name"] for column in layouts["splits"]["columns"]] == [
        "symbol",
        "ex_date",
        "numerator",
        "denominator",
        "provider_type",
    ]
    assert [column["name"] for column in layouts["dividends"]["columns"]] == [
        "symbol",
        "ex_date",
        "cash_amount",
        "record_date",
        "pay_date",
        "declaration_date",
        "frequency",
    ]
    rule_ids = {rule["id"] for rule in schema["x-findb-semantic-rules"]}
    assert {"calendar.window", "calendar.rows.layout", "table.single_trading_day"} <= rule_ids
    assert not any(rule.startswith("row.ohlc.") for rule in rule_ids)


def test_contract_accepts_one_table_of_one_data_date():
    body = _rows_object("splits", [split("NVDA", "2026-12-22", 10, 1)])
    request = validate_ingress_request(_request(_payload("splits", body, row_count=1)))
    assert request.payload.data[0].symbol == "splits"


@pytest.mark.parametrize(
    "change",
    [
        {"source": "twelve_data"},
        {"payload": "window_inverted"},
        {"payload": "trade_date_differs"},
        {"payload": "unknown_table"},
        {"payload": "window_too_long"},
    ],
)
def test_contract_rejects(change):
    body = _rows_object("splits", [])
    payload = _payload("splits", body, row_count=0)
    table = payload["data"][0]
    if change.get("payload") == "window_inverted":
        table["window_start"], table["window_end"] = table["window_end"], table["window_start"]
    elif change.get("payload") == "trade_date_differs":
        table["trade_date"] = (DAY - timedelta(days=1)).isoformat()
    elif change.get("payload") == "unknown_table":
        table["symbol"] = "mergers"
    elif change.get("payload") == "window_too_long":
        table["window_start"] = "2025-01-01"
    request = _request(payload, **({"source": change["source"]} if "source" in change else {}))
    with pytest.raises(ValidationError):
        validate_ingress_request(request)


def test_ratio_subtype_and_symbol_conventions():
    assert split_ratio(10, 1) == Decimal("10")
    assert split_ratio(1, 10) == Decimal("0.1")
    assert split_ratio(10, 849) == Decimal("0.01177856")
    assert split_subtype("stock-split", 10, 1) == "forward_split"
    assert split_subtype("stock-split", 1, 20) == "reverse_split"
    assert split_subtype("stock-split", 1, 1) == "unknown"
    assert split_subtype("adr-change", 2, 1) == "adr_ratio_change"
    assert split_subtype(None, 2, 1) == "unknown"
    assert findb_symbol("BRK-B") == "BRK.B"


# --- Storage -------------------------------------------------------------------------


async def test_splits_link_existing_listings_from_the_start_of_us_history(
    test_session, stores, dataset
):
    # FinDB's US history begins 10-05 here: the earliest first price of any listing.
    nvda = await listed(test_session, "NVDA", first=date(2026, 10, 5))
    brk = await listed(test_session, "BRK.B", first=date(2026, 10, 6))
    late = await listed(test_session, "LATE", first=date(2026, 11, 2))
    run_id, result = await deliver(
        test_session,
        stores,
        "splits",
        [
            split("NVDA", "2026-12-22", 10, 1),
            split("BRK-B", "2026-12-23", 1, 20),
            # Before LATE's own first price but within FinDB's US history: a backfill
            # may still write LATE's earlier bars, and restoring them needs the split.
            split("LATE", "2026-10-20", 1, 5),
            # Before any US equity price: possibly an earlier company's event.
            split("LATE", "2026-10-01", 1, 4),
            split("LATE", "2026-12-28", 3, 2, "stock-dividend"),
            # Not a FinDB listing.
            split("OTCX", "2026-12-22", 1, 100),
        ],
    )
    assert (result.success_records, result.failed_records) == (1, 0)
    events = {(event.instrument_id, event.ex_date): event for event in await _events(test_session)}
    assert set(events) == {
        (nvda, date(2026, 12, 22)),
        (brk, date(2026, 12, 23)),
        (late, date(2026, 10, 20)),
        (late, date(2026, 12, 28)),
    }
    forward = events[(nvda, date(2026, 12, 22))]
    assert (forward.action_type, forward.action_subtype) == ("split", "forward_split")
    assert (forward.split_numerator, forward.split_denominator, forward.ratio) == (
        10,
        1,
        Decimal("10"),
    )
    assert forward.currency == "USD" and forward.source == "fmp"
    assert forward.first_seen_at is not None and forward.withdrawn_at is None
    assert forward.extra == {"provider_type": "stock-split"}
    assert events[(brk, date(2026, 12, 23))].action_subtype == "reverse_split"
    assert events[(late, date(2026, 12, 28))].action_subtype == "stock_dividend"
    publication = await test_session.scalar(select(CorporateActionPublication))
    assert publication is not None
    assert (publication.table_name, publication.trade_date, publication.row_count) == (
        "splits",
        DAY,
        6,
    )
    assert (publication.window_start, publication.window_end) == WINDOW
    assert publication.run_id == run_id


async def test_dividends_split_regular_and_special_of_one_day(test_session, stores, dataset):
    await listed(test_session, "KO", close="60")
    _, result = await deliver(
        test_session,
        stores,
        "dividends",
        [
            dividend("KO", "2026-12-01", "0.51"),
            dividend("KO", "2026-12-01", "1.0000000004", "Special"),
            [
                "KO",
                "2027-03-13",
                "0.53",
                "2027-03-14",
                "2027-04-01",
                "2027-02-20",
                "Quarterly",
            ],
        ],
    )
    assert result.failed_records == 0
    events = await _events(test_session)
    assert [(e.ex_date, e.action_type, e.cash_amount) for e in events] == [
        (date(2026, 12, 1), "cash_dividend", Decimal("0.51")),
        (date(2026, 12, 1), "special_cash_dividend", Decimal("1.00000000")),
        (date(2027, 3, 13), "cash_dividend", Decimal("0.53")),
    ]
    future = events[2]
    assert (future.record_date, future.pay_date, future.declaration_date) == (
        date(2027, 3, 14),
        date(2027, 4, 1),
        date(2027, 2, 20),
    )
    assert future.extra == {"frequency": "Quarterly"}


async def test_a_repeated_event_is_held_and_the_rest_of_the_table_written(
    test_session, stores, dataset
):
    """FMP listed DRPRF twice on 2026-06-25; one symbol's day must not reject the table."""
    ko = await listed(test_session, "KO")
    await listed(test_session, "PEP")
    await deliver(
        test_session,
        stores,
        "dividends",
        [dividend("KO", "2026-12-01", "0.4")],
        fetched_at=FETCHED - timedelta(days=1),
    )
    before = {e.ex_date: (e.action_id, e.cash_amount) for e in await _events(test_session)}
    run_id, result = await deliver(
        test_session,
        stores,
        "dividends",
        [
            dividend("KO", "2026-12-01", "0.51"),
            dividend("KO", "2026-12-01", "0.52"),
            # A special dividend the same day is another event and is written.
            dividend("KO", "2026-12-01", "1", "Special"),
            dividend("PEP", "2026-12-04", "1.42"),
            # Not a FinDB listing: left out without a report, as any unlinked row.
            dividend("DRPRF", "2026-12-02", "0.84597", "Annual"),
            dividend("DRPRF", "2026-12-02", "2.2996", "Annual"),
        ],
    )
    assert (result.failed_records, result.success_records) == (0, 1)
    events = await _events(test_session)
    assert [(e.ex_date, e.action_type, e.cash_amount, e.withdrawn_at) for e in events] == [
        # The stored event is kept as it was, neither revised nor withdrawn.
        (date(2026, 12, 1), "cash_dividend", Decimal("0.40000000"), None),
        (date(2026, 12, 1), "special_cash_dividend", Decimal("1.00000000"), None),
        (date(2026, 12, 4), "cash_dividend", Decimal("1.42000000"), None),
    ]
    assert events[0].action_id == before[date(2026, 12, 1)][0]
    issues = await _issues(test_session, run_id)
    assert [(i.issue_type, i.severity, i.instrument_id) for i in issues] == [
        (EVENT_REPEATED, "warning", ko)
    ]
    assert issues[0].raw_data == {
        "symbol": "dividends",
        "event_symbol": "KO",
        "ex_date": "2026-12-01",
        "type": "cash_dividend",
        "values": ["0.51000000", "0.52000000"],
    }
    assert await _evidence(test_session, run_id) == {"dividends"}


@pytest.mark.parametrize(
    ("table", "rows", "rule"),
    [
        ("splits", [split("NVDA", "2027-06-01", 10, 1)], "ex_date_outside_window"),
        ("splits", [split("NVDA", "2026-12-22", 0, 1)], "split_ratio"),
        ("splits", [split("NVDA", "2026-12-22", 1.5, 1)], "split_ratio"),
        ("splits", [split("NVDA.L", "2026-12-22", 2, 1)], "symbol"),
        ("dividends", [dividend("KO", "2026-12-01", "-0.1")], "negative_dividend"),
        ("dividends", [dividend("KO", "2026-12-01", 0.51)], "value_type"),
        ("dividends", [dividend("KO", "2026-13-01", "0.51")], "value_type"),
        ("splits", [["NVDA", "2026-12-22", 10, 1]], "row_shape"),
    ],
)
async def test_a_malformed_row_rejects_the_table_and_keeps_stored_events(
    test_session, stores, dataset, table, rows, rule
):
    await listed(test_session, "KO")
    await listed(test_session, "NVDA")
    await deliver(
        test_session,
        stores,
        table,
        [split("NVDA", "2026-12-24", 2, 1)]
        if table == "splits"
        else [dividend("KO", "2026-11-30", "0.4")],
        fetched_at=FETCHED - timedelta(days=1),
    )
    before = [(e.action_id, e.withdrawn_at) for e in await _events(test_session)]
    run_id, result = await deliver(test_session, stores, table, rows)
    assert result.failed_records == 1
    issues = await _issues(test_session, run_id)
    assert [(i.issue_type, i.severity, i.raw_data["rule"]) for i in issues] == [
        (TABLE_REJECTED, "error", rule)
    ]
    assert issues[0].raw_data["symbol"] == table
    assert [(e.action_id, e.withdrawn_at) for e in await _events(test_session)] == before


@pytest.mark.parametrize(
    ("body", "rule", "row_count"),
    [
        (b"not json", "rows_object_json", 0),
        (json.dumps({"rows": []}).encode(), "rows_object_shape", 0),
        (
            json.dumps({"columns": ["symbol", "ex_date"], "rows": []}).encode(),
            "rows_object_layout",
            0,
        ),
        (_rows_object("splits", [split("NVDA", "2026-12-22", 2, 1)]), "row_count", 2),
    ],
)
async def test_a_malformed_rows_object_rejects_the_table(
    test_session, stores, dataset, body, rule, row_count
):
    run_id, result = await deliver(test_session, stores, "splits", body, row_count=row_count)
    assert result.failed_records == 1
    assert [i.raw_data["rule"] for i in await _issues(test_session, run_id)] == [rule]


async def test_a_missing_rows_object_rejects_the_table(test_session, stores, dataset):
    body = _rows_object("splits", [])
    run = await IngestionService(test_session).create_ingestion_run(
        DATASET,
        source="fmp",
        raw_records=1,
        schema_id=SCHEMA,
        schema_version=1,
        batch_data_date=DAY,
        delivery_mode="incremental",
    )
    await test_session.commit()
    normalizer = CorporateActionCalendarNormalizer(
        test_session, {**_config(), "_ingest_source": "fmp", "_ingest_fetched_at": FETCHED}
    )
    result = await normalizer.process(_payload("splits", body, row_count=0), run.run_id)
    assert result.failed_records == 1
    assert [i.raw_data["rule"] for i in await _issues(test_session, run.run_id)] == ["rows_object"]
    stored = await test_session.get(IngestionRun, run.run_id)
    assert stored is not None and stored.status == "completed_with_errors"


async def test_an_empty_window_is_a_stored_table(test_session, stores, dataset):
    _, result = await deliver(test_session, stores, "splits", [])
    assert (result.success_records, result.failed_records) == (1, 0)
    publication = await test_session.scalar(select(CorporateActionPublication))
    assert publication is not None and publication.row_count == 0


async def _evidence(db, run_id: UUID) -> set[str]:
    run = await db.get(IngestionRun, run_id)
    await record_delivery_evidence(db, run)
    return set(
        await db.scalars(
            select(DeliveryMemberEvidence.member_key).where(DeliveryMemberEvidence.run_id == run_id)
        )
    )


async def test_a_stored_table_is_its_members_delivery_and_a_stale_one_is_not(
    test_session, stores, dataset
):
    await listed(test_session, "NVDA")
    stored, _ = await deliver(test_session, stores, "splits", [split("NVDA", "2026-12-22", 10, 1)])
    # A refetch with the same rows is still that day's delivery: it names the new run.
    again, _ = await deliver(test_session, stores, "splits", [split("NVDA", "2026-12-22", 10, 1)])
    stale, result = await deliver(
        test_session, stores, "splits", [], fetched_at=FETCHED - timedelta(hours=1)
    )
    assert result.precedence_rejected_records == 1
    assert await _evidence(test_session, again) == {"splits"}
    assert await _evidence(test_session, stale) == set()
    # Historical gaps read the stored fetch of each table and day, whatever run wrote it.
    written = await _written_symbols(
        test_session,
        provider="fmp",
        dataset_key=DATASET,
        days=[DAY, DAY - timedelta(days=1)],
        symbols={"splits", "dividends"},
    )
    assert written == {DAY: {"splits"}, DAY - timedelta(days=1): set()}
    assert stored != again


async def test_a_rejected_table_is_no_delivery(test_session, stores, dataset):
    await listed(test_session, "NVDA")
    run_id, result = await deliver(
        test_session, stores, "splits", [split("NVDA", "2026-12-22", 0, 1)]
    )
    assert result.failed_records == 1
    assert await _evidence(test_session, run_id) == set()


# --- Revisions, withdrawal and precedence ---------------------------------------------


async def test_an_unlisted_event_is_withdrawn_and_restored_on_the_same_row(
    test_session, stores, dataset
):
    nvda = await listed(test_session, "NVDA")
    await listed(test_session, "MOD")
    await deliver(
        test_session,
        stores,
        "splits",
        [split("NVDA", "2026-12-22", 10, 1), split("MOD", "2026-10-02", 543, 500)],
        fetched_at=FETCHED - timedelta(days=2),
    )
    first = {e.ex_date: e for e in await _events(test_session)}
    nvda_id, first_seen = (
        first[date(2026, 12, 22)].action_id,
        first[date(2026, 12, 22)].first_seen_at,
    )

    # MOD moved to 10-01 and was retyped; NVDA is not listed today.
    await deliver(
        test_session,
        stores,
        "splits",
        [split("MOD", "2026-10-01", 523, 500, "spin-off")],
        fetched_at=FETCHED - timedelta(days=1),
    )
    events = {e.ex_date: e for e in await _events(test_session)}
    assert events[date(2026, 12, 22)].withdrawn_at is not None
    assert events[date(2026, 10, 2)].withdrawn_at is not None
    assert events[date(2026, 10, 1)].action_subtype == "spin_off"
    assert events[date(2026, 10, 1)].withdrawn_at is None

    # NVDA is listed again: the same row, mark cleared, first receipt kept.
    await deliver(
        test_session,
        stores,
        "splits",
        [split("MOD", "2026-10-01", 523, 500, "spin-off"), split("NVDA", "2026-12-22", 10, 1)],
    )
    restored = next(
        e
        for e in await _events(test_session)
        if e.instrument_id == nvda and e.ex_date == date(2026, 12, 22)
    )
    assert restored.action_id == nvda_id
    assert restored.first_seen_at == first_seen
    assert restored.withdrawn_at is None
    assert restored.asof_ts == FETCHED


async def test_events_outside_the_window_are_not_withdrawn(test_session, stores, dataset):
    await listed(test_session, "NVDA")
    await deliver(
        test_session,
        stores,
        "splits",
        [split("NVDA", "2026-06-01", 4, 1)],
        window=(date(2026, 5, 1), date(2026, 6, 30)),
        fetched_at=FETCHED - timedelta(days=1),
    )
    await deliver(test_session, stores, "splits", [])
    (event,) = await _events(test_session)
    assert event.withdrawn_at is None


async def test_dividends_do_not_withdraw_splits(test_session, stores, dataset):
    await listed(test_session, "NVDA")
    await deliver(
        test_session,
        stores,
        "splits",
        [split("NVDA", "2026-12-22", 10, 1)],
        fetched_at=FETCHED - timedelta(days=1),
    )
    await deliver(test_session, stores, "dividends", [])
    (event,) = await _events(test_session)
    assert event.withdrawn_at is None


async def test_a_response_dropping_many_events_is_rejected_as_incomplete(
    test_session, stores, dataset
):
    symbols = [f"S{index:02d}" for index in range(25)]
    for symbol in symbols:
        await listed(test_session, symbol)
    rows = [split(symbol, "2026-12-22", 2, 1) for symbol in symbols]
    await deliver(test_session, stores, "splits", rows, fetched_at=FETCHED - timedelta(days=1))

    run_id, result = await deliver(test_session, stores, "splits", rows[:19])
    assert result.failed_records == 1
    (issue,) = await _issues(test_session, run_id)
    assert issue.raw_data == {
        "rule": "withdrawal_guard",
        "listed": 25,
        "withdrawing": 6,
        "symbol": "splits",
    }
    assert all(e.withdrawn_at is None for e in await _events(test_session))

    # Within the bound, the omitted events are withdrawn.
    _, result = await deliver(
        test_session, stores, "splits", rows[:20], fetched_at=FETCHED + timedelta(hours=1)
    )
    assert result.failed_records == 0
    assert sum(e.withdrawn_at is not None for e in await _events(test_session)) == 5


async def test_an_older_fetch_changes_nothing(test_session, stores, dataset):
    await listed(test_session, "NVDA")
    await deliver(test_session, stores, "splits", [split("NVDA", "2026-12-22", 10, 1)])
    run_id, result = await deliver(
        test_session,
        stores,
        "splits",
        [split("NVDA", "2026-12-22", 4, 1)],
        fetched_at=FETCHED - timedelta(hours=1),
    )
    assert result.precedence_rejected_records == 1
    assert [i.issue_type for i in await _issues(test_session, run_id)] == [TABLE_STALE]
    (event,) = await _events(test_session)
    assert event.split_numerator == 10


# --- Warnings --------------------------------------------------------------------------


async def test_warnings_flag_new_or_changed_events_only(test_session, stores, dataset):
    await listed(test_session, "APVO")
    await listed(test_session, "ONE")
    await listed(test_session, "KO", close="1.5")
    splits = [
        # FMP lists some splits on a Sunday (2026-12-20).
        split("APVO", "2026-12-20", 1, 10),
        split("ONE", "2026-12-22", 1, 1),
    ]
    run_id, _ = await deliver(test_session, stores, "splits", splits)
    warned = {
        (i.issue_type, i.raw_data["event_symbol"]) for i in await _issues(test_session, run_id)
    }
    assert warned == {(EX_DATE_CLOSED, "APVO"), (SPLIT_RATIO_ONE, "ONE")}
    assert all(i.severity == "warning" for i in await _issues(test_session, run_id))

    run_id, _ = await deliver(
        test_session, stores, "dividends", [dividend("KO", "2026-12-22", "0.80")]
    )
    (issue,) = await _issues(test_session, run_id)
    assert issue.issue_type == DIVIDEND_LARGE
    assert issue.raw_data["previous_close"] == "1.50000000"
    assert issue.instrument_id is not None

    # The next day's refetch of the same events is quiet.
    run_id, _ = await deliver(
        test_session, stores, "splits", splits, fetched_at=FETCHED + timedelta(days=1)
    )
    assert await _issues(test_session, run_id) == []


# --- Continuity --------------------------------------------------------------------------


async def test_continuity_ignores_a_withdrawn_split(test_session, stores, dataset):
    nvda = await listed(test_session, "NVDA", close="1000")
    await deliver(
        test_session,
        stores,
        "splits",
        [split("NVDA", "2026-12-22", 10, 1)],
        fetched_at=FETCHED - timedelta(days=1),
    )
    record = MappedRecord(
        symbol="NVDA",
        trade_date=datetime(2026, 12, 22, tzinfo=timezone.utc),
        open=Decimal("1000"),
        high=Decimal("1000"),
        low=Decimal("1000"),
        close=Decimal("1000"),
        volume=1,
    )
    issue = await DQValidator().check_corporate_action_continuity(test_session, nvda, record)
    assert issue is not None and issue.issue_type == "CORP_ACTION_CONTINUITY"

    await deliver(test_session, stores, "splits", [])
    assert await DQValidator().check_corporate_action_continuity(test_session, nvda, record) is None
