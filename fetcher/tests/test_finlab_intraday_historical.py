"""FinLab intraday historical dates: each member's answer becomes its own outcome (#731)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from findb_fetcher import member_historical
from findb_fetcher.execution_metadata import feed_lane, historical_feed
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
READY = IntradayPartition("ready", {"generation": "7"}, 3, b"provider file", b"mapped rows")


def _intraday(monkeypatch, tmp_path, answers: dict[str, list]):
    """A FinLab intraday date whose symbols answer in turn; the last answer repeats."""
    members = [{**_member(symbol, "TWD"), "exchange": "XTAI"} for symbol in answers]
    item = _item("finlab", DATASET, members)
    runner, owner, s3 = _runner(monkeypatch, tmp_path, "finlab", item, _Delivery())
    monkeypatch.setenv("FETCHER_CONTRACTS_DIR", str(CONTRACTS))
    calls: list[str] = []
    queues = {symbol: list(values) for symbol, values in answers.items()}

    def fetch_many(gateway, *, members, **arguments):
        outcomes = []
        for provider_symbol, _ in members:
            calls.append(provider_symbol)
            owner.dispatch_observations += 1
            queue = queues[provider_symbol]
            outcomes.append(queue.pop(0) if len(queue) > 1 else queue[0])
        return outcomes

    monkeypatch.setattr(adapter_module, "fetch_partitions", fetch_many)
    adapter = FinLabAdapter()
    adapter.gateway = lambda observe: object()  # type: ignore[method-assign]
    usage: list[str] = []
    adapter.round_finished = usage.append  # type: ignore[method-assign]
    runner.adapter = adapter
    sleeps: list[float] = []
    monkeypatch.setattr(member_historical.time, "sleep", sleeps.append)
    return SimpleNamespace(
        runner=runner, owner=owner, item=item, calls=calls, usage=usage, sleeps=sleeps, s3=s3
    )


def test_every_finlab_intraday_feed_runs_historical_dates_in_its_lane():
    for dataset in ("tw_equity_bar_1m", "tw_etf_bar_1m", "tw_equity_tick", "tw_etf_tick"):
        feed = historical_feed("finlab", dataset)
        assert feed["historical_cohort"] == "dated_release"
        assert feed_lane(feed) == "intraday"


def _symbol_error(code: str = "sdk_error") -> FinLabIntradaySymbolError:
    return FinLabIntradaySymbolError("FinLab SDK intraday retrieval failed", code)


def _outcomes(result) -> dict[str, dict]:
    return {row["member_key"]: row for row in result.result_evidence["members"]}


def test_each_finlab_answer_becomes_its_member_outcome(monkeypatch, tmp_path):
    date = _intraday(
        monkeypatch,
        tmp_path,
        {
            "2330": [READY],
            "2610": [IntradayPartition("no_trades", {"status": "no_trades"})],
            "7869": [IntradayPartition("absent", {"status": "absent"})],
        },
    )
    result = date.runner.run(date.item)
    outcomes = _outcomes(result)
    assert outcomes["2330"] == {"member_key": "2330", "outcome": "data"}
    # FinLab's own no-trades statement is no data, cited from its manifest.
    assert outcomes["2610"]["outcome"] == "no_data"
    assert "reason" not in outcomes["2610"]
    # No partition at all: missing with the manifest, for Source to corroborate.
    absent = outcomes["7869"]
    assert (absent["outcome"], absent["reason"]) == ("missing", "no_source_row")
    assert f"/finlab/{DATASET}/" in absent["raw"]["ref"]
    assert any(put["Key"] in absent["raw"]["ref"] for put in date.s3.puts)
    # The Fetcher cannot tell the corroborated ones; Source settles the item.
    assert result.status == "partial"
    # One usage read for the date, as one Full daily round does.
    assert date.usage == [DATASET]
    assert date.sleeps == []


@pytest.mark.parametrize(
    "failure",
    [_symbol_error("sdk_error"), _symbol_error("bad_response"), _symbol_error("os_error")],
)
def test_one_symbols_own_failure_retries_it_after_the_others(monkeypatch, tmp_path, failure):
    date = _intraday(
        monkeypatch,
        tmp_path,
        {"1101": [failure, READY], "2330": [READY], "2610": [READY]},
    )
    result = date.runner.run(date.item)
    # The date did not wait: the others went on and 1101 was asked again after them.
    assert date.calls == ["1101", "2330", "2610", "1101"]
    assert date.sleeps == [member_historical.MEMBER_RETRY_DELAY_SECONDS]
    assert {row["outcome"] for row in _outcomes(result).values()} == {"data"}
    assert result.status == "completed"


def test_a_partition_still_being_built_retries_only_its_member(monkeypatch, tmp_path):
    date = _intraday(
        monkeypatch,
        tmp_path,
        {"1101": [FinLabIntradayNotReadyError("partition"), READY], "2330": [READY]},
    )
    result = date.runner.run(date.item)
    assert date.calls == ["1101", "2330", "1101"]
    assert result.status == "completed"


def test_a_symbol_failing_every_attempt_is_missing(monkeypatch, tmp_path):
    date = _intraday(monkeypatch, tmp_path, {"1101": [_symbol_error()], "2330": [READY]})
    result = date.runner.run(date.item)
    assert date.calls.count("1101") == member_historical.MEMBER_ATTEMPTS
    assert _outcomes(result)["1101"] == {"member_key": "1101", "outcome": "missing"}
    assert _outcomes(result)["2330"]["outcome"] == "data"
    assert result.status == "partial"
    assert len(date.sleeps) == member_historical.MEMBER_ATTEMPTS


def test_members_failing_in_a_row_retry_the_date(monkeypatch, tmp_path):
    date = _intraday(
        monkeypatch,
        tmp_path,
        {"1101": [_symbol_error()], "1102": [_symbol_error()], "1103": [_symbol_error()]},
    )
    with pytest.raises(HistoricalWorkDeferredError) as deferred:
        date.runner.run(date.item)
    assert deferred.value.reason == "provider_retry"
    assert deferred.value.proof()["deferral"]["category"] == "finlab_sdk:sdk_error"
    # Each spent one attempt; the reclaimed date asks them again within the same bound.
    for symbol in ("1101", "1102", "1103"):
        assert date.owner.journal.reserve_attempt("member-historical:member:" + symbol, 5) == 2
    # The usage of what was fetched is still recorded.
    assert date.usage == [DATASET]


def test_an_unverified_trade_date_retries_the_whole_date(monkeypatch, tmp_path):
    date = _intraday(
        monkeypatch,
        tmp_path,
        {"1101": [FinLabIntradayNotReadyError("calendar")], "2330": [READY]},
    )
    with pytest.raises(HistoricalWorkDeferredError) as deferred:
        date.runner.run(date.item)
    assert deferred.value.reason == "provider_retry"
    assert date.calls == ["1101", "2330"]


def test_a_replayed_date_reads_no_usage_without_a_provider_call(monkeypatch, tmp_path):
    date = _intraday(monkeypatch, tmp_path, {"2330": [READY]})
    date.runner.run(date.item)
    date.usage.clear()
    replay = date.runner.run(date.item)
    assert _outcomes(replay)["2330"]["outcome"] == "data"
    assert date.calls == ["2330"]
    assert date.usage == []
