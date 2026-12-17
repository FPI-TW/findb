"""Real acquisition boundaries and shared durable account pacing regressions."""

from __future__ import annotations

import gzip
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

import findb_fetcher.full_market_runtime as runtime_module
from findb_fetcher import full_market_cli, provider_work
from findb_fetcher.full_market_runtime import ReadinessBlockedError
from findb_fetcher.full_market_state import FullMarketState, QuotaBlockedError
from findb_fetcher.full_market_universe import TAIFEX_URL, canonical_bytes
from findb_fetcher.provider_adapters import finlab as finlab_adapter
from findb_fetcher.providers.finlab import FinLabSdkGateway
from findb_fetcher.providers.taifex import TaifexOperationalError, fetch_report
from findb_fetcher.providers.twelve_data import (
    TwelveDataClient,
    TwelveDataConfig,
    TwelveDataResponseError,
)
from test_full_market import _checkpoint_reserve, _member, _plan, _proof, _runtime
from test_full_market_finlab_rate import _Clock, _finlab_runtime, _quota


@pytest.mark.parametrize("path", ["catalogue", "daily"])
@pytest.mark.parametrize("response_crosses_midnight", [False, True])
def test_twelve_data_429_account_cooldown_crosses_day_and_shared_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    response_crosses_midnight: bool,
) -> None:
    first, source, raw = _runtime(tmp_path)
    clock = _Clock(monkeypatch)
    clock.elapsed = 43199
    first.proof = _proof(clock.now())
    first._ensure_proof = lambda: None
    monkeypatch.setenv("TWELVE_DATA_API_KEY", "offline-secret")
    calls = []

    def limited(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, clock.now()))
        if response_crosses_midnight:
            clock.elapsed += 2
        return httpx.Response(429, json={"status": "error", "code": 429})

    with httpx.Client(transport=httpx.MockTransport(limited)) as http:
        if path == "catalogue":
            first.http.close()
            first.http = http
            with pytest.raises(QuotaBlockedError):
                first._catalogue()
        else:
            first.adapter.client = TwelveDataClient(
                TwelveDataConfig(api_key="offline-secret"), client=http
            )
            plan = _plan()
            plan["parts"][0]["member_keys"] = ["AAPL"]
            first.state.record_plan(plan, first.provider)
            assert not first._deliver_plan(
                plan, {"release_id": "r", "members": [_member()]}, first.feeds[0]
            )
            assert source.outcomes[-1]["reason"] == "rate_limited"
    cooldown_until = clock.now().timestamp() + 60
    with first.state.connection() as db:
        assert db.execute("SELECT next_at FROM full_pacing").fetchone()[0] == cooldown_until
        assert db.execute(
            "SELECT requests,bytes FROM full_quota WHERE window='2026-10-01'"
        ).fetchone()[:] == (1, 0)
        assert db.execute("SELECT * FROM full_quota WHERE window='2026-10-02'").fetchone() is None
    assert raw.calls == [] and first.catalogue_evidence == {}
    # Cross midnight before a second runtime opens the same account state.
    clock.elapsed = max(clock.elapsed, 43201)
    second, _, _ = _runtime(tmp_path)
    second.proof = first.proof.copy()
    second.proof["expires_at"] = (clock.now() + timedelta(seconds=2)).isoformat()
    _checkpoint_reserve(second)  # Expired legacy evidence cannot bypass or shorten cooldown.
    assert clock.now().timestamp() >= cooldown_until
    second.proof = _proof(clock.now())

    def acquired(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, clock.now()))
        return httpx.Response(503)

    with httpx.Client(transport=httpx.MockTransport(acquired)) as http:
        second.adapter.client = TwelveDataClient(
            TwelveDataConfig(api_key="offline-secret"), client=http
        )
        plan = _plan()
        with pytest.raises(TwelveDataResponseError):
            second._acquire(_member(), plan, plan["parts"][0], {"release_id": "r"}, second.feeds[0])
    assert len(calls) == 2 and calls[-1][1].timestamp() == pytest.approx(cooldown_until + 0.1)
    assert all(wait <= 1 for wait in clock.waits)
    with second.state.connection() as db:
        assert db.execute(
            "SELECT requests,bytes FROM full_quota WHERE window='2026-10-02'"
        ).fetchone()[:] == (1, 1000)
    first.http.close()
    second.http.close()


def test_legacy_dated_cooldown_promoted_and_new_cooldown_preserves_later_permit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, _, _ = _runtime(tmp_path)
    clock = _Clock(monkeypatch)
    clock.elapsed = 43201
    runtime.proof = _proof(clock.now())
    until = clock.now().timestamp() + 5
    with runtime.state.connection() as db:
        db.execute("INSERT INTO full_quota VALUES('twelve_data','2026-10-01',1,1000,?)", (until,))
    runtime.state = FullMarketState(runtime.state.path)
    runtime.state.rate_limited(account="twelve_data", window="2026-10-02", until=until - 2)
    _checkpoint_reserve(runtime)
    assert clock.now().timestamp() == until and clock.waits == [1] * 5
    assert _daily(runtime) == (1, 1000)
    with runtime.state.connection() as db:
        assert db.execute(
            "SELECT requests,bytes FROM full_quota WHERE window='2026-10-02'"
        ).fetchone()[:] == (1, 1000)
    runtime.http.close()


@pytest.mark.parametrize("fail_at", [None, 1, 2])
@pytest.mark.parametrize("missing_etf", [False, True])
def test_finlab_catalogue_slow_gateway_completion_paces_next_field_and_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_at: int | None, missing_etf: bool
) -> None:
    runtime, source, raw, clock, _ = _finlab_runtime(tmp_path, monkeypatch, "tw_equity_eod")
    runtime._ensure_proof = lambda: None
    runtime.feeds[0]["source_timezone"] = "Asia/Taipei"
    runtime.feeds.append({**runtime.feeds[0], "dataset_key": "tw_etf_eod", "asset_class": "etf"})
    runtime.installed_feeds = list(runtime.feeds)
    runtime.proof["datasets"] = ["tw_equity_eod", "tw_etf_eod"]
    members = {
        "equity": {
            **_member(),
            "symbol": "2330",
            "provider_symbol": "2330",
            "exchange": "XTAI",
            "classification": "ordinary",
        },
        "etf": {
            **_member(),
            "symbol": "0050",
            "provider_symbol": "0050",
            "exchange": "XTAI",
            "classification": "etf",
        },
    }
    monkeypatch.setattr(
        finlab_adapter,
        "parse_tw_companies",
        lambda body, *, otc: [] if otc else [members["equity"]],
    )
    monkeypatch.setattr(
        finlab_adapter,
        "parse_tw_ordinary",
        lambda body, *, otc: [] if otc else [members["equity"].copy()],
    )
    monkeypatch.setattr(
        finlab_adapter, "parse_tw_etfs", lambda body, *, otc: [] if otc else [members["etf"].copy()]
    )
    runtime._snapshot = lambda url: b"official snapshot"
    submitted = []
    source.submit = lambda body: submitted.append(body) or body
    calls = []
    frame = SimpleNamespace(
        index=(clock.now().astimezone(runtime_module.ZoneInfo("Asia/Taipei")).date(),),
        columns=("2330",) if missing_etf else ("2330", "0050"),
        loc=_Loc(),
    )

    def get(name: str) -> Any:
        calls.append((name, clock.elapsed))
        clock.elapsed += 2
        if len(calls) == fail_at:
            raise RuntimeError("offline SDK failure")
        return frame

    gateway = FinLabSdkGateway(
        api_token="offline-secret",
        _sdk=SimpleNamespace(login=lambda token: None, data=SimpleNamespace(get=get)),
    )
    runtime.adapter.gateway = lambda *_: gateway
    authorizations = []

    def authorize(method, path):
        assert (
            method == "GET"
            and path
            == "full-market/authorization?consumer=maintenance&execution_profile=full_market"
        )
        authorizations.append(path)
        return {
            "acquisition_allowed": True,
            "authorized_dataset_keys": ["tw_equity_eod", "tw_etf_eod"],
        }

    source.request = authorize
    if fail_at is None:
        runtime.sync_universes()
    else:
        from findb_fetcher.providers.finlab import FinLabOperationalError

        with pytest.raises(FinLabOperationalError):
            runtime.sync_universes()
    assert len(authorizations) == 1
    assert [call[1] for call in calls] == [100, 103][:fail_at]
    assert len(submitted) == (2 if fail_at is None else 0) and runtime.adapter.bundles == {}
    for index, body in enumerate(submitted, start=1):
        mapped = index == 1 or not missing_etf
        assert body["members"][0]["mapping_status"] == ("mapped" if mapped else "gap")
        evidence = [
            row for row in body["evidence"] if row["url"].startswith("https://www.finlab.tw/")
        ]
        assert len(evidence) == int(fail_at != index)
    assert _quota(runtime, "2026-10-01") == (len(calls), 0)
    completion = clock.elapsed
    fresh, _, _ = _runtime(tmp_path, provider="finlab")
    fresh.proof = runtime.proof.copy()
    from findb_fetcher.acquisition import Acquisition, authorization_scope

    with (
        authorization_scope(fresh.source.authorization, state_path=fresh.state.path),
        Acquisition("finlab", credential=gateway._identity_credential) as operation,
    ):
        operation.start()
    assert clock.elapsed == completion + 1
    assert _quota(fresh, "2026-10-01") == (len(calls) + 1, 0)
    assert sum(b"dates" in body for body in raw.calls) == (2 if fail_at is None else fail_at - 1)
    runtime.http.close()
    fresh.http.close()


