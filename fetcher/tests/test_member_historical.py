"""Full release cohort historical dates: per-member isolation through the Full adapters."""

from __future__ import annotations

import importlib.metadata
import json
import math
import threading
from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
import pytest

from findb_fetcher import member_historical
from findb_fetcher.full_market_universe import canonical_bytes
from findb_fetcher.historical_backfill import (
    HistoricalRunResult,
    HistoricalWorkDeferredError,
    HistoricalWorkItem,
)
from findb_fetcher.member_historical import MemberHistoricalRunner
from findb_fetcher.provider_work import WorkJournal
from findb_fetcher.raw_storage import R2RawPayloadStore, RawStorageConfig

DAY = date(2026, 11, 4)
ITEM = UUID("01982886-b452-7c71-b166-cb74cfd1d002")
REQUEST = UUID("01982886-b452-7c71-b166-cb74cfd1d003")


@pytest.fixture(autouse=True)
def _ungoverned_official_reads(monkeypatch):
    """Official evidence reads go through the account boundary, which needs a host owner."""
    import contextlib

    from findb_fetcher import acquisition

    @contextlib.contextmanager
    def http_acquisition(provider, client, *, url, **kwargs):
        yield SimpleNamespace(rate_limited=lambda retry_after: None), {}

    monkeypatch.setattr(acquisition, "http_acquisition", http_acquisition)


class _S3:
    def __init__(self) -> None:
        self.puts: list[dict[str, Any]] = []

    def put_object(self, **arguments: Any) -> dict:
        self.puts.append(arguments)
        return {}


class _Delivery:
    def __init__(
        self,
        invalid: set[str] = frozenset(),
        issue_types: dict[str, tuple[str, ...]] | None = None,
    ) -> None:
        self.prepared: list[dict] = []
        self.job_keys: list[str | None] = []
        self.invalid = invalid
        # A rejected row's DQ error types, by symbol (Source's ``dq_error_types``).
        self.issue_types = issue_types or {}

    def prepare(self, request: dict, *, job_key: str | None = None) -> dict:
        self.prepared.append(json.loads(canonical_bytes(request)))
        self.job_keys.append(job_key)
        return request

    def deliver(self, request: dict) -> Any:
        return SimpleNamespace(run_id=UUID(int=len(self.prepared)))

    def get_run_status(self, run_id: UUID, *, expected: dict) -> Any:
        symbol = expected["payload"]["data"][0]["symbol"]
        bad = symbol in self.invalid
        return SimpleNamespace(
            status="completed_with_errors" if bad else "completed",
            total_records=1,
            success_records=int(not bad),
            failed_records=int(bad),
            dq_error_types=self.issue_types.get(symbol, ()),
        )


class _Owner:
    dispatch_observations = 0

    def __init__(self, tmp_path, item: HistoricalWorkItem) -> None:
        self.journal = WorkJournal(tmp_path / "work.sqlite3", "historical-work")
        self.work = {"stable_key": f"historical:{item.item_id}", "kind": "historical"}
        self.failed = threading.Event()
        self.frozen: list[dict] = []

    def freeze(self, manifest: dict) -> dict:
        self.frozen.append(manifest)
        self.work["manifest"] = self.journal.freeze(manifest)
        return self.work["manifest"]

    def restore(self, **kwargs: Any) -> list[str]:
        return []


def _member(symbol: str, currency: str, provider_symbol: str | None = None) -> dict:
    return {
        "member_key": symbol,
        "symbol": symbol,
        "provider_symbol": provider_symbol or symbol,
        "exchange": "XNAS",
        "currency": currency,
        "asset_class": "equity",
        "classification": "ordinary",
        "mapping_status": "mapped",
        "raw_evidence_ref": None,
    }


def _item(provider: str, dataset: str, members: list[dict]) -> HistoricalWorkItem:
    return HistoricalWorkItem(
        item_id=ITEM,
        request_id=REQUEST,
        request_key="cohort",
        provider=provider,
        dataset_key=dataset,
        market="US" if provider == "twelve_data" else "TW",
        trade_date=DAY,
        lease_token=UUID(int=7),
        universe_snapshot={
            "version": 2,
            "cohort": "full_release",
            "trade_date": DAY.isoformat(),
            "release_id": "01982886-b452-7c71-b166-cb74cfd1d004",
            "effective_date": DAY.isoformat(),
            "member_sha256": "a" * 64,
            "plan_id": None,
            "members": members,
        },
    )


def _runner(monkeypatch, tmp_path, provider: str, item, delivery=None):
    owner = _Owner(tmp_path, item)
    monkeypatch.setattr(member_historical, "active", lambda: owner)
    s3 = _S3()
    runner = MemberHistoricalRunner(
        provider,
        delivery=delivery or _Delivery(),
        raw_store=R2RawPayloadStore(
            RawStorageConfig(
                account_id="a" * 32,
                bucket="findb-raw-test",
                access_key_id="k",
                secret_access_key="s",
            ),
            client=s3,
        ),
        http=httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(500))),
    )
    return runner, owner, s3


def _twelve(symbol: str, currency: str = "USD", kind: str = "REIT") -> dict:
    return {
        "status": "ok",
        "meta": {
            "symbol": symbol,
            "type": kind,
            "currency": currency,
            "exchange": "NYSE",
            "mic_code": "XNYS",
            "interval": "1day",
            "exchange_timezone": "America/New_York",
        },
        "values": [
            {
                "datetime": DAY.isoformat(),
                "open": "10",
                "high": "11",
                "low": "9",
                "close": "10.5",
                "volume": "100",
            }
        ],
    }


def _single_requests(monkeypatch) -> None:
    """One provider request per member, the path a batch-less adapter takes."""
    from findb_fetcher.provider_adapters.twelve_data import TwelveDataAdapter

    monkeypatch.setattr(TwelveDataAdapter, "member_batch_limit", 0)


_TD_NO_DATA = {
    "code": 400,
    "message": "No data is available on the specified dates.",
    "status": "error",
}


