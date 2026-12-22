"""FMP split and dividend calendars delivered as ``corporate_action_calendar.v1`` tables."""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from findb_fetcher.contracts import ContractRegistry
from findb_fetcher.full_market_errors import MemberUnavailableError
from findb_fetcher.provider_adapters.base import AcquisitionContext, FailureKind, UniverseContext
from findb_fetcher.provider_adapters.fmp import CORPORATE_ACTION_DATASET, FMPAdapter
from findb_fetcher.providers import fmp_calendar
from findb_fetcher.providers.fmp import FMPPayloadError
from findb_fetcher.raw_storage import RawObject, attach_raw_object

KEY = "test-fmp-key-0123456789"
DAY = date(2026, 12, 21)
FETCHED = datetime(2026, 12, 21, 13, 0, tzinfo=timezone.utc)
DATASET = CORPORATE_ACTION_DATASET


class _FMP:
    """FMP behind one MockTransport: answers by calendar, segment and page."""

    def __init__(self, answer) -> None:
        self.answer = answer
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        table = request.url.path.rsplit("/", 1)[1].removesuffix("-calendar")
        params = dict(request.url.params)
        value = self.answer(table, params)
        if isinstance(value, httpx.Response):
            return value
        return httpx.Response(200, content=json.dumps(value).encode())


class _Raw:
    def __init__(self) -> None:
        self.calls: list[tuple[bytes, str]] = []

    def __call__(self, raw: bytes, symbol: str, *, payload_format: str = "json") -> RawObject:
        self.calls.append((raw, symbol))
        digest = hashlib.sha256(raw).hexdigest()
        return RawObject(f"r2://{'a' * 32}/raw/fmp/{DATASET}/{digest}.json", digest, len(raw))


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("FMP_API_KEY", KEY)


def _context(server: _FMP, *, historical: bool = False) -> tuple[AcquisitionContext, _Raw]:
    raw = _Raw()
    work = ("historical:" if historical else "fp1:") + "a" * 32
    context = AcquisitionContext(
        dataset_key=DATASET,
        trade_date=DAY,
        fetched_at=FETCHED,
        feed={"provider": "fmp", "dataset_key": DATASET},
        delivery={
            "slot_id": "western_markets_window",
            "scheduled_for": FETCHED.isoformat(),
            "target_data_date": DAY.isoformat(),
            "work_item_id": work,
        },
        contract={"schema_id": "corporate_action_calendar", "current_version": 1},
        limits={"max_response_bytes": 16 * 1024 * 1024},
        http=httpx.Client(transport=httpx.MockTransport(server)),
        persist=raw,
        observe_response=lambda size, declared=0: None,
        rate_limited=lambda: None,
        snapshot=lambda url, provider_response=False: pytest.fail("no snapshot expected"),
    )
    return context, raw


def _member(table: str) -> dict[str, Any]:
    return {
        "member_key": table,
        "symbol": table,
        "provider_symbol": table,
        "exchange": "FMP",
        "currency": "USD",
        "asset_class": "equity",
        "mapping_status": "mapped",
    }


def _split(symbol: str, day: str, numerator: Any = 10, denominator: Any = 1, kind="stock-split"):
    return {
        "symbol": symbol,
        "date": day,
        "numerator": numerator,
        "denominator": denominator,
        "splitType": kind,
    }


def _dividend(symbol: str, day: str, amount: Any = 0.25, frequency: str = "Quarterly"):
    return {
        "symbol": symbol,
        "date": day,
        "recordDate": day,
        "paymentDate": "",
        "declarationDate": "",
        "adjDividend": amount,
        "dividend": amount,
        "yield": 1.2,
        "frequency": frequency,
    }


def _validated(request: dict[str, Any], stored: RawObject, contracts_dir: Path) -> dict:
    request = {**request, "request_key": "full:x", "idempotency_key": "full:x"}
    attach_raw_object(request, stored)
    ContractRegistry(contracts_dir).validate("corporate_action_calendar", 1, request)
    return request


def _rows(raw: _Raw, request: dict[str, Any]) -> dict[str, Any]:
    table = request["payload"]["data"][0]
    body = next(
        body for body, _ in raw.calls if hashlib.sha256(body).hexdigest() == table["rows_sha256"]
    )
    assert len(body) == table["rows_bytes"]
    return json.loads(body)


def test_windows_and_segments():
    assert fmp_calendar.daily_window(DAY) == (date(2026, 9, 22), date(2027, 3, 21))
    assert fmp_calendar.historical_window(DAY) == (date(2026, 12, 15), DAY)
    assert fmp_calendar.segments(date(2026, 9, 22), date(2027, 3, 21)) == [
        (date(2026, 9, 22), date(2026, 12, 20)),
        (date(2026, 12, 21), date(2027, 3, 20)),
        (date(2027, 3, 21), date(2027, 3, 21)),
    ]


