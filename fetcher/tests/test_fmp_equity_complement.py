"""FMP's whole-market end-of-day file fills Twelve Data's US equity gaps (#852)."""

from __future__ import annotations

import gzip
import hashlib
from dataclasses import replace
from datetime import date
from typing import Any

import httpx
import pytest

from findb_fetcher.full_market_errors import MemberUnavailableError
from findb_fetcher.provider_adapters.base import FailureKind
from findb_fetcher.provider_adapters.fmp import EQUITY_COMPLEMENT_DATASET, FMPAdapter
from findb_fetcher.providers.fmp import (
    FMPBulkNotPublishedError,
    FMPBulkRowMissingError,
    FMPPayloadError,
    FMPRowError,
    bulk_rows,
    equity_contract_row,
)
from test_fmp import _FMP, FETCHED, _context, _validated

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
        server, dataset_key=EQUITY_COMPLEMENT_DATASET, trade_date=DAY, fetched_at=FETCHED
    )
    adapter = FMPAdapter()
    assert adapter.pending_shared_fetch(EQUITY_COMPLEMENT_DATASET, DAY)
    assert not adapter.pending_shared_fetch("us_index_eod", DAY)

    first = adapter.acquire(_equity("BIO.B"), context)
    assert not adapter.pending_shared_fetch(EQUITY_COMPLEMENT_DATASET, DAY)
    second = adapter.acquire(_equity("MOG.B"), context)
    with pytest.raises(FMPBulkRowMissingError):
        adapter.acquire(_equity("ABSENT"), context)

    # One request and one compressed raw object for the whole date.
    assert [request.url.params["date"] for request in server.requests] == [DAY.isoformat()]
    assert raw.calls == [(gzip.compress(SERVED, mtime=0), "eod_bulk", "csv_gzip")]
    assert first.raw_object == second.raw_object
    request = _validated(first.request, first.raw_object, contracts_dir)
    assert request["dataset_key"] == EQUITY_COMPLEMENT_DATASET
    assert request["payload"]["data"][0]["symbol"] == "BIO.B"
    assert request["payload"]["data"][0]["source_symbol"] == "BIO-B"
    # Another date, or a new owner, reads its own file.
    adapter.reset()
    assert adapter.pending_shared_fetch(EQUITY_COMPLEMENT_DATASET, DAY)


def test_an_invalid_row_is_that_member_alone() -> None:
    served = _csv('"BAD","{day}",0,0,0,0,0,10', '"GOOD","{day}",1,1,1,1,1,10')
    server = _FMP(eod_bulk=[httpx.Response(200, content=served)])
    context, _, _ = _context(server, dataset_key=EQUITY_COMPLEMENT_DATASET, trade_date=DAY)
    adapter = FMPAdapter()
    with pytest.raises(MemberUnavailableError, match="fmp_value_invalid"):
        adapter.acquire(_equity("BAD"), context)
    assert adapter.acquire(_equity("GOOD"), context).request is not None


def test_bulk_failures_hold_the_date_or_end_one_member() -> None:
    adapter = FMPAdapter()
    waiting = adapter.classify(FMPBulkNotPublishedError("x"), "member")
    assert (waiting.kind, waiting.wait) == (FailureKind.ROUND_RETRY, "publication")
    assert adapter.classify(FMPBulkRowMissingError("x"), "member").kind is FailureKind.MEMBER
    # A listing absent from a published file stays missing; an unpublished file retries.
    assert adapter.member_outcome(FMPBulkRowMissingError("x")) == ("missing", "no_source_row")
    assert adapter.member_outcome(FMPBulkNotPublishedError("x")) is None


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
    requested: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.params["date"])
        return httpx.Response(200, content=SERVED)

    members = [_equity("BIO.B"), _equity("MOG.B"), _equity("ABSENT")]
    item = _item("fmp", EQUITY_COMPLEMENT_DATASET, members)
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
    assert len(s3.puts) == 1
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
    volumes = {body["payload"]["data"][0]["symbol"]: body["payload"]["data"][0]["volume"]
               for body in delivery.prepared}  # fmt: skip
    assert volumes == {"BIO.B": 27, "MOG.B": 35}