class _Body(httpx.SyncByteStream):
    def __init__(self, body: bytes) -> None:
        self.body = body

    def __iter__(self) -> Any:
        yield self.body


@pytest.mark.parametrize("path", ["catalogue", "daily"])
@pytest.mark.parametrize("status", [200, 429])
@pytest.mark.parametrize(
    "boundary",
    ["declared", "negative_length", "wire", "encoding", "transport", "non_json", "shape"],
)
def test_known_http_429_survives_invalid_body_and_fresh_shared_hk_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    status: int,
    boundary: str,
) -> None:
    first, _, raw = _runtime(tmp_path)
    clock = _Clock(monkeypatch)
    first.proof = _proof(clock.now())
    first._ensure_proof = lambda: None
    monkeypatch.setenv("TWELVE_DATA_API_KEY", "offline-secret")
    headers = {}
    body = b"[]"
    if boundary == "declared":
        headers = {"Content-Length": "1001"}
    elif boundary == "negative_length":
        headers = {"Content-Length": "-1"}
    elif boundary == "wire":
        body = b"x" * 1200
    elif boundary == "encoding":
        headers = {"Content-Encoding": "br"}
    elif boundary == "non_json":
        body = b"not JSON"
    calls = []
    started_at = clock.now().timestamp()

    class CheckedBody(_Body):
        def __iter__(self) -> Any:
            if status == 429:
                with first.state.connection() as db:
                    assert db.execute("SELECT next_at FROM full_pacing").fetchone()[0] == (
                        started_at + 60
                    )
            if boundary == "transport":
                raise httpx.ReadError("offline read failure")
            yield from super().__iter__()

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.headers["Accept-Encoding"] == "identity"
        return httpx.Response(status, headers=headers, stream=CheckedBody(body))

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        if path == "catalogue":
            first.http.close()
            first.http = http
            error = (
                QuotaBlockedError
                if status == 429
                else ReadinessBlockedError
                if boundary in {"declared", "negative_length", "wire", "encoding", "shape"}
                else httpx.ReadError
                if boundary == "transport"
                else json.JSONDecodeError
            )
            with pytest.raises(error):
                first._catalogue()
        else:
            first.adapter.client = TwelveDataClient(
                TwelveDataConfig(api_key="offline-secret"), client=http
            )
            with pytest.raises(TwelveDataResponseError) as caught:
                first._acquire(
                    _member(), _plan(), _plan()["parts"][0], {"release_id": "r"}, first.feeds[0]
                )
            assert caught.value.status_code == status
            assert caught.value.is_rate_limited is (status == 429)
            assert caught.value.observed_bytes == (
                1200 if boundary == "wire" else 2 if boundary == "shape" and status == 429 else 0
            )
    assert len(calls) == 1
    assert _daily(first) == (1, 0)
    assert (
        raw.calls == []
        and first.catalogue_evidence == {}
        and getattr(first.adapter, "bundles", {}) == {}
    )
    assert first.state.prepared("fp1:123:AAPL") is None
    with first.state.connection() as db:
        permit = db.execute("SELECT next_at FROM full_pacing").fetchone()[0]
        assert permit == pytest.approx(started_at + (60 if status == 429 else 60 / 1597))
    # A fresh runtime must respect the remaining account cooldown after restart.
    clock.elapsed += 1
    second, _, _ = _runtime(tmp_path)
    second.proof = first.proof.copy()
    _checkpoint_reserve(second)
    assert clock.now().timestamp() == started_at + (60 if status == 429 else 1)
    assert clock.waits == ([1] * 59 if status == 429 else [])
    assert _daily(second) == (2, 1000)
    first.http.close()
    second.http.close()


@pytest.mark.parametrize("path", ["catalogue", "daily"])
def test_http_429_cooldown_commits_before_secondary_byte_ledger_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    runtime, _, raw = _runtime(tmp_path)
    clock = _Clock(monkeypatch)
    runtime.proof = _proof(clock.now())
    runtime._ensure_proof = lambda: None
    monkeypatch.setenv("TWELVE_DATA_API_KEY", "offline-secret")
    original_overage = runtime.state.observe_capacity
    until = clock.now().timestamp() + 60

    def record_then_fail(**kwargs: Any) -> None:
        with runtime.state.connection() as db:
            assert db.execute("SELECT next_at FROM full_pacing").fetchone()[0] == until
        original_overage(**kwargs)
        raise QuotaBlockedError("secondary ledger failure")

    monkeypatch.setattr(runtime.state, "observe_capacity", record_then_fail)
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(429, stream=_Body(b"x" * 1200))
        )
    ) as http:
        if path == "catalogue":
            runtime.http.close()
            runtime.http = http
            acquire = runtime._catalogue
        else:
            runtime.adapter.client = TwelveDataClient(
                TwelveDataConfig(api_key="offline-secret"), client=http
            )

            def acquire() -> Any:
                return runtime._acquire(
                    _member(), _plan(), _plan()["parts"][0], {"release_id": "r"}, runtime.feeds[0]
                )

        with pytest.raises(QuotaBlockedError, match="secondary ledger failure"):
            acquire()
    assert _daily(runtime) == (1, 0)
    assert raw.calls == [] and runtime.catalogue_evidence == {}
    clock.elapsed += 1
    fresh, _, _ = _runtime(tmp_path)
    fresh.proof = runtime.proof.copy()
    _checkpoint_reserve(fresh)
    assert clock.now().timestamp() == until and clock.waits == [1] * 59
    with fresh.state.connection() as db:
        assert db.execute("SELECT next_at FROM full_pacing").fetchone()[0] == pytest.approx(
            until + 0.1
        )
    runtime.http.close()
    fresh.http.close()


@pytest.mark.parametrize("body", [b"not JSON", b"x" * 1200])
def test_daily_invalid_http_429_stops_delivery_without_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: bytes
) -> None:
    runtime, source, raw = _runtime(tmp_path)
    clock = _Clock(monkeypatch)
    runtime.proof = _proof(clock.now())
    plan = _plan()
    plan["parts"][0]["member_keys"] = ["AAPL"]
    runtime.state.record_plan(plan, runtime.provider)
    runtime.delivery = SimpleNamespace(
        prepare=lambda *args: pytest.fail("invalid 429 response prepared")
    )
    with httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(429, stream=_Body(body)))
    ) as http:
        runtime.adapter.client = TwelveDataClient(
            TwelveDataConfig(api_key="offline-secret"), client=http
        )
        assert not runtime._deliver_plan(
            plan, {"release_id": "r", "members": [_member()]}, runtime.feeds[0]
        )
    assert source.outcomes[-1]["reason"] == "rate_limited"
    assert runtime.state.prepared("fp1:123:AAPL") is None and raw.calls == []
    assert _daily(runtime) == (1, 0)
    runtime.http.close()


def _daily(runtime: Any) -> tuple[int, int]:
    with runtime.state.connection() as db:
        row = db.execute(
            "SELECT SUM(requests) AS requests,SUM(bytes) AS bytes FROM full_quota WHERE (account=? OR account LIKE ?) AND window=(SELECT MAX(window) FROM full_quota WHERE (account=? OR account LIKE ?) AND length(window)=10)",
            (runtime.provider, runtime.provider + ":%", runtime.provider, runtime.provider + ":%"),
        ).fetchone()
        return row["requests"] or 0, row["bytes"] or 0