def _batched_twelve(monkeypatch, *, fail_first: set[tuple[str, ...]] = frozenset()):
    """Serve comma-separated requests; a single-symbol request fails the test."""
    from findb_fetcher.providers.twelve_data import (
        TwelveDataClient,
        TwelveDataConfig,
        TwelveDataResponse,
        TwelveDataResponseError,
    )

    monkeypatch.setattr(TwelveDataConfig, "from_env", classmethod(lambda cls: cls(api_key="k")))
    batches: list[tuple[str, ...]] = []
    pending = set(fail_first)

    def fetch_daily_batch(self, symbols, *, start_date, end_date, **kwargs):
        assert start_date == end_date == DAY
        batches.append(symbols)
        if symbols in pending:
            pending.discard(symbols)
            raise TwelveDataResponseError("limited", status_code=429, dispatched=True)
        payload = {
            symbol: _TD_NO_DATA
            if symbol == "NODATA"
            else _twelve(symbol, "HKD" if symbol == "BADCCY" else "USD")
            for symbol in symbols
        }
        return TwelveDataResponse(payload, raw_bytes=canonical_bytes(payload))

    monkeypatch.setattr(TwelveDataClient, "fetch_daily_batch", fetch_daily_batch)
    monkeypatch.setattr(
        TwelveDataClient, "fetch_daily", lambda *args, **kwargs: pytest.fail("one batch per run")
    )
    return batches


def test_twelve_data_date_shares_batches_and_each_member_delivers_alone(monkeypatch, tmp_path):
    from findb_fetcher.provider_adapters.twelve_data import TwelveDataAdapter

    batches = _batched_twelve(monkeypatch)
    monkeypatch.setattr(TwelveDataAdapter, "member_batch_limit", 3)
    keys = ["BADCCY", "DONE", "IBM", "NODATA", "O", "Z"]
    item = _item("twelve_data", "us_equity_eod", [_member(key, "USD") for key in keys])
    delivery = _Delivery()
    runner, owner, s3 = _runner(monkeypatch, tmp_path, "twelve_data", item, delivery)
    # A member already settled by an earlier claim never joins (or spends credits in) a batch.
    owner.journal.response(
        "member-historical:outcome:DONE", canonical_bytes({"member_key": "DONE", "outcome": "data"})
    )
    try:
        result = runner.run(item)
    finally:
        runner.close()
    assert batches == [("BADCCY", "IBM", "NODATA"), ("O", "Z")]
    # One raw object per batch is the lineage of every member it served.
    assert len(s3.puts) == 2
    assert [body["payload"]["data"][0]["symbol"] for body in delivery.prepared] == [
        "IBM",
        "O",
        "Z",
    ]
    raw = {
        body["payload"]["data"][0]["symbol"]: body["payload"]["batch"] for body in delivery.prepared
    }
    assert raw["IBM"]["source_raw_sha256"] != raw["O"]["source_raw_sha256"]
    assert raw["O"]["source_raw_sha256"] == raw["Z"]["source_raw_sha256"]
    evidence = {row["member_key"]: row for row in result.result_evidence["members"]}
    assert {key: row["outcome"] for key, row in evidence.items()} == {
        "BADCCY": "invalid",
        "DONE": "data",
        "IBM": "data",
        "NODATA": "missing",
        "O": "data",
        "Z": "data",
    }
    # A member-scoped failure, the symbol's own no-data answer included, cites the
    # shared batch response it was read from.
    assert evidence["BADCCY"]["raw"]["sha256"] == raw["IBM"]["source_raw_sha256"]
    assert evidence["NODATA"]["raw"] == evidence["BADCCY"]["raw"]
    assert result.status == "partial"


def test_a_retried_date_batches_only_the_members_it_still_acquires(monkeypatch, tmp_path):
    from findb_fetcher.provider_adapters.twelve_data import TwelveDataAdapter

    batches = _batched_twelve(monkeypatch, fail_first={("D", "E")})
    monkeypatch.setattr(TwelveDataAdapter, "member_batch_limit", 3)
    keys = ["A", "B", "C", "D", "E"]
    item = _item("twelve_data", "us_equity_eod", [_member(key, "USD") for key in keys])
    delivery = _Delivery()
    runner, owner, _ = _runner(monkeypatch, tmp_path, "twelve_data", item, delivery)
    # Source keeps each prepared body, so a reclaimed date restores instead of refetching.
    owner.restore = lambda *, job_key=None, **kwargs: [
        canonical_bytes(body).decode()
        for body, key in zip(delivery.prepared, delivery.job_keys)
        if key == job_key
    ]
    try:
        with pytest.raises(HistoricalWorkDeferredError):
            runner.run(item)
        result = runner.run(item)
    finally:
        runner.close()
    assert batches == [("A", "B", "C"), ("D", "E"), ("D", "E")]
    # Restored members are prepared again from their kept bodies, never refetched.
    assert list(dict.fromkeys(b["payload"]["data"][0]["symbol"] for b in delivery.prepared)) == keys
    assert result.status == "completed"


