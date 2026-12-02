#!/usr/bin/env python3
"""Wait for installed Fetcher runtimes to recover after a FinDB rollout."""

from __future__ import annotations

import argparse
import json
import re
import stat
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

# BEGIN GENERATED PROVIDER INVENTORY
PROVIDERS = ("factset", "finlab", "fmp", "hkex", "taifex", "tpex", "twelve_data", "twse")
CONSUMERS = (
    ("findb-full-market-factset", "factset", "full_market", "default", "factset"),
    ("findb-full-market-finlab", "finlab", "full_market", "default", "finlab"),
    ("findb-full-market-fmp", "fmp", "full_market", "default", "twelve_data"),
    ("findb-full-market-hkex", "hkex", "full_market", "default", "twelve_data"),
    ("findb-full-market-intraday-finlab", "finlab", "full_market", "intraday", "finlab"),
    ("findb-full-market-taifex", "taifex", "full_market", "default", "twelve_data"),
    ("findb-full-market-tpex", "tpex", "full_market", "default", "twelve_data"),
    ("findb-full-market-twelve-data", "twelve_data", "full_market", "default", "twelve_data"),
    ("findb-full-market-twse", "twse", "full_market", "default", "twelve_data"),
    ("findb-historical-factset", "factset", "historical", "default", "factset"),
    ("findb-historical-finlab", "finlab", "historical", "default", "finlab"),
    ("findb-historical-fmp", "fmp", "historical", "default", "twelve_data"),
    ("findb-historical-hkex", "hkex", "historical", "default", "twelve_data"),
    ("findb-historical-intraday-finlab", "finlab", "historical", "intraday", "finlab"),
    ("findb-historical-taifex", "taifex", "historical", "default", "twelve_data"),
    ("findb-historical-tpex", "tpex", "historical", "default", "twelve_data"),
    ("findb-historical-twelve-data", "twelve_data", "historical", "default", "twelve_data"),
    ("findb-historical-twse", "twse", "historical", "default", "twelve_data"),
)
EXPECTED_RUNTIMES = tuple(row[0] for row in CONSUMERS)
# END GENERATED PROVIDER INVENTORY

# Consumers of providers a newer bundle first installs, by provider: before that
# release a provider's are absent as a whole, after it they recover like every other.
NEWER_PROVIDERS = ("hkex", "fmp", "twse", "tpex")
# Likewise a provider lane's consumer a newer bundle first installs, by role
# (v8: FinLab intraday Full; v10: FinLab intraday historical).
NEWER_LANES = (("finlab", "full_market", "intraday"), ("finlab", "historical", "intraday"))
NEWER_RUNTIMES = {
    **{
        provider: frozenset(row[0] for row in CONSUMERS if row[1] == provider)
        for provider in NEWER_PROVIDERS
    },
    **{
        f"{provider}:{role}:{lane}": frozenset(
            row[0] for row in CONSUMERS if (row[1], row[2], row[3]) == (provider, role, lane)
        )
        for provider, role, lane in NEWER_LANES
    },
}


def _installed_runtimes(present: set[str]) -> tuple[str, ...]:
    """The consumers this host must recover: all, less newer providers not installed yet."""
    absent: set[str] = set()
    for group in NEWER_RUNTIMES.values():
        if present & group and not group <= present:
            raise ValueError("installed runtime inventory is incomplete")
        if not present & group:
            absent |= group
    return tuple(name for name in EXPECTED_RUNTIMES if name not in absent)


RuntimeSnapshot = tuple[tuple[str, str, str, int, str, bool], ...]


class RecoveryTimeoutError(RuntimeError):
    """The installed runtimes did not remain healthy for the required window."""


def committed_runtime(row, base=Path("/opt/fetcher")):
    labels = row["Config"].get("Labels") or {}
    transaction = labels.get("com.findb.deployment.transaction")
    if transaction is None:
        return labels.get("com.findb.fetcher.accepted") == "true"
    if not re.fullmatch(r"[0-9a-f]{64}-[0-9]+-[0-9]+", transaction):
        return False
    directory = base / "transactions" / transaction
    try:
        for path in (directory, directory / "journal.json", directory / "receipt.json"):
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
                return False
        journal = json.loads((directory / "journal.json").read_text())
        receipt = json.loads((directory / "receipt.json").read_text())
        return (
            journal["phase"] == "committed"
            and receipt["transaction_id"] == transaction
            and receipt["schema_version"] == 4
            and receipt["phase"] == "healthy"
            and receipt["state"] == "accepted"
            and any(
                item["id"] == row["Id"] and item["image"] == row["Config"]["Image"]
                for item in journal["healthy"]
            )
        )
    except (OSError, ValueError, KeyError):
        return False


