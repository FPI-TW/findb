"""The universe refresh hands Source the ticker changes the provider lists (#932)."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import httpx
import pytest

from findb_fetcher.full_market_client import FullMarketProtocolError
from findb_fetcher.full_market_universe import NASDAQ_URLS
from findb_fetcher.providers.fmp import (
    FMP_DEFAULT_BASE_URL,
    FMP_SYMBOL_CHANGE_PATH,
    FMP_SYMBOL_CHANGE_ROWS,
    FMPPayloadError,
    symbol_changes,
)
from test_provider_adapter_golden import _clock, _feed, _runtime

EQUITY = "us_equity_fmp_eod"
LIST_URL = FMP_DEFAULT_BASE_URL + FMP_SYMBOL_CHANGE_PATH
LISTED = (
    b"Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares\n"
    b"AAPL|Apple Inc. - Common Stock|Q|N|N|100|N|N\n"
    b"File Creation Time: 1001202621:31|||||||\n"
)
OTHER = (
    b"ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol\n"
    b"IBM|International Business Machines Corporation Common Stock|N|IBM|N|100|N|IBM\n"
    b"File Creation Time: 1001202621:31|||||||\n"
)
ROWS = [
    {"date": "2026-10-01", "companyName": "New Co", "oldSymbol": "OLDCO", "newSymbol": "NEWCO"},
    {"date": "2026-09-30", "companyName": "Unit", "oldSymbol": "GRAF.U", "newSymbol": "TONT.U"},
]
CHANGES = [
    {"old_symbol": "OLDCO", "new_symbol": "NEWCO", "effective_date": "2026-10-01"},
    {"old_symbol": "GRAF.U", "new_symbol": "TONT.U", "effective_date": "2026-09-30"},
]


def test_listed_rows_are_read_as_old_symbol_new_symbol_and_date() -> None:
    raw = json.dumps(
        [
            *ROWS,
            {"date": "2026-09-29 00:00:00", "oldSymbol": "A", "newSymbol": "B"},
            {"date": "2026-09-29", "oldSymbol": "A B", "newSymbol": "C"},
            {"date": "2026-09-29", "oldSymbol": "A", "newSymbol": None},
            {"date": "2026-09-29", "oldSymbol": " D ", "newSymbol": "E"},
            {"companyName": "no symbols"},
        ]
    ).encode()

    # A row that names no two symbols and a date is not a listing's change.
    assert symbol_changes(raw) == [
        *CHANGES,
        {"old_symbol": "D", "new_symbol": "E", "effective_date": "2026-09-29"},
    ]
    for malformed in (b"<html>", b'{"Error Message": "x"}', b'["KRAQ"]'):
        with pytest.raises(FMPPayloadError):
            symbol_changes(malformed)


def _refresh(tmp_path, monkeypatch, listing: httpx.Response, recorded: Any = None):
    """One equity universe refresh; the list request, the submission and the log."""
    from execution_config_support import publication

    monkeypatch.setenv("FMP_API_KEY", "list-key")
    _clock(monkeypatch)
    requested: list[httpx.Request] = []

    def native(request: httpx.Request) -> httpx.Response:
        requested.append(request)
        url = str(request.url).split("?", 1)[0]
        if url == LIST_URL:
            return listing
        return httpx.Response(
            200, content=dict(zip(NASDAQ_URLS, (LISTED, OTHER), strict=True))[url]
        )

    runtime, source, _, s3 = _runtime(
        tmp_path, "fmp", httpx.Client(transport=httpx.MockTransport(native))
    )
    runtime._ensure_proof = lambda: None
    # The equity feed runs in its own lane, beside the index feeds' default one.
    runtime.lane = "equity"
    runtime.installed_feeds = runtime.feeds = [_feed("fmp", EQUITY)]
    source.execution_config = lambda: publication("fmp")
    universes: list[dict[str, Any]] = []
    lists: list[dict[str, Any]] = []
    source.submit = lambda body: universes.append(body) or {"status": "published"}

    def submit_symbol_changes(body: dict[str, Any]) -> dict[str, Any]:
        # The universe is with Source before its changes are.
        assert len(universes) == 1
        lists.append(body)
        if isinstance(recorded, Exception):
            raise recorded
        return recorded

    source.submit_symbol_changes = submit_symbol_changes
    try:
        result = runtime.sync_universes(dataset_keys=[EQUITY])
    finally:
        runtime.close()
    assert result == [{"status": "published"}] and len(universes) == 1
    asked = [request for request in requested if str(request.url).startswith(LIST_URL)]
    return asked, lists, [put["Body"] for put in s3.puts]


def _logged(capsys) -> dict[str, Any]:
    (line,) = [
        json.loads(line)
        for line in capsys.readouterr().out.splitlines()
        if line.startswith('{"symbol_change_list"')
    ]
    return line["symbol_change_list"]


def test_the_refresh_submits_the_list_it_read_and_keeps_its_bytes(tmp_path, monkeypatch, capsys):
    raw = json.dumps(ROWS).encode()
    answer = {
        "created": [CHANGES[0]],
        "recorded": 0,
        "skipped": {"not_instrument": 1},
    }

    asked, lists, stored = _refresh(tmp_path, monkeypatch, httpx.Response(200, content=raw), answer)

    (request,) = asked
    assert dict(request.url.params) == {"limit": str(FMP_SYMBOL_CHANGE_ROWS)}
    assert request.headers["apikey"] == "list-key"
    assert "list-key" not in str(request.url)
    (body,) = lists
    assert body == {
        "version": 1,
        "dataset_key": EQUITY,
        "provider": "fmp",
        "observed_at": "2026-10-02T01:30:00+00:00",
        "evidence": {"url": LIST_URL, "sha256": hashlib.sha256(raw).hexdigest()},
        "changes": CHANGES,
    }
    assert raw in stored
    assert _logged(capsys) == {"dataset": EQUITY, "listed": 2, **answer}


@pytest.mark.parametrize(
    ("listing", "recorded", "error", "submitted"),
    [
        (httpx.Response(503), None, "FMPResponseError", 0),
        (httpx.Response(200, content=b"<html>"), None, "FMPPayloadError", 0),
        # A Backend older than the endpoint, or one that refuses the list.
        (
            httpx.Response(200, content=b"[]"),
            FullMarketProtocolError("Not Found", status_code=404),
            "FullMarketProtocolError",
            1,
        ),
    ],
    ids=["provider_unavailable", "malformed_list", "source_refuses"],
)
def test_a_list_that_cannot_be_read_or_recorded_leaves_the_refresh_as_it_was(
    tmp_path, monkeypatch, capsys, listing, recorded, error, submitted
):
    _, lists, _ = _refresh(tmp_path, monkeypatch, listing, recorded)

    assert len(lists) == submitted
    assert _logged(capsys) == {"dataset": EQUITY, "error": error}


def test_a_dataset_without_a_list_asks_for_none(tmp_path, monkeypatch, capsys):
    from findb_fetcher.provider_adapters.base import ProviderAdapter
    from findb_fetcher.provider_adapters.fmp import FMPAdapter

    assert ProviderAdapter.symbol_change_list(FMPAdapter(), EQUITY, None) is None
    # FMP's index lists never change with the date.
    assert FMPAdapter().symbol_change_list("us_index_eod", None) is None