def test_twelve_data_member_failures_stay_member_scoped_and_replay(monkeypatch, tmp_path):
    from findb_fetcher.providers.twelve_data import (
        TwelveDataClient,
        TwelveDataConfig,
        TwelveDataResponse,
        TwelveDataResponseError,
    )

    monkeypatch.setattr(TwelveDataConfig, "from_env", classmethod(lambda cls: cls(api_key="k")))
    calls: list[str] = []
    limited = {"LIMIT": 1}

    def fetch_daily(self, symbol, *, start_date, end_date, **kwargs):
        assert start_date == end_date == DAY and "exchange" not in kwargs
        calls.append(symbol)
        if symbol == "NODATA":
            raise TwelveDataResponseError("absent", status_code=404, dispatched=True)
        if symbol == "LIMIT" and limited["LIMIT"]:
            limited["LIMIT"] -= 1
            raise TwelveDataResponseError("limited", status_code=429, dispatched=True)
        payload = _twelve(symbol, "HKD" if symbol == "BADCCY" else "USD")
        return TwelveDataResponse(payload, raw_bytes=canonical_bytes(payload))

    monkeypatch.setattr(TwelveDataClient, "fetch_daily", fetch_daily)
    _single_requests(monkeypatch)
    members = [
        _member("O", "USD"),
        _member("NODATA", "USD"),
        _member("BADCCY", "USD"),
        _member("LIMIT", "USD"),
    ]
    item = _item("twelve_data", "us_equity_eod", members)
    delivery = _Delivery()
    runner, owner, _ = _runner(monkeypatch, tmp_path, "twelve_data", item, delivery)
    try:
        # A rate limit retries the date; the members already settled are not refetched.
        with pytest.raises(HistoricalWorkDeferredError) as deferred:
            runner.run(item)
        assert calls == ["BADCCY", "LIMIT"]
        # The settled attempt keeps the provider failure's bounded class and status.
        assert deferred.value.proof() == {
            "deferral": {
                "reason": "provider_retry",
                "category": "rate_limited",
                "http_status": 429,
                "dispatched": True,
            }
        }
        result = runner.run(item)
    finally:
        runner.close()
    assert calls == ["BADCCY", "LIMIT", "LIMIT", "NODATA", "O"]
    assert isinstance(result, HistoricalRunResult) and result.status == "partial"
    assert result.run_id is None
    assert {row["member_key"]: row["outcome"] for row in result.result_evidence["members"]} == {
        "BADCCY": "invalid",
        "LIMIT": "data",
        "NODATA": "missing",
        "O": "data",
    }
    evidence = {row["member_key"]: row for row in result.result_evidence["members"]}
    # An identity mismatch cites its own raw response; a provider 404 has none.
    assert "/twelve_data/us_equity_eod/" in evidence["BADCCY"]["raw"]["ref"]
    assert "raw" not in evidence["NODATA"]
    assert result.result_evidence["schema_version"] == 1
    assert owner.frozen[0]["contract"] == {"schema_id": "market_eod", "schema_version": 1}
    assert [m["key"] for m in owner.frozen[0]["members"]] == ["BADCCY", "LIMIT", "NODATA", "O"]
    # REIT members deliver as in Full daily, one backfill body per member.
    assert [body["payload"]["data"][0]["symbol"] for body in delivery.prepared] == ["LIMIT", "O"]
    for body in delivery.prepared:
        batch = body["payload"]["batch"]
        assert batch["delivery_mode"] == "backfill"
        assert batch["coverage_start_date"] == batch["coverage_end_date"] == DAY.isoformat()
        assert body["delivery"]["work_item_id"] == f"historical:{ITEM}"
        assert batch["source_raw_ref"].startswith(
            "r2://" + "a" * 32 + "/findb-raw-test/twelve_data/"
        )
        assert body["idempotency_key"].startswith("twelve_data:")
    assert delivery.job_keys == ["historical-member:LIMIT", "historical-member:O"]


def _finlab_table(symbols, values):
    from findb_fetcher.providers.finlab import FinLabDatasetTable

    return FinLabDatasetTable((DAY.isoformat(),), symbols, (values,))


@pytest.mark.parametrize(
    ("dataset", "asset_class"), [("tw_equity_eod", "equity"), ("tw_etf_eod", "etf")]
)
def test_finlab_downloads_five_tables_once_and_isolates_members(
    monkeypatch, tmp_path, dataset, asset_class
):
    from findb_fetcher.providers.finlab import FINLAB_SDK_VERSION, FinLabSdkGateway

    real = importlib.metadata.version
    monkeypatch.setattr(
        importlib.metadata,
        "version",
        lambda name: FINLAB_SDK_VERSION if name == "finlab" else real(name),
    )
    served = ("2330", "1101", "2317")
    prices = {
        "open": ("580", math.nan, "100"),
        "high": ("590", math.nan, "90"),
        "low": ("575", math.nan, "95"),
        "close": ("588", math.nan, "99"),
        "volume": ("1000", 0, "10"),
    }
    names = dict(
        zip(
            ("price:開盤價", "price:最高價", "price:最低價", "price:收盤價", "price:成交股數"),
            prices,
            strict=True,
        )
    )
    fetched: list[str] = []

    class Gateway:
        def fetch_dataset(self, name, *, target_date, symbols):
            assert target_date == DAY and tuple(symbols) == ("1101", "2317", "2330", "9999")
            fetched.append(name)
            return _finlab_table(served, prices[names[name]])

        fetch_market_dataset = fetch_dataset

    monkeypatch.setattr(FinLabSdkGateway, "from_env", classmethod(lambda cls, **kw: Gateway()))
    members = [
        {**_member(symbol, "TWD"), "exchange": "XTAI", "asset_class": asset_class}
        for symbol in ("1101", "2317", "2330", "9999")
    ]
    item = _item("finlab", dataset, members)
    runner, owner, s3 = _runner(monkeypatch, tmp_path, "finlab", item)
    try:
        result = runner.run(item)
    finally:
        runner.close()
    assert len(fetched) == 5
    outcomes = {row["member_key"]: row for row in result.result_evidence["members"]}
    assert {key: row["outcome"] for key, row in outcomes.items()} == {
        "1101": "no_data",
        "2317": "invalid",
        "2330": "data",
        "9999": "missing",
    }
    bundle = next(put for put in s3.puts if put["Metadata"]["source-symbol"] == "dataset_bundle")
    assert outcomes["1101"]["raw"]["ref"].endswith(bundle["Metadata"]["sha256"] + ".json")
    assert outcomes["9999"]["reason"] == "no_source_row"
    assert outcomes["9999"]["raw"] == outcomes["2317"]["raw"] == outcomes["1101"]["raw"]
    assert result.status == "partial"


