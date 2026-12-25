"""FMP's whole-market end-of-day file: Twelve Data's US equity gaps (#852), and the whole
list once FMP is the daily source (#932)."""

from __future__ import annotations

import gzip
import hashlib
import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from findb_fetcher.full_market_errors import MemberUnavailableError, ReadinessBlockedError
from findb_fetcher.full_market_universe import (
    NASDAQ_HALTS_URL,
    NASDAQ_URLS,
    canonical_bytes,
    official_snapshot_dataset,
)
from findb_fetcher.provider_adapters.base import FailureKind
from findb_fetcher.provider_adapters.fmp import (
    EQUITY_DATASET,
    WHOLE_MARKET_MEMBERS,
    FMPAdapter,
)
from findb_fetcher.providers.fmp import (
    FMPBulkNotPublishedError,
    FMPBulkRowMissingError,
    FMPPayloadError,
    FMPResponseError,
    FMPRowError,
    bulk_rows,
    equity_contract_row,
)
from test_fmp import _FMP, FETCHED, _context, _universe_context, _validated

DAY = date(2026, 12, 2)
HEADER = '"symbol","date","open","low","high","close","adjClose","volume"'


def _csv(*rows: str, day: date = DAY) -> bytes:
    lines = [HEADER, *(row.replace("{day}", day.isoformat()) for row in rows)]
    return ("\n".join(lines) + "\n").encode()


SERVED = _csv(
    '"BIO-B","{day}",389.98,389.98,389.98,389.98,389.98,27',
    '"MOG-B","{day}",334.33,334.33,334.33,334.33,334.33,35.07947',
    '"7851.T","{day}",211,210,211,210,210,200',
)


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("FMP_API_KEY", "test-fmp-key-0123456789")


def _equity(symbol: str) -> dict[str, Any]:
    return {
        "member_key": symbol,
        "symbol": symbol,
        "provider_symbol": symbol.replace(".", "-"),
        "exchange": "NYSE",
        "currency": "USD",
        "asset_class": "equity",
        "mapping_status": "mapped",
    }


def test_the_file_is_read_by_symbol_for_its_own_date_only() -> None:
    rows = bulk_rows(SERVED + b'"OLD","2026-12-01",1,1,1,1,1,1\n', day=DAY)
    assert sorted(rows) == ["7851.T", "BIO-B", "MOG-B"]
    with pytest.raises(FMPBulkNotPublishedError):
        bulk_rows(_csv(), day=DAY)
    with pytest.raises(FMPPayloadError, match="repeats"):
        bulk_rows(_csv('"A","{day}",1,1,1,1,1,1', '"A","{day}",1,1,1,1,1,1'), day=DAY)
    with pytest.raises(FMPPayloadError, match="columns"):
        bulk_rows(b'"symbol","date"\n"A","2026-12-02"\n', day=DAY)


def test_a_fractional_volume_is_floored_and_an_untraded_bar_kept() -> None:
    rows = bulk_rows(SERVED, day=DAY)
    row = equity_contract_row(rows["MOG-B"], symbol="MOG.B", currency="USD")
    assert row == {
        "symbol": "MOG.B",
        "source_symbol": "MOG-B",
        "trade_date": DAY.isoformat(),
        "currency": "USD",
        "open": "334.33",
        "high": "334.33",
        "low": "334.33",
        "close": "334.33",
        "volume": 35,
    }
    assert equity_contract_row(rows["BIO-B"], symbol="BIO.B", currency="USD")["volume"] == 27
    blank = {**rows["BIO-B"], "volume": ""}
    assert equity_contract_row(blank, symbol="BIO.B", currency="USD")["volume"] is None
    for volume in ("-1", "abc", "nan"):
        with pytest.raises(FMPRowError, match="VOLUME"):
            equity_contract_row({**rows["BIO-B"], "volume": volume}, symbol="BIO.B", currency="USD")