def test_a_daily_split_table_covers_the_window_and_keeps_us_listings(contracts_dir):
    def answer(table, params):
        assert table == "splits"
        if params["from"] == "2026-09-22":
            return [
                _split("1234.T", "2026-09-23", 2, 1),
                _split("NVDA", "2026-10-01"),
                _split("NVDA", "2026-10-01"),  # repeated exactly
                _split("2838.TW", "2026-10-02", 53, 50),
                _split("BRK-B", "2026-12-20", 1, 20),
                _split("BAD", "2026-11-03", 1.5, 1),
                _split("NOD", "", 2, 1),
            ]
        if params["from"] == "2026-12-21":
            # FMP's answer reaches back before the segment: dropped outside the window.
            return [_split("OLD", "2026-09-01", 2, 1), _split("FUT", "2027-01-05", 3, 2.0, None)]
        return []

    server = _FMP(answer)
    context, raw = _context(server)
    result = FMPAdapter().acquire(_member("splits"), context)
    request = _validated(result.request, result.raw_object, contracts_dir)
    table = request["payload"]["data"][0]
    assert (table["symbol"], table["window_start"], table["window_end"]) == (
        "splits",
        "2026-09-22",
        "2027-03-21",
    )
    assert [dict(r.url.params) for r in server.requests] == [
        {"from": "2026-09-22", "to": "2026-12-20"},
        {"from": "2026-12-21", "to": "2027-03-20"},
        {"from": "2027-03-21", "to": "2027-03-21"},
    ]
    assert all(r.headers["apikey"] == KEY and KEY not in str(r.url) for r in server.requests)
    rows = _rows(raw, request)
    assert rows["columns"] == list(fmp_calendar.COLUMNS["splits"])
    assert rows["rows"] == [
        ["NVDA", "2026-10-01", 10, 1, "stock-split"],
        ["BRK-B", "2026-12-20", 1, 20, "stock-split"],
        ["FUT", "2027-01-05", 3, 2, None],
    ]
    assert table["row_count"] == 3
    manifest = json.loads(
        next(
            body
            for body, _ in raw.calls
            if result.raw_object.sha256 == hashlib.sha256(body).hexdigest()
        )
    )
    assert manifest["window"] == ["2026-09-22", "2027-03-21"]
    assert [page["parameters"] for page in manifest["pages"]] == [
        {"from": "2026-09-22", "to": "2026-12-20"},
        {"from": "2026-12-21", "to": "2027-03-20"},
        {"from": "2027-03-21", "to": "2027-03-21"},
    ]
    assert manifest["counts"] == {
        "listed": 9,
        "other_markets": 2,
        "outside_window": 1,
        "repeated": 1,
        "invalid": 2,
    }


def test_dividends_page_until_a_short_page(contracts_dir, monkeypatch):
    monkeypatch.setattr("findb_fetcher.provider_adapters.fmp.FMP_CALENDAR_PAGE_ROWS", 2)

    def answer(table, params):
        assert table == "dividends"
        if params["from"] != "2026-12-15":
            return []
        return {
            "0": [_dividend("KO", "2026-12-15", 0.51), _dividend("KO", "2026-12-15", 1, "Special")],
            "1": [
                _dividend("PEP", "2026-12-16", 0.1 + 0.2),
                _dividend("X.L", "2026-12-16"),
            ],
            "2": [_dividend("T", "2026-12-17", "0.2775")],
        }[params["page"]]

    server = _FMP(answer)
    context, raw = _context(server, historical=True)
    result = FMPAdapter().acquire(_member("dividends"), context)
    request = _validated(result.request, result.raw_object, contracts_dir)
    table = request["payload"]["data"][0]
    assert (table["window_start"], table["window_end"]) == ("2026-12-15", "2026-12-21")
    assert [r.url.params["page"] for r in server.requests] == ["0", "1", "2"]
    assert _rows(raw, request)["rows"] == [
        ["KO", "2026-12-15", "0.51", "2026-12-15", None, None, "Quarterly"],
        ["KO", "2026-12-15", "1", "2026-12-15", None, None, "Special"],
        ["PEP", "2026-12-16", "0.30000000000000004", "2026-12-16", None, None, "Quarterly"],
        ["T", "2026-12-17", "0.2775", "2026-12-17", None, None, "Quarterly"],
    ]


def test_an_empty_window_is_still_a_table(contracts_dir):
    server = _FMP(lambda table, params: [])
    context, raw = _context(server, historical=True)
    result = FMPAdapter().acquire(_member("splits"), context)
    request = _validated(result.request, result.raw_object, contracts_dir)
    assert request["payload"]["data"][0]["row_count"] == 0
    assert _rows(raw, request)["rows"] == []


def test_a_full_split_page_may_be_cut_off_and_retries_the_round(monkeypatch):
    monkeypatch.setattr(fmp_calendar, "FMP_CALENDAR_PAGE_ROWS", 2)
    server = _FMP(lambda table, params: [_split("A", "2026-12-16"), _split("B", "2026-12-16")])
    context, _ = _context(server, historical=True)
    adapter = FMPAdapter()
    with pytest.raises(FMPPayloadError) as caught:
        adapter.acquire(_member("splits"), context)
    assert adapter.classify(caught.value, "member").kind is FailureKind.ROUND_RETRY