def test_finlab_unpublished_date_retries_the_date_within_one_shared_budget(monkeypatch, tmp_path):
    from findb_fetcher.providers.finlab import (
        FINLAB_SDK_VERSION,
        FinLabSdkGateway,
        FinLabTargetNotReadyError,
    )

    real = importlib.metadata.version
    monkeypatch.setattr(
        importlib.metadata,
        "version",
        lambda name: FINLAB_SDK_VERSION if name == "finlab" else real(name),
    )
    attempts = []

    class Gateway:
        def fetch_dataset(self, name, *, target_date, symbols):
            attempts.append(name)
            raise FinLabTargetNotReadyError("not yet")

        fetch_market_dataset = fetch_dataset

    monkeypatch.setattr(FinLabSdkGateway, "from_env", classmethod(lambda cls, **kw: Gateway()))
    members = [{**_member(s, "TWD"), "exchange": "XTAI"} for s in ("1101", "2330")]
    item = _item("finlab", "tw_equity_eod", members)
    runner, owner, _ = _runner(monkeypatch, tmp_path, "finlab", item)
    try:
        for _ in range(member_historical.MEMBER_ATTEMPTS):
            with pytest.raises(HistoricalWorkDeferredError):
                runner.run(item)
        # The date budget, not each member's, is spent; exhaustion fails the date.
        with pytest.raises(ValueError):
            runner.run(item)
    finally:
        runner.close()
    assert len(attempts) == member_historical.MEMBER_ATTEMPTS


@pytest.mark.parametrize("state", ["closed", "draining"])
def test_a_recovered_closed_round_defers_members_it_has_not_fetched(monkeypatch, tmp_path, state):
    item = _item("twelve_data", "us_equity_eod", [_member("AAPL", "USD")])
    runner, owner, s3 = _runner(monkeypatch, tmp_path, "twelve_data", item)
    # The round closed before its settlement was durable; Source refuses new I/O on it.
    owner.work["state"] = state
    monkeypatch.setattr(
        runner.adapter,
        "acquire",
        lambda *args, **kwargs: pytest.fail("a closed round fetched a new member"),
    )
    try:
        with pytest.raises(HistoricalWorkDeferredError, match="new attempt"):
            runner.run(item)
    finally:
        runner.close()
    assert s3.puts == []
    with owner.journal.connection() as db:
        # Nothing was reserved: the next attempt spends the member's whole budget.
        assert db.execute("SELECT COUNT(*) FROM work_budget").fetchone()[0] == 0


@pytest.mark.parametrize("provider", ["twelve_data", "finlab"])
def test_an_item_without_a_frozen_cohort_is_refused(monkeypatch, provider):
    from findb_fetcher import historical_runtime

    monkeypatch.setattr(historical_runtime, "require_owner", lambda provider: None)
    monkeypatch.setattr(
        historical_runtime.MemberHistoricalRunner,
        "from_env",
        classmethod(lambda cls, provider: pytest.fail("an uncohorted item reached the runner")),
    )
    runner = (
        historical_runtime.TwelveDataHistoricalRunner
        if provider == "twelve_data"
        else historical_runtime.FinLabHistoricalRunner
    )()
    item = _item(provider, "us_equity_eod" if provider == "twelve_data" else "tw_equity_eod", [])
    # Requests from before cohorts existed have all drained; none may acquire now.
    with pytest.raises(historical_runtime.HistoricalRuntimeError, match="no frozen cohort"):
        runner.run(replace(item, universe_snapshot=None))
    runner.close()


def test_a_finlab_month_item_reaches_the_member_runner(monkeypatch):
    from findb_fetcher import historical_runtime

    monkeypatch.setattr(historical_runtime, "require_owner", lambda provider: None)
    ran = []
    monkeypatch.setattr(
        historical_runtime.MemberHistoricalRunner,
        "from_env",
        classmethod(lambda cls, provider: SimpleNamespace(run=ran.append, close=lambda: None)),
    )
    runner = historical_runtime.FinLabHistoricalRunner()
    item = _item("finlab", "tw_equity_bar_1m", [_member("2330", "TWD")])
    current = {
        **{k: v for k, v in item.universe_snapshot.items() if k != "trade_date"},
        "cohort": "current_hkex",
    }
    month = {"start": "2026-10-01", "end": "2026-10-31", "days": ["2026-10-01"]}
    # A month backfill freezes the release current at its creation (#731).
    runner.run(replace(item, universe_snapshot={**current, "granularity": "month", "month": month}))
    assert len(ran) == 1
    # Any other current-release FinLab item still has no dated cohort.
    with pytest.raises(historical_runtime.HistoricalRuntimeError, match="no frozen cohort"):
        runner.run(replace(item, universe_snapshot=current))
    runner.close()


def test_cohort_items_complete_with_member_evidence(monkeypatch):
    from findb_fetcher.historical_backfill import _member_evidence

    item = _item("twelve_data", "us_equity_eod", [_member("O", "USD")])
    assert _member_evidence(item)
    # A request created before Full release binding completes by its Source run.
    legacy = SimpleNamespace(
        provider="twelve_data", dataset_key="us_equity_eod", universe_snapshot=None
    )
    assert not _member_evidence(legacy)
    # A report or current-release cohort always completes by its own evidence.
    for provider, dataset in (("taifex", "tw_futures_eod"), ("factset", "hk_equity_eod")):
        assert _member_evidence(
            SimpleNamespace(provider=provider, dataset_key=dataset, universe_snapshot=None)
        )


class _RowAdapter:
    """One valid row per member, without any provider call."""

    def pending_shared_fetch(self, dataset_key: str, trade_date: date) -> bool:
        return False

    def acquire(self, member: dict, context: Any) -> Any:
        from findb_fetcher.provider_adapters import AcquisitionResult

        stored = context.persist(canonical_bytes({"member": member["symbol"]}), member["symbol"])
        return AcquisitionResult.data(
            {
                "dataset_key": context.dataset_key,
                "schema_id": "market_eod",
                "schema_version": 1,
                "source": "finlab",
                "payload": {"batch": {}, "data": [{"symbol": member["symbol"]}]},
            },
            stored,
        )

    def unlisted_requests(self, context: Any) -> list:
        return []

    def member_outcome(self, exc: BaseException) -> None:
        return None

    def reset(self) -> None:
        pass

    def close(self) -> None:
        pass