@pytest.mark.parametrize("declared_length", [False, True])
def test_actual_twelve_data_stream_uses_readiness_cap_before_preparation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    declared_length: bool,
) -> None:
    runtime, _, raw = _runtime(tmp_path)
    monkeypatch.setenv("TWELVE_DATA_API_KEY", "offline-secret")
    body = canonical_bytes({"status": "ok", "meta": {}, "padding": "x" * 2228})
    assert len(body) == 2266
    calls = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(
            200,
            headers={"Content-Length": str(len(body))} if declared_length else {},
            stream=_Body(body),
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        runtime.adapter.client = TwelveDataClient(
            TwelveDataConfig(api_key="offline-secret", max_response_bytes=8000000), client=client
        )
        plan = _plan()
        plan["parts"][0]["member_keys"] = ["AAPL"]
        runtime.state.record_plan(plan, runtime.provider)
        runtime.delivery = SimpleNamespace(
            prepare=lambda *args: pytest.fail("oversized provider response prepared")
        )
        runtime._deliver_plan(plan, {"release_id": "r", "members": [_member()]}, runtime.feeds[0])
    assert len(calls) == 1
    assert raw.calls == []
    assert runtime.state.prepared("fp1:123:AAPL") is None
    # Declared length rejects before reading; a received oversized chunk is retained in ledger.
    assert _daily(runtime) == (1, 0)
    runtime.http.close()


def test_actual_twelve_data_creation_tightens_environment_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, _, _ = _runtime(tmp_path)
    monkeypatch.setenv("TWELVE_DATA_API_KEY", "offline-secret")
    monkeypatch.setenv("TWELVE_DATA_MAX_RESPONSE_BYTES", "8000000")
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: runtime.http)
    with pytest.raises(TwelveDataResponseError):
        runtime._acquire(
            _member(), _plan(), _plan()["parts"][0], {"release_id": "r"}, runtime.feeds[0]
        )
    assert runtime.adapter.client._config.max_response_bytes == 1000
    runtime.http.close()


class _Loc:
    def __getitem__(self, key: Any) -> int:
        return 1000 if self.volume else 10

    volume = False


def _real_finlab_gateway(runtime: Any, symbols: tuple[str, ...]) -> list[str]:
    calls = []
    loc = _Loc()
    frame = SimpleNamespace(index=(date(2026, 10, 1),), columns=symbols, loc=loc)

    def get(name: str) -> Any:
        calls.append(name)
        loc.volume = name == "price:成交股數"
        return frame

    gateway = FinLabSdkGateway(
        api_token="offline-secret",
        _sdk=SimpleNamespace(login=lambda token: None, data=SimpleNamespace(get=get)),
    )
    runtime.adapter.gateway = lambda *_: gateway
    return calls


@pytest.mark.parametrize("bound,expected_calls,expected_bytes", [(1000, 1, 2449), (2500, 5, 12849)])
def test_real_finlab_gateway_oversized_field_rejects_and_records_observable_overage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bound: int,
    expected_calls: int,
    expected_bytes: int,
) -> None:
    runtime, source, raw, _, context = _finlab_runtime(tmp_path, monkeypatch, "tw_equity_eod")
    symbols = tuple(f"{1000 + index}" for index in range(200))
    context.release["members"] = [
        {
            "symbol": symbol,
            "provider_symbol": symbol,
            "member_key": symbol,
            "mapping_status": "mapped",
        }
        for symbol in symbols
    ]
    context.plan["parts"][0]["member_keys"] = [symbols[0]]
    runtime.state.record_plan(context.plan, runtime.provider)
    calls = _real_finlab_gateway(runtime, symbols)
    runtime.proof["max_response_bytes"] = bound
    runtime.proof["bytes_per_day"] = 5 * bound
    runtime.delivery = SimpleNamespace(
        prepare=lambda *args: pytest.fail("oversized SDK table prepared")
    )
    runtime._deliver_plan(context.plan, context.release, runtime.feeds[0])
    assert len(calls) == expected_calls
    observed = len(
        canonical_bytes({"dates": ["2026-10-01"], "symbols": symbols, "values": [["10"] * 200]})
    )
    assert observed == 2449
    assert _quota(runtime, "2026-10-01")[0] == expected_calls
    assert _quota(runtime, "2026-10-01")[1] == 0
    assert raw.calls == [] and runtime.adapter.bundles == {}
    assert runtime.state.prepared("tw_equity_eod:" + symbols[0]) is None
    assert source.outcomes == [
        {"work_item_id": "tw_equity_eod", "member_key": symbols[0], "reason": "source_error"}
    ]
    runtime.http.close()


def test_finlab_valid_five_field_bundle_can_exceed_single_response_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, _, raw, _, context = _finlab_runtime(tmp_path, monkeypatch, "tw_equity_eod")
    runtime.proof["max_response_bytes"] = 100
    calls = _real_finlab_gateway(runtime, ("2330", "2317"))
    requests = runtime._acquire(
        context.release["members"][0],
        context.plan,
        context.plan["parts"][0],
        context.release,
        runtime.feeds[0],
    )
    assert len(calls) == 5 and len(requests) == 1
    assert 100 < len(raw.calls[0]) <= 5 * 100 + 64
    assert _quota(runtime, "2026-10-01") == (5, 0)
    runtime.http.close()


@pytest.mark.parametrize("path", ["catalogue", "latest", "historical"])
def test_other_provider_acquisition_paths_enforce_verified_byte_bound(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    provider = "twelve_data" if path == "catalogue" else "taifex"
    runtime, _, raw = _runtime(tmp_path, provider=provider)
    clock = _Clock(monkeypatch)
    runtime.proof = _proof(clock.now())
    oversized = b"x" * 2266
    runtime.http.close()
    runtime.http = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=_Body(oversized)))
    )
    runtime._ensure_proof = lambda: None
    monkeypatch.setenv("TWELVE_DATA_API_KEY", "offline-secret")
    if path == "catalogue":
        acquire = runtime._catalogue
    elif path == "latest":
        _checkpoint_reserve(runtime)

        def acquire() -> Any:
            return runtime._snapshot(TAIFEX_URL, provider_response=True)
    else:
        _checkpoint_reserve(runtime)

        def acquire() -> Any:
            return fetch_report(
                runtime.http,
                target_date=date(2026, 10, 1),
                latest=False,
                max_response_bytes=1000,
                on_observed_bytes=runtime._observed_response,
            )

    with pytest.raises(ReadinessBlockedError, match="size bound"):
        acquire()
    assert (
        _daily(runtime)[1] > 1000
        if path in {"snapshot", "latest", "historical"}
        else _daily(runtime)[1] == 0
    )
    assert raw.calls == []
    runtime.http.close()


@pytest.mark.parametrize("provider", ["twelve_data", "finlab", "taifex"])
def test_restart_runtime_waits_entire_durable_account_rate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
) -> None:
    first, _, _ = _runtime(tmp_path, provider=provider)
    clock = _Clock(monkeypatch)
    first.proof = _proof(clock.now())
    first.proof["requests_per_second"] = 1 / 120
    _checkpoint_reserve(first)
    second, _, _ = _runtime(tmp_path, provider=provider)
    second.proof = first.proof.copy()
    _checkpoint_reserve(second)
    assert clock.elapsed == 220 and clock.waits == [1] * 120
    assert _daily(second)[0] == 2
    first.http.close()
    second.http.close()


def test_shared_instances_take_one_transactional_permit(tmp_path: Path) -> None:
    states = [
        FullMarketState(tmp_path / "state.sqlite3", clock=lambda: 1790856000) for _ in range(2)
    ]
    barrier = Barrier(2)

    def take(state: FullMarketState) -> Any:
        barrier.wait()
        return state.reserve_acquisition(
            account="twelve_data",
            interval=120,
            requests=1,
            byte_count=1000,
            request_limit=10,
            byte_limit=10000,
            minute_limit=10,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(take, states))
    assert sorted(results) == [(0, 0, 1, "2026-10-01"), (120, 0, 0, "2026-10-01")]
    with states[0].connection() as db:
        assert db.execute("SELECT SUM(requests),SUM(bytes) FROM full_quota").fetchone()[:] == (
            2,
            1000,
        )
        assert db.execute("SELECT next_at FROM full_pacing").fetchone()[0] == 1790856120


def test_clock_rollback_preserves_pacing_without_expiry_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, _, _ = _runtime(tmp_path)
    clock = _Clock(monkeypatch)
    runtime.proof = _proof(clock.now())
    runtime.proof["requests_per_second"] = 1 / 120
    _checkpoint_reserve(runtime)
    clock.elapsed = 90
    _checkpoint_reserve(runtime)
    assert clock.elapsed == 220 and clock.waits == [1] * 130
    runtime.proof["expires_at"] = (clock.now() + timedelta(seconds=2)).isoformat()
    _checkpoint_reserve(runtime)
    assert _daily(runtime)[0] == 3
    runtime.http.close()


def test_failed_minute_quota_changes_neither_daily_nor_pacing_permit(
    tmp_path: Path,
) -> None:
    now = 1790856000.0
    state = FullMarketState(tmp_path / "state.sqlite3", clock=lambda: now)
    kwargs = dict(
        account="finlab",
        interval=1,
        requests=1,
        byte_count=1000,
        request_limit=10,
        byte_limit=10000,
        minute_limit=1,
    )
    state.reserve_acquisition(**kwargs)
    now += 1
    with pytest.raises(QuotaBlockedError):
        state.reserve_acquisition(**kwargs)
    with state.connection() as db:
        assert (
            db.execute("SELECT requests FROM full_quota WHERE length(window)=10").fetchone()[0] == 1
        )
        assert db.execute("SELECT next_at FROM full_pacing").fetchone()[0] == 1790856001


