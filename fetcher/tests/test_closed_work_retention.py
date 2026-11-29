"""Local journal and checkpoint rows retire only after Source closed the work a week ago."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from findb_fetcher import full_market_cli, provider_work
from findb_fetcher.full_market_state import FullMarketState
from findb_fetcher.provider_work import WorkJournal, journal_path, prune_closed_journal

NOW = datetime(2026, 11, 20, tzinfo=timezone.utc).timestamp()
OLD = "2026-11-12T00:00:00+00:00"
RECENT = "2026-11-18T00:00:00+00:00"
OLD_WORK = "019a0000-0000-7000-8000-000000000001"
UNRECEIPTED = "019a0000-0000-7000-8000-000000000002"
RECENT_WORK = "019a0000-0000-7000-8000-000000000003"
OPEN_WORK = "019a0000-0000-7000-8000-000000000004"
# A closed work that only ever journaled responses (no manifest, delivery or job).
RESPONSE_ONLY = "019a0000-0000-7000-8000-000000000005"
SNAPSHOT = "official_snapshot:" + "a" * 64


class _Source:
    def __init__(self, closed: dict[str, str]) -> None:
        self.closed = closed
        self.calls: list[dict[str, Any]] = []

    def request(self, method: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
        assert (method, path) == ("POST", "provider-work/closed")
        assert 1 <= len(body["work_ids"]) + len(body["stable_keys"]) <= 500
        self.calls.append(body)
        return {
            "data": [
                {"work_id": key, "stable_key": key, "state": "completed", "completed_at": at}
                for key, at in self.closed.items()
                if key in body["work_ids"] or key in body["stable_keys"]
            ]
        }


def _journal(tmp_path: Path, provider: str = "finlab") -> Path:
    path = journal_path(tmp_path, provider)
    for key in (OLD_WORK, UNRECEIPTED, RECENT_WORK, OPEN_WORK):
        journal = WorkJournal(path, key)
        journal.freeze({"members": [{"key": "m"}]})
        with journal.connection() as db:
            db.execute(
                "INSERT INTO work_delivery VALUES(?,?,?,?,?,?)",
                (key, "m", b"{}", "0" * 64, None if key == UNRECEIPTED else "run", None),
            )
            db.execute("INSERT INTO work_budget VALUES(?,?,?)", (key, "op", 1))
            db.execute("INSERT INTO work_response VALUES(?,?,?,?)", (key, "r", b"{}", "0" * 64))
            db.execute(
                "INSERT INTO work_response VALUES(?,?,?,?)", (key, SNAPSHOT, b"x" * 4096, "0" * 64)
            )
    with WorkJournal(path, RESPONSE_ONLY).connection() as db:
        db.execute(
            "INSERT INTO work_response VALUES(?,?,?,?)",
            (RESPONSE_ONLY, SNAPSHOT, b"x" * 4096, "0" * 64),
        )
    return path


def _responses(path: Path) -> set[tuple[str, str]]:
    with sqlite3.connect(path) as db:
        return {
            (row[0], row[1].split(":")[0])
            for row in db.execute("SELECT work_key,response_key FROM work_response")
        }


def _keys(path: Path, table: str) -> set[str]:
    with sqlite3.connect(path) as db:
        return {row[0] for row in db.execute(f"SELECT work_key FROM {table}")}


@pytest.mark.parametrize(
    ("provider", "responses_retired"),
    # Each HKEX report body is the gzip it persisted to Raw R2.
    # FMP, TWSE and TPEx journal each index response they persisted unchanged.
    [
        ("twelve_data", True),
        ("hkex", True),
        ("fmp", True),
        ("twse", True),
        ("tpex", True),
        ("finlab", False),
    ],
)
def test_journal_retires_only_week_old_closed_and_receipted_works(
    tmp_path: Path, provider: str, responses_retired: bool
) -> None:
    path = _journal(tmp_path, provider)
    source = _Source({OLD_WORK: OLD, UNRECEIPTED: OLD, RECENT_WORK: RECENT, RESPONSE_ONLY: OLD})

    removed = prune_closed_journal(source, provider, root=tmp_path, now=NOW)

    assert removed is not None
    assert {key: removed[key] for key in ("works", "unreceipted")} == {
        "works": 2,
        "unreceipted": 1,
    }
    kept = {UNRECEIPTED, RECENT_WORK, OPEN_WORK}
    assert _keys(path, "work_delivery") == kept
    assert _keys(path, "work_budget") == kept
    assert _keys(path, "work_manifest") == (kept if responses_retired else kept | {OLD_WORK})
    # Official snapshots have an R2 copy whoever owns the work, so they always go;
    # the provider's other responses go only where every body is R2-backed.
    untouched = {(key, name) for key in kept for name in ("r", "official_snapshot")}
    assert _responses(path) == (untouched if responses_retired else untouched | {(OLD_WORK, "r")})
    assert removed["responses"] == (3 if responses_retired else 2)
    assert removed["file_bytes"] > 0 and 0 <= removed["free_bytes"] < removed["file_bytes"]
    # Once a day per provider: the next pass neither asks Source nor deletes.
    assert prune_closed_journal(source, provider, root=tmp_path, now=NOW + 60) is None
    assert len(source.calls) == 1
    _journal(tmp_path, "taifex")
    assert prune_closed_journal(source, "taifex", root=tmp_path, now=NOW + 60) is not None


def test_failed_journal_pass_keeps_its_progress_and_retries_within_the_hour(
    tmp_path: Path,
) -> None:
    path = _journal(tmp_path)
    source = _Source({OLD_WORK: OLD, RESPONSE_ONLY: OLD})
    with sqlite3.connect(path) as db:
        # The second closed work cannot be retired on the first pass.
        db.execute(
            "CREATE TRIGGER stuck BEFORE DELETE ON work_response "
            f"WHEN old.work_key='{RESPONSE_ONLY}' BEGIN SELECT RAISE(ABORT,'stuck'); END"
        )

    with pytest.raises(sqlite3.Error):
        prune_closed_journal(source, "finlab", root=tmp_path, now=NOW)

    # The first work stays retired, and the day's claim is released to an hour.
    assert OLD_WORK not in _keys(path, "work_delivery")
    assert (RESPONSE_ONLY, "official_snapshot") in _responses(path)
    assert prune_closed_journal(source, "finlab", root=tmp_path, now=NOW + 3599) is None
    with sqlite3.connect(path) as db:
        db.execute("DROP TRIGGER stuck")
    removed = prune_closed_journal(source, "finlab", root=tmp_path, now=NOW + 3600)
    assert removed is not None and removed["responses"] == 1
    assert (RESPONSE_ONLY, "official_snapshot") not in _responses(path)
    # A completed pass holds the claim for the whole day again.
    assert prune_closed_journal(source, "finlab", root=tmp_path, now=NOW + 7200) is None


def test_source_failure_after_the_claim_is_also_retried_within_the_hour(tmp_path: Path) -> None:
    _journal(tmp_path)

    class Unavailable:
        def request(self, *args: Any) -> dict[str, Any]:
            raise RuntimeError("Source unavailable")

    with pytest.raises(RuntimeError):
        prune_closed_journal(Unavailable(), "finlab", root=tmp_path, now=NOW)
    source = _Source({OLD_WORK: OLD})
    assert prune_closed_journal(source, "finlab", root=tmp_path, now=NOW + 60) is None
    assert prune_closed_journal(source, "finlab", root=tmp_path, now=NOW + 3600) is not None


def test_retiring_snapshots_does_not_rewrite_the_pages_it_frees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = journal_path(tmp_path, "finlab")
    body = b"x" * (8 << 20)
    with WorkJournal(path, OLD_WORK).connection() as db:
        db.execute(
            "INSERT INTO work_response VALUES(?,?,?,?)", (OLD_WORK, SNAPSHOT, body, "0" * 64)
        )
    connect = sqlite3.connect

    def image_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        # The image's SQLite is built to zero freed pages unless a connection opts out.
        db = connect(*args, **kwargs)
        db.execute("PRAGMA secure_delete=ON")
        return db

    monkeypatch.setattr(sqlite3, "connect", image_connect)
    # Only the delete is measured here; giving pages back is bounded in test_sqlite_space.
    monkeypatch.setattr(
        provider_work,
        "release_free_pages",
        lambda db: {"released_bytes": 0, "unreleased_free_bytes": 0},
    )
    # An open connection keeps the WAL file, which records every page the pass wrote.
    holder = connect(path)
    try:
        holder.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        removed = prune_closed_journal(_Source({OLD_WORK: OLD}), "finlab", root=tmp_path, now=NOW)
        assert removed is not None and removed["responses"] == 1
        assert removed["free_bytes"] >= len(body)
        # Zeroing the snapshot would write all of it again, and inside the statement
        # the same pages go to /tmp, which holds 16 MiB on a consumer.
        assert Path(f"{path}-wal").stat().st_size < len(body) // 8
    finally:
        holder.close()


def test_missing_journal_is_never_created(tmp_path: Path) -> None:
    assert prune_closed_journal(_Source({}), "finlab", root=tmp_path, now=NOW) is None
    assert not journal_path(tmp_path, "finlab").exists()
    assert not journal_path(tmp_path).exists()


def _plan(state: FullMarketState, day: str, *, prepared: bool) -> str:
    plan_id = f"plan:{day}"
    state.record_plan(
        {
            "plan_id": plan_id,
            "dataset_key": "tw_equity_eod",
            "trade_date": day,
            "parts": [{"work_item_id": "part-" + day, "member_keys": ["2330", "2317"]}],
        },
        "finlab",
    )
    key = f"part-{day}:2330"
    if prepared:
        state.prepare(key, b"[]")
    else:
        state.finish(key, status="complete", receipt="run")
        state.save_sequence_receipt(key, "idem", "run")
        state.record_diagnostic(key, provider="finlab", category="member:non_finite")
    with state.connection() as db:
        db.execute("INSERT INTO full_no_data_round VALUES(?,?,?)", (plan_id, 2, NOW))
    return plan_id


def test_checkpoint_retires_closed_plans_but_keeps_undelivered_bodies(tmp_path: Path) -> None:
    state = FullMarketState(tmp_path / "state.sqlite3", clock=lambda: NOW)
    closed = _plan(state, "2026-11-02", prepared=False)
    undelivered = _plan(state, "2026-11-03", prepared=True)
    recent = _plan(state, "2026-11-17", prepared=False)
    source = _Source(
        {
            "daily:full_market:tw_equity_eod:2026-11-02": OLD,
            "daily:full_market:tw_equity_eod:2026-11-03": OLD,
            "daily:full_market:tw_equity_eod:2026-11-17": RECENT,
        }
    )
    from findb_fetcher.provider_work import closed_work_times

    removed = state.prune_closed_plans(
        "finlab", lambda keys: closed_work_times(source, stable_keys=keys)
    )

    assert removed is not None
    assert {key: removed[key] for key in ("plans", "undelivered")} == {"plans": 1, "undelivered": 1}
    assert removed["released_bytes"] >= 0
    with state.connection() as db:
        plans = {row[0] for row in db.execute("SELECT plan_id FROM full_plan")}
        work = {row[0] for row in db.execute("SELECT DISTINCT plan_id FROM full_work")}
        receipts = {row[0] for row in db.execute("SELECT key FROM full_work_receipt")}
        diagnostics = {row[0] for row in db.execute("SELECT key FROM full_work_diagnostic")}
        rounds = {row[0] for row in db.execute("SELECT plan_id FROM full_no_data_round")}
    assert plans == work == rounds == {undelivered, recent}
    assert receipts == diagnostics == {"part-2026-11-17:2330"}
    assert state.prune_closed_plans("finlab", lambda keys: pytest.fail("throttled")) is None
    assert closed not in plans


def test_retention_failure_does_not_stop_the_worker(monkeypatch, capsys) -> None:
    events = []

    def failing():
        raise RuntimeError("Source unavailable")

    monkeypatch.setattr(full_market_cli, "prune_ledger", lambda: None)
    runtime = SimpleNamespace(
        prune_closed_state=failing,
        drain=lambda: events.append("drain"),
        pause=lambda: events.append("pause"),
    )
    control = SimpleNamespace(poll=lambda **_: SimpleNamespace(desired_state="stopped"))
    assert (
        full_market_cli.run_worker(
            runtime,
            control,
            lambda: True,
            stopped=threading.Event(),
            run_forever=False,
            poll_seconds=1,
        )
        == 0
    )
    assert events == ["drain", "pause"]
    out = capsys.readouterr().out
    assert '"closed_work_retention": {"failed": "RuntimeError"}' in out
    assert "Source unavailable" not in out


def test_sqlite_retention_failure_logs_its_result_code_only(monkeypatch, capsys, tmp_path) -> None:
    path = tmp_path / "busy.sqlite3"
    holder = sqlite3.connect(path)
    holder.execute("CREATE TABLE t(x)")
    holder.execute("BEGIN IMMEDIATE")

    def locked():
        waiter = sqlite3.connect(path, timeout=0)
        try:
            waiter.execute("BEGIN IMMEDIATE")
        finally:
            waiter.close()

    monkeypatch.setattr(full_market_cli, "prune_ledger", lambda: None)
    runtime = SimpleNamespace(prune_closed_state=locked, drain=lambda: None, pause=lambda: None)
    control = SimpleNamespace(poll=lambda **_: SimpleNamespace(desired_state="stopped"))
    try:
        full_market_cli.run_worker(
            runtime,
            control,
            lambda: True,
            stopped=threading.Event(),
            run_forever=False,
            poll_seconds=1,
        )
    finally:
        holder.close()
    out = capsys.readouterr().out
    assert '"closed_work_retention": {"failed": "OperationalError", "code": "SQLITE_BUSY"}' in out
    assert "locked" not in out


def test_journal_writers_wait_as_long_as_the_checkpoint_state(tmp_path: Path) -> None:
    # Every consumer on the host writes the journal; a 5 second default once timed
    # out a FinLab round while another provider's retention held the write lock.
    with WorkJournal(journal_path(tmp_path, "finlab"), OLD_WORK).connection() as db:
        journal_wait = db.execute("PRAGMA busy_timeout").fetchone()[0]
    with FullMarketState(tmp_path / "state.sqlite3").connection() as db:
        state_wait = db.execute("PRAGMA busy_timeout").fetchone()[0]
    assert journal_wait == state_wait == 30000


def _traced(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """Record each statement retention runs, and whether it ran inside a transaction."""
    import findb_fetcher.provider_work as provider_work

    statements: list[tuple[str, bool]] = []
    connect = sqlite3.connect

    def traced_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)
        db.set_trace_callback(lambda sql: statements.append((sql, db.in_transaction)))
        return db

    monkeypatch.setattr(provider_work.sqlite3, "connect", traced_connect)
    return statements


def test_retention_scans_every_provider_outside_the_write_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _journal(tmp_path, "fmp")
    statements = _traced(monkeypatch)

    assert prune_closed_journal(_Source({OLD_WORK: OLD}), "fmp", root=tmp_path, now=NOW)

    (scan,) = [held for sql, held in statements if "UNION SELECT work_key" in sql]
    assert not scan


def test_retention_deletes_a_large_work_in_short_transactions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import findb_fetcher.provider_work as provider_work

    path = _journal(tmp_path, "twelve_data")
    with sqlite3.connect(path) as db:
        db.executemany(
            "INSERT INTO work_response VALUES(?,?,?,?)",
            [(OLD_WORK, f"quote:{index}", b"{}", "0" * 64) for index in range(5)],
        )
    monkeypatch.setattr(provider_work, "CLOSED_WORK_PRUNE_DELETE_BATCH", 2)
    statements = _traced(monkeypatch)

    removed = prune_closed_journal(_Source({OLD_WORK: OLD}), "twelve_data", root=tmp_path, now=NOW)

    assert removed is not None and removed["works"] == 1
    # The work's seven responses go in four transactions of at most two rows.
    assert removed["responses"] == 7
    deletes = [sql for sql, _ in statements if sql.startswith("DELETE FROM work_response ")]
    assert len(deletes) == 4
    assert OLD_WORK not in _keys(path, "work_response") | _keys(path, "work_manifest")


def test_work_stopped_partway_keeps_its_manifest_for_the_next_pass(tmp_path: Path) -> None:
    path = _journal(tmp_path, "twelve_data")
    source = _Source({OLD_WORK: OLD})
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TRIGGER stuck BEFORE DELETE ON work_manifest "
            f"WHEN old.work_key='{OLD_WORK}' BEGIN SELECT RAISE(ABORT,'stuck'); END"
        )

    with pytest.raises(sqlite3.Error):
        prune_closed_journal(source, "twelve_data", root=tmp_path, now=NOW)

    # Its replay rows and responses are gone; the manifest still names the work.
    assert OLD_WORK not in _keys(path, "work_delivery") | _keys(path, "work_response")
    assert OLD_WORK in _keys(path, "work_manifest")
    with sqlite3.connect(path) as db:
        db.execute("DROP TRIGGER stuck")
    removed = prune_closed_journal(source, "twelve_data", root=tmp_path, now=NOW + 3600)
    assert removed is not None and removed["works"] == 1
    assert OLD_WORK not in _keys(path, "work_manifest")


class _Archive:
    """Raw R2 stand-in that keeps each object by its key."""

    def __init__(self, *, max_object_bytes: int = 8 * 1024 * 1024, fail: bool = False) -> None:
        self.max_object_bytes = max_object_bytes
        self.fail = fail
        self.objects: list[dict[str, Any]] = []

    def persist(self, raw_bytes: bytes, **kwargs: Any) -> Any:
        if self.fail:
            from findb_fetcher.raw_storage import RawStorageUploadError

            raise RawStorageUploadError("raw provider payload upload failed", retryable=True)
        assert len(raw_bytes) <= self.max_object_bytes
        self.objects.append({"body": raw_bytes, **kwargs})
        return SimpleNamespace(sha256=hashlib.sha256(raw_bytes).hexdigest())

    def records(self) -> list[dict[str, Any]]:
        return [
            json.loads(line)
            for item in self.objects
            for line in gzip.decompress(item["body"]).splitlines()
        ]


def _observe(path: Path, key: str) -> None:
    with WorkJournal(path, key).connection() as db:
        db.execute(
            "INSERT INTO work_response_observation VALUES(?,?,?,?,?,?)",
            (key, "r", 1.5, "native", b"rejected", "1" * 64),
        )


@pytest.mark.parametrize("provider", ["finlab", "factset", "taifex"])
def test_a_provider_without_r2_copies_archives_closed_works_before_deleting_them(
    tmp_path: Path, provider: str
) -> None:
    path = _journal(tmp_path, provider)
    _observe(path, OLD_WORK)
    archive = _Archive()
    source = _Source({OLD_WORK: OLD, UNRECEIPTED: OLD, RECENT_WORK: RECENT, RESPONSE_ONLY: OLD})

    removed = prune_closed_journal(source, provider, root=tmp_path, now=NOW, archive=archive)

    assert removed is not None
    # One object per closed work; the response-only work held nothing but a snapshot.
    assert removed["archived"] == 1 and removed["archive_oversized"] == 0
    [stored] = archive.objects
    assert stored["provider"] == provider and stored["source_symbol"] == OLD_WORK
    assert (stored["dataset_key"], stored["payload_format"]) == (
        "provider_work_journal",
        "jsonl_gzip",
    )
    header, *rows = archive.records()
    assert header == {
        "format": "findb_provider_work_journal",
        "version": 1,
        "provider": provider,
        "work_key": OLD_WORK,
        "part": 1,
        "parts": 1,
    }
    by_table = {row["table"]: row for row in rows}
    assert set(by_table) == {"work_response", "work_response_observation", "work_manifest"}
    # The official snapshot already has its own R2 copy, so it is not archived again.
    assert [row["response_key"] for row in rows if row["table"] == "work_response"] == ["r"]
    observation = by_table["work_response_observation"]
    assert (observation["origin"], observation["observed_at"]) == ("native", 1.5)
    assert base64.b64decode(observation["body"]) == b"rejected"
    assert json.loads(base64.b64decode(by_table["work_manifest"]["body"])) == {
        "members": [{"key": "m"}]
    }
    # Then every row of the archived work goes, as for an R2-backed provider.
    kept = {UNRECEIPTED, RECENT_WORK, OPEN_WORK}
    assert _keys(path, "work_manifest") == kept
    assert _keys(path, "work_response_observation") == set()
    assert {key for key, _ in _responses(path)} == kept
    assert removed["responses"] == 3


def test_archive_bytes_are_deterministic(tmp_path: Path) -> None:
    first, second = _Archive(), _Archive()
    for root, archive in ((tmp_path / "a", first), (tmp_path / "b", second)):
        root.mkdir()
        _journal(root)
        prune_closed_journal(
            _Source({OLD_WORK: OLD}), "finlab", root=root, now=NOW, archive=archive
        )
    assert [item["body"] for item in first.objects] == [item["body"] for item in second.objects]


def test_a_failed_upload_keeps_the_whole_work_and_retries_within_the_hour(tmp_path: Path) -> None:
    from findb_fetcher.raw_storage import RawStorageUploadError

    path = _journal(tmp_path)
    source = _Source({OLD_WORK: OLD})

    with pytest.raises(RawStorageUploadError):
        prune_closed_journal(source, "finlab", root=tmp_path, now=NOW, archive=_Archive(fail=True))

    assert OLD_WORK in _keys(path, "work_delivery")
    assert OLD_WORK in _keys(path, "work_manifest")
    assert (OLD_WORK, "r") in _responses(path)
    archive = _Archive()
    assert prune_closed_journal(source, "finlab", root=tmp_path, now=NOW + 3600, archive=archive)
    assert len(archive.objects) == 1 and OLD_WORK not in _keys(path, "work_manifest")


def test_a_large_work_is_archived_in_parts(tmp_path: Path) -> None:
    path = journal_path(tmp_path, "factset")
    with WorkJournal(path, OLD_WORK).connection() as db:
        for index in range(6):
            db.execute(
                "INSERT INTO work_response VALUES(?,?,?,?)",
                (OLD_WORK, f"factset-eod:{index}", os.urandom(2048), "0" * 64),
            )
    archive = _Archive(max_object_bytes=8 * 1024)

    removed = prune_closed_journal(
        _Source({OLD_WORK: OLD}), "factset", root=tmp_path, now=NOW, archive=archive
    )

    assert removed is not None and removed["archived"] == len(archive.objects) > 1
    headers = [row for row in archive.records() if "format" in row]
    assert [(row["part"], row["parts"]) for row in headers] == [
        (index, len(headers)) for index in range(1, len(headers) + 1)
    ]
    assert sum(row.get("table") == "work_response" for row in archive.records()) == 6
    assert _responses(path) == set()


def test_a_row_over_the_object_limit_keeps_its_responses(tmp_path: Path) -> None:
    path = journal_path(tmp_path, "finlab")
    with WorkJournal(path, OLD_WORK).connection() as db:
        db.execute(
            "INSERT INTO work_response VALUES(?,?,?,?)",
            (OLD_WORK, "finlab_dataset:big", os.urandom(16 * 1024), "0" * 64),
        )
        db.execute("INSERT INTO work_budget VALUES(?,?,?)", (OLD_WORK, "op", 1))
    archive = _Archive(max_object_bytes=8 * 1024)

    removed = prune_closed_journal(
        _Source({OLD_WORK: OLD}), "finlab", root=tmp_path, now=NOW, archive=archive
    )

    assert removed is not None and removed["archive_oversized"] == 1
    assert archive.objects == [] and (OLD_WORK, "finlab_dataset") in _responses(path)
    # Replay state needs no archive and still goes.
    assert _keys(path, "work_budget") == set()


def test_r2_backed_providers_upload_nothing_more(tmp_path: Path) -> None:
    _journal(tmp_path, "twelve_data")
    archive = _Archive()
    removed = prune_closed_journal(
        _Source({OLD_WORK: OLD}), "twelve_data", root=tmp_path, now=NOW, archive=archive
    )
    assert removed is not None and removed["archived"] == 0 and archive.objects == []


def test_full_worker_retention_archives_to_its_raw_store(monkeypatch) -> None:
    from findb_fetcher import full_market_runtime

    calls: list[dict[str, Any]] = []

    def prune(source: Any, provider: str, **kwargs: Any) -> dict[str, int]:
        calls.append({"provider": provider, **kwargs})
        return {"works": 0}

    monkeypatch.setattr(full_market_runtime, "prune_closed_journal", prune)
    store = object()
    runtime = SimpleNamespace(
        source=object(),
        provider="finlab",
        lane="default",
        raw_store=store,
        execution_profile="full_market",
        state=SimpleNamespace(prune_closed_plans=lambda *args, **kwargs: None),
    )
    full_market_runtime.FullMarketRuntime.prune_closed_state(runtime)  # type: ignore[arg-type]
    assert calls == [{"provider": "finlab", "lane": "default", "archive": store}]


def test_an_archive_backlog_drains_a_bounded_number_of_works_each_hour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from findb_fetcher import provider_work

    monkeypatch.setattr(provider_work, "CLOSED_WORK_ARCHIVE_PER_PASS", 2)
    path = journal_path(tmp_path, "taifex")
    works = [f"019a0000-0000-7000-8000-0000000001{index:02d}" for index in range(5)]
    for key in works:
        WorkJournal(path, key).freeze({"members": []})
    source = _Source(dict.fromkeys(works, OLD))
    archive = _Archive()

    first = prune_closed_journal(source, "taifex", root=tmp_path, now=NOW, archive=archive)
    assert first is not None and (first["works"], first["archive_deferred"]) == (2, 3)
    assert len(_keys(path, "work_manifest")) == 3
    # The rest comes back within the hour, not tomorrow.
    assert prune_closed_journal(source, "taifex", root=tmp_path, now=NOW + 60) is None
    second = prune_closed_journal(source, "taifex", root=tmp_path, now=NOW + 3600, archive=archive)
    assert second is not None and second["archive_deferred"] == 1
    third = prune_closed_journal(source, "taifex", root=tmp_path, now=NOW + 7200, archive=archive)
    assert third is not None and third["archive_deferred"] == 0
    assert _keys(path, "work_manifest") == set() and len(archive.objects) == 5
    # A finished backlog holds the claim for the whole day again.
    assert prune_closed_journal(source, "taifex", root=tmp_path, now=NOW + 10800) is None