class _QueuedDelivery(_Delivery):
    """Records the call order; ``queued`` maps a symbol to its non-terminal reads."""

    def __init__(self, queued: dict[str, int] | None = None) -> None:
        super().__init__()
        self.events: list[tuple[str, str]] = []
        self.queued = dict(queued or {})

    def deliver(self, request: dict) -> Any:
        self.events.append(("deliver", request["payload"]["data"][0]["symbol"]))
        return super().deliver(request)

    def get_run_status(self, run_id: UUID, *, expected: dict) -> Any:
        symbol = expected["payload"]["data"][0]["symbol"]
        self.events.append(("status", symbol))
        if self.queued.get(symbol, 0) > 0:
            self.queued[symbol] -= 1
            return SimpleNamespace(status="queued")
        return super().get_run_status(run_id, expected=expected)


def _row_runner(monkeypatch, tmp_path, count: int, delivery: _QueuedDelivery):
    members = [{**_member(f"{1101 + index}", "TWD"), "exchange": "XTAI"} for index in range(count)]
    item = _item("finlab", "tw_equity_eod", members)
    runner, owner, _ = _runner(monkeypatch, tmp_path, "finlab", item, delivery)
    runner.adapter = _RowAdapter()
    clock = SimpleNamespace(now=1000.0, sleeps=[])

    def sleep(seconds: float) -> None:
        clock.sleeps.append(seconds)
        clock.now += seconds

    monkeypatch.setattr(member_historical.time, "sleep", sleep)
    monkeypatch.setattr(member_historical.time, "monotonic", lambda: clock.now)
    return runner, item, clock, [member["member_key"] for member in members]


def test_runs_are_read_back_behind_a_bounded_window_without_waiting(monkeypatch, tmp_path, capsys):
    window = member_historical.UNCONFIRMED_WINDOW
    delivery = _QueuedDelivery()
    runner, item, clock, keys = _row_runner(monkeypatch, tmp_path, window + 3, delivery)
    try:
        result = runner.run(item)
    finally:
        runner.close()

    # No run is read until a full window of later members has been delivered.
    first_status = delivery.events.index(("status", keys[0]))
    assert delivery.events[:first_status] == [("deliver", key) for key in keys[: window + 1]]
    assert [symbol for kind, symbol in delivery.events if kind == "status"] == keys
    unread = 0
    for kind, _ in delivery.events:
        unread += 1 if kind == "deliver" else -1
        assert unread <= window + 1
    # Terminal runs cost one read each and no sleep.
    assert clock.sleeps == []
    assert [row["member_key"] for row in result.result_evidence["members"]] == keys
    assert {row["outcome"] for row in result.result_evidence["members"]} == {"data"}
    assert result.status == "completed"
    lines = [
        json.loads(line)["delivery_timing"]
        for line in capsys.readouterr().out.splitlines()
        if line.startswith('{"delivery_timing"')
    ]
    assert [line["final"] for line in lines] == [True]
    assert lines[0]["item_id"] == str(ITEM) and lines[0]["members"] == window + 3
    assert lines[0]["timing"]["step provider_acquire"][0] == window + 3


def test_a_queued_run_is_polled_with_short_growing_delays(monkeypatch, tmp_path):
    delivery = _QueuedDelivery({"1102": 5})
    runner, item, clock, keys = _row_runner(monkeypatch, tmp_path, 2, delivery)
    try:
        result = runner.run(item)
    finally:
        runner.close()

    assert clock.sleeps == [0.25, 0.5, 1.0, 2.0, 2.0]
    assert {row["member_key"]: row["outcome"] for row in result.result_evidence["members"]} == {
        "1101": "data",
        "1102": "data",
    }


def test_a_run_still_queued_after_the_deadline_defers_and_keeps_read_outcomes(
    monkeypatch, tmp_path
):
    delivery = _QueuedDelivery({"1102": 10_000})
    runner, item, clock, keys = _row_runner(monkeypatch, tmp_path, 2, delivery)
    owner = member_historical.active()
    try:
        with pytest.raises(HistoricalWorkDeferredError, match="normalization pending"):
            runner.run(item)
    finally:
        runner.close()

    assert 30 <= sum(clock.sleeps) < 34
    # The member read before the stuck one keeps its outcome for the resumed date.
    saved = owner.journal.response("member-historical:outcome:1101")
    assert json.loads(saved) == {"member_key": "1101", "outcome": "data"}
    assert owner.journal.response("member-historical:outcome:1102") is None


def test_later_release_members_are_requested_but_never_expected(monkeypatch, tmp_path):
    from findb_fetcher.providers.twelve_data import (
        TwelveDataClient,
        TwelveDataConfig,
        TwelveDataResponse,
        TwelveDataResponseError,
    )

    monkeypatch.setattr(TwelveDataConfig, "from_env", classmethod(lambda cls: cls(api_key="k")))
    calls: list[str] = []

    def fetch_daily(self, symbol, *, start_date, end_date, **kwargs):
        calls.append(symbol)
        if symbol == "LATE404":
            raise TwelveDataResponseError("absent", status_code=404, dispatched=True)
        payload = _twelve(symbol)
        return TwelveDataResponse(payload, raw_bytes=canonical_bytes(payload))

    monkeypatch.setattr(TwelveDataClient, "fetch_daily", fetch_daily)
    _single_requests(monkeypatch)
    item = _item("twelve_data", "us_equity_eod", [_member("O", "USD")])
    assert item.universe_snapshot is not None
    item.universe_snapshot["supplementary"] = [_member("LATE", "USD"), _member("LATE404", "USD")]
    delivery = _Delivery()
    runner, owner, _ = _runner(monkeypatch, tmp_path, "twelve_data", item, delivery)
    try:
        result = runner.run(item)
    finally:
        runner.close()
    assert calls == ["O", "LATE", "LATE404"]
    # The frozen manifest names the supplement; the evidence covers members only.
    assert owner.frozen[0]["supplementary"] == [
        {"key": "LATE", "source_symbol": "LATE"},
        {"key": "LATE404", "source_symbol": "LATE404"},
    ]
    assert result.status == "completed"
    assert result.result_evidence["members"] == [{"member_key": "O", "outcome": "data"}]
    assert [body["payload"]["data"][0]["symbol"] for body in delivery.prepared] == ["O", "LATE"]