def test_expiry_during_transaction_keeps_reservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, _, _ = _runtime(tmp_path)
    clock = _Clock(monkeypatch)
    runtime.proof = _proof(clock.now())
    original = runtime.state.reserve_acquisition

    def delayed(**kwargs: Any) -> Any:
        result = original(**kwargs)
        clock.elapsed += 2
        return result

    runtime.state.reserve_acquisition = delayed
    runtime.proof["expires_at"] = (clock.now() + timedelta(seconds=1)).isoformat()
    _checkpoint_reserve(runtime)
    assert _daily(runtime) == (1, 1000)
    runtime.http.close()


def test_sqlite_contention_preserves_actual_one_second_permit_spacing(tmp_path: Path) -> None:
    first, _, _ = _runtime(tmp_path)
    second, _, _ = _runtime(tmp_path)
    grant_clocks: dict[int, list[float]] = {}
    for runtime in (first, second):
        runtime.proof = _proof(datetime.now(timezone.utc))
        runtime.proof["requests_per_second"] = 1
        # Record the real grant clock each state samples after owning the lock.
        # Timing the caller after the reservation returns adds thread-scheduling
        # jitter that can shrink the observed gap on a busy CI runner.
        samples = grant_clocks.setdefault(id(runtime), [])
        runtime.state.clock = lambda samples=samples: samples.append(time.time()) or samples[-1]
    started = Barrier(3)

    def take(runtime: Any) -> float:
        started.wait()
        _checkpoint_reserve(runtime)
        return grant_clocks[id(runtime)][-1]

    # Both processes enter with a pre-lock clock more than one permit old.
    with sqlite3.connect(first.state.path) as blocker, ThreadPoolExecutor(max_workers=2) as pool:
        blocker.execute("BEGIN IMMEDIATE")
        pending = [pool.submit(take, runtime) for runtime in (first, second)]
        started.wait()
        time.sleep(1.2)
        blocker.commit()
        actual_permits = sorted(future.result(timeout=5) for future in pending)
    assert actual_permits[1] - actual_permits[0] >= 0.98
    assert _daily(first) == (2, 2000)
    first.http.close()
    second.http.close()


@pytest.mark.parametrize("boundary", ["minute", "day"])
def test_sqlite_wait_uses_post_lock_quota_window_and_overage_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    runtime, _, _ = _runtime(tmp_path)
    clock = _Clock(monkeypatch)
    clock.elapsed = 59 if boundary == "minute" else 43199
    runtime.proof = _proof(clock.now())
    old_day = clock.now().date().isoformat()
    old_minute = clock.now().strftime("%Y-%m-%dT%H:%M")
    runtime.state.clock = lambda: clock.now().timestamp()
    entered = Event()
    original_connection = runtime.state.connection

    @contextmanager
    def traced_connection() -> Any:
        with original_connection() as db:
            db.set_trace_callback(
                lambda statement: entered.set() if statement == "BEGIN IMMEDIATE" else None
            )
            yield db

    monkeypatch.setattr(runtime.state, "connection", traced_connection)

    def take() -> None:
        _checkpoint_reserve(runtime)

    # A real SQLite writer blocks reservation while UTC crosses a quota boundary.
    with sqlite3.connect(runtime.state.path) as blocker, ThreadPoolExecutor(max_workers=1) as pool:
        blocker.execute("BEGIN IMMEDIATE")
        pending = pool.submit(take)
        assert entered.wait(timeout=2)
        # The real SQLite trace confirms BEGIN has reached the write-lock boundary.
        clock.elapsed += 2
        expected_epoch = clock.now().timestamp()
        blocker.commit()
        pending.result(timeout=3)
    new_day = clock.now().date().isoformat()
    new_minute = clock.now().strftime("%Y-%m-%dT%H:%M")
    assert runtime.reservation_window == new_day
    with runtime.state.connection() as db:
        rows = {
            row["window"]: (row["requests"], row["bytes"])
            for row in db.execute("SELECT * FROM full_quota")
        }
        assert rows == {new_day: (1, 1000), new_minute: (1, 0)}
        assert old_minute not in rows
        if boundary == "day":
            assert old_day not in rows
        assert db.execute("SELECT next_at FROM full_pacing").fetchone()[0] > expected_epoch
    with pytest.raises(ReadinessBlockedError, match="size bound"):
        runtime._observed_response(1200)
    assert _daily(runtime) == (1, 1200)
    runtime.http.close()


@pytest.mark.parametrize("path", ["catalogue", "snapshot", "report"])
@pytest.mark.parametrize(
    "boundary", ["gzip", "encoding", "declared", "invalid", "negative", "wire", "identity"]
)
def test_http_catalogue_and_public_reports_enforce_exact_raw_body_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, boundary: str
) -> None:
    runtime, _, raw = _runtime(tmp_path)
    clock = _Clock(monkeypatch)
    runtime.proof = _proof(clock.now())
    runtime.proof["max_response_bytes"] = 20
    runtime._ensure_proof = lambda: None
    monkeypatch.setenv("TWELVE_DATA_API_KEY", "offline-secret")
    body = b'{"data":[]}'
    headers = {}
    if boundary == "gzip":
        body = gzip.compress(body)
        headers = {"Content-Encoding": "gzip", "Content-Length": str(len(body))}
        assert len(body) == 31
    elif boundary == "encoding":
        headers = {"Content-Encoding": "br"}
    elif boundary == "declared":
        headers = {"Content-Length": "21"}
    elif boundary in {"invalid", "negative"}:
        headers = {"Content-Length": "invalid" if boundary == "invalid" else "-1"}
    elif boundary == "wire":
        body += b" " * 21
    else:
        headers = {"Content-Length": str(len(body)), "Content-Encoding": "Identity"}
    calls = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.headers["Accept-Encoding"] == "identity"
        return httpx.Response(200, headers=headers, stream=_Body(body))

    runtime.http.close()
    runtime.http = httpx.Client(transport=httpx.MockTransport(handle))
    if path == "catalogue":
        acquire = runtime._catalogue
    else:
        _checkpoint_reserve(runtime)
        if path == "snapshot":

            def acquire() -> Any:
                return runtime._snapshot(TAIFEX_URL, provider_response=True)
        else:

            def acquire() -> Any:
                return fetch_report(
                    runtime.http,
                    target_date=date(2026, 10, 1),
                    latest=False,
                    max_response_bytes=20,
                    on_observed_bytes=runtime._observed_response,
                    on_bounded_response=lambda size, declared: runtime._observed_response(
                        size, declared=declared
                    ),
                )

    if boundary == "identity":
        assert acquire() == ([] if path == "catalogue" else body)
        if path != "report":
            assert raw.calls == [body]
        if path == "catalogue":
            assert list(runtime.catalogue_evidence.values()) == [body]
    else:
        error = (
            ReadinessBlockedError
            if path != "report" or boundary in {"gzip", "declared", "wire"}
            else TaifexOperationalError
        )
        message = (
            "Content-Encoding"
            if boundary == "encoding"
            else "Content-Length"
            if boundary in {"invalid", "negative"}
            else "size"
        )
        if error is TaifexOperationalError:
            message = "response bound failed"
        with pytest.raises(error, match=message):
            acquire()
        assert (
            raw.calls == []
            and runtime.catalogue_evidence == {}
            and getattr(runtime.adapter, "bundles", {}) == {}
        )
    assert len(calls) == 1
    assert _daily(runtime) == (
        (2, len(body) if boundary == "wire" else 20)
        if path == "snapshot"
        else (1, len(body) if boundary == "wire" else 20)
        if path == "report"
        else (1, 0)
    )
    runtime.http.close()

    with runtime.state.connection() as db:
        violation = db.execute("SELECT * FROM full_capacity_violation").fetchone()
        if boundary in {"gzip", "declared", "wire"}:
            assert violation is not None
            assert violation["received_bytes"] == (len(body) if boundary == "wire" else 0)
            assert violation["declared_bytes"] == (
                31 if boundary == "gzip" else 21 if boundary == "declared" else 0
            )
        else:
            assert violation is None


@pytest.mark.parametrize("buffered", [True, False])
def test_official_universe_snapshot_enforces_enrolled_bound_and_records_violation(
    tmp_path, buffered
):
    from findb_fetcher.full_market_universe import NASDAQ_URLS

    runtime, _, _ = _runtime(tmp_path)
    runtime.proof = {"max_response_bytes": 100}

    def response(request):
        if buffered:
            return httpx.Response(200, content=b"x" * 250)
        return httpx.Response(200, stream=_Body(b"x" * 250))

    runtime.http.close()
    runtime.http = httpx.Client(transport=httpx.MockTransport(response))
    with pytest.raises(ReadinessBlockedError, match="size bound"):
        runtime._snapshot(NASDAQ_URLS[0])
    assert runtime.snapshot_objects == {}
    with runtime.state.connection() as db:
        row = db.execute("SELECT * FROM full_capacity_violation").fetchone()
        assert row["account"] == "twelve_data" and row["observed_bytes"] == 250
    runtime.close()


