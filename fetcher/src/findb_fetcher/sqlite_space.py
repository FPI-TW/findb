"""Give the disk back the pages SQLite frees (#754 PR G2).

SQLite keeps a deleted row's pages for reuse, so a file never shrinks on its own.
With ``auto_vacuum=INCREMENTAL`` the freed pages can be returned a few at a time:
each batch is one short write transaction, so other consumers of the file only
wait as long as for any other write.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable

INCREMENTAL = 2
# 1024 pages of 4 KiB: about 4 MiB moved and truncated per write transaction.
RELEASE_BATCH_PAGES = 1024
# Returning pages runs inside the worker loop after retention: bound it per file.
RELEASE_SECONDS = 60.0


def prefer_incremental_vacuum(db: sqlite3.Connection) -> None:
    """Give a new, still empty file incremental vacuum, before choosing the WAL mode.

    The file takes the mode when its first page is written, and the WAL switch
    writes the header, so this must come first. Only an empty file is asked:
    setting the mode on an existing one waits for the write lock on every
    connection, and changes nothing until a one-time VACUUM converts it.
    """
    if int(db.execute("PRAGMA page_count").fetchone()[0]) == 0:
        db.execute("PRAGMA auto_vacuum=INCREMENTAL")


def release_free_pages(
    db: sqlite3.Connection,
    *,
    batch_pages: int = RELEASE_BATCH_PAGES,
    budget_seconds: float = RELEASE_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, int]:
    """Return free pages to the disk in short transactions, within a time budget.

    The connection must not hold an open transaction. A file without incremental
    vacuum is left as it is and reports what it could give back after conversion.
    """
    if db.in_transaction:
        raise ValueError("release free pages outside a transaction")
    page_size = int(db.execute("PRAGMA page_size").fetchone()[0])
    before = int(db.execute("PRAGMA page_count").fetchone()[0])
    if int(db.execute("PRAGMA auto_vacuum").fetchone()[0]) == INCREMENTAL:
        wal = str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        deadline = clock() + budget_seconds
        while int(db.execute("PRAGMA freelist_count").fetchone()[0]) and clock() < deadline:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(f"PRAGMA incremental_vacuum({int(batch_pages)})").fetchall()
            except BaseException:
                db.rollback()
                raise
            db.commit()
            if wal:
                # Moving pages writes them to the WAL; writing it back after each batch
                # lets the next batch reuse it, so the WAL stays about one batch long.
                # A passive checkpoint never waits for readers: a busy reader only
                # postpones the file shrinking to a later checkpoint.
                db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
    after = int(db.execute("PRAGMA page_count").fetchone()[0])
    return {
        "released_bytes": (before - after) * page_size,
        "unreleased_free_bytes": int(db.execute("PRAGMA freelist_count").fetchone()[0]) * page_size,
    }
