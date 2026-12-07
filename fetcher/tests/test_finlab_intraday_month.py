"""A FinLab intraday month backfill: each member's month delivered at once (#731)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from findb_fetcher import member_historical
from findb_fetcher.historical_backfill import HistoricalWorkDeferredError
from findb_fetcher.provider_adapters import finlab as adapter_module
from findb_fetcher.provider_adapters.finlab import FinLabAdapter
from findb_fetcher.providers.finlab_intraday import (
    FinLabIntradayNotReadyError,
    FinLabIntradaySymbolError,
    IntradayPartition,
)
from test_member_historical import _Delivery, _item, _member, _runner

CONTRACTS = Path(__file__).resolve().parents[2] / "contracts"
DATASET = "tw_equity_bar_1m"
DAYS = ("2026-09-01", "2026-09-02", "2026-09-03")


def _ready(day: str) -> IntradayPartition:
    return IntradayPartition(
        "ready",
        {"date": day, "generation": "7"},
        3,
        b"file " + day.encode(),
        b"rows " + day.encode(),
    )


NO_TRADES = IntradayPartition("no_trades", {"status": "no_trades"})
ABSENT = IntradayPartition("absent", {"status": "absent"})


def _month(monkeypatch, tmp_path, answers: dict[str, object], *, stored=None, used_mb=100.0):
    """A month item whose symbols answer per day; a list answers in turn, its last repeating."""
    members = [{**_member(symbol, "TWD"), "exchange": "XTAI"} for symbol in answers]
    base = _item("finlab", DATASET, members)
    snapshot = {key: value for key, value in base.universe_snapshot.items() if key != "trade_date"}
    item = replace(
        base,
        trade_date=date(2026, 9, 1),
        universe_snapshot={
            **snapshot,
            "version": 1,
            "cohort": "current_hkex",
            "granularity": "month",
            "month": {
                "start": "2026-09-01",
                "end": "2026-09-30",
                "days": list(DAYS),
                "stored": stored or {},
            },
        },
    )
    delivery = _Delivery()
    runner, owner, s3 = _runner(monkeypatch, tmp_path, "finlab", item, delivery)
    monkeypatch.setenv("FETCHER_CONTRACTS_DIR", str(CONTRACTS))
    calls: list[tuple[str, tuple[str, ...]]] = []
    queues = {
        symbol: {
            day: list(value) if isinstance(value, list) else [value] for day, value in days.items()
        }
        if isinstance(days, dict)
        else {day: [days] for day in DAYS}
        for symbol, days in answers.items()
    }

    def fetch_days(gateway, *, provider_symbol, days, **arguments):
        calls.append((provider_symbol, tuple(day.isoformat() for day in days)))
        owner.dispatch_observations += 1
        outcomes = []
        for day in days:
            queue = queues[provider_symbol][day.isoformat()]
            answer = queue.pop(0) if len(queue) > 1 else queue[0]
            outcomes.append(_ready(day.isoformat()) if answer == "ready" else answer)
        return outcomes

    monkeypatch.setattr(adapter_module, "fetch_days", fetch_days)
    adapter = FinLabAdapter()
    adapter.gateway = lambda observe: object()  # type: ignore[method-assign]
    usage: list[str] = []
    adapter.round_finished = usage.append  # type: ignore[method-assign]
    checks: list[str] = []

    def account_usage(dataset):
        checks.append(dataset)
        return {"used_mb": used_mb, "limit_mb": 5000.0, "resets_in_seconds": 7200.0}

    adapter.account_usage = account_usage  # type: ignore[method-assign]
    runner.adapter = adapter
    sleeps: list[float] = []
    monkeypatch.setattr(member_historical.time, "sleep", sleeps.append)
    return SimpleNamespace(
        runner=runner,
        owner=owner,
        item=item,
        calls=calls,
        usage=usage,
        checks=checks,
        sleeps=sleeps,
        s3=s3,
        delivery=delivery,
    )


def _outcomes(result) -> dict[str, dict]:
    return {row["member_key"]: row for row in result.result_evidence["members"]}


def _evidence(month, ref: str) -> dict:
    (put,) = [put for put in month.s3.puts if put["Key"] in ref]
    return json.loads(put["Body"])


def test_each_members_month_is_one_delivery_of_its_days(monkeypatch, tmp_path):
    month = _month(
        monkeypatch,
        tmp_path,
        {
            "2330": "ready",
            "2610": NO_TRADES,
            "7869": ABSENT,
            # Already stored on every day of the month.
            "1101": "ready",
        },
        stored={"1101": list(DAYS)},
    )

    result = month.runner.run(month.item)

    # The work freezes the month contract.
    assert month.owner.frozen[0]["contract"] == {
        "schema_id": "intraday_partition",
        "schema_version": 2,
    }
    outcomes = _outcomes(result)
    assert outcomes["2330"] == {"member_key": "2330", "outcome": "data"}
    assert outcomes["1101"] == {"member_key": "1101", "outcome": "data"}
    # No partition on any asked day, FinLab's word or its silence: no data, cited
    # from the month's answers (the Owner's choice for history).
    for symbol in ("2610", "7869"):
        assert outcomes[symbol]["outcome"] == "no_data"
        assert f"/finlab/{DATASET}/" in outcomes[symbol]["raw"]["ref"]
        answers = _evidence(month, outcomes[symbol]["raw"]["ref"])
        assert (answers["symbol"], answers["month"]) == (symbol, "2026-09")
        assert sorted(answers["days"]) == list(DAYS)
    assert result.status == "completed"
    assert result.result_evidence["schema_version"] == 2
    assert result.result_evidence["trade_date"] == "2026-09-01"
    # 1101 needed no question at all.
    assert [symbol for symbol, _ in month.calls] == ["2330", "2610", "7869"]
    (request,) = month.delivery.prepared
    assert request["schema_version"] == 2
    batch = request["payload"]["batch"]
    assert (batch["coverage_start_date"], batch["coverage_end_date"], batch["data_date"]) == (
        "2026-09-01",
        "2026-09-30",
        "2026-09-30",
    )
    assert batch["delivery_mode"] == "backfill"
    assert request["delivery"]["target_data_date"] == "2026-09-01"
    (row,) = request["payload"]["data"]
    assert [day["trade_date"] for day in row["days"]] == list(DAYS)
    assert all(day["row_count"] == 3 for day in row["days"])
    assert row["source_symbol"] == "2330" and row["record_kind"] == "bar_1m"
    assert request["idempotency_key"].startswith("historical:")
    # The body is what the published month contract accepts.
    from findb_fetcher.contracts import ContractRegistry

    ContractRegistry(CONTRACTS).validate("intraday_partition", 2, request)
    # One usage check before the first member, one usage record for the month.
    assert month.checks == [DATASET] and month.usage == [DATASET]


def test_a_member_skips_the_days_it_already_has(monkeypatch, tmp_path):
    month = _month(
        monkeypatch,
        tmp_path,
        {"2330": "ready", "2610": NO_TRADES},
        stored={"2330": ["2026-09-01"], "2610": ["2026-09-02"]},
    )

    result = month.runner.run(month.item)

    assert month.calls == [
        ("2330", ("2026-09-02", "2026-09-03")),
        ("2610", ("2026-09-01", "2026-09-03")),
    ]
    (request,) = month.delivery.prepared
    assert [day["trade_date"] for day in request["payload"]["data"][0]["days"]] == list(DAYS[1:])
    # FinLab holds nothing more, but the stored day makes the month data.
    assert _outcomes(result)["2610"] == {"member_key": "2610", "outcome": "data"}


def test_one_days_own_failure_asks_only_that_day_again(monkeypatch, tmp_path):
    error = FinLabIntradaySymbolError("FinLab SDK intraday retrieval failed", "sdk_error")
    month = _month(
        monkeypatch,
        tmp_path,
        {
            "1101": {"2026-09-01": "ready", "2026-09-02": [error, "ready"], "2026-09-03": "ready"},
            "2330": "ready",
        },
    )

    result = month.runner.run(month.item)

    assert month.calls == [("1101", DAYS), ("2330", DAYS), ("1101", ("2026-09-02",))]
    assert month.sleeps == [member_historical.MEMBER_RETRY_DELAY_SECONDS]
    request = next(
        request
        for request in month.delivery.prepared
        if request["payload"]["data"][0]["symbol"] == "1101"
    )
    assert [day["trade_date"] for day in request["payload"]["data"][0]["days"]] == list(DAYS)
    assert result.status == "completed"


def test_a_member_failing_every_attempt_is_missing(monkeypatch, tmp_path):
    error = FinLabIntradaySymbolError("FinLab SDK intraday retrieval failed", "bad_response")
    month = _month(monkeypatch, tmp_path, {"1101": error, "2330": "ready"})

    result = month.runner.run(month.item)

    assert [symbol for symbol, _ in month.calls].count("1101") == member_historical.MEMBER_ATTEMPTS
    assert _outcomes(result)["1101"] == {"member_key": "1101", "outcome": "missing"}
    assert result.status == "partial"


def test_an_unverified_trade_date_retries_the_month(monkeypatch, tmp_path):
    month = _month(monkeypatch, tmp_path, {"1101": FinLabIntradayNotReadyError("calendar")})

    with pytest.raises(HistoricalWorkDeferredError) as deferred:
        month.runner.run(month.item)

    assert deferred.value.reason == "provider_retry"


def test_above_the_reserve_the_month_waits_for_the_quota_reset(monkeypatch, tmp_path):
    month = _month(monkeypatch, tmp_path, {"2330": "ready"}, used_mb=4000.5)

    with pytest.raises(HistoricalWorkDeferredError) as deferred:
        month.runner.run(month.item)

    assert deferred.value.reason == "provider_quota_reserve"
    assert deferred.value.retry_after == 7200
    assert month.calls == [] and month.delivery.prepared == []


def test_the_usage_is_read_again_every_few_members(monkeypatch, tmp_path):
    monkeypatch.setattr(member_historical, "MONTH_QUOTA_CHECK_MEMBERS", 2)
    month = _month(
        monkeypatch, tmp_path, dict.fromkeys(("1101", "1102", "1103", "1104", "1105"), "ready")
    )

    month.runner.run(month.item)

    assert len(month.checks) == 3


def test_a_long_month_yields_its_lane_and_resumes_from_its_journal(monkeypatch, tmp_path):
    monkeypatch.setattr(member_historical, "MONTH_YIELD_MEMBERS", 2)
    month = _month(monkeypatch, tmp_path, dict.fromkeys(("1101", "1102", "1103"), "ready"))

    with pytest.raises(HistoricalWorkDeferredError) as deferred:
        month.runner.run(month.item)
    assert deferred.value.reason == "month_yield"
    assert deferred.value.retry_after == member_historical.MONTH_YIELD_DELAY_SECONDS
    assert [symbol for symbol, _ in month.calls] == ["1101", "1102"]

    result = month.runner.run(month.item)

    # The members already delivered are read from the journal, not asked again.
    assert [symbol for symbol, _ in month.calls] == ["1101", "1102", "1103"]
    assert {row["outcome"] for row in _outcomes(result).values()} == {"data"}
    assert len(month.delivery.prepared) == 3


def test_a_symbols_month_is_one_request_of_its_days_a_few_in_flight(monkeypatch):
    from findb_fetcher.providers import finlab_intraday

    batches: list[tuple[list[tuple[str, str, date]], int]] = []

    def requests(gateway, *, record_kind, requests, layout, manifest_only=False, parallel):
        batches.append((list(requests), parallel))
        return [day.isoformat() for _, _, day in requests]

    monkeypatch.setattr(finlab_intraday, "_fetch_requests", requests)
    longest = finlab_intraday.FINLAB_INTRADAY_MONTH_DAYS
    days = [date(2026, 9, 1) + timedelta(days=offset) for offset in range(longest)]

    outcomes = finlab_intraday.fetch_days(
        object(), record_kind="tick", provider_symbol="2330", symbol="2330", days=days, layout=[]
    )

    # One acquisition for the whole month, never one per round of days.
    assert batches == [
        ([("2330", "2330", day) for day in days], finlab_intraday.FINLAB_INTRADAY_MONTH_PARALLEL)
    ]
    assert outcomes == [day.isoformat() for day in days]
    for invalid in ([], days + [days[-1] + timedelta(days=1)], [days[0], days[0]]):
        with pytest.raises(finlab_intraday.FinLabConfigError):
            finlab_intraday.fetch_days(
                object(),
                record_kind="tick",
                provider_symbol="2330",
                symbol="2330",
                days=invalid,
                layout=[],
            )


def test_a_months_next_day_starts_as_soon_as_any_day_answers(monkeypatch):
    # Rounds of twelve waited for each round's slowest day (production, 2026-12-07):
    # here the first day answers only after every other day was asked.
    import threading
    import types
    from contextlib import contextmanager, nullcontext

    from findb_fetcher import acquisition, provider_process
    from findb_fetcher.providers import finlab_intraday

    parallel = finlab_intraday.FINLAB_INTRADAY_MONTH_PARALLEL
    days = [date(2026, 10, 1) + timedelta(days=offset) for offset in range(19)]
    others_asked = threading.Event()
    lock = threading.Lock()
    state = {"asked": 0, "in_flight": 0, "most": 0}
    acquired: list[int] = []

    @contextmanager
    def acquiring(provider, credential=None, lock_scope=None, units=1):
        acquired.append(units)
        yield types.SimpleNamespace(dispatch_checkpoint=lambda: 0.0)

    def call(operation, payload, **kwargs):
        day = payload["trade_date"]
        with lock:
            state["asked"] += 1
            state["in_flight"] += 1
            state["most"] = max(state["most"], state["in_flight"])
            if state["asked"] == len(days):
                others_asked.set()
        if day == days[0].isoformat():
            assert others_asked.wait(timeout=5), "a later day waited for the slowest one"
        with lock:
            state["in_flight"] -= 1
        return ("ready", {"date": day}, 1, b"file", b"rows")

    monkeypatch.setattr(acquisition, "Acquisition", acquiring)
    monkeypatch.setattr(finlab_intraday, "sdk_credential_scope", nullcontext)
    monkeypatch.setattr(provider_process, "supervised_call", call)

    outcomes = finlab_intraday.fetch_days(
        finlab_intraday.FinLabSdkGateway("offline"),
        record_kind="bar_1m",
        provider_symbol="2330",
        symbol="2330",
        days=days,
        layout=[],
    )

    assert [outcome.manifest["date"] for outcome in outcomes] == [d.isoformat() for d in days]
    assert acquired == [len(days)]
    assert state["most"] <= parallel


def test_a_months_raw_objects_are_stored_at_once_in_their_order(monkeypatch):
    import threading
    import time
    import types

    from findb_fetcher.provider_adapters import finlab as adapter

    lock = threading.Lock()
    state = {"in_flight": 0, "most": 0}

    def persist(raw, symbol, *, payload_format="json"):
        with lock:
            state["in_flight"] += 1
            state["most"] = max(state["most"], state["in_flight"])
        # Later objects finish first; the results still follow the objects' order.
        time.sleep(0.02 if raw.endswith(b"0") else 0.0)
        with lock:
            state["in_flight"] -= 1
        return types.SimpleNamespace(raw=raw, symbol=symbol, payload_format=payload_format)

    objects = [(b"evidence-0", "json")] + [(f"day-{i}".encode(), "parquet") for i in range(1, 20)]
    stored = adapter._persist_all(types.SimpleNamespace(persist=persist), "2330", objects)

    assert [(item.raw, item.payload_format) for item in stored] == objects
    assert {item.symbol for item in stored} == {"2330"}
    assert 1 < state["most"] <= adapter.FINLAB_MONTH_PERSIST_PARALLEL


def test_a_day_whose_grant_expired_is_asked_again_within_its_round(monkeypatch, capsys):
    # Production's month backfill of ticks lost a whole round to each expired grant
    # (2026-12-07): the day is asked again at once, and the round keeps its symbol.
    import threading
    import types
    from contextlib import contextmanager, nullcontext

    from findb_fetcher import acquisition, provider_process
    from findb_fetcher.provider_process import ProviderProcessError
    from findb_fetcher.providers import finlab_intraday

    expired = {"2026-09-03"}
    asked: list[str] = []
    lock = threading.Lock()

    @contextmanager
    def acquiring(provider, credential=None, lock_scope=None, units=1):
        yield types.SimpleNamespace(dispatch_checkpoint=lambda: 0.0)

    def call(operation, payload, **kwargs):
        day = payload["trade_date"]
        with lock:
            asked.append(day)
            if day in expired:
                expired.discard(day)
                raise ProviderProcessError("expired", "dispatch_expired")
        return ("ready", {"date": day}, 1, b"file", b"rows")

    monkeypatch.setattr(acquisition, "Acquisition", acquiring)
    monkeypatch.setattr(finlab_intraday, "sdk_credential_scope", nullcontext)
    monkeypatch.setattr(provider_process, "supervised_call", call)
    days = [date(2026, 9, 1) + timedelta(days=offset) for offset in range(5)]

    outcomes = finlab_intraday.fetch_days(
        finlab_intraday.FinLabSdkGateway("offline"),
        record_kind="tick",
        provider_symbol="2330",
        symbol="2330",
        days=days,
        layout=[],
    )

    assert [outcome.manifest["date"] for outcome in outcomes] == [d.isoformat() for d in days]
    assert sorted(asked) == sorted([d.isoformat() for d in days] + ["2026-09-03"])
    assert "finlab_sdk_failure" not in capsys.readouterr().out
