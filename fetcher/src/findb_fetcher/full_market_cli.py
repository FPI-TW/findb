"""Environment-bound full-market entrypoint; every rollout remains manually stopped."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from findb_fetcher.account_governor import prune_ledger
from findb_fetcher.client import SourceAPIClient
from findb_fetcher.config import FetcherConfig, app_environment, require_provider_work_protocol
from findb_fetcher.contracts import ContractRegistry
from findb_fetcher.execution_metadata import (
    DEFAULT_LANE,
    acquisition_feeds,
    feed_lane,
    provider_ids,
)
from findb_fetcher.full_market_client import FullMarketSourceClient, check_private_source
from findb_fetcher.full_market_runtime import FullMarketRuntime
from findb_fetcher.full_market_state import FullMarketState, FullMarketStateError
from findb_fetcher.raw_storage import R2RawPayloadStore, RawStorageConfig
from findb_fetcher.scheduler_control import SchedulerControlClient, scheduler_stop_event
from findb_fetcher.source_recovery import (
    SourceWaitStoppedError,
    retry_source,
    transient_source_error,
)

_SCOPES: dict[str, set[str]] = {}
# Each provider's installed feeds by lane; the default lane is always present.
_LANES: dict[str, dict[str, set[str]]] = {}
for _feed in acquisition_feeds():
    _SCOPES.setdefault(_feed["provider"], set()).add(_feed["dataset_key"])
    _LANES.setdefault(_feed["provider"], {DEFAULT_LANE: set()}).setdefault(
        feed_lane(_feed), set()
    ).add(_feed["dataset_key"])


def default_state_path(provider: str, lane: str = DEFAULT_LANE) -> Path:
    """A provider lane's Full checkpoint; the default lane keeps the pre-lane file name."""
    suffix = "" if lane == DEFAULT_LANE else f"-{lane}"
    return Path("/var/lib/findb-full-market") / f"state-{provider}{suffix}.sqlite3"


def load_config(path: Path) -> dict[str, Any]:
    """Load process bootstrap only. No feed clocks, schedules or local overrides."""
    if path.stat().st_size > 65536:
        raise ValueError("bootstrap config exceeds bound")
    value = json.loads(path.read_bytes())
    if (
        set(value) != {"version", "deployment_target", "poll_seconds"}
        or type(value["version"]) is not int
        or value["version"] != 1
        or value["deployment_target"] not in {"local", "staging", "production"}
        or type(value["poll_seconds"]) is not int
        or not 1 <= value["poll_seconds"] <= 30
    ):
        raise ValueError("runtime requires environment-bound bootstrap without schedules")
    return value


# A health line is written every cycle next to timing and diagnostic lines that share
# the container's rotated log; its size must not grow with the plans it reports.
HEALTH_LINE_LIMIT_BYTES = 16 * 1024
# An unchanged report is repeated at this interval instead of every cycle.
HEALTH_LOG_INTERVAL_SECONDS = 600


def health_line(health: dict[str, Any], *, limit: int = HEALTH_LINE_LIMIT_BYTES) -> str:
    """One JSON log line within ``limit``; detail is dropped and marked before it is exceeded."""

    def encode(value: dict[str, Any]) -> str:
        return json.dumps(value, separators=(",", ":"))

    line = encode(health)
    if len(line.encode()) <= limit:
        return line
    plans = health.get("plans", [])
    reduced = {
        **health,
        "plans": [{k: v for k, v in plan.items() if k != "failures"} for plan in plans],
        "truncated": True,
    }
    line = encode(reduced)
    if len(line.encode()) <= limit:
        return line
    # Counts only: the checkpoint keeps every plan for ``--health`` and SQL.
    lists = ("plans", "unresolved", "date_prerequisites", "provider_outages")
    return encode(
        {
            **{key: value for key, value in health.items() if key not in lists},
            **{f"{key}_count": len(health.get(key, [])) for key in lists},
            "truncated": True,
        }
    )


