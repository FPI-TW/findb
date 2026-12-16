"""A provider the catalog no longer acquires daily keeps an idle daily consumer (#932).

Its container stays installed: it reports to the provider's control and settles the
daily and maintenance work still queued for it, which only this consumer may claim.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from findb_fetcher import full_market_cli

CONFIG = Path(__file__).resolve().parents[1] / "configs/bootstrap.local.v1.json"


@pytest.fixture
def no_daily_feed(monkeypatch):
    """Twelve Data as after the switch: listed, with no acquiring feed."""
    monkeypatch.setattr(
        full_market_cli,
        "_SCOPES",
        {k: v for k, v in full_market_cli._SCOPES.items() if k != "twelve_data"},
    )
    monkeypatch.setattr(
        full_market_cli,
        "_LANES",
        {k: v for k, v in full_market_cli._LANES.items() if k != "twelve_data"},
    )


def test_the_consumer_never_runs_a_round_and_keeps_draining_and_reporting():
    stopped = threading.Event()
    calls: list[str] = []

    class Stopped:
        def wait(self, seconds: float) -> None:
            if calls.count("drain") == 2:
                stopped.set()

        def is_set(self) -> bool:
            return stopped.is_set()

    runtime = SimpleNamespace(
        heartbeat=None,
        prune_closed_state=lambda: None,
        drain=lambda: calls.append("drain"),
        pause=lambda: calls.append("pause"),
        cycle=lambda: pytest.fail("no round without an acquiring feed"),
    )

    def poll(**report):
        calls.append("poll:" + report["observed_state"])
        return SimpleNamespace(desired_state="running")

    result = full_market_cli.run_worker(
        runtime,
        SimpleNamespace(poll=poll),
        lambda: pytest.fail("nothing to authorize"),
        stopped=Stopped(),
        run_forever=True,
        poll_seconds=1,
        acquires=False,
    )

    assert result == 0
    # The control still runs; the consumer reports stopped, as between rounds.
    assert calls == ["drain", "poll:stopped", "pause"] * 2


def test_the_cli_accepts_the_provider_in_its_default_lane(
    no_daily_feed, monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("APP_ENVIRONMENT", "local")
    monkeypatch.setenv("FETCHER_ACCOUNT_STATE_PATH", str(tmp_path / "account" / "governor.sqlite3"))
    arguments = ["--config", str(CONFIG), "--provider", "twelve_data"]

    assert full_market_cli.main([*arguments, "--check"]) == 0
    assert json.loads(capsys.readouterr().out)["provider"] == "twelve_data"
    checkpoint = tmp_path / "state-twelve_data.sqlite3"
    assert (
        full_market_cli.main([*arguments, "--state-path", str(checkpoint), "--initialize-state"])
        == 0
    )
    assert checkpoint.is_file()
    # It has no lane but the default one, and an unknown provider is still refused.
    with pytest.raises(SystemExit) as raised:
        full_market_cli.main([*arguments, "--lane", "intraday", "--check"])
    assert raised.value.code == 2
    with pytest.raises(SystemExit):
        full_market_cli.main(["--config", str(CONFIG), "--provider", "shioaji", "--check"])


def test_the_control_only_has_to_be_the_providers_own(no_daily_feed, monkeypatch, tmp_path):
    """Its control binds datasets no lane acquires; another provider's is still refused."""
    monkeypatch.setenv("APP_ENVIRONMENT", "local")
    monkeypatch.setenv("FETCHER_ACCOUNT_STATE_PATH", str(tmp_path / "account" / "governor.sqlite3"))
    monkeypatch.setenv("SOURCE_API_URL", "https://source.example")
    monkeypatch.setenv("SOURCE_CLIENT_KEY", "private")
    checkpoint = tmp_path / "state-twelve_data.sqlite3"
    arguments = [
        "--config",
        str(CONFIG),
        "--provider",
        "twelve_data",
        "--state-path",
        str(checkpoint),
    ]
    assert full_market_cli.main([*arguments, "--initialize-state"]) == 0
    observed = SimpleNamespace(
        provider="twelve_data", dataset_keys=["us_equity_eod"], desired_state="stopped"
    )

    class Control:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def poll(self, **report):
            return observed

    monkeypatch.setattr(full_market_cli, "SchedulerControlClient", Control)
    assert full_market_cli.main([*arguments, "--require-stopped"]) == 0
    observed.provider = "finlab"
    assert full_market_cli.main([*arguments, "--require-stopped"]) == 2