def _parse_runtime_rows(rows: object) -> RuntimeSnapshot:
    if not isinstance(rows, list):
        raise ValueError("runtime inventory is incomplete")
    by_name: dict[str, dict] = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("Name"), str):
            raise ValueError("runtime inventory row is invalid")
        name = row["Name"].removeprefix("/")
        if name in by_name:
            raise ValueError("runtime inventory contains duplicate names")
        by_name[name] = row
    expected = _installed_runtimes(set(by_name))
    if len(rows) != len(expected):
        raise ValueError("runtime inventory is incomplete")
    if set(by_name) != set(expected):
        raise ValueError("runtime inventory identity differs")

    snapshot = []
    for name in expected:
        row = by_name[name]
        config, state = row.get("Config"), row.get("State")
        if not isinstance(config, dict) or not isinstance(state, dict):
            raise ValueError("runtime state is invalid")
        labels = config.get("Labels") or {}
        if not isinstance(labels, dict):
            raise ValueError("runtime labels are invalid")
        container_id = row.get("Id")
        image = config.get("Image")
        restart_count = row.get("RestartCount")
        started_at = state.get("StartedAt")
        if (
            not isinstance(container_id, str)
            or not container_id
            or not isinstance(image, str)
            or not image
            or type(restart_count) is not int
            or restart_count < 0
            or not isinstance(started_at, str)
            or not started_at
        ):
            raise ValueError("runtime recovery identity is invalid")
        healthy = (
            committed_runtime(row)
            and state.get("Running") is True
            and state.get("Status") == "running"
            and state.get("ExitCode") == 0
            and state.get("OOMKilled") is False
            and state.get("Error") == ""
        )
        if state.get("OOMKilled") is not False or state.get("Error") != "":
            raise ValueError("runtime failed with OOM or Docker error")
        if state.get("Status") not in ("running", "restarting") or not committed_runtime(row):
            raise ValueError("runtime not eligible for recovery")
        snapshot.append((name, container_id, image, restart_count, started_at, healthy))
    return tuple(snapshot)


def read_runtime_snapshot() -> RuntimeSnapshot:
    inventory = subprocess.run(
        ["docker", "container", "ls", "--all", "--format", "{{.Names}}"],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    ).stdout.splitlines()
    present = set(inventory) & set(EXPECTED_RUNTIMES)
    if not present:
        current = Path("/opt/fetcher/current")
        if current.exists() or current.is_symlink():
            raise ValueError("installed runtime inventory is missing")
        return ()
    expected = _installed_runtimes(present)
    if present != set(expected):
        raise ValueError("installed runtime inventory is incomplete")
    result = subprocess.run(
        ["docker", "inspect", *expected],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    return _parse_runtime_rows(json.loads(result.stdout))


def wait_until_recovered(
    snapshot_reader: Callable[[], RuntimeSnapshot] = read_runtime_snapshot,
    *,
    stable_seconds: float,
    timeout_seconds: float,
    poll_seconds: float,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> RuntimeSnapshot:
    if (
        stable_seconds < 0
        or timeout_seconds < stable_seconds
        or poll_seconds <= 0
        or (stable_seconds > 0 and poll_seconds > stable_seconds)
    ):
        raise ValueError("runtime recovery timing is invalid")
    deadline = monotonic() + timeout_seconds
    baseline: RuntimeSnapshot | None = None
    stable_since: float | None = None
    while True:
        try:
            snapshot = snapshot_reader()
        except (OSError, ValueError, json.JSONDecodeError, subprocess.SubprocessError):
            if stable_seconds == 0:
                raise
            snapshot = None
        now = monotonic()
        if snapshot == ():
            return snapshot
        if snapshot is not None and all(row[-1] for row in snapshot):
            if stable_seconds == 0:
                return snapshot
            if snapshot != baseline:
                baseline = snapshot
                stable_since = now
            elif stable_since is not None and now - stable_since >= stable_seconds:
                return snapshot
        else:
            baseline = None
            stable_since = None
        remaining = deadline - now
        if remaining <= 0:
            raise RecoveryTimeoutError("runtime_not_recovered_after_findb_rollout")
        sleep(min(poll_seconds, remaining))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stable-seconds", type=float, default=60)
    parser.add_argument("--timeout-seconds", type=float, default=180)
    parser.add_argument("--poll-seconds", type=float, default=5)
    args = parser.parse_args()
    try:
        snapshot = wait_until_recovered(
            stable_seconds=args.stable_seconds,
            timeout_seconds=args.timeout_seconds,
            poll_seconds=args.poll_seconds,
        )
    except (RecoveryTimeoutError, ValueError):
        print(
            "fetcher_aws_deploy=failed reason=runtime_not_recovered_after_findb_rollout",
            flush=True,
        )
        return 1
    # The consumers actually recovered: a host awaiting a newer provider has fewer.
    runtime_count = len(snapshot)
    stable_seconds = args.stable_seconds
    if not snapshot:
        runtime_count = 0
        stable_seconds = 0
    print(
        f"fetcher_runtime_recovery=ready runtimes={runtime_count} stable_seconds={stable_seconds:g}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
