"""Twelve Data responses replay only under the current price basis."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import httpx

from findb_fetcher import provider_work as queue
from findb_fetcher.providers.twelve_data import (
    TWELVE_DATA_RESPONSE_BASIS,
    TwelveDataClient,
    TwelveDataConfig,
)

FIXTURE_PATH = (
    Path(__file__).parent / "fixtures" / "twelve_data" / "aapl_1day_2024-01-02_2024-01-05.json"
)
DAY = date(2024, 1, 5)


def _encoded(raw: bytes) -> bytes:
    return json.dumps(
        {
            "type": "TwelveDataResponse",
            "data": {"payload": json.loads(raw), "raw_bytes": base64.b64encode(raw).decode()},
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def _base(symbol: str = "AAPL", exchange: str | None = None) -> str:
    identity = {
        "symbol": symbol,
        "start_date": DAY,
        "end_date": DAY,
        "outputsize": None,
        "exchange": exchange,
    }
    encoded = json.dumps(identity, sort_keys=True, default=str, separators=(",", ":"))
    return "twelve_daily:" + hashlib.sha256(encoded.encode()).hexdigest()


def _offline_client() -> TwelveDataClient:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise AssertionError("replay must not refetch the provider")

    return TwelveDataClient(
        TwelveDataConfig(api_key="offline-secret"),
        client=httpx.Client(transport=httpx.MockTransport(refuse)),
    )


def _observations(journal: queue.WorkJournal) -> list[tuple[str, str]]:
    with journal.connection() as db:
        return [
            tuple(row)
            for row in db.execute(
                "SELECT response_key,origin FROM work_response_observation ORDER BY rowid"
            )
        ]


def test_current_basis_response_replays_without_provider_io(tmp_path):
    journal = queue.WorkJournal(tmp_path / "journal.sqlite3", "original")
    raw = json.dumps(json.loads(FIXTURE_PATH.read_text())).encode()
    journal.response(
        _base() + ":" + TWELVE_DATA_RESPONSE_BASIS + ":validated-target-v1", _encoded(raw)
    )
    token = queue._current.set(SimpleNamespace(journal=journal))
    try:
        replay = _offline_client().fetch_daily("AAPL", start_date=DAY, end_date=DAY)
    finally:
        queue._current.reset(token)
    assert replay.raw_bytes == raw
    assert _observations(journal) == []


def test_diagnostic_write_failure_never_suppresses_the_source_report(tmp_path, monkeypatch):
    from provider_work_support import owned_unit_work
    from test_full_market import _member, _plan, _runtime

    runtime, source, _ = _runtime(tmp_path)
    runtime._acquisition_allowed = lambda: True

    def acquire(*args):
        raise RuntimeError("private provider detail")

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    runtime._acquire = acquire
    monkeypatch.setattr(runtime.state, "record_diagnostic", locked)
    plan = _plan()
    plan["parts"][0]["member_keys"] = ["AAPL"]
    runtime.state.record_plan(plan, runtime.provider)
    try:
        with owned_unit_work(runtime.provider, tmp_path):
            # The only member failed on its own: the round still scans to its end.
            assert runtime._deliver_plan(plan, {"members": [_member()]}, runtime.feeds[0])
        assert source.outcomes == [
            {"work_item_id": "fp1:123", "member_key": "AAPL", "reason": "source_error"}
        ]
        assert not runtime.state.pending_source_error_keys("p")
    finally:
        runtime.close()