@pytest.mark.parametrize("boundary", ["header", "transport"])
def test_official_snapshot_records_only_received_bytes_on_incomplete_body(tmp_path, boundary):
    from findb_fetcher.full_market_universe import NASDAQ_URLS

    runtime, _, _ = _runtime(tmp_path)
    runtime.proof = {"max_response_bytes": 100}
    observed = []
    original_observer = runtime._observed_response

    def observe(size, **kwargs):
        observed.append(size)
        return original_observer(size, **kwargs)

    runtime._observed_response = observe

    class Partial(httpx.SyncByteStream):
        def __iter__(self):
            yield b"x" * 50
            raise httpx.ReadError("offline interrupted body")

    headers = {"Content-Length": "250"} if boundary == "header" else {}
    stream = _Body(b"x" * 250) if boundary == "header" else Partial()
    runtime.http.close()
    runtime.http = httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, headers=headers, stream=stream))
    )
    with pytest.raises(ReadinessBlockedError if boundary == "header" else httpx.ReadError):
        runtime._snapshot(NASDAQ_URLS[0])
    with runtime.state.connection() as db:
        # Do not invent the unread 250 as received bytes.
        row = db.execute("SELECT * FROM full_capacity_violation").fetchone()
        if boundary == "header":
            assert row["received_bytes"] == 0 and row["declared_bytes"] == 250
            assert row["observed_bytes"] == 250
        else:
            assert row is None
    assert runtime.snapshot_objects == {}
    assert observed == ([0] if boundary == "header" else [50])
    runtime.close()


def test_cached_taifex_report_checks_control_without_provider_quota(tmp_path, monkeypatch):
    from uuid import UUID

    from findb_fetcher import full_market_cli
    from findb_fetcher.providers.taifex import parse_report, report_members
    from test_full_market import _taifex

    runtime, _, _ = _runtime(tmp_path, provider="taifex")
    day = date(2026, 10, 1)
    raw = canonical_bytes(
        [_taifex(product=product, month="202610", session="一般") for product in ("TX", "MTX")]
    )
    rows = parse_report(raw, target_date=day)
    members = report_members(rows)
    for member, row in zip(members, rows, strict=True):
        member.update(
            session=row["session"], member_key=row["contract_code"] + ":" + row["session"]
        )
    runtime.adapter.reports[day.isoformat()] = (raw, rows, False)
    calls = []

    def poll(**kwargs):
        calls.append("control")
        return SimpleNamespace(desired_state="running")

    def authorize(*args):
        calls.append("authorization")
        return {"acquisition_allowed": True}

    # Use the actual CLI callback, including its control/auth calls.
    can_acquire = full_market_cli.acquisition_gate(
        "full_market", SimpleNamespace(poll=poll), SimpleNamespace(request=authorize)
    )
    monkeypatch.setenv("FETCHER_CONSUMER_PROFILE", "full_market")

    def deliver(prepared):
        calls.append("ingest")
        return SimpleNamespace(run_id=UUID(int=1))

    def status(*args, **kwargs):
        calls.append("status")
        return SimpleNamespace(
            status="completed", failed_records=0, success_records=1, total_records=1
        )

    runtime.can_acquire = can_acquire
    runtime.delivery = SimpleNamespace(
        prepare=lambda request: request, deliver=deliver, get_run_status=status
    )
    plan = _plan()
    plan["dataset_key"] = "tw_futures_eod"
    plan["parts"][0]["member_keys"] = [member["member_key"] for member in members]
    runtime.state.record_plan(plan, "taifex")
    feed = {**runtime.feeds[0], "dataset_key": "tw_futures_eod", "slot_id": "taiwan_market_window"}
    try:
        assert runtime._deliver_plan(plan, {"release_id": "r", "members": members}, feed)
        # The gate is asked once and its open answer reused for both members: no
        # provider call goes out, which alone would ask again.
        assert calls == ["control", "authorization", *(["ingest", "status"] * len(members))]
        assert len(members) == 2
        # A cached report needs no new provider permit/request for either member.
        with runtime.state.connection() as db:
            assert db.execute("SELECT count(*) FROM full_quota").fetchone()[0] == 0
    finally:
        runtime.close()


@pytest.mark.parametrize("path", ["snapshot", "catalogue", "daily", "taifex-report"])
@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize(
    "buffered,boundary",
    [
        (False, "bounded"),
        (True, "bounded"),
        (False, "header"),
        (True, "header"),
        (False, "header-encoding"),
        (True, "header-encoding"),
        (False, "wire"),
        (True, "wire"),
        (False, "transport"),
        (False, "invalid-length"),
        (False, "encoding"),
    ],
)
def test_http_error_boundaries_use_actual_shared_account_before_body_failures(
    tmp_path,
    monkeypatch,
    path,
    status,
    buffered,
    boundary,
):
    from findb_fetcher import account_governor
    from findb_fetcher.full_market_universe import NASDAQ_URLS

    runtime, _, raw_store = _runtime(tmp_path)
    clock = _Clock(monkeypatch)
    started = clock.now().timestamp()
    shared_path = tmp_path / "account" / "governor.sqlite3"
    shared = FullMarketState(shared_path)
    _, _, _, window = shared.reserve_acquisition(
        account="actual-provider-account",
        interval=0,
        requests=0,
        byte_count=10,
        request_limit=100,
        byte_limit=10000,
        minute_limit=100,
    )
    runtime.proof = {**_proof(clock.now()), "max_response_bytes": 10}
    runtime.reservation_window = window
    runtime._ensure_proof = lambda: None
    monkeypatch.setenv("FETCHER_CONSUMER_PROFILE", "full_market")
    monkeypatch.setenv("TWELVE_DATA_API_KEY", "offline-fixture")
    import hashlib

    from findb_fetcher import acquisition

    monkeypatch.setenv("FETCHER_ACCOUNT_STATE_PATH", str(shared_path))
    shared.account_identity(
        "taifex" if path == "taifex-report" else "twelve_data",
        hashlib.sha256(b"public" if path == "taifex-report" else b"offline-fixture").hexdigest(),
        "actual-provider-account",
    )
    monkeypatch.setattr(
        acquisition, "limits", lambda provider: {**runtime.proof, "requests_per_second": 10}
    )
    headers = {"Content-Length": "100"} if boundary in {"header", "header-encoding"} else {}
    if boundary == "invalid-length":
        headers["Content-Length"] = "invalid"
    if boundary in {"encoding", "header-encoding"}:
        headers["Content-Encoding"] = "gzip"
    body = b"x" * (25 if boundary in {"header", "wire", "header-encoding"} else 5)
    observed = []
    original = runtime._observed_response

    def observe(size, **kwargs):
        observed.append((size, kwargs.get("declared", 0)))
        return original(size, **kwargs)

    runtime._observed_response = observe

    class Partial(httpx.SyncByteStream):
        def __iter__(self):
            yield b"12345"
            raise httpx.ReadError("offline interrupted HTTP error body")

    def response(request):
        if buffered:
            result = httpx.Response(status, content=body)
            result.headers.update(
                headers
            )  # Model already-decoded buffered content without inventing wire bytes.
            if boundary == "wire":
                del result.headers["Content-Length"]
            return result
        return httpx.Response(
            status, headers=headers, stream=Partial() if boundary == "transport" else _Body(body)
        )

    runtime.http.close()
    runtime.http = httpx.Client(transport=httpx.MockTransport(response))
    if path == "daily":
        runtime.adapter.client = TwelveDataClient(
            TwelveDataConfig(api_key="offline-fixture"), client=runtime.http
        )

    def acquire():
        if path == "snapshot":
            return runtime._snapshot(NASDAQ_URLS[0])
        if path == "catalogue":
            return runtime._catalogue()
        if path == "daily":
            return runtime._acquire(
                _member(), _plan(), _plan()["parts"][0], {"release_id": "r"}, runtime.feeds[0]
            )
        return fetch_report(
            runtime.http,
            target_date=date(2026, 10, 1),
            latest=False,
            max_response_bytes=10,
            on_observed_bytes=runtime._observed_response,
            on_bounded_response=lambda size, declared: runtime._observed_response(
                size, declared=declared
            ),
            on_http_rate_limited=runtime._rate_limited,
        )

    try:
        with pytest.raises(
            (
                ReadinessBlockedError,
                QuotaBlockedError,
                TwelveDataResponseError,
                TaifexOperationalError,
                httpx.ReadError,
            )
        ):
            from findb_fetcher.acquisition import authorization_scope

            with authorization_scope(runtime.source.authorization, state_path=shared_path):
                acquire()
        assert runtime.snapshot_objects == {} and raw_store.calls == []
        assert runtime.catalogue_evidence == {}
        expected_actual = 25 if boundary == "wire" or (boundary == "header" and buffered) else 0
        violated = boundary in {"header", "header-encoding", "wire"}
        with shared.connection() as db:
            row = db.execute(
                "SELECT * FROM full_quota WHERE account='actual-provider-account' AND window=?",
                (window,),
            ).fetchone()
            assert (row["requests"], row["bytes"]) == (1, 10)
            pacing = db.execute(
                "SELECT next_at FROM full_pacing WHERE account='actual-provider-account'"
            ).fetchone()[0]
            assert pacing == started + (60 if status == 429 else 0.1)
            assert db.execute("SELECT * FROM full_capacity_violation").fetchone() is None
        with runtime.state.connection() as db:
            assert db.execute("SELECT count(*) FROM full_quota").fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM full_pacing").fetchone()[0] == (
                1 if status == 429 else 0
            )
            violation = db.execute("SELECT * FROM full_capacity_violation").fetchone()
            if violated:
                assert violation["account"] == "twelve_data"
                assert violation["received_bytes"] == expected_actual
                assert violation["declared_bytes"] == (
                    100 if boundary in {"header", "header-encoding"} else 0
                )
            else:
                assert violation is None
        if path in {"snapshot", "taifex-report"} and boundary == "transport":
            assert observed == [(5, 0)]
        # A distinct consumer/process opens the shared governor after restart.
        restarted = FullMarketState(shared_path)

        def reserve():
            return restarted.reserve_acquisition(
                account="actual-provider-account",
                interval=0.1,
                requests=1,
                byte_count=10,
                request_limit=100,
                byte_limit=10000,
                minute_limit=100,
            )

        wait, *_ = reserve()
        assert wait == pytest.approx(60 if status == 429 else 0.1, abs=1e-6)
        clock.elapsed += 60 if status == 429 else 1
        assert reserve()[0] == 0
        # Shared provider cooldown/violation does not stop prepared Source drain.
        allocation = tmp_path / "account.json"
        allocation.write_text('{"source_requests_per_minute":120}')
        monkeypatch.setenv("FETCHER_ACCOUNT_ALLOCATION_FILE", str(allocation))
        monkeypatch.setenv("FETCHER_ACCOUNT_STATE_PATH", str(shared_path))
        account_governor.source_permit("prepared-source-key")
    finally:
        runtime.close()