@pytest.mark.parametrize(
    ("dataset", "asset_class", "unlisted"),
    [("tw_equity_eod", "equity", "7799"), ("tw_etf_eod", "etf", "00999")],
)
def test_finlab_date_delivers_served_unlisted_rows_of_its_own_class(
    monkeypatch, tmp_path, dataset, asset_class, unlisted
):
    from findb_fetcher.providers.finlab import (
        FINLAB_SDK_VERSION,
        FinLabDatasetTable,
        FinLabSdkGateway,
    )

    real = importlib.metadata.version
    monkeypatch.setattr(
        importlib.metadata,
        "version",
        lambda name: FINLAB_SDK_VERSION if name == "finlab" else real(name),
    )
    member = "2330" if asset_class == "equity" else "0050"
    served = (member, "7799", "00999", "2881A")

    class Gateway:
        def fetch_dataset(self, name, *, target_date, symbols):
            raise AssertionError("a delivering feed reads the whole market")

        def fetch_market_dataset(self, name, *, target_date, symbols):
            assert tuple(symbols) == (member,)
            value = "1000" if name == "price:成交股數" else "10"
            return FinLabDatasetTable(
                dates=(target_date.isoformat(),),
                symbols=served,
                values=(tuple(value for _ in served),),
                unlisted=served[1:],
            )

        def fetch_security_types(self):
            # 2881A (a preferred share) is in neither set and is never delivered.
            return {"equity": ("2330", "7799"), "etf": ("0050", "00999")}

    monkeypatch.setattr(FinLabSdkGateway, "from_env", classmethod(lambda cls, **kw: Gateway()))
    item = _item(
        "finlab",
        dataset,
        [{**_member(member, "TWD"), "exchange": "XTAI", "asset_class": asset_class}],
    )
    delivery = _Delivery()
    runner, _, _ = _runner(monkeypatch, tmp_path, "finlab", item, delivery)
    try:
        result = runner.run(item)
        # A replay of the date delivers nothing again.
        runner.run(item)
    finally:
        runner.close()
    assert result.status == "completed"
    assert result.result_evidence["members"] == [{"member_key": member, "outcome": "data"}]
    assert [body["payload"]["data"][0]["symbol"] for body in delivery.prepared] == [
        member,
        unlisted,
    ]
    assert delivery.job_keys[-1] == "historical-unlisted:" + unlisted
    assert delivery.prepared[-1]["payload"]["batch"]["delivery_mode"] == "backfill"


@pytest.mark.parametrize("selection", ["gaps", "symbols"])
def test_a_selected_finlab_date_delivers_no_unlisted_rows(monkeypatch, tmp_path, selection):
    from findb_fetcher.providers.finlab import (
        FINLAB_SDK_VERSION,
        FinLabDatasetTable,
        FinLabSdkGateway,
    )

    real = importlib.metadata.version
    monkeypatch.setattr(
        importlib.metadata,
        "version",
        lambda name: FINLAB_SDK_VERSION if name == "finlab" else real(name),
    )
    # 2317 is in the date's list but was not selected: the narrowed cohort only
    # holds 2330, so it must not come back as an unlisted row.
    served = ("2330", "2317", "7799")

    class Gateway:
        def fetch_market_dataset(self, name, *, target_date, symbols):
            value = "1000" if name == "price:成交股數" else "10"
            return FinLabDatasetTable(
                dates=(target_date.isoformat(),),
                symbols=served,
                values=(tuple(value for _ in served),),
                unlisted=served[1:],
            )

        def fetch_security_types(self):
            raise AssertionError("a selected date never classifies unlisted rows")

    monkeypatch.setattr(FinLabSdkGateway, "from_env", classmethod(lambda cls, **kw: Gateway()))
    item = _item(
        "finlab",
        "tw_equity_eod",
        [{**_member("2330", "TWD"), "exchange": "XTAI", "asset_class": "equity"}],
    )
    item = replace(item, universe_snapshot={**item.universe_snapshot, "selection": selection})
    delivery = _Delivery()
    runner, _, _ = _runner(monkeypatch, tmp_path, "finlab", item, delivery)
    try:
        result = runner.run(item)
    finally:
        runner.close()
    assert result.status == "completed"
    assert [body["payload"]["data"][0]["symbol"] for body in delivery.prepared] == ["2330"]
    assert not any(key.startswith("historical-unlisted:") for key in delivery.job_keys)


def test_a_refused_unlisted_row_never_fails_its_date(monkeypatch, tmp_path):
    from findb_fetcher.client import SourceAPIResponseError
    from findb_fetcher.providers.finlab import (
        FINLAB_SDK_VERSION,
        FinLabDatasetTable,
        FinLabSdkGateway,
    )

    real = importlib.metadata.version
    monkeypatch.setattr(
        importlib.metadata,
        "version",
        lambda name: FINLAB_SDK_VERSION if name == "finlab" else real(name),
    )
    served = ("2330", "7799")

    class Gateway:
        def fetch_market_dataset(self, name, *, target_date, symbols):
            value = "1000" if name == "price:成交股數" else "10"
            return FinLabDatasetTable(
                dates=(target_date.isoformat(),),
                symbols=served,
                values=((value, value),),
                unlisted=("7799",),
            )

        fetch_dataset = fetch_market_dataset

        def fetch_security_types(self):
            return {"equity": served, "etf": ()}

    class Refusing(_Delivery):
        def deliver(self, request: dict) -> Any:
            if request["payload"]["data"][0]["symbol"] == "7799":
                # Another asset class's list names it, for example.
                raise SourceAPIResponseError(409, "FULL_MARKET_PLAN_INVALID")
            return super().deliver(request)

    monkeypatch.setattr(FinLabSdkGateway, "from_env", classmethod(lambda cls, **kw: Gateway()))
    item = _item(
        "finlab",
        "tw_equity_eod",
        [{**_member("2330", "TWD"), "exchange": "XTAI", "asset_class": "equity"}],
    )
    runner, owner, _ = _runner(monkeypatch, tmp_path, "finlab", item, Refusing())
    try:
        result = runner.run(item)
    finally:
        runner.close()
    assert result.status == "completed"
    assert json.loads(owner.journal.response("member-historical:outcome:unlisted:7799")) == {
        "refused": 409
    }