def test_one_file_per_date_serves_every_member_and_is_kept_once(contracts_dir) -> None:
    server = _FMP(eod_bulk=[httpx.Response(200, content=SERVED)])
    context, raw, _ = _context(
        server, dataset_key=EQUITY_DATASET, trade_date=DAY, fetched_at=FETCHED
    )
    adapter = FMPAdapter()
    assert adapter.pending_shared_fetch(EQUITY_DATASET, DAY)
    assert not adapter.pending_shared_fetch("us_index_eod", DAY)

    first = adapter.acquire(_equity("BIO.B"), context)
    assert not adapter.pending_shared_fetch(EQUITY_DATASET, DAY)
    second = adapter.acquire(_equity("MOG.B"), context)
    with pytest.raises(FMPBulkRowMissingError):
        adapter.acquire(_equity("ABSENT"), context)

    # One request and one compressed raw object for the whole date.
    assert [request.url.params["date"] for request in server.requests] == [DAY.isoformat()]
    assert raw.calls == [(gzip.compress(SERVED, mtime=0), "eod_bulk", "csv_gzip")]
    assert first.raw_object == second.raw_object
    request = _validated(first.request, first.raw_object, contracts_dir)
    assert request["dataset_key"] == EQUITY_DATASET
    assert request["payload"]["data"][0]["symbol"] == "BIO.B"
    assert request["payload"]["data"][0]["source_symbol"] == "BIO-B"
    # Another date, or a new owner, reads its own file.
    adapter.reset()
    assert adapter.pending_shared_fetch(EQUITY_DATASET, DAY)


def test_an_invalid_row_is_that_member_alone() -> None:
    served = _csv('"BAD","{day}",0,0,0,0,0,10', '"GOOD","{day}",1,1,1,1,1,10')
    server = _FMP(eod_bulk=[httpx.Response(200, content=served)])
    context, _, _ = _context(server, dataset_key=EQUITY_DATASET, trade_date=DAY)
    adapter = FMPAdapter()
    with pytest.raises(MemberUnavailableError, match="fmp_value_invalid"):
        adapter.acquire(_equity("BAD"), context)
    assert adapter.acquire(_equity("GOOD"), context).request is not None


def test_bulk_failures_hold_the_date_or_end_one_member() -> None:
    adapter = FMPAdapter()
    waiting = adapter.classify(FMPBulkNotPublishedError("x"), "member")
    assert (waiting.kind, waiting.wait) == (FailureKind.ROUND_RETRY, "publication")
    absent = adapter.classify(FMPBulkRowMissingError("x"), "member")
    # The file has no record of the listing: a halt may be why (``no_data_evidence``).
    assert (absent.kind, absent.absent) == (FailureKind.MEMBER, True)
    # A listing absent from a published file stays missing; an unpublished file retries.
    assert adapter.member_outcome(FMPBulkRowMissingError("x")) == ("missing", "no_source_row")
    assert adapter.member_outcome(FMPBulkNotPublishedError("x")) is None


def test_a_listing_nasdaq_halted_through_the_date_is_evidence_of_no_session() -> None:
    """FMP writes no row for a halted listing; Nasdaq's halts feed says why (#932)."""
    from test_no_data_final_evidence import DAY as HALT_DAY
    from test_no_data_final_evidence import HALTS

    fetched = []

    def snapshot(url, **_):
        fetched.append(url)
        return HALTS

    context, _, _ = _context(_FMP(), dataset_key=EQUITY_DATASET, trade_date=HALT_DAY)
    context = replace(context, snapshot=snapshot)
    adapter = FMPAdapter()

    evidence = adapter.no_data_evidence(_equity("SVA"), context)
    assert evidence is not None
    assert {key: evidence[key] for key in ("url", "source_symbol", "trade_date")} == {
        "url": NASDAQ_HALTS_URL,
        "source_symbol": "SVA",
        "trade_date": HALT_DAY.isoformat(),
    }
    assert (
        evidence["source_status"] == "halted"
        and '"ReasonCode":"T12"' in (evidence["source_excerpt"])
    )
    assert evidence["sha256"] == hashlib.sha256(HALTS).hexdigest()
    # Halted on the date itself, resumed on it, or not listed as halted at all.
    for symbol in ("PASG", "RSMD", "AAPL"):
        assert adapter.no_data_evidence(_equity(symbol), context) is None
    assert official_snapshot_dataset(NASDAQ_HALTS_URL, [EQUITY_DATASET]) == EQUITY_DATASET
    # An index has no listing to halt: the feed is not read for it.
    fetched.clear()
    index = replace(context, dataset_key="us_index_eod")
    assert adapter.no_data_evidence(_equity("SVA"), index) is None and fetched == []