def test_429_is_committed_before_secondary_observer_failure(tmp_path, monkeypatch):
    from findb_fetcher.full_market_universe import NASDAQ_URLS

    runtime, _, _ = _runtime(tmp_path)
    clock = _Clock(monkeypatch)
    runtime.proof = {"max_response_bytes": 10}
    runtime._observed_response = lambda *args, **kwargs: (_ for _ in ()).throw(
        QuotaBlockedError("offline ledger failure")
    )
    runtime.http.close()
    runtime.http = httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(429, stream=_Body(b"123")))
    )
    try:
        with pytest.raises(QuotaBlockedError, match="ledger failure"):
            runtime._snapshot(NASDAQ_URLS[0])
        with runtime.state.connection() as db:
            assert (
                db.execute(
                    "SELECT next_at FROM full_pacing WHERE account='twelve_data'"
                ).fetchone()[0]
                == clock.now().timestamp() + 60
            )
    finally:
        runtime.close()


@pytest.mark.parametrize("length", ["100", "invalid", "-1", None])
def test_buffered_encoded_error_uses_measured_wire_bytes_instead_of_decoded_length(length):
    from findb_fetcher.http_response import BoundedResponseError, read_identity_response

    wire = gzip.compress(b"x" * 250)
    headers = {"Content-Encoding": "gzip"}
    if length is not None:
        headers["Content-Length"] = length
    response = httpx.Response(429, headers=headers, stream=_Body(wire))
    response.read()  # Model an already-buffered client with a real raw-byte counter.
    assert len(response.content) == 250 and response.num_bytes_downloaded == len(wire)
    with pytest.raises(BoundedResponseError) as caught:
        read_identity_response(response, bound=10)
    assert caught.value.observed_bytes == len(wire)
    assert caught.value.observed_bytes != 250
    assert caught.value.declared_bytes == (100 if length == "100" else 0)


@pytest.mark.parametrize("consumer", ["historical"])
@pytest.mark.parametrize(
    "buffered,boundary",
    [
        (buffered, boundary)
        for buffered in [False, True]
        for boundary in [
            "bounded",
            "header",
            "wire",
            "transport",
            "encoding",
            "callback",
        ]
        if not (buffered and boundary == "transport")
    ],
)
def test_twelve_data_acquisition_persists_429_before_every_error_boundary(
    tmp_path, monkeypatch, consumer, buffered, boundary
):
    import hashlib

    from findb_fetcher import account_governor, acquisition
    from findb_fetcher.acquisition import authorization_scope

    runtime, _, _ = _runtime(tmp_path)
    clock = _Clock(monkeypatch)
    started = clock.now().timestamp()
    path = tmp_path / "shared.sqlite3"
    shared = FullMarketState(path)
    _, _, _, window = shared.reserve_acquisition(
        account="actual-twelve-data-account",
        interval=0,
        requests=1,
        byte_count=10,
        request_limit=100,
        byte_limit=10000,
        minute_limit=100,
    )
    shared.account_identity(
        "twelve_data",
        hashlib.sha256(b"offline-secret").hexdigest(),
        "actual-twelve-data-account",
    )
    runtime.proof = {**_proof(clock.now()), "max_response_bytes": 10}
    monkeypatch.setenv("FETCHER_CONSUMER_PROFILE", consumer)
    monkeypatch.setenv("FETCHER_ACCOUNT_STATE_PATH", str(path))
    monkeypatch.setattr(
        acquisition, "limits", lambda provider: {**runtime.proof, "requests_per_second": 10}
    )

    class Partial(httpx.SyncByteStream):
        def __iter__(self):
            yield b"12345"
            raise httpx.ReadError("offline interrupted Twelve Data error body")

    def response(_):
        headers = {"Content-Length": "100"} if boundary == "header" else {}
        body = b"x" * (25 if boundary == "wire" else 5)
        if buffered:
            result = httpx.Response(429, content=body)
            result.headers.update(headers)
        else:
            result = httpx.Response(
                429, headers=headers, stream=Partial() if boundary == "transport" else _Body(body)
            )
        if boundary == "encoding":
            result.headers["Content-Encoding"] = "gzip"
        return result

    def callback():
        raise RuntimeError("offline callback failure")

    try:
        with httpx.Client(transport=httpx.MockTransport(response)) as http:
            client = TwelveDataClient(TwelveDataConfig(api_key="offline-secret"), client=http)
            with (
                pytest.raises((TwelveDataResponseError, QuotaBlockedError, RuntimeError)) as caught,
                authorization_scope(runtime.source.authorization, state_path=path),
            ):
                client.fetch_daily(
                    "AAPL", on_http_rate_limited=callback if boundary == "callback" else None
                )
    finally:
        runtime.close()
    if boundary == "transport":
        assert caught.value.observed_bytes == 5
    with shared.connection() as db:
        assert tuple(
            db.execute(
                "SELECT requests,bytes FROM full_quota WHERE account=? AND window=?",
                ("actual-twelve-data-account", window),
            ).fetchone()
        ) == (2, 10)
        assert (
            db.execute(
                "SELECT next_at FROM full_pacing WHERE account='actual-twelve-data-account'"
            ).fetchone()[0]
            == started + 60
        )
        # Response bounds raise to the caller; the provider client records no violation.
        assert db.execute("SELECT * FROM full_capacity_violation").fetchone() is None
    restarted = FullMarketState(path)

    def reserve():
        return restarted.reserve_acquisition(
            account="actual-twelve-data-account",
            interval=0.1,
            requests=1,
            byte_count=10,
            request_limit=100,
            byte_limit=10000,
            minute_limit=100,
        )

    assert reserve()[0] == pytest.approx(60)
    clock.elapsed += 60
    assert reserve()[0] == 0
    allocation = tmp_path / "account.json"
    allocation.write_text('{"source_requests_per_minute":120}')
    monkeypatch.setenv("FETCHER_ACCOUNT_ALLOCATION_FILE", str(allocation))
    monkeypatch.setenv("FETCHER_ACCOUNT_STATE_PATH", str(path))
    account_governor.source_permit("prepared-source-key")


@pytest.mark.parametrize("status", [201, 206])
def test_twelve_data_success_shaped_non_200_is_rejected_with_observed_bytes(status):
    raw = b'{"status":"ok","values":[]}'
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(status, content=raw))
    ) as http:
        client = TwelveDataClient(TwelveDataConfig(api_key="offline-secret"), client=http)
        with pytest.raises(TwelveDataResponseError) as caught:
            client.fetch_daily("AAPL")
    assert caught.value.status_code == status
    assert caught.value.observed_bytes == len(raw)


