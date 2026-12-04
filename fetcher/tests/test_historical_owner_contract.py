"""Historical decisions and recovery use the session returned by require_owner."""

from types import SimpleNamespace
from uuid import UUID

import pytest

from findb_fetcher import provider_work
from findb_fetcher.client import SourceAPIResponseError
from findb_fetcher.historical_backfill import (
    HistoricalWorkDeferredError,
    _run_once,
)

RUN_ID = UUID("01982886-b452-7c71-b166-cb74cfd1d002")


def harness(monkeypatch, **work):
    events = []
    owner = SimpleNamespace(
        work={"state": "open", **work},
        drain_prepared=lambda: events.append("drain") or [],
        settle=lambda outcome, **kwargs: events.append(("settle", outcome, kwargs)),
    )
    monkeypatch.setattr(provider_work, "require_owner", lambda provider: owner)
    monkeypatch.setattr(
        provider_work, "active", lambda: pytest.fail("validated owner was discarded")
    )
    item = SimpleNamespace(provider="finlab", dataset_key="tw_equity_eod")
    control = SimpleNamespace(
        provider="finlab",
        claim=lambda: events.append("claim") or item,
        authorize=lambda item, **_: pytest.fail("fake runner should not dispatch"),
        complete=lambda item, run_id: events.append(("complete", run_id)),
        fail=lambda item, code: events.append(("fail", code)),
    )
    runner = SimpleNamespace(run=lambda item: events.append("run") or RUN_ID)
    return owner, control, runner, events


@pytest.mark.parametrize("has_receipt", [False, True])
def test_stopped_scope_drains_or_completes_without_acquisition(monkeypatch, has_receipt):
    owner, control, runner, events = harness(monkeypatch, scope_stopped=True)
    if has_receipt:
        owner.drain_prepared = lambda: events.append("drain") or [SimpleNamespace(run_id=RUN_ID)]
    assert _run_once(control, runner)
    assert events == [
        "claim",
        "drain",
        ("complete", RUN_ID)
        if has_receipt
        else ("settle", "cancelled", {"proof": {"reason": "historical_request_stopped"}}),
    ]


def test_open_drain_only_scope_retries_without_acquisition(monkeypatch):
    _, control, runner, events = harness(monkeypatch, drain_only=True)
    assert _run_once(control, runner)
    assert events == [
        "claim",
        "drain",
        ("settle", "retry", {"failure_code": "PROVIDER_ACCOUNT_COOLDOWN", "delay": 60}),
    ]


@pytest.mark.parametrize("state", ["closed", "draining"])
def test_closed_round_reuses_receipts_or_safely_retries(monkeypatch, state):
    _, control, runner, events = harness(monkeypatch, state=state)
    assert _run_once(control, runner)
    assert events == [
        "claim",
        "drain",
        ("settle", "retry", {"failure_code": "RECOVERED_CLOSED_ROUND", "delay": 60}),
    ]


@pytest.mark.parametrize(
    "fault,expected",
    [
        (SourceAPIResponseError(429, retry_after=90), "SOURCE_TEMPORARILY_UNAVAILABLE"),
        (SourceAPIResponseError(503), "SOURCE_TEMPORARILY_UNAVAILABLE"),
    ],
)
def test_exception_settlement_uses_same_validated_owner(monkeypatch, fault, expected):
    _, control, runner, events = harness(monkeypatch)

    def fail(item):
        raise fault

    runner.run = fail
    assert _run_once(control, runner)
    assert events == [
        "claim",
        (
            "settle",
            "retry",
            {"failure_code": expected, "delay": max(60, int(getattr(fault, "retry_after", 0)))},
        ),
    ]


@pytest.mark.parametrize(
    "fault,deferral",
    [
        (HistoricalWorkDeferredError(), {"reason": "deferred"}),
        (
            HistoricalWorkDeferredError(
                "historical provider retry",
                reason="provider_retry",
                diagnostic={"category": "twse_unavailable", "http_status": 403},
            ),
            {"reason": "provider_retry", "category": "twse_unavailable", "http_status": 403},
        ),
        (
            # Unbounded fields never reach FinDB: free text, a bad class, a bad status.
            HistoricalWorkDeferredError(
                reason="Provider said: blocked",
                diagnostic={"category": "blocked page!", "http_status": 4030, "body": "x"},
            ),
            {"reason": "deferred", "category": "exception:Unknown"},
        ),
    ],
)
def test_deferral_settles_with_its_bounded_reason_and_diagnostic(monkeypatch, fault, deferral):
    _, control, runner, events = harness(monkeypatch)

    def fail(item):
        raise fault

    runner.run = fail
    assert _run_once(control, runner)
    assert events == [
        "claim",
        (
            "settle",
            "retry",
            {"failure_code": "DEFERRED", "proof": {"deferral": deferral}, "delay": 60},
        ),
    ]