def test_a_historical_date_reads_one_file_for_its_whole_cohort(monkeypatch, tmp_path):
    from findb_fetcher import member_historical
    from findb_fetcher.member_historical import MemberHistoricalRunner
    from findb_fetcher.raw_storage import R2RawPayloadStore, RawStorageConfig
    from test_member_historical import _S3, _Delivery, _item, _Owner

    monkeypatch.setattr(
        member_historical,
        "historical_feed",
        lambda provider, dataset: {
            "provider": provider,
            "dataset_key": dataset,
            "contract": {"schema_id": "market_eod", "current_version": 2},
            "delivery": {"slot_id": "western_markets_window"},
        },
    )
    from test_no_data_final_evidence import HALTS

    requested: list[str] = []
    halts: list[str] = []
    calendar: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == NASDAQ_HALTS_URL:
            halts.append(str(request.url))
            return httpx.Response(200, content=HALTS)
        if request.url.path == "/stable/splits-calendar":
            calendar.append(request.url.params["from"])
            return _splits_answer(request)
        requested.append(request.url.params["date"])
        return httpx.Response(200, content=SERVED)

    # SVA has been halted since 2019; the file has no row for it or for ABSENT.
    members = [_equity("BIO.B"), _equity("MOG.B"), _equity("ABSENT"), _equity("SVA")]
    item = _item("fmp", EQUITY_DATASET, members)
    # Each date borrows Twelve Data's release for that date (a dated cohort).
    item = replace(
        item,
        market="US",
        trade_date=DAY,
        universe_snapshot={**item.universe_snapshot, "trade_date": DAY.isoformat()},
    )
    owner = _Owner(tmp_path, item)
    monkeypatch.setattr(member_historical, "active", lambda: owner)
    s3, delivery = _S3(), _Delivery()
    runner = MemberHistoricalRunner(
        "fmp",
        delivery=delivery,
        raw_store=R2RawPayloadStore(
            RawStorageConfig(
                account_id="a" * 32,
                bucket="findb-raw-test",
                access_key_id="k",
                secret_access_key="s",
            ),
            client=s3,
        ),
        http=httpx.Client(transport=httpx.MockTransport(answer)),
        adapter=FMPAdapter(),
    )
    try:
        result = runner.run(item)
    finally:
        runner.close()

    assert requested == [DAY.isoformat()]
    # The splits calendar is read once for the date, from the date onward (#606).
    assert calendar[0] == DAY.isoformat()
    # The halts feed is read once for the date and kept as the evidence's raw object;
    # the calendar's pages and their manifest are kept as well.
    assert len(halts) == 1 and len(s3.puts) == 2 + len(calendar) + 1
    outcomes = {row["member_key"]: row for row in result.result_evidence["members"]}
    assert outcomes["BIO.B"]["outcome"] == outcomes["MOG.B"]["outcome"] == "data"
    # A listing the published file lacks is missing, citing that file.
    assert (outcomes["ABSENT"]["outcome"], outcomes["ABSENT"]["reason"]) == (
        "missing",
        "no_source_row",
    )
    assert (
        outcomes["ABSENT"]["raw"]["sha256"]
        == hashlib.sha256(gzip.compress(SERVED, mtime=0)).hexdigest()
    )
    # A listing Nasdaq halted through the date had no session (#932): proven no-data.
    assert outcomes["SVA"]["outcome"] == "no_data" and "reason" not in outcomes["SVA"]
    assert outcomes["SVA"]["raw"]["sha256"] == hashlib.sha256(HALTS).hexdigest()
    volumes = {body["payload"]["data"][0]["symbol"]: body["payload"]["data"][0]["volume"]
               for body in delivery.prepared}  # fmt: skip
    assert volumes == {"BIO.B": 27, "MOG.B": 35}