@pytest.mark.parametrize("kind", ["Limited Partnership", "Trust"])
def test_listed_partnerships_and_royalty_trusts_deliver_as_equities(monkeypatch, tmp_path, kind):
    from findb_fetcher.providers.twelve_data import (
        TwelveDataClient,
        TwelveDataConfig,
        TwelveDataResponse,
    )

    monkeypatch.setattr(TwelveDataConfig, "from_env", classmethod(lambda cls: cls(api_key="k")))

    def fetch_daily(self, symbol, *, start_date, end_date, **kwargs):
        payload = _twelve(symbol, kind=kind)
        return TwelveDataResponse(payload, raw_bytes=canonical_bytes(payload))

    monkeypatch.setattr(TwelveDataClient, "fetch_daily", fetch_daily)
    item = _item("twelve_data", "us_equity_eod", [_member("EPD", "USD")])
    delivery = _Delivery()
    runner, _, _ = _runner(monkeypatch, tmp_path, "twelve_data", item, delivery)
    try:
        result = runner.run(item)
    finally:
        runner.close()
    assert result.result_evidence["members"] == [{"member_key": "EPD", "outcome": "data"}]
    assert [body["payload"]["data"][0]["symbol"] for body in delivery.prepared] == ["EPD"]


@pytest.mark.parametrize(
    ("snapshot", "accepted"),
    [
        # One release current at the request's creation serves each of its dates.
        ({"cohort": "current_hkex", "trade_date": None}, True),
        # A dated release serves only the date it was frozen for.
        ({"cohort": "full_release", "trade_date": "2026-10-14"}, False),
        ({"cohort": "unknown"}, False),
    ],
)
def test_a_current_release_cohort_serves_every_date_of_its_request(
    monkeypatch, tmp_path, snapshot, accepted
):
    from findb_fetcher.providers.twelve_data import (
        TwelveDataClient,
        TwelveDataConfig,
        TwelveDataResponse,
    )

    monkeypatch.setattr(TwelveDataConfig, "from_env", classmethod(lambda cls: cls(api_key="k")))

    def fetch_daily(self, symbol, *, start_date, end_date, **kwargs):
        payload = _twelve(symbol, "USD")
        return TwelveDataResponse(payload, raw_bytes=canonical_bytes(payload))

    monkeypatch.setattr(TwelveDataClient, "fetch_daily", fetch_daily)
    item = _item("twelve_data", "us_equity_eod", [_member("O", "USD")])
    frozen = {**item.universe_snapshot, **snapshot}
    item = replace(item, universe_snapshot={k: v for k, v in frozen.items() if v is not None})
    runner, owner, _ = _runner(monkeypatch, tmp_path, "twelve_data", item)
    try:
        if not accepted:
            with pytest.raises(ValueError, match="cohort or owner"):
                runner.run(item)
            return
        result = runner.run(item)
    finally:
        runner.close()
    assert result.status == "completed"
    assert owner.frozen[0]["universe_release_id"] == item.universe_snapshot["release_id"]


_HALTS = b"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0" xmlns:ndaq="http://www.nasdaqtrader.com/">
  <channel>
    <item>
      <ndaq:HaltDate>02/22/2019</ndaq:HaltDate>
      <ndaq:IssueSymbol>SVA</ndaq:IssueSymbol>
      <ndaq:ResumptionDate />
    </item>
    <item>
      <ndaq:HaltDate>11/03/2026</ndaq:HaltDate>
      <ndaq:IssueSymbol>LONG</ndaq:IssueSymbol>
      <ndaq:ResumptionDate />
    </item>
    <item>
      <ndaq:HaltDate>11/04/2026</ndaq:HaltDate>
      <ndaq:IssueSymbol>SAMEDAY</ndaq:IssueSymbol>
      <ndaq:ResumptionDate />
    </item>
  </channel>
</rss>"""


def _halted_twelve(monkeypatch, absent: set[str]) -> None:
    from findb_fetcher.providers.twelve_data import (
        TwelveDataClient,
        TwelveDataConfig,
        TwelveDataResponse,
        TwelveDataResponseError,
    )

    monkeypatch.setattr(TwelveDataConfig, "from_env", classmethod(lambda cls: cls(api_key="k")))

    def fetch_daily(self, symbol, *, start_date, end_date, **kwargs):
        if symbol in absent:
            raise TwelveDataResponseError("absent", status_code=404, dispatched=True)
        payload = _twelve(symbol)
        return TwelveDataResponse(payload, raw_bytes=canonical_bytes(payload))

    monkeypatch.setattr(TwelveDataClient, "fetch_daily", fetch_daily)
    _single_requests(monkeypatch)


def _listings(*rows: tuple[str, str, str]) -> bytes:
    """Twelve Data's Nasdaq directory: (symbol, MIC, country) rows."""
    return json.dumps(
        {
            "data": [
                {"symbol": symbol, "mic_code": mic, "country": country, "currency": "USD"}
                for symbol, mic, country in rows
            ]
        }
    ).encode()


def _halts_http(
    status: int = 200, listings: bytes = b'{"data": []}'
) -> tuple[httpx.Client, list[str]]:
    """The halts feed (requests recorded) and Twelve Data's Nasdaq directory."""
    from findb_fetcher.full_market_universe import (
        NASDAQ_HALTS_URL,
        TWELVE_DATA_NASDAQ_LISTINGS_URL,
    )

    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TWELVE_DATA_NASDAQ_LISTINGS_URL:
            return httpx.Response(200, content=listings)
        requested.append(str(request.url))
        assert str(request.url) == NASDAQ_HALTS_URL
        return httpx.Response(status, content=_HALTS if status == 200 else b"")

    return httpx.Client(transport=httpx.MockTransport(handler)), requested


