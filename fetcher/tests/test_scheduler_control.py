from __future__ import annotations

import json
import signal
import threading
from datetime import datetime, time, timezone
from typing import Any

import httpx
import pytest

from findb_fetcher.config import ConfigError, FetcherConfig
from findb_fetcher.scheduler_control import (
    SchedulerControlClient,
    SchedulerControlProtocolError,
    scheduler_stop_event,
)

TWELVE_CONTROL_KEY = "full_market_twelve_data_v1"
UTC = timezone.utc


def _config(**overrides: object) -> FetcherConfig:
    values: dict[str, object] = {
        "source_api_url": "https://source.example.test",
        "source_client_key": "source-key",
        "max_attempts": 1,
        "scheduler_control_poll_seconds": 0.01,
    }
    values.update(overrides)
    return FetcherConfig(**values)  # type: ignore[arg-type]


def _response(key: str, desired: str = "running", revision: int = 1) -> dict[str, object]:
    return {
        "success": True,
        "scheduler_key": key,
        "desired_state": desired,
        "revision": revision,
        "server_time": "2026-08-04T00:00:00Z",
    }


def _definition_response(key: str, desired: str = "running") -> dict[str, object]:
    return {
        **_response(key, desired),
        "provider": "twelve_data",
        "dataset_keys": ["us_equity_eod"],
        "slot_id": "western_markets_window",
        "scheduled_local_time": "08:15:00",
        "timezone": "Asia/Taipei",
    }


def test_interval_configuration_uses_one_shared_environment_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SOURCE_API_URL", "https://source.example.test")
    monkeypatch.setenv("SOURCE_CLIENT_KEY", "source-key")
    assert FetcherConfig.from_env().scheduler_control_poll_seconds == 30.0
    monkeypatch.setenv("FETCHER_SCHEDULER_CONTROL_POLL_SECONDS", "7.5")
    assert FetcherConfig.from_env().scheduler_control_poll_seconds == 7.5
    for value in ("0", "30.1", "NaN"):
        monkeypatch.setenv("FETCHER_SCHEDULER_CONTROL_POLL_SECONDS", value)
        with pytest.raises(ConfigError):
            FetcherConfig.from_env()


def test_scheduler_stop_event_translates_signals_and_restores_handlers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = {
        signal.SIGTERM: object(),
        signal.SIGINT: object(),
    }
    handlers = dict(original)

    monkeypatch.setattr(signal, "getsignal", lambda signum: handlers[signum])

    def install(signum: signal.Signals, handler: Any) -> None:
        handlers[signum] = handler

    monkeypatch.setattr(signal, "signal", install)

    with scheduler_stop_event() as stopper:
        assert not stopper.is_set()
        handler = handlers[signal.SIGTERM]
        assert callable(handler)
        handler(signal.SIGTERM, None)
        assert stopper.is_set()
        assert handlers[signal.SIGINT] is not original[signal.SIGINT]

    assert handlers == original


def test_scheduler_stop_event_preserves_injected_event_without_signal_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    supplied = threading.Event()
    monkeypatch.setattr(
        signal,
        "signal",
        lambda *_args: pytest.fail("signal handlers must not change"),
    )

    with scheduler_stop_event(supplied) as stopper:
        assert stopper is supplied


def test_control_client_rejects_protocol_identity_and_sends_safe_payload() -> None:
    key = TWELVE_CONTROL_KEY
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_response("wrong-key"), request=request)

    client = SchedulerControlClient(
        _config(),
        key,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(SchedulerControlProtocolError):
        client.poll(
            observed_state="running",
            cycle_started_at=datetime(2026, 8, 4, tzinfo=UTC),
            last_error="token=super-secret " + "x" * 1000,
        )
    assert requests[0].url.path == f"/api/v1/source/scheduler-controls/{key}/poll"
    assert requests[0].headers["X-API-Key"] == "source-key"
    body = json.loads(requests[0].content)
    assert body["observed_state"] == "running"
    assert body["cycle_started_at"].endswith("Z")
    assert len(body["last_error"]) <= 512
    assert "super-secret" not in body["last_error"]


def test_control_client_parses_authoritative_scheduler_definition() -> None:
    key = TWELVE_CONTROL_KEY
    client = SchedulerControlClient(
        _config(),
        key,
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=_definition_response(key), request=request)
            )
        ),
    )
    response = client.poll(observed_state="stopped")
    assert response.provider == "twelve_data"
    assert response.dataset_keys == ("us_equity_eod",)
    assert response.slot_id == "western_markets_window"
    assert response.scheduled_local_time == time(8, 15)
    assert response.timezone == "Asia/Taipei"