@pytest.mark.parametrize("status", [201, 206])
def test_full_twelve_data_non_200_never_persists_provider_payload(tmp_path, monkeypatch, status):
    runtime, _, raw_store = _runtime(tmp_path)
    clock = _Clock(monkeypatch)
    runtime.proof = _proof(clock.now())
    runtime._ensure_proof = lambda: None
    monkeypatch.setenv("TWELVE_DATA_API_KEY", "offline-secret")
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(status, json={"status": "ok", "values": []})
        )
    ) as http:
        runtime.adapter.client = TwelveDataClient(
            TwelveDataConfig(api_key="offline-secret"), client=http
        )
        try:
            with pytest.raises(TwelveDataResponseError) as caught:
                runtime._acquire(
                    _member(), _plan(), _plan()["parts"][0], {"release_id": "r"}, runtime.feeds[0]
                )
            assert caught.value.status_code == status
            assert caught.value.observed_bytes > 0
            assert _daily(runtime) == (1, 0)
            assert raw_store.calls == []
            assert runtime.state.prepared("fp1:123:AAPL") is None
        finally:
            runtime.close()


@pytest.mark.parametrize("status", [200, 503])
def test_twelve_data_partial_transport_preserves_known_received_bytes(status):
    class Partial(httpx.SyncByteStream):
        def __iter__(self):
            yield b"12345"
            raise httpx.ReadError("offline interrupted body")

    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(status, stream=Partial()))
    ) as http:
        client = TwelveDataClient(TwelveDataConfig(api_key="offline-secret"), client=http)
        with pytest.raises(TwelveDataResponseError) as caught:
            client.fetch_daily("AAPL")
    assert caught.value.status_code == status
    assert caught.value.observed_bytes == 5
    assert caught.value.declared_bytes == 0
    assert caught.value.__cause__.observed_bytes == 5


@pytest.mark.parametrize(
    "failure", ["authorization", "accounting", "r2", "quota_500", "quota_5000", "network", "login"]
)
def test_finlab_catalogue_operational_failure_does_not_submit_mapping_gaps(
    tmp_path, monkeypatch, failure
):
    from findb_fetcher.providers.finlab import FinLabOperationalError
    from test_finlab_dataframe_bytes import Frame

    runtime, source, raw, clock, _ = _finlab_runtime(tmp_path, monkeypatch, "tw_equity_eod")
    runtime._ensure_proof = lambda: None
    member = {
        **_member(),
        "symbol": "2330",
        "provider_symbol": "2330",
        "exchange": "XTAI",
        "classification": "ordinary",
    }
    monkeypatch.setattr(
        finlab_adapter, "parse_tw_companies", lambda body, *, otc: [] if otc else [member]
    )
    monkeypatch.setattr(
        finlab_adapter, "parse_tw_ordinary", lambda body, *, otc: [] if otc else [member.copy()]
    )
    monkeypatch.setattr(finlab_adapter, "parse_tw_etfs", lambda body, *, otc: [])
    runtime._snapshot = lambda url: b"official snapshot"
    submitted, calls = [], []
    source.submit = lambda body: submitted.append(body) or body

    def authorize(*args, **kwargs):
        raise QuotaBlockedError("private failure context")

    if failure == "authorization":
        source.authorization = authorize

    def observed(size):
        if failure == "accounting":
            raise ReadinessBlockedError("private failure context")

    def get(dataset):
        calls.append(dataset)
        if failure == "quota_500":
            raise Exception(
                "**Error: Usage exceed 500 MB/day. Please consider upgrade to VIP program."
            )
        if failure == "quota_5000":
            raise Exception(
                "**Error: Usage exceed 5000 MB/day. Please consider reaching out to us at "
                "https://discord.gg/tAr4ysPqvR to reset your usage."
            )
        if failure == "network":
            raise OSError("private connection failure")
        return Frame(["2330"])

    def login(token):
        if failure == "login":
            raise RuntimeError("private login failure " + token)

    gateway = FinLabSdkGateway(
        api_token="offline-token",
        _sdk=SimpleNamespace(login=login, data=SimpleNamespace(get=get)),
        on_response_bytes=observed,
    )
    runtime.adapter.gateway = lambda *_: gateway
    if failure == "r2":

        def persist(*args, **kwargs):
            raise RuntimeError("offline raw storage unavailable")

        raw.persist = persist
    with pytest.raises(RuntimeError if failure == "r2" else FinLabOperationalError) as caught:
        runtime.sync_universes(dataset_keys=["tw_equity_eod"])
    assert "private" not in str(caught.value) and "offline-token" not in str(caught.value)
    assert submitted == [] and runtime.adapter.bundles == {}
    assert len(calls) == int(failure not in {"authorization", "login"})
    if failure.startswith("quota_") or failure == "network":
        with runtime.state.connection() as db:
            assert (
                db.execute(
                    "SELECT SUM(requests) FROM full_quota WHERE window NOT LIKE '%T%'"
                ).fetchone()[0]
                == 1
            )
    runtime.http.close()


def _stream(*chunks: bytes) -> httpx.SyncByteStream:
    class Chunks(httpx.SyncByteStream):
        def __iter__(self) -> Any:
            yield from chunks

    return Chunks()