def test_a_member_nasdaq_lists_halted_before_the_date_is_proven_no_data(monkeypatch, tmp_path):
    """A backfill proves a halted member no-data as Full daily does (#593)."""
    _halted_twelve(monkeypatch, {"SVA", "LONG", "SAMEDAY", "GONE"})
    members = [_member(symbol, "USD") for symbol in ("GONE", "LONG", "O", "SAMEDAY", "SVA")]
    item = _item("twelve_data", "us_equity_eod", members)
    runner, _, s3 = _runner(monkeypatch, tmp_path, "twelve_data", item)
    runner.http, requested = _halts_http()
    try:
        result = runner.run(item)
        # A replayed date settles from its journal without reading the feed again.
        replay = runner.run(item)
    finally:
        runner.close()
    evidence = {row["member_key"]: row for row in result.result_evidence["members"]}
    assert {key: row["outcome"] for key, row in evidence.items()} == {
        "GONE": "missing",
        "LONG": "no_data",
        "O": "data",
        "SAMEDAY": "missing",
        "SVA": "no_data",
    }
    # The feed is read once for the date and both halted members cite that object.
    assert len(requested) == 1
    halts = [put for put in s3.puts if put["Body"] == _HALTS]
    assert len(halts) == 1
    cited = evidence["SVA"]["raw"]
    assert cited == evidence["LONG"]["raw"]
    assert "/twelve_data/us_equity_eod/" in cited["ref"]
    assert cited["ref"].endswith(f"/{cited['sha256']}.json")
    assert cited["sha256"] == halts[0]["Key"].rsplit("/", 1)[1].removesuffix(".json")
    # Not halted, or halted only on the day itself: the member stays a gap.
    assert evidence["SAMEDAY"]["reason"] == evidence["GONE"]["reason"] == "no_source_row"
    assert result.status == "partial"
    assert replay.result_evidence == result.result_evidence and len(requested) == 1


def test_an_unreadable_halts_feed_leaves_the_member_a_gap(monkeypatch, tmp_path):
    _halted_twelve(monkeypatch, {"SVA"})
    item = _item("twelve_data", "us_equity_eod", [_member("SVA", "USD")])
    runner, _, _ = _runner(monkeypatch, tmp_path, "twelve_data", item)
    runner.http, requested = _halts_http(status=503)
    try:
        result = runner.run(item)
    finally:
        runner.close()
    (row,) = result.result_evidence["members"]
    assert (row["outcome"], row["reason"]) == ("missing", "no_source_row")
    assert len(requested) == 1


def test_a_historical_date_reads_no_other_official_snapshot(monkeypatch, tmp_path):
    item = _item("twelve_data", "us_equity_eod", [_member("SVA", "USD")])
    runner, _, _ = _runner(monkeypatch, tmp_path, "twelve_data", item)
    runner.http, requested = _halts_http()
    feed = {"delivery": {"slot_id": "slot"}, "contract": {}}
    try:
        with pytest.raises(member_historical.ReadinessBlockedError, match="no official snapshot"):
            runner._context(item, feed, [], []).snapshot("https://www.nasdaqtrader.com/other")
    finally:
        runner.close()
    assert requested == []


def test_a_symbol_listed_twice_is_fetched_from_its_nasdaq_segment(monkeypatch, tmp_path):
    """Twelve Data resolves WCCB to an empty listing unless the MIC is named (#593)."""
    from findb_fetcher.providers.twelve_data import TwelveDataClient, TwelveDataResponse

    _halted_twelve(monkeypatch, {"WCCB", "SVA"})
    listed: list[tuple[str, str]] = []

    def fetch_daily_listing(self, symbol, *, mic_code, start_date, end_date, **kwargs):
        listed.append((symbol, mic_code))
        payload = _twelve(symbol, kind="Common Stock")
        payload["meta"].update(exchange="NASDAQ", mic_code=mic_code)
        return TwelveDataResponse(payload, raw_bytes=canonical_bytes(payload))

    monkeypatch.setattr(TwelveDataClient, "fetch_daily_listing", fetch_daily_listing)
    members = [_member(symbol, "USD") for symbol in ("SVA", "WCCB")]
    item = _item("twelve_data", "us_equity_eod", members)
    runner, _, _ = _runner(monkeypatch, tmp_path, "twelve_data", item)
    runner.http, _ = _halts_http(
        listings=_listings(("WCCB", "XNAS", ""), ("WCCB", "XNCM", "United States"))
    )
    try:
        result = runner.run(item)
    finally:
        runner.close()
    evidence = {row["member_key"]: row["outcome"] for row in result.result_evidence["members"]}
    # SVA is listed once and stays halted; only WCCB is asked again, from XNCM.
    assert evidence == {"SVA": "no_data", "WCCB": "data"}
    assert listed == [("WCCB", "XNCM")]


@pytest.mark.parametrize("confirmed", [True, False])
def test_hk_history_retained_bars_do_not_abort_the_seventeenth_delivery(
    monkeypatch, tmp_path, confirmed
):
    class Retained(_QueuedDelivery):
        def get_run_status(self, run_id, *, expected):
            status = super().get_run_status(run_id, expected=expected)
            status.dataset_key = "hk_equity_fmp_eod"
            status.success_records = int(run_id.int > 17)
            status.precedence_rejected = not status.success_records and confirmed
            return status

    members = [_member(f"{n:05d}", "HKD", f"{n:04d}.HK") for n in range(1, 19)]
    item = _item("fmp", "hk_equity_fmp_eod", members)
    item = replace(
        item,
        market="HK",
        universe_snapshot={
            **item.universe_snapshot,
            "cohort": member_historical.CURRENT_RELEASE_COHORT,
        },
    )
    delivery = Retained()
    runner, owner, _ = _runner(monkeypatch, tmp_path, "fmp", item, delivery)
    runner.adapter = _RowAdapter()
    owner.request = lambda action: {"statuses": {m["member_key"]: "traded" for m in members}}
    try:
        if not confirmed:
            with pytest.raises(ValueError, match="did not produce a row outcome"):
                runner.run(item)
            assert len(delivery.prepared) == 17
            return
        result = runner.run(item)
        assert result.status == "partial"
        assert [row["outcome"] for row in result.result_evidence["members"]] == ["missing"] * 17 + [
            "data"
        ]
        assert runner.run(item).result_evidence == result.result_evidence
        assert len(delivery.prepared) == 18
    finally:
        runner.close()
