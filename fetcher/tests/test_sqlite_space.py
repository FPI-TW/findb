"""SQLite files give freed pages back to the disk in short, bounded steps (#754 PR G2)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from findb_fetcher.full_market_state import FullMarketState
from findb_fetcher.provider_work import WorkJournal, journal_path, prune_closed_journal
from findb_fetcher.sqlite_space import (
    INCREMENTAL,
    prefer_incremental_vacuum,
    release_free_pages,
)

PAGE = 4096
WORK = "019a0000-0000-7000-8000-000000000001"


def _filled(path: Path, *, incremental: bool, rows: int = 2000) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    if incremental:
        prefer_incremental_vacuum(db)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE t(x BLOB)")
    db.executemany("INSERT INTO t VALUES(?)", [(b"x" * PAGE,)] * rows)
    db.commit()
    db.execute("DELETE FROM t")
    db.commit()
    return db


def test_a_new_file_gets_incremental_vacuum_and_an_existing_one_keeps_its_mode(
    tmp_path: Path,
) -> None:
    new = _filled(tmp_path / "new.sqlite3", incremental=True)
    assert new.execute("PRAGMA auto_vacuum").fetchone()[0] == INCREMENTAL
    old = _filled(tmp_path / "old.sqlite3", incremental=False)
    prefer_incremental_vacuum(old)
    assert old.execute("PRAGMA auto_vacuum").fetchone()[0] == 0


def test_asking_an_existing_file_never_waits_for_its_writer(tmp_path: Path) -> None:
    path = tmp_path / "busy.sqlite3"
    _filled(path, incremental=False).close()
    writer = sqlite3.connect(path)
    writer.execute("BEGIN IMMEDIATE")
    try:
        reader = sqlite3.connect(path, timeout=0.05)
        prefer_incremental_vacuum(reader)  # would raise "database is locked" if it waited
        reader.close()
    finally:
        writer.rollback()
        writer.close()


def test_release_shrinks_the_file_and_keeps_the_wal_about_one_batch_long(tmp_path: Path) -> None:
    path = tmp_path / "shrink.sqlite3"
    db = _filled(path, incremental=True)
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = path.stat().st_size

    released = release_free_pages(db, batch_pages=256)

    assert released["released_bytes"] >= 2000 * PAGE
    assert released["unreleased_free_bytes"] == 0
    assert path.stat().st_size < before // 10
    assert Path(f"{path}-wal").stat().st_size <= 2 * 256 * PAGE


def test_release_stops_at_its_time_budget(tmp_path: Path) -> None:
    db = _filled(tmp_path / "budget.sqlite3", incremental=True)
    ticks = iter([0.0, 0.0, 1.0, 99.0])

    released = release_free_pages(db, batch_pages=64, budget_seconds=5, clock=lambda: next(ticks))

    # Two batches fit in the budget; the rest waits for the next retention pass.
    assert released["released_bytes"] == 2 * 64 * PAGE
    assert released["unreleased_free_bytes"] > 0


def test_a_file_without_incremental_vacuum_only_reports_its_free_space(tmp_path: Path) -> None:
    path = tmp_path / "legacy.sqlite3"
    db = _filled(path, incremental=False)
    size = path.stat().st_size

    released = release_free_pages(db)

    assert released["released_bytes"] == 0
    assert released["unreleased_free_bytes"] >= 2000 * PAGE
    assert path.stat().st_size == size


def test_release_refuses_an_open_transaction(tmp_path: Path) -> None:
    db = _filled(tmp_path / "open.sqlite3", incremental=True)
    db.execute("BEGIN IMMEDIATE")
    with pytest.raises(ValueError, match="outside a transaction"):
        release_free_pages(db)


def test_journal_retention_gives_a_new_journal_its_space_back(tmp_path: Path) -> None:
    path = journal_path(tmp_path, "finlab")
    with WorkJournal(path, WORK).connection() as db:
        db.execute(
            "INSERT INTO work_response VALUES(?,?,?,?)",
            (WORK, "official_snapshot:" + "a" * 64, b"x" * (4 << 20), "0" * 64),
        )

    class Source:
        def request(self, *args: Any) -> dict[str, Any]:
            return {
                "data": [
                    {
                        "work_id": WORK,
                        "stable_key": WORK,
                        "state": "completed",
                        "completed_at": "2026-11-12T00:00:00+00:00",
                    }
                ]
            }

    now = datetime(2026, 11, 20, tzinfo=timezone.utc).timestamp()
    removed = prune_closed_journal(Source(), "finlab", root=tmp_path, now=now)

    assert removed is not None and removed["released_bytes"] >= 4 << 20
    assert removed["file_bytes"] < 1 << 20 and path.stat().st_size < 1 << 20


def test_full_state_files_are_created_with_incremental_vacuum(tmp_path: Path) -> None:
    state = FullMarketState(tmp_path / "state.sqlite3")
    with state.connection() as db:
        assert db.execute("PRAGMA auto_vacuum").fetchone()[0] == INCREMENTAL