def _splits_answer(request: httpx.Request, *events: dict[str, Any]) -> httpx.Response:
    """One splits-calendar segment: the events in it, and one elsewhere on its first day.

    A long segment must reach back to its start (``check_segment_start``).
    """
    first, last = (date.fromisoformat(request.url.params[name]) for name in ("from", "to"))
    rows = [{"symbol": "7203.T", "date": first.isoformat(), "numerator": 2, "denominator": 1}]
    rows += [event for event in events if first <= date.fromisoformat(event["date"]) <= last]
    return httpx.Response(200, json=rows)


def _historical_runner(monkeypatch, tmp_path, members, answer):
    from findb_fetcher import member_historical
    from findb_fetcher.member_historical import MemberHistoricalRunner
    from findb_fetcher.raw_storage import R2RawPayloadStore, RawStorageConfig
    from test_member_historical import _S3, _Delivery, _item, _Owner

    monkeypatch.setattr(
        member_historical,
        "historical_feed",
        lambda provider, dataset: {
            "provider": provider,
            "dataset_key": dataset,
            "contract": {"schema_id": "market_eod", "current_version": 2},
            "delivery": {"slot_id": "western_markets_window"},
        },
    )
    item = _item("fmp", EQUITY_DATASET, members)
    item = replace(
        item,
        market="US",
        trade_date=DAY,
        universe_snapshot={**item.universe_snapshot, "trade_date": DAY.isoformat()},
    )
    owner = _Owner(tmp_path, item)
    monkeypatch.setattr(member_historical, "active", lambda: owner)
    s3, delivery = _S3(), _Delivery()
    runner = MemberHistoricalRunner(
        "fmp",
        delivery=delivery,
        raw_store=R2RawPayloadStore(
            RawStorageConfig(
                account_id="a" * 32,
                bucket="findb-raw-test",
                access_key_id="k",
                secret_access_key="s",
            ),
            client=s3,
        ),
        http=httpx.Client(transport=httpx.MockTransport(answer)),
        adapter=FMPAdapter(),
    )
    return runner, item, s3, delivery