@pytest.mark.parametrize("failure_status", [None, 429, 503, 403])
def test_suspension_recovery_never_drops_owner(monkeypatch, failure_status):
    _, control, runner, events = harness(monkeypatch)

    def stopped(item):
        raise provider_work.ProviderWorkAcquisitionStopped()

    runner.run = stopped

    def fail(item, code):
        events.append(("fail", code))
        if failure_status and code == "ACQUISITION_SUSPENDED":
            raise SourceAPIResponseError(failure_status)

    control.fail = fail
    assert _run_once(control, runner)
    expected = ["claim", ("fail", "ACQUISITION_SUSPENDED")]
    if failure_status in {429, 503}:
        expected.append(("settle", "retry", {"failure_code": "ACQUISITION_SUSPENDED", "delay": 60}))
    elif failure_status == 403:
        expected.append(("fail", "PREPARED_DELIVERY_MANUAL_REVIEW"))
    assert events == expected


def test_empty_item_remains_a_legitimate_idle_result(monkeypatch):
    _, control, runner, events = harness(monkeypatch)
    control.claim = lambda: None
    assert not _run_once(control, runner)
    assert events == []


def test_source_fence_error_retains_owner_for_recovery(monkeypatch):
    _, control, runner, events = harness(monkeypatch)

    def fenced(item):
        raise SourceAPIResponseError(409, "PROVIDER_WORK_FENCE")

    runner.run = fenced
    with pytest.raises(provider_work.ProviderWorkRecoveryBlockedError):
        _run_once(control, runner)
    assert events == ["claim"]


def test_missing_owner_is_rejected_before_item_claim(monkeypatch):
    control = SimpleNamespace(provider="finlab", claim=lambda: pytest.fail("unowned claim"))
    with pytest.raises(provider_work.ProviderWorkRecoveryBlockedError):
        _run_once(control, SimpleNamespace())


def test_installed_runners_declare_their_own_operation_retries():
    from findb_fetcher.factset_historical import FactSetHistoricalRunner
    from findb_fetcher.historical_backfill import runner_retries_operations
    from findb_fetcher.historical_runtime import FinLabHistoricalRunner, TwelveDataHistoricalRunner
    from findb_fetcher.taifex_historical import TaifexHistoricalRunner

    assert runner_retries_operations(TaifexHistoricalRunner)
    for runner in (TwelveDataHistoricalRunner, FinLabHistoricalRunner, FactSetHistoricalRunner):
        assert not runner_retries_operations(runner)


@pytest.mark.parametrize("retries", [False, True])
def test_authorization_attempts_follow_the_runner(monkeypatch, retries):
    from contextlib import contextmanager

    from findb_fetcher import acquisition

    _, control, _, events = harness(monkeypatch)
    scopes, grants = [], []

    @contextmanager
    def scope(callback, *, dispatch_attempts=3, state_path=None):
        scopes.append(dispatch_attempts)
        grants.append(callback())
        yield

    monkeypatch.setattr(acquisition, "authorization_scope", scope)
    control.authorize = lambda item, *, runner_retries=False: runner_retries
    runner = SimpleNamespace(run=lambda item: RUN_ID, retries_operations=retries)

    assert _run_once(control, runner)
    assert scopes == [1 if retries else 3] and grants == [retries]
    assert ("complete", RUN_ID) in events


def test_a_deferral_may_name_when_its_work_is_claimed_again(monkeypatch):
    _, control, runner, events = harness(monkeypatch)

    def wait(item):
        # A month backfill above the quota reserve waits for the account's reset (#731).
        raise HistoricalWorkDeferredError(reason="provider_quota_reserve", retry_after=7200)

    runner.run = wait
    assert _run_once(control, runner)
    assert events == [
        "claim",
        (
            "settle",
            "retry",
            {
                "failure_code": "DEFERRED",
                "proof": {"deferral": {"reason": "provider_quota_reserve"}},
                "delay": 7200,
            },
        ),
    ]
