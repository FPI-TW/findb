#!/usr/bin/env python3
"""Convert a Fetcher host's SQLite files to incremental vacuum, once (#754 PR G2c).

Files created before fetcher #795 never give freed pages back to the disk. This
rewrites each one with ``auto_vacuum=INCREMENTAL`` and ``VACUUM`` so that daily
retention can shrink it from then on. It runs only in a maintenance window: no
deployment in progress, no Fetcher container running and no process holding any
of the files. A dry run (the default) lists what it would do and why it would
refuse; ``--apply`` converts. Files are never deleted.

Standard library only: the deploy workflow runs it on the host from base64.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Iterable
from pathlib import Path

ENVIRONMENTS = ("staging", "production")
HEADER = b"SQLite format 3\x00"
INCREMENTAL = 2
# A file already converted is rewritten again only when this much of it is free.
ALREADY_FREE_BYTES = 1 << 20
# VACUUM writes a full copy to its temporary file, and in WAL mode the whole new
# file passes through the WAL as well: room for two copies plus a margin.
SPACE_MARGIN_BYTES = 1 << 30
CHILD_TIMEOUT_SECONDS = 1800
# Files SQLite creates beside a database while it is open or being rewritten.
SIDECARS = ("-wal", "-shm", "-journal")

# Runs as root: the consumers' directories sit under root-only parents that only the
# containers' bind mounts make reachable, so the files' owner cannot open them from
# the host. SQLite gives a WAL, shared-memory or rollback journal it creates as root
# to the database file's owner; ``own_sidecars`` checks that afterwards.
# isolation_level=None: VACUUM cannot run inside a transaction.
CHILD = r"""
import json, sqlite3, sys
path = sys.argv[1]
db = sqlite3.connect(path, timeout=5, isolation_level=None)
mode = db.execute("PRAGMA journal_mode").fetchone()[0].lower()
if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
    print(json.dumps({"error": "quick_check_before"}))
    sys.exit(3)
db.execute("PRAGMA auto_vacuum=INCREMENTAL")
db.execute("VACUUM")
if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
    print(json.dumps({"error": "quick_check_after"}))
    sys.exit(3)