def test_a_listing_split_since_the_date_also_sends_fmp_unadjusted_bar(monkeypatch, tmp_path):
    """Only listings the splits calendar shows after the date call the unadjusted endpoint."""
    split = {"symbol": "BIO-B", "date": "2026-12-10", "numerator": 2, "denominator": 1}
    unadjusted: list[tuple[str, str]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/stable/splits-calendar":
            return _splits_answer(request, split)
        if request.url.path == "/stable/historical-price-eod/non-split-adjusted":
            unadjusted.append((request.url.params["symbol"], request.url.params["from"]))
            return httpx.Response(
                200,
                json=[
                    {
                        "symbol": "BIO-B",
                        "date": DAY.isoformat(),
                        "adjOpen": 779.96,
                        "adjHigh": 779.96,
                        "adjLow": 779.96,
                        "adjClose": 779.96,
                        "volume": 13.5,
                    }
                ],
            )
        return httpx.Response(200, content=SERVED)

    runner, item, s3, delivery = _historical_runner(
        monkeypatch, tmp_path, [_equity("BIO.B"), _equity("MOG.B")], answer
    )
    try:
        result = runner.run(item)
    finally:
        runner.close()

    assert unadjusted == [("BIO-B", DAY.isoformat())]
    assert {row["outcome"] for row in result.result_evidence["members"]} == {"data"}
    rows = {body["payload"]["data"][0]["symbol"]: body for body in delivery.prepared}
    restored = rows["BIO.B"]["payload"]["data"][0]
    assert (restored["close"], restored["volume"]) == ("389.98", 27)
    assert {name: value for name, value in restored.items() if name.startswith("unadjusted_")} == {
        "unadjusted_open": "779.96",
        "unadjusted_high": "779.96",
        "unadjusted_low": "779.96",
        "unadjusted_close": "779.96",
        "unadjusted_volume": 13,
    }
    assert not any(name.startswith("unadjusted_") for name in rows["MOG.B"]["payload"]["data"][0])
    # The restored bar cites a manifest of the file, the calendar and FMP's bar.
    objects = {put["Key"]: put["Body"] for put in s3.puts}
    manifest = json.loads(
        next(
            body
            for key, body in objects.items()
            if key.endswith(".json") and b'"non_split_adjusted"' in body
        )
    )
    assert manifest["symbol"] == "BIO-B" and manifest["non_split_adjusted"]["row"] is True
    assert manifest["eod_bulk"]["sha256"] == (
        hashlib.sha256(gzip.compress(SERVED, mtime=0)).hexdigest()
    )
    batches = {symbol: body["payload"]["batch"] for symbol, body in rows.items()}
    assert (
        batches["BIO.B"]["source_raw_sha256"]
        == hashlib.sha256(canonical_bytes(manifest)).hexdigest()
    )
    assert batches["MOG.B"]["source_raw_sha256"] == manifest["eod_bulk"]["sha256"]
    screen = json.loads(
        next(body for body in objects.values() if b'"symbols"' in body and b'"pages"' in body)
    )
    assert screen["symbols"] == ["BIO-B"] and screen["window"][0] == DAY.isoformat()


def test_fmp_without_the_dates_unadjusted_bar_leaves_the_row_as_the_file_has_it(
    monkeypatch, tmp_path
):
    split = {"symbol": "BIO-B", "date": "2026-12-10", "numerator": 2, "denominator": 1}

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/stable/splits-calendar":
            return _splits_answer(request, split)
        if request.url.path == "/stable/historical-price-eod/non-split-adjusted":
            return httpx.Response(200, json=[])
        return httpx.Response(200, content=SERVED)

    runner, item, _, delivery = _historical_runner(
        monkeypatch, tmp_path, [_equity("BIO.B")], answer
    )
    try:
        result = runner.run(item)
    finally:
        runner.close()
    # Backend then writes it only when no later split applies (``SPLIT_UNVERIFIED``).
    assert result.result_evidence["members"][0]["outcome"] == "data"
    row = delivery.prepared[0]["payload"]["data"][0]
    assert not any(name.startswith("unadjusted_") for name in row)


def test_a_rejected_split_check_settles_the_member_with_its_reason(monkeypatch, tmp_path):
    from test_member_historical import _Delivery

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/stable/splits-calendar":
            return _splits_answer(request)
        return httpx.Response(200, content=SERVED)

    runner, item, _, _ = _historical_runner(
        monkeypatch, tmp_path, [_equity("BIO.B"), _equity("MOG.B")], answer
    )
    runner.delivery = _Delivery(
        invalid={"BIO.B", "MOG.B"},
        issue_types={"BIO.B": ("SPLIT_UNVERIFIED",), "MOG.B": ("OHLC_INVALID",)},
    )
    try:
        result = runner.run(item)
    finally:
        runner.close()
    reasons = {row["member_key"]: row["reason"] for row in result.result_evidence["members"]}
    assert reasons == {"BIO.B": "split_unverified", "MOG.B": "row_structure_invalid"}


@pytest.mark.parametrize(
    ("served", "kind", "code"),
    [
        (httpx.Response(503), FailureKind.ROUND_RETRY, "fmp_split_calendar_unavailable"),
        (httpx.Response(200, json=[{"bad": 1}] * 4000), FailureKind.ROUND_RETRY,
         "fmp_split_calendar_unavailable"),
        (httpx.Response(401), FailureKind.WORK_FAILED, None),
    ],
)  # fmt: skip
def test_a_splits_calendar_failure_waits_or_ends_for_the_whole_date(served, kind, code):
    server = _FMP(eod_bulk=[httpx.Response(200, content=SERVED)], splits_calendar=[served])
    context, _, _ = _context(
        server,
        dataset_key=EQUITY_DATASET,
        trade_date=DAY,
        delivery={"work_item_id": "historical:item"},
    )
    adapter = FMPAdapter()
    with pytest.raises((FMPResponseError, FMPPayloadError)) as raised:
        adapter.acquire(_equity("BIO.B"), context)
    failure = adapter.classify(raised.value, "member")
    assert failure.kind == kind
    if code:
        assert failure.code == code


def test_a_daily_fetch_reads_no_splits_calendar():
    server = _FMP(eod_bulk=[httpx.Response(200, content=SERVED)])
    context, _, _ = _context(server, dataset_key=EQUITY_DATASET, trade_date=DAY)
    FMPAdapter().acquire(_equity("BIO.B"), context)
    assert [request.url.path for request in server.requests] == ["/stable/eod-bulk"]


# A whole market: every listing FMP should hold once the date's file is written.
MARKET = [f"S{number:04d}" for number in range(WHOLE_MARKET_MEMBERS)]
CLOSED = datetime(DAY.year, DAY.month, DAY.day, 22, 30, tzinfo=timezone.utc)


def _file(symbols) -> bytes:
    return _csv(*(f'"{symbol}","{{day}}",1,1,1,1,1,10' for symbol in symbols))


def _daily(server, cohort=MARKET, fetched_at=CLOSED):
    return _context(
        server,
        dataset_key=EQUITY_DATASET,
        trade_date=DAY,
        fetched_at=fetched_at,
        cohort=[_equity(symbol) for symbol in cohort],
    )[0]


def test_a_recent_whole_market_file_is_published_only_with_most_of_the_cohort() -> None:
    assert sorted(bulk_rows(_file(MARKET[:800]), day=DAY, expected=MARKET)) == MARKET[:800]
    with pytest.raises(FMPBulkNotPublishedError):
        bulk_rows(_file(MARKET[:799]), day=DAY, expected=MARKET)

    # The first reading holds 8% of the market: FMP is still writing the date.
    server = _FMP(
        eod_bulk=[
            httpx.Response(200, content=_file(MARKET[:80])),
            httpx.Response(200, content=_file(MARKET[:990])),
        ]
    )
    adapter = FMPAdapter()
    with pytest.raises(FMPBulkNotPublishedError) as partial:
        adapter.acquire(_equity(MARKET[0]), _daily(server))
    held = adapter.classify(partial.value, "member")
    assert (held.kind, held.wait) == (FailureKind.ROUND_RETRY, "publication")
    # Nothing was kept as the date's file: the next round fetches again.
    assert adapter.pending_shared_fetch(EQUITY_DATASET, DAY)
    assert adapter.acquire(_equity(MARKET[0]), _daily(server)).request is not None
    # A listing the written file lacks is that member's own, and final for the round.
    with pytest.raises(FMPBulkRowMissingError) as absent:
        adapter.acquire(_equity(MARKET[-1]), _daily(server))
    assert adapter.classify(absent.value, "member").kind is FailureKind.MEMBER
    assert len(server.requests) == 2


@pytest.mark.parametrize(
    "cohort, fetched_at",
    [
        # A gap backfill asks for the few listings other sources lack.
        (["BIO.B", "ABSENT", "GONE"], CLOSED),
        # A date this old is as complete as FMP will make it.
        (["BIO.B", *MARKET], CLOSED + timedelta(days=2)),
    ],
)
def test_a_gap_cohort_or_an_old_date_takes_the_file_as_it_is(cohort, fetched_at) -> None:
    server = _FMP(eod_bulk=[httpx.Response(200, content=SERVED)])
    adapter = FMPAdapter()
    result = adapter.acquire(_equity("BIO.B"), _daily(server, cohort, fetched_at))
    assert result.request["payload"]["data"][0]["source_symbol"] == "BIO-B"


@pytest.mark.parametrize(
    "response, kind, wait, code",
    [
        (httpx.Response(503), FailureKind.ROUND_RETRY, "publication", "fmp_bulk_unavailable"),
        (httpx.Response(429), FailureKind.ROUND_RETRY, "publication", "fmp_bulk_unavailable"),
        (
            httpx.Response(200, content=b"not,a,file\n"),
            FailureKind.ROUND_RETRY,
            "publication",
            "fmp_bulk_unavailable",
        ),
        (httpx.Response(401), FailureKind.WORK_FAILED, None, "auth_failed"),
        (httpx.Response(403), FailureKind.WORK_FAILED, None, "plan_restricted"),
    ],
)
def test_a_failure_of_the_file_is_the_cohorts_never_a_members(response, kind, wait, code) -> None:
    adapter = FMPAdapter()
    with pytest.raises((FMPResponseError, FMPPayloadError)) as failed:
        adapter.acquire(_equity("BIO.B"), _daily(_FMP(eod_bulk=[response]), ["BIO.B"]))
    failure = adapter.classify(failed.value, "member")
    assert (failure.kind, failure.wait, failure.code) == (kind, wait, code)
    # The same failure of one index request stays that index's own.
    index = adapter.classify(
        FMPResponseError("x", status_code=403, category="plan_restricted"), "member"
    )
    assert index.kind is FailureKind.MEMBER


NASDAQ_LISTED = (
    b"Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares\n"
    b"AAPL|Apple Inc. - Common Stock|Q|N|N|100|N|N\n"
    b"QQQ|Invesco QQQ Trust, Series 1|Q|N|N|100|Y|N\n"
    b"File Creation Time: 1202202617:01|||||||\n"
)
OTHER_LISTED = (
    b"ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol\n"
    b"BRK.B|Berkshire Hathaway Inc. Class B Common Stock|N|BRK.B|N|100|N|BRK-B\n"
    b"BGR|BlackRock Energy and Resources Trust|N|BGR|N|100|N|BGR\n"
    b"BAC$K|Bank of America Corporation Preferred Stock|N|BACpK|N|100|N|BAC-K\n"
    b"File Creation Time: 1202202617:01|||||||\n"
)


def _equity_universe_context(other: bytes = OTHER_LISTED):
    snapshots = dict(zip(NASDAQ_URLS, (NASDAQ_LISTED, other), strict=True))
    return replace(
        _universe_context(_FMP(), observed_at=CLOSED),
        dataset_keys=[EQUITY_DATASET],
        zones={EQUITY_DATASET: ZoneInfo("America/New_York")},
        snapshot=lambda url, provider_response=False: snapshots[url],
        http=None,
    )


def test_the_equity_list_is_the_official_directories_under_fmps_symbols() -> None:
    context = _equity_universe_context()
    groups = FMPAdapter().build_universe([{"dataset_key": EQUITY_DATASET}], context)

    snapshot = groups[EQUITY_DATASET]
    # The directories date the list, and are its whole evidence: no FMP request.
    assert snapshot.effective_date == DAY
    assert snapshot.evidence == dict(zip(NASDAQ_URLS, (NASDAQ_LISTED, OTHER_LISTED), strict=True))
    assert snapshot.supplementary is None
    # The directories' own rules drop the ETF and the preferred share; a closed-end
    # fund named neither stays, since nothing here knows its security type.
    assert [
        (member["symbol"], member["provider_symbol"], member["exchange"], member["mapping_status"])
        for member in snapshot.members
    ] == [
        ("AAPL", "AAPL", "XNAS", "mapped"),
        ("BRK.B", "BRK-B", "XNYS", "mapped"),
        ("BGR", "BGR", "XNYS", "mapped"),
    ]
    # Each member carries the directory's security name, for Source's symbol change
    # candidates (#919).
    assert [member["name"] for member in snapshot.members] == [
        "Apple Inc. - Common Stock",
        "Berkshire Hathaway Inc. Class B Common Stock",
        "BlackRock Energy and Resources Trust",
    ]
    # The snapshots are stored with the dataset of the provider that read them.
    for url in NASDAQ_URLS:
        assert official_snapshot_dataset(url, [EQUITY_DATASET, "us_index_eod"]) == EQUITY_DATASET
        assert official_snapshot_dataset(url, ["us_equity_eod"]) == "us_equity_eod"


def test_directories_of_different_dates_stop_the_equity_refresh() -> None:
    other = OTHER_LISTED.replace(b"1202202617:01", b"1201202621:31")
    with pytest.raises(ReadinessBlockedError, match="different effective dates"):
        FMPAdapter().build_universe(
            [{"dataset_key": EQUITY_DATASET}], _equity_universe_context(other)
        )