def acquisition_gate(
    execution_profile: str, control: SchedulerControlClient, source: FullMarketSourceClient
) -> Callable[[], bool]:
    """Return the per-acquisition control and Source authorization check."""

    def can_acquire() -> bool:
        if os.getenv("FETCHER_CONSUMER_PROFILE") == "maintenance":
            return (
                source.request(
                    "GET",
                    "full-market/authorization?consumer=maintenance&execution_profile="
                    + execution_profile,
                ).get("acquisition_allowed")
                is True
            )
        current = control.poll(observed_state="running")
        authorization = source.request(
            "GET", "full-market/authorization?consumer=" + execution_profile
        )
        return (
            current.desired_state == "running" and authorization.get("acquisition_allowed") is True
        )

    return can_acquire


def run_worker(
    runtime: FullMarketRuntime,
    control: SchedulerControlClient,
    can_acquire: Callable[[], bool],
    *,
    stopped: threading.Event,
    run_forever: bool,
    poll_seconds: float,
    acquires: bool = True,
) -> int:
    """Drain, then run a round while the control runs.

    ``acquires`` is false for a provider the catalog no longer acquires daily (#932):
    it has no round to run, so its consumer only keeps the heartbeat and settles the
    work it still holds.
    """
    logged: dict[str, Any] = {"report": None, "at": 0.0}

    def log_health(health: dict[str, Any]) -> None:
        report = {key: value for key, value in health.items() if key != "observed_at"}
        now = time.monotonic()
        if report == logged["report"] and now - logged["at"] < HEALTH_LOG_INTERVAL_SECONDS:
            return
        logged.update(report=report, at=now)
        print(health_line(health), flush=True)

    def iteration() -> int:
        try:
            pruned = prune_ledger()
        except (sqlite3.Error, OSError, FullMarketStateError):
            # Retention is housekeeping; a failure must not stop acquisition.
            pruned = {"failed": 1}
        if pruned is not None:
            print(json.dumps({"account_ledger_retention": pruned}), flush=True)
        try:
            retired = runtime.prune_closed_state()
        except Exception as exc:
            # Housekeeping too: Source or SQLite trouble retries later without
            # stopping acquisition. Only bounded names are logged: the exception
            # class and, for SQLite, its result code such as SQLITE_BUSY.
            retired = {"failed": re.sub(r"[^A-Za-z0-9_]", "", type(exc).__name__)[:60]}
            code = getattr(exc, "sqlite_errorname", None)
            if isinstance(code, str) and re.fullmatch(r"SQLITE_[A-Z_]{1,40}", code):
                retired["code"] = code
        if retired is not None:
            print(json.dumps({"closed_work_retention": retired}), flush=True)
        # Retained work drains whatever the desired state, so the drain keeps the
        # stopped observation and only refreshes the heartbeat.
        runtime.heartbeat = lambda: control.poll(observed_state="stopped")
        try:
            runtime.drain()
        finally:
            runtime.heartbeat = None
        observed = control.poll(observed_state="stopped")
        if acquires and observed.desired_state == "running" and can_acquire():
            control.poll(observed_state="running", cycle_started_at=datetime.now(timezone.utc))
            # A long official download blocks the cycle; it keeps reporting through this.
            runtime.heartbeat = lambda: control.poll(observed_state="running")
            try:
                log_health(runtime.cycle())
                control.poll(
                    observed_state="stopped", cycle_completed_at=datetime.now(timezone.utc)
                )
            except SourceWaitStoppedError:
                raise
            except Exception as exc:
                if transient_source_error(exc):
                    raise
                control.poll(observed_state="stopped", last_error="full_market_cycle_blocked")
                log_health(
                    {
                        "provider": runtime.provider,
                        "status": "blocked",
                        **runtime.state.health(runtime.provider),
                    }
                )
                if not run_forever:
                    return 2
            finally:
                runtime.heartbeat = None
        else:
            runtime.pause()
        return 0

    while not stopped.is_set():
        result = retry_source(
            iteration,
            stopped=stopped,
            run_forever=run_forever,
            max_delay=poll_seconds,
            on_retry=runtime.pause,
        )
        if not run_forever:
            return result
        stopped.wait(poll_seconds)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config", type=Path, default=Path("/app/configs/bootstrap.production.v1.json")
    )
    # Every provider keeps its daily consumer: one without an acquiring feed idles.
    parser.add_argument("--provider", required=True, choices=sorted(provider_ids()))
    # Retained for command compatibility; full_market is the only daily profile.
    parser.add_argument("--execution-profile", default="full_market")
    # One consumer per provider lane; the default lane keeps every pre-lane name.
    parser.add_argument(
        "--lane",
        default=DEFAULT_LANE,
        choices=sorted({lane for lanes in _LANES.values() for lane in lanes}),
    )
    # Each provider lane owns its checkpoint (#691).
    parser.add_argument("--state-path", type=Path)
    parser.add_argument("--readiness-file", type=Path)
    modes = parser.add_mutually_exclusive_group()
    for mode in (
        "check",
        "require-stopped",
        "initialize-state",
        "run-forever",
        "once",
        "sync-universes",
        "health",
    ):
        modes.add_argument("--" + mode, action="store_true")
    args = parser.parse_args(argv)
    lanes = _LANES.get(args.provider, {DEFAULT_LANE: set()})
    if args.lane not in lanes:
        parser.error(f"--lane {args.lane!r} is not a lane of provider {args.provider!r}")
    if args.state_path is None:
        args.state_path = default_state_path(args.provider, args.lane)
    if args.execution_profile != "full_market":
        parser.error(
            f"--execution-profile {args.execution_profile!r} is retired; "
            "only 'full_market' is supported"
        )
    runtime = None
    source = None
    delivery = None
    try:
        require_provider_work_protocol()
        account_path = Path(
            os.getenv("FETCHER_ACCOUNT_STATE_PATH", "/var/lib/findb-account/governor.sqlite3")
        )
        if args.state_path.resolve() == account_path.resolve():
            raise ValueError("execution checkpoint must be separate from account governor")
        config = load_config(args.config)
        if config["deployment_target"] != app_environment("local"):
            raise ValueError("runtime environment identity mismatch")
        os.environ["FETCHER_CONSUMER_PROFILE"] = args.execution_profile
        os.environ["FETCHER_BOOTSTRAP_CONFIG"] = str(args.config)
        os.environ["FETCHER_ACCOUNT_READINESS_FILE"] = str(
            args.readiness_file
            or Path(
                os.getenv(
                    "FETCHER_ACCOUNT_READINESS_FILE",
                    f"/var/lib/findb-account/readiness/{args.provider}.json",
                )
            )
        )
        if args.check:
            if os.getenv("SOURCE_API_URL"):
                check_private_source(FetcherConfig.from_env(), args.provider)
            print(
                json.dumps(
                    {"status": "valid", "desired_state": "stopped", "provider": args.provider}
                )
            )
            return 0
        if args.require_stopped:
            # A control probe must never construct/migrate an empty replacement
            # for a lost checkpoint. Validate existing core schema read-only
            # before loading credentials or creating a Source client.
            if (
                not args.state_path.is_file()
                or args.state_path.is_symlink()
                or args.state_path.parent.is_symlink()
            ):
                raise ValueError("full-market checkpoint must already exist")
            with closing(
                sqlite3.connect(args.state_path.resolve().as_uri() + "?mode=ro", uri=True)
            ) as db:
                if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("checkpoint integrity failed")
                core_columns = {
                    "full_work": "key,provider,plan_id,member_key,status,attempts,lease_until,body,body_sha256,receipt,reason,next_at",
                    "full_plan": "plan_id,provider,dataset,trade_date,body,complete,late",
                    "full_quota": "account,window,requests,bytes,blocked_until",
                    "full_cursor": "provider,dataset,trade_date",
                }
                for table, columns in core_columns.items():
                    db.execute(f"SELECT {columns} FROM {table} LIMIT 0")
                identity_table = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='execution_identity'"
                ).fetchone()
                identity = (
                    db.execute("SELECT profile FROM execution_identity WHERE id=1").fetchone()
                    if identity_table
                    else None
                )
                # Every supported checkpoint (rollback floor fetcher-v0.1.71) is bound.
                if identity is None or identity[0] != args.execution_profile:
                    raise ValueError("checkpoint execution profile mismatch")
        else:
            state = FullMarketState(args.state_path)
            state.bind_profile(args.execution_profile)
        if args.initialize_state or args.health:
            if args.initialize_state:
                from findb_fetcher.provider_work import initialize_host_lock

                initialize_host_lock(args.provider, args.lane)
            from findb_fetcher.daily_runtime import window

            print(
                json.dumps(
                    {
                        **state.health(args.provider),
                        "daily_runtime_window": window(
                            None,
                            datetime.now(timezone.utc),
                        ),
                    },
                    separators=(",", ":"),
                )
            )
            return 0
        fetcher = FetcherConfig.from_env()
        scheduler_key = f"{args.execution_profile}_{args.provider}_v1"
        with (
            scheduler_stop_event() as stopped,
            SchedulerControlClient(fetcher, scheduler_key, lane=args.lane) as control,
        ):
            observed = retry_source(
                lambda: control.poll(observed_state="stopped"),
                stopped=stopped,
                run_forever=args.run_forever,
                max_delay=config["poll_seconds"],
            )
            # A Backend deployed ahead of or behind this image may bind more or fewer
            # datasets; the control must still be this provider's and share some
            # with this lane. All of a provider's lanes share its one control. A
            # provider without an acquiring feed has no dataset to share.
            if observed.provider != args.provider or (
                args.provider in _SCOPES and not set(observed.dataset_keys) & lanes[args.lane]
            ):
                raise ValueError("full-market control scope mismatch")
            if args.require_stopped:
                if observed.desired_state != "stopped":
                    # A fixed, bounded protocol is safe to surface from SSM stdout.
                    # Never print arbitrary Source responses or credential errors.
                    print(
                        "fetcher_deployment_blocked reason=scheduler_not_stopped "
                        f"execution_profile={args.execution_profile} provider={args.provider}",
                        flush=True,
                    )
                    print(
                        "Deployment blocked: stop this scheduler in Dashboard and wait for "
                        "desired/observed stopped before retrying.",
                        file=sys.stderr,
                    )
                    return 2
                print(json.dumps({"status": "stopped", "provider": args.provider}))
                return 0
            source = FullMarketSourceClient(fetcher, execution_profile=args.execution_profile)
            delivery = SourceAPIClient(fetcher, ContractRegistry(fetcher.contracts_dir))

            can_acquire = acquisition_gate(args.execution_profile, control, source)
            runtime = FullMarketRuntime(
                provider=args.provider,
                execution_profile=args.execution_profile,
                config=config,
                state=state,
                source=source,
                delivery=delivery,
                raw_store=R2RawPayloadStore(RawStorageConfig.from_env()),
                can_acquire=can_acquire,
                readiness_file=Path(os.environ["FETCHER_ACCOUNT_READINESS_FILE"]),
                lane=args.lane,
            )
            if args.sync_universes:
                os.environ["FETCHER_CONSUMER_PROFILE"] = "maintenance"
                # Publishing remains an Admin-only action.

                print(
                    json.dumps(
                        runtime.sync_queued_universes(),
                        separators=(",", ":"),
                    )
                )
                return 0
            return run_worker(
                runtime,
                control,
                can_acquire,
                stopped=stopped,
                run_forever=args.run_forever,
                poll_seconds=config["poll_seconds"],
                acquires=args.provider in _SCOPES,
            )
        return 0
    except SourceWaitStoppedError:
        return 0
    except Exception:
        print(
            "full-market startup or operation blocked; inspect baseline, authentication and durable state",
            file=sys.stderr,
        )
        return 2
    finally:
        if runtime is not None:
            runtime.close()
        if source is not None:
            source.close()
        if delivery is not None:
            delivery.close()


if __name__ == "__main__":
    raise SystemExit(main())
