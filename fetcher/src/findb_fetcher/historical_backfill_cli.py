"""Long-running Fetcher entrypoint for provider historical control work."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
from typing import cast

from findb_fetcher.config import FetcherConfig
from findb_fetcher.execution_metadata import (
    DEFAULT_LANE,
    historical_feeds,
    historical_provider_ids,
    provider_lanes,
)
from findb_fetcher.factset_historical import FactSetHistoricalRunner
from findb_fetcher.full_market_client import check_private_source
from findb_fetcher.historical_backfill import (
    HistoricalControlClient,
    HistoricalProviderRunner,
    run_once,
)
from findb_fetcher.historical_runtime import (
    FinLabHistoricalRunner,
    FmpHistoricalRunner,
    HkexHistoricalRunner,
    TpexHistoricalRunner,
    TwelveDataHistoricalRunner,
    TwseHistoricalRunner,
)
from findb_fetcher.scheduler_control import scheduler_stop_event
from findb_fetcher.source_recovery import SourceWaitStoppedError, retry_source
from findb_fetcher.taifex_historical import TaifexHistoricalRunner


def main(argv: list[str] | None = None) -> int:
    os.environ["FETCHER_CONSUMER_PROFILE"] = "historical"
    parser = argparse.ArgumentParser(
        description="Run one provider's historical backfill control worker."
    )
    parser.add_argument(
        "--provider",
        required=True,
        choices=historical_provider_ids(),
    )
    # One consumer per provider lane: a feed's historical dates run in its own lane (#731).
    parser.add_argument("--lane", default=DEFAULT_LANE)
    parser.add_argument("--run-forever", action="store_true")
    parser.add_argument(
        "--check", action="store_true", help="Validate configuration without claiming work"
    )
    args = parser.parse_args(argv)
    if args.lane not in provider_lanes(args.provider):
        parser.error(f"--lane {args.lane!r} is not a lane of provider {args.provider!r}")
    if args.check:
        check_private_source(FetcherConfig.from_env(), args.provider)
        historical_feeds(args.provider)
        return 0
    with scheduler_stop_event() as stopper:
        runner = cast(
            HistoricalProviderRunner,
            {
                "twelve_data": TwelveDataHistoricalRunner.from_env,
                "finlab": FinLabHistoricalRunner.from_env,
                "taifex": TaifexHistoricalRunner.from_env,
                "factset": FactSetHistoricalRunner.from_env,
                "hkex": HkexHistoricalRunner.from_env,
                "fmp": FmpHistoricalRunner.from_env,
                "twse": TwseHistoricalRunner.from_env,
                "tpex": TpexHistoricalRunner.from_env,
            }[args.provider](),
        )
        with HistoricalControlClient(
            FetcherConfig.from_env(), provider=args.provider, lane=args.lane
        ) as control:
            try:
                run_worker(control, runner, run_forever=args.run_forever, stop_event=stopper)
            except Exception as exc:
                # Container output is shipped and retained: name the failure class only.
                # A traceback would carry the message, which can quote a provider reply.
                failure = re.sub(r"[^A-Za-z0-9_]", "", type(exc).__name__)[:60]
                print(
                    json.dumps({"error": "historical_worker_failed", "failure": failure}),
                    file=sys.stderr,
                    flush=True,
                )
                return 2
            finally:
                close = getattr(runner, "close", None)
                if callable(close):
                    close()
    return 0


def run_worker(
    control: HistoricalControlClient,
    runner: HistoricalProviderRunner,
    *,
    run_forever: bool,
    stop_event: threading.Event,
) -> None:
    """Finish a leased date and its terminal report before honoring a stop.

    Do not interrupt raw persistence or delivery. An interrupted process still
    relies on the server's expiring lease and immutable delivery identity.
    """
    while not stop_event.is_set():
        _prune_checkpoint(runner)
        try:
            worked = retry_source(
                lambda: run_once(control, runner),
                stopped=stop_event,
                run_forever=run_forever,
            )
        except SourceWaitStoppedError:
            return
        if worked:
            continue
        if not run_forever:
            return
        stop_event.wait(15)


def _prune_checkpoint(runner: HistoricalProviderRunner) -> None:
    """Daily checkpoint retention of runners that keep one; never stops the worker."""
    prune = getattr(runner, "prune_completed", None)
    if prune is None:
        return
    try:
        removed = prune()
    except Exception as exc:
        # Housekeeping: name the failure class (and SQLite result code) only.
        removed = {"failed": re.sub(r"[^A-Za-z0-9_]", "", type(exc).__name__)[:60]}
        code = getattr(exc, "sqlite_errorname", None)
        if isinstance(code, str) and re.fullmatch(r"SQLITE_[A-Z_]{1,40}", code):
            removed["code"] = code
    if removed is not None:
        print(json.dumps({"historical_checkpoint_retention": removed}), flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
