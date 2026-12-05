from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest

from findb_fetcher.config import FetcherConfig
from findb_fetcher.historical_backfill import HistoricalControlClient
from findb_fetcher.historical_backfill import _run_once as run_once


def _config() -> FetcherConfig:
    return FetcherConfig(source_api_url="https://source.example.test", source_client_key="safe-key")


def test_claim_and_complete_use_provider_neutral_control_contract() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path.endswith("/claim"):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "item_id": "01982886-b452-7c71-b166-cb74cfd1d000",
                    "request_id": "01982886-b452-7c71-b166-cb74cfd1d001",
                    "request_key": "request-001",
                    "provider": "finlab",
                    "dataset_key": "tw_equity_minute",
                    "market": "TW",
                    "trade_date": "2026-08-31",
                    "lease_token": "01982886-b452-7c71-b166-cb74cfd1d003",
                },
            )
        return httpx.Response(200, json={"success": True})

    class Runner:
        def run(self, _item: object) -> UUID:
            return UUID("01982886-b452-7c71-b166-cb74cfd1d002")

    control = HistoricalControlClient(
        _config(), provider="finlab", client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    assert run_once(control, Runner()) is True
    assert [call.url.path for call in calls] == [
        "/api/v1/source/historical-backfills/claim",
        "/api/v1/source/historical-backfills/01982886-b452-7c71-b166-cb74cfd1d000/complete",
    ]
    assert b"safe-key" not in calls[1].content
    assert b"lease_token" in calls[1].content


def test_failed_provider_reports_only_safe_failure_code(capsys) -> None:
    responses = iter(
        [
            {
                "success": True,
                "item_id": "01982886-b452-7c71-b166-cb74cfd1d000",
                "request_id": "01982886-b452-7c71-b166-cb74cfd1d001",
                "request_key": "request-001",
                "provider": "finlab",
                "dataset_key": "tw_equity_minute",
                "market": "TW",
                "trade_date": "2026-08-31",
                "lease_token": "01982886-b452-7c71-b166-cb74cfd1d003",
            },
            {"success": True},
        ]
    )
    bodies: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content)
        return httpx.Response(200, json=next(responses))

    class Runner:
        def run(self, _item: object) -> UUID:
            raise RuntimeError("credential=must-not-leak")

    control = HistoricalControlClient(
        _config(), provider="finlab", client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    assert run_once(control, Runner()) is True
    assert b"credential" not in bodies[-1]
    assert b"PROVIDER_ACQUISITION_FAILED" in bodies[-1]
    assert b"lease_token" in bodies[-1]
    # The container log names the exception's type, never its message.
    logged = capsys.readouterr().err
    assert "historical_acquisition_failed" in logged and "error=RuntimeError" in logged
    assert "credential" not in logged


def test_runner_without_source_run_fails_instead_of_completing() -> None:
    responses = iter(
        [
            {
                "success": True,
                "item_id": "01982886-b452-7c71-b166-cb74cfd1d000",
                "request_id": "01982886-b452-7c71-b166-cb74cfd1d001",
                "request_key": "request-001",
                "provider": "finlab",
                "dataset_key": "tw_equity_minute",
                "market": "TW",
                "trade_date": "2026-08-31",
                "lease_token": "01982886-b452-7c71-b166-cb74cfd1d003",
            },
            {"success": True},
        ]
    )
    bodies: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content)
        return httpx.Response(200, json=next(responses))

    class Runner:
        def run(self, _item: object) -> UUID | None:
            return None

    control = HistoricalControlClient(
        _config(), provider="finlab", client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    assert run_once(control, Runner()) is True  # type: ignore[arg-type]
    assert b'"status":"failed"' in bodies[-1]


def _lane_claim(monkeypatch, work: dict) -> tuple[dict, list]:
    """``run_once`` against a claimed work, recording the claim and its settlement."""
    import contextlib

    from findb_fetcher import historical_backfill, provider_work

    claimed: dict = {}
    settled: list = []
    owner = SimpleNamespace(
        work=work, settle=lambda *args, **kwargs: settled.append((args, kwargs))
    )

    @contextlib.contextmanager
    def claimed_work(source, provider, **kwargs):
        claimed.update(provider=provider, **kwargs)
        yield owner

    class Source:
        def __init__(self, config):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    monkeypatch.setattr(provider_work, "enabled", lambda: None)
    monkeypatch.setattr(provider_work, "claimed_work", claimed_work)
    monkeypatch.setattr(historical_backfill, "FullMarketSourceClient", Source)
    return claimed, settled


def test_a_lane_consumer_claims_historical_work_of_its_own_lane(monkeypatch) -> None:
    from findb_fetcher import historical_backfill

    claimed, settled = _lane_claim(monkeypatch, {"kind": "historical", "lane": "intraday"})
    ran: list = []
    monkeypatch.setattr(historical_backfill, "_run_once", lambda *args: ran.append(args) or True)
    control = HistoricalControlClient(
        _config(),
        provider="finlab",
        lane="intraday",
    )
    assert historical_backfill.run_once(control, SimpleNamespace()) is True
    assert claimed["lane"] == "intraday"
    assert claimed["accepted_kinds"] == ["historical", "rerun"]
    assert ran and not settled


def test_work_claimed_in_another_lane_waits_for_its_own_consumer(monkeypatch) -> None:
    from findb_fetcher import historical_backfill

    # A Source that predates lanes answers from the default lane and names none.
    _, settled = _lane_claim(monkeypatch, {"kind": "historical"})
    monkeypatch.setattr(historical_backfill, "_run_once", lambda *args: pytest.fail("ran"))
    control = HistoricalControlClient(
        _config(),
        provider="finlab",
        lane="intraday",
    )
    assert historical_backfill.run_once(control, SimpleNamespace()) is False
    [(args, kwargs)] = settled
    assert args == ("retry",)
    assert kwargs["failure_code"] == "LANE_MISMATCH"
    assert kwargs["delay"] == historical_backfill.LANE_MISMATCH_RETRY_SECONDS
    assert kwargs["proof"] == {
        "lane_mismatch": {"consumer_lane": "intraday", "claimed_lane": "default"}
    }


def test_the_historical_cli_accepts_only_its_providers_lanes(monkeypatch, capsys) -> None:
    from findb_fetcher import historical_backfill_cli

    monkeypatch.setenv("SOURCE_API_URL", "https://source.example")
    monkeypatch.setenv("SOURCE_CLIENT_KEY", "test-key")
    assert (
        historical_backfill_cli.main(["--provider", "finlab", "--lane", "intraday", "--check"]) == 0
    )
    assert historical_backfill_cli.main(["--provider", "finlab", "--check"]) == 0
    with pytest.raises(SystemExit) as refused:
        historical_backfill_cli.main(["--provider", "twelve_data", "--lane", "intraday", "--check"])
    assert refused.value.code == 2
    assert "is not a lane of provider 'twelve_data'" in capsys.readouterr().err