def test_a_malformed_answer_retries_the_round():
    server = _FMP(lambda table, params: {"Error Message": "x"})
    context, _ = _context(server, historical=True)
    adapter = FMPAdapter()
    with pytest.raises(FMPPayloadError) as caught:
        adapter.acquire(_member("splits"), context)
    assert adapter.classify(caught.value, "member").kind is FailureKind.ROUND_RETRY


def test_a_rate_limit_waits_for_quota():
    server = _FMP(lambda table, params: httpx.Response(429, headers={"Retry-After": "5"}))
    context, _ = _context(server, historical=True)
    adapter = FMPAdapter()
    with pytest.raises(Exception) as caught:
        adapter.acquire(_member("splits"), context)
    assert adapter.classify(caught.value, "member").kind is FailureKind.QUOTA_WAIT


def test_an_unknown_member_is_unavailable():
    context, _ = _context(_FMP(lambda table, params: []))
    with pytest.raises(MemberUnavailableError):
        FMPAdapter().acquire(_member("mergers"), context)


def test_the_universe_is_the_two_tables():
    server = _FMP(lambda table, params: [_split("NVDA", "2026-12-21")])
    context = UniverseContext(
        dataset_keys=[DATASET],
        observed_at=FETCHED,
        zones={DATASET: ZoneInfo("America/New_York")},
        snapshot=lambda url, provider_response=False: pytest.fail("no official snapshot"),
        catalogue=lambda **kwargs: pytest.fail("no runtime catalogue"),
        catalogue_evidence=lambda url: pytest.fail("no runtime catalogue"),
        persist=lambda *args, **kwargs: pytest.fail("evidence is persisted by the runtime"),
        observe_response=lambda *args, **kwargs: None,
        snapshot_objects={},
        refresh_limits=lambda: None,
        pace=lambda: None,
        http=httpx.Client(transport=httpx.MockTransport(server)),
        target_date_lags={DATASET: 0},
    )
    groups = FMPAdapter().build_universe([{"dataset_key": DATASET}], context)
    snapshot = groups[DATASET]
    assert snapshot.effective_date == DAY
    assert [member["symbol"] for member in snapshot.members] == ["splits", "dividends"]
    assert list(snapshot.evidence) == ["https://financialmodelingprep.com/stable/splits-calendar"]
    assert dict(server.requests[0].url.params) == {"from": "2026-12-21", "to": "2026-12-21"}


def test_a_long_segment_must_reach_back_to_its_start():
    # FMP answers about 90 days back from ``to``; a later first event means cut short.
    def answer(table, params):
        return [_split("NVDA", "2026-11-01")] if params["from"] == "2026-09-22" else []

    context, _ = _context(_FMP(answer))
    adapter = FMPAdapter()
    with pytest.raises(FMPPayloadError) as caught:
        adapter.acquire(_member("splits"), context)
    assert "segment start" in str(caught.value)
    assert adapter.classify(caught.value, "member").kind is FailureKind.ROUND_RETRY
    # A short segment (a historical date) may be empty or start late.
    fmp_calendar.check_segment_start([], start=DAY, end=DAY)


@pytest.mark.parametrize("reaches_start", [True, False])
def test_newest_first_dividend_pages_are_judged_by_their_whole_segment(
    contracts_dir, monkeypatch, reaches_start
):
    # FMP pages dividends newest first (measured 2026-12-22: page 0 of 09-23..12-21 held
    # 12-15..12-21, page 8 reached 09-23). Only the segment's last page shows its start.
    monkeypatch.setattr("findb_fetcher.provider_adapters.fmp.FMP_CALENDAR_PAGE_ROWS", 2)
    oldest = "2026-09-23" if reaches_start else "2026-10-15"

    def answer(table, params):
        assert table == "dividends"
        if params["from"] == "2026-12-21":
            return [_dividend("MO", "2026-12-21")]
        if params["from"] != "2026-09-22":
            return []
        return {
            "0": [_dividend("KO", "2026-12-15"), _dividend("PEP", "2026-12-14")],
            "1": [_dividend("T", oldest)],
        }[params["page"]]

    server = _FMP(answer)
    context, raw = _context(server)
    adapter = FMPAdapter()
    if not reaches_start:
        with pytest.raises(FMPPayloadError, match="segment start"):
            adapter.acquire(_member("dividends"), context)
        return
    result = adapter.acquire(_member("dividends"), context)
    request = _validated(result.request, result.raw_object, contracts_dir)
    assert [row[0] for row in _rows(raw, request)["rows"]] == ["T", "PEP", "KO", "MO"]
    assert [
        dict(r.url.params) for r in server.requests if r.url.params["from"] == "2026-09-22"
    ] == [
        {"from": "2026-09-22", "to": "2026-12-20", "page": "0"},
        {"from": "2026-09-22", "to": "2026-12-20", "page": "1"},
    ]