def test_a_trickling_download_ends_at_its_total_time_limit(monkeypatch):
    from findb_fetcher import http_response

    # One chunk every 100 seconds: each read is within the client's read timeout.
    clock = iter(range(0, 10_000, 100))
    monkeypatch.setattr(http_response, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    response = httpx.Response(200, stream=_stream(*[b"x" * 10] * 20))

    with pytest.raises(httpx.ReadTimeout) as caught:
        http_response.read_identity_response(response, bound=1000, time_limit=250)

    # Chunks at 100, 200 and 300 seconds were read before the limit was noticed.
    assert caught.value.observed_bytes == 30


def test_a_long_download_reports_progress_at_most_once_per_interval(monkeypatch):
    from findb_fetcher import http_response

    clock = iter([0, 10, 20, 31, 40, 62, 70])
    monkeypatch.setattr(http_response, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    reports: list[int] = []
    response = httpx.Response(200, stream=_stream(*[b"x"] * 6))

    body = http_response.read_identity_response(
        response, bound=100, on_progress=lambda: reports.append(1), progress_seconds=30
    )

    assert body == b"x" * 6
    # Reported at 31 and 62 seconds, not on every chunk.
    assert len(reports) == 2


def _owned(tmp_path: Path, key: str, kind: str) -> Any:
    """A minimal owner whose journal makes the snapshot durable for that work."""
    return SimpleNamespace(
        # Not the acquiring provider: dispatch accounting stays with the unit boundary.
        provider="unit-owner",
        work={"kind": kind, "state": "open"},
        journal=provider_work.WorkJournal(tmp_path / "work.sqlite3", key),
        dispatch_observations=0,
        authorize=lambda: None,
        reserve=lambda request: None,
    )


def test_sibling_maintenance_works_share_one_official_download(tmp_path):
    from findb_fetcher.full_market_universe import NASDAQ_URLS

    runtime, _, raw = _runtime(tmp_path)
    runtime.proof = {"max_response_bytes": 1000}
    requests: list[str] = []

    def response(request):
        requests.append(str(request.url))
        return httpx.Response(200, content=b"official listing")

    runtime.http.close()
    runtime.http = httpx.Client(transport=httpx.MockTransport(response))
    url = NASDAQ_URLS[0]

    def snapshot(key: str, kind: str) -> bytes:
        runtime.snapshot_objects.clear()
        token = provider_work._current.set(_owned(tmp_path, key, kind))
        try:
            return runtime._snapshot(url)
        finally:
            provider_work._current.reset(token)

    try:
        assert snapshot("equity-refresh", "maintenance") == b"official listing"
        first = runtime.snapshot_objects[url]
        # The sibling refresh reuses the bytes and their R2 object without a request.
        assert snapshot("etf-refresh", "maintenance") == b"official listing"
        assert runtime.snapshot_objects[url] is first
        assert len(requests) == 1 and len(raw.calls) == 1
        # Each work still keeps its own durable copy for replay.
        with provider_work.WorkJournal(tmp_path / "work.sqlite3", "x").connection() as db:
            saved = db.execute(
                "SELECT work_key FROM work_response WHERE response_key LIKE 'official_snapshot:%'"
            ).fetchall()
        assert sorted(row[0] for row in saved) == ["equity-refresh", "etf-refresh"]
        # A daily work reads dated reports that change as they are published.
        assert snapshot("daily", "daily") == b"official listing"
        assert len(requests) == 2
        # Outside the reuse window the listing is downloaded again.
        at, body, stored = runtime._recent_snapshots[url]
        runtime._recent_snapshots[url] = (
            at - runtime_module.OFFICIAL_SNAPSHOT_REUSE_SECONDS - 1,
            body,
            stored,
        )
        assert snapshot("later-refresh", "maintenance") == b"official listing"
        assert len(requests) == 3
    finally:
        runtime.close()


def _listing_runtime(tmp_path: Path, answers: list[Any]) -> tuple[Any, list[str]]:
    """A runtime whose official site answers each request with the next of ``answers``."""
    runtime, _, _ = _runtime(tmp_path)
    runtime.proof = {"max_response_bytes": 1000}
    requests: list[str] = []

    def response(request):
        requests.append(str(request.url))
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    runtime.http.close()
    runtime.http = httpx.Client(transport=httpx.MockTransport(response))
    return runtime, requests


@contextmanager
def _maintenance(tmp_path: Path):
    token = provider_work._current.set(_owned(tmp_path, "etf-refresh", "maintenance"))
    try:
        yield
    finally:
        provider_work._current.reset(token)


def test_a_listing_whose_connection_fails_at_once_is_asked_once_more(tmp_path, capsys):
    """#598: TW ISIN refreshes failed within a second and cleared within minutes."""
    from findb_fetcher.full_market_universe import TW_ISIN_ETF_URLS

    url = TW_ISIN_ETF_URLS[0]
    runtime, requests = _listing_runtime(
        tmp_path,
        [httpx.ConnectError("reset"), httpx.Response(200, content=b"official listing")],
    )
    waits: list[int] = []
    runtime._listing_retry_wait = lambda: waits.append(1)
    try:
        with _maintenance(tmp_path):
            assert runtime._listing_snapshot(url) == b"official listing"
        assert requests == [url, url] and waits == [1]
        line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert line == {
            "official_listing_retry": {
                "url": url,
                "error": "ConnectError",
                "wait_seconds": runtime_module.OFFICIAL_LISTING_RETRY_SECONDS,
            }
        }
    finally:
        runtime.close()


@pytest.mark.parametrize(
    "answers",
    [
        # A timeout already waited its own bound.
        [httpx.ReadTimeout("slow")],
        [httpx.ConnectTimeout("slow")],
        # The second failure is the refresh's own, settled as a transport retry.
        [httpx.ConnectError("reset"), httpx.RemoteProtocolError("closed")],
    ],
    ids=["read-timeout", "connect-timeout", "second-failure"],
)
def test_a_listing_is_asked_at_most_twice_and_never_after_a_timeout(tmp_path, answers):
    from findb_fetcher.full_market_universe import TW_ISIN_ETF_URLS

    expected = type(answers[-1])
    count = len(answers)
    runtime, requests = _listing_runtime(tmp_path, answers)
    runtime._listing_retry_wait = lambda: None
    try:
        with _maintenance(tmp_path), pytest.raises(expected):
            runtime._listing_snapshot(TW_ISIN_ETF_URLS[0])
        assert len(requests) == count
    finally:
        runtime.close()


def test_a_listing_broken_partway_through_is_not_asked_again(tmp_path, monkeypatch):
    from findb_fetcher.full_market_universe import TW_ISIN_ETF_URLS

    runtime, _, _ = _runtime(tmp_path)
    now = [0.0]
    monkeypatch.setattr(
        runtime_module,
        "time",
        SimpleNamespace(monotonic=lambda: now[0], sleep=lambda _: None, time=time.time),
    )
    calls: list[str] = []

    def snapshot(url: str, **kwargs: Any) -> bytes:
        calls.append(url)
        now[0] += runtime_module.OFFICIAL_LISTING_FAST_FAILURE_SECONDS
        raise httpx.ReadError("dropped")

    runtime._snapshot = snapshot
    runtime._listing_retry_wait = lambda: pytest.fail("a slow failure is not retried")
    try:
        with pytest.raises(httpx.ReadError):
            runtime._listing_snapshot(TW_ISIN_ETF_URLS[0])
        assert len(calls) == 1
    finally:
        runtime.close()


def test_a_listing_http_error_is_not_asked_again(tmp_path):
    from findb_fetcher.full_market_universe import TW_ISIN_ETF_URLS

    runtime, requests = _listing_runtime(tmp_path, [httpx.Response(503, content=b"busy")])
    runtime._listing_retry_wait = lambda: pytest.fail("an HTTP answer is not retried here")
    try:
        with _maintenance(tmp_path), pytest.raises(runtime_module.ProviderHTTPError):
            runtime._listing_snapshot(TW_ISIN_ETF_URLS[0])
        assert len(requests) == 1
    finally:
        runtime.close()


def test_a_stop_during_the_listing_wait_ends_the_refresh(tmp_path):
    from findb_fetcher.full_market_universe import TW_ISIN_ETF_URLS

    runtime, requests = _listing_runtime(
        tmp_path,
        [httpx.ConnectError("reset"), httpx.Response(200, content=b"official listing")],
    )

    def stopped() -> None:
        runtime._acquisition_allowed = lambda: False

    runtime._listing_retry_wait = stopped
    try:
        with (
            _maintenance(tmp_path),
            pytest.raises(
                (
                    runtime_module.ProviderWorkAcquisitionStopped,
                    runtime_module.DailyWindowClosedError,
                )
            ),
        ):
            runtime._listing_snapshot(TW_ISIN_ETF_URLS[0])
        assert len(requests) == 1
    finally:
        runtime.close()


def test_the_listing_wait_keeps_the_control_heartbeat(tmp_path, monkeypatch):
    runtime, _, _ = _runtime(tmp_path)
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(
        runtime_module,
        "time",
        SimpleNamespace(monotonic=lambda: now[0], sleep=sleep, time=time.time),
    )
    beats: list[float] = []
    runtime.heartbeat = lambda: beats.append(now[0])
    try:
        runtime._listing_retry_wait()
        assert now[0] == runtime_module.OFFICIAL_LISTING_RETRY_SECONDS
        assert beats == [float(t) for t in range(5, 61, 5)]
    finally:
        runtime.close()


def test_universe_refreshes_read_listings_through_the_retry(tmp_path, monkeypatch):
    runtime, _, _ = _runtime(tmp_path)
    seen: list[Any] = []

    class BuiltError(Exception):
        pass

    def build_universe(feeds, context):
        seen.append(context.snapshot)
        raise BuiltError

    monkeypatch.setattr(runtime.adapter, "build_universe", build_universe)
    runtime.refresh_snapshot = SimpleNamespace(feeds=[])
    runtime._universe_zones = lambda feeds: {}
    try:
        with pytest.raises(BuiltError):
            runtime.sync_universes(dataset_keys=[runtime.installed_feeds[0]["dataset_key"]])
        assert seen == [runtime._listing_snapshot]
    finally:
        runtime.close()


def test_official_download_keeps_the_control_heartbeat(tmp_path, monkeypatch):
    from findb_fetcher import http_response
    from findb_fetcher.full_market_universe import NASDAQ_URLS

    runtime, _, _ = _runtime(tmp_path)
    runtime.proof = {"max_response_bytes": 1000}
    clock = iter(range(0, 10_000, 40))
    monkeypatch.setattr(http_response, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    runtime.http.close()
    runtime.http = httpx.Client(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, stream=_stream(*[b"x" * 10] * 5))
        )
    )
    beats: list[int] = []

    def heartbeat() -> None:
        beats.append(1)
        raise RuntimeError("control unavailable")

    runtime.heartbeat = heartbeat
    try:
        # A failing heartbeat never fails the download it accompanies.
        assert runtime._snapshot(NASDAQ_URLS[0]) == b"x" * 50
        assert len(beats) == 5
    finally:
        runtime.close()


def test_the_worker_keeps_the_heartbeat_through_the_drain_and_the_cycle(monkeypatch):
    import threading

    monkeypatch.setattr(full_market_cli, "prune_ledger", lambda: None)
    polls: list[str] = []
    seen: list[bool] = []

    def poll(**kwargs: Any) -> Any:
        polls.append(kwargs["observed_state"])
        return SimpleNamespace(desired_state="running")

    def beat() -> dict:
        seen.append(runtime.heartbeat is not None)
        runtime.heartbeat()
        return {"status": "ok"}

    runtime = SimpleNamespace(
        heartbeat=None,
        prune_closed_state=lambda: None,
        drain=beat,
        pause=lambda: None,
        cycle=beat,
    )
    control = SimpleNamespace(poll=poll)

    assert (
        full_market_cli.run_worker(
            runtime,
            control,
            lambda: True,
            stopped=threading.Event(),
            run_forever=False,
            poll_seconds=1,
        )
        == 0
    )
    # Both have it; afterwards it is gone again.
    assert seen == [True, True] and runtime.heartbeat is None
    # A drained retry runs whatever the desired state, so it keeps reporting stopped.
    assert polls == ["stopped", "stopped", "running", "running", "stopped"]


def test_a_long_member_loop_keeps_the_heartbeat_at_most_once_a_minute(tmp_path, monkeypatch):
    runtime, _, _ = _runtime(tmp_path)
    now = [1000.0]
    monkeypatch.setattr(
        runtime_module,
        "time",
        SimpleNamespace(monotonic=lambda: now[0], sleep=time.sleep, time=time.time),
    )
    beats: list[float] = []
    try:
        # Without a worker heartbeat the loop has nothing to report.
        runtime._member_progress()
        runtime.heartbeat = lambda: beats.append(now[0])
        for _ in range(200):
            now[0] += 1.5
            runtime._member_progress()
        assert beats == [1060.0, 1120.0, 1180.0, 1240.0, 1300.0]
    finally:
        runtime.close()