if mode == "wal":
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
print(json.dumps({"auto_vacuum": db.execute("PRAGMA auto_vacuum").fetchone()[0], "journal_mode": mode}))
"""


def roots(environment: str, base: Path = Path("/var/lib")) -> list[Path]:
    """Where a Fetcher host keeps its SQLite files."""
    found = [base / "findb-account" / environment, base / "findb-full-market"]
    found += sorted(base.glob("findb-*-fetcher/historical"))
    return [path for path in found if path.is_dir() and not path.is_symlink()]


def discover(directories: Iterable[Path]) -> list[Path]:
    """SQLite database files under the roots; sidecars, caches and links are skipped."""
    files = []
    for directory in directories:
        for path in sorted(directory.rglob("*.sqlite3")):
            if "cache" in path.relative_to(directory).parts or path.is_symlink():
                continue
            if not stat.S_ISREG(path.lstat().st_mode):
                continue
            with path.open("rb") as handle:
                if handle.read(len(HEADER)) != HEADER:
                    continue
            files.append(path)
    return files


def describe(path: Path) -> dict[str, object]:
    """Size, free pages and vacuum mode, read without writing to the file."""
    import sqlite3

    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    try:
        page_size = int(db.execute("PRAGMA page_size").fetchone()[0])
        pages = int(db.execute("PRAGMA page_count").fetchone()[0])
        free = int(db.execute("PRAGMA freelist_count").fetchone()[0])
        mode = int(db.execute("PRAGMA auto_vacuum").fetchone()[0])
    finally:
        db.close()
    return {
        "path": str(path),
        "bytes": path.stat().st_size,
        "live_bytes": (pages - free) * page_size,
        "free_bytes": free * page_size,
        "auto_vacuum": mode,
        "convert": mode != INCREMENTAL or free * page_size >= ALREADY_FREE_BYTES,
    }


def open_holders(files: Iterable[Path], proc: Path = Path("/proc")) -> list[dict[str, object]]:
    """Processes holding any file or its WAL/shared memory, matched by device and inode.

    Container processes show their own mount paths, so names cannot be compared.
    """
    wanted = {}
    for path in files:
        for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
            try:
                info = candidate.stat()
            except FileNotFoundError:
                continue
            wanted[(info.st_dev, info.st_ino)] = str(candidate)
    holders = []
    own = os.getpid()
    for fd_dir in proc.glob("[0-9]*/fd"):
        pid = int(fd_dir.parent.name)
        if pid == own:
            continue
        try:
            descriptors = list(fd_dir.iterdir())
        except OSError:
            continue
        for descriptor in descriptors:
            try:
                info = descriptor.stat()
            except OSError:
                continue
            if (info.st_dev, info.st_ino) in wanted:
                holders.append({"pid": pid, "path": wanted[(info.st_dev, info.st_ino)]})
    return holders


def running_containers(
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> list[str]:
    result = run(
        ["docker", "ps", "--format", "{{.Names}}"],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return sorted(name for name in result.stdout.split() if name.startswith("findb-"))


def deployment_in_progress(base: Path = Path("/opt/fetcher/transactions")) -> bool:
    """Same rule as image maintenance: an unfinished deployment owns the host."""
    for path in base.glob("*/journal.json"):
        if json.loads(path.read_text())["phase"] not in ("committed", "aborted"):
            return True
    return False


def refusals(
    plan: list[dict[str, object]],
    *,
    containers: list[str],
    holders: list[dict[str, object]],
    free_bytes: int,
    deploying: bool,
) -> list[str]:
    reasons = []
    if deploying:
        reasons.append("deployment_in_progress")
    if containers:
        reasons.append("containers_running:" + ",".join(containers))
    if holders:
        reasons.append(f"files_open:{len(holders)}")
    largest = max((int(item["live_bytes"]) for item in plan if item["convert"]), default=0)
    if largest and free_bytes < 2 * largest + SPACE_MARGIN_BYTES:
        reasons.append(f"disk_space:{free_bytes}<{2 * largest + SPACE_MARGIN_BYTES}")
    return reasons


def own_sidecars(
    path: Path, uid: int, gid: int, *, chown: Callable[..., None] = os.chown
) -> list[str]:
    """Give the file's WAL, shared memory and rollback journal back to the file's owner."""
    fixed = []
    for suffix in SIDECARS:
        sidecar = Path(f"{path}{suffix}")
        try:
            info = sidecar.lstat()
        except FileNotFoundError:
            continue
        if (info.st_uid, info.st_gid) != (uid, gid):
            chown(sidecar, uid, gid, follow_symlinks=False)
            fixed.append(sidecar.name)
    return fixed


def convert(path: Path, *, chown: Callable[..., None] = os.chown) -> dict[str, object]:
    """VACUUM one file into incremental mode in place, with temp files beside it.

    VACUUM rewrites the file through its own inode, so the owner and mode the
    consumers need stay as they were; only the sidecars are checked.
    """
    info = path.stat()
    temp = path.parent / f".compact-{path.name}"
    temp.mkdir(mode=0o700)
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", CHILD, str(path)],
            capture_output=True,
            text=True,
            timeout=CHILD_TIMEOUT_SECONDS,
            env={"SQLITE_TMPDIR": str(temp), "PATH": "/usr/bin:/bin"},
        )
    finally:
        shutil.rmtree(temp, ignore_errors=True)
        fixed = own_sidecars(path, info.st_uid, info.st_gid, chown=chown)
    lines = result.stdout.strip().splitlines()
    outcome = json.loads(lines[-1]) if lines else {}
    if result.returncode != 0 or "error" in outcome:
        # The child's own message (an SQLite error, for one) says why; keep it short.
        detail = (
            outcome.get("error") or result.stderr.strip().splitlines()[-1:] or result.returncode
        )
        raise RuntimeError(f"conversion failed: {path} {detail}")
    after = path.stat()
    if (after.st_ino, after.st_uid, after.st_gid, after.st_mode) != (
        info.st_ino,
        info.st_uid,
        info.st_gid,
        info.st_mode,
    ):
        raise RuntimeError(f"conversion changed the file's inode, owner or mode: {path}")
    return {
        "path": str(path),
        "bytes_after": after.st_size,
        "sidecars_chowned": fixed,
        **outcome,
    }


def run(
    environment: str,
    *,
    apply: bool,
    base: Path = Path("/var/lib"),
    proc: Path = Path("/proc"),
    transactions: Path = Path("/opt/fetcher/transactions"),
    docker: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    emit: Callable[[str], None] = print,
) -> int:
    files = discover(roots(environment, base))
    plan = [describe(path) for path in files]
    for item in plan:
        emit(json.dumps({"file": item}, sort_keys=True))
    targets = [Path(str(item["path"])) for item in plan if item["convert"]]
    usage = shutil.disk_usage(base)
    reasons = refusals(
        plan,
        containers=running_containers(docker),
        holders=open_holders(files, proc),
        free_bytes=usage.free,
        deploying=deployment_in_progress(transactions),
    )
    summary = {
        "files": len(plan),
        "convert": len(targets),
        "bytes": sum(int(item["bytes"]) for item in plan),
        "free_bytes_in_files": sum(int(item["free_bytes"]) for item in plan),
        "disk_free_bytes": usage.free,
        "refusals": reasons,
    }
    emit(json.dumps({"summary": summary}, sort_keys=True))
    if not apply:
        emit("fetcher_state_compaction=dry_run" + (" blocked" if reasons else ""))
        return 0
    if reasons:
        emit("fetcher_state_compaction=refused")
        return 2
    released = 0
    for path in targets:
        before = path.stat().st_size
        result = convert(path)
        released += before - int(result["bytes_after"])
        emit(json.dumps({"converted": {**result, "bytes_before": before}}, sort_keys=True))
    emit(json.dumps({"released_bytes": released}))
    emit("fetcher_state_compaction=success")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--environment", required=True, choices=ENVIRONMENTS)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit("root required")
    base = Path("/opt/fetcher/transactions")
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(base / "lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        # A deployment holds this lock for its whole transaction.
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        raise SystemExit(run(args.environment, apply=args.apply))
    finally:
        os.close(fd)


if __name__ == "__main__":
    main()
