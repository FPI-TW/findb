"""One-time Fetcher SQLite conversion runs only in a quiet maintenance window (#754 G2c)."""

import importlib.util
import json
import sqlite3
import subprocess
from collections import namedtuple
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "compact_fetcher_state", ROOT / "infra/deploy/compact_fetcher_state.py"
)
compact = importlib.util.module_from_spec(spec)
spec.loader.exec_module(compact)

PAGE = 4096


def _database(path: Path, *, wal: bool = True, incremental: bool = False, rows: int = 600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    if incremental:
        db.execute("PRAGMA auto_vacuum=INCREMENTAL")
    if wal:
        db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE t(k INTEGER PRIMARY KEY, x BLOB)")
    db.executemany("INSERT INTO t(x) VALUES(?)", [(b"x" * PAGE,)] * rows)
    db.commit()
    # Keep a tenth of the rows; the rest leaves free pages behind.
    db.execute("DELETE FROM t WHERE k % 10 != 0")
    db.commit()
    db.close()


@pytest.fixture
def host(tmp_path: Path):
    base = tmp_path / "var-lib"
    files = {
        "journal": base / "findb-account/staging/provider-work-finlab.sqlite3",
        "governor": base / "findb-account/staging/governor.sqlite3",
        "checkpoint": base / "findb-full-market/state-finlab.sqlite3",
        "taifex": base / "findb-taifex-fetcher/historical/state.sqlite3",
    }
    for name, path in files.items():
        _database(path, wal=name != "taifex")
    (tmp_path / "proc").mkdir()
    (tmp_path / "transactions").mkdir()
    return tmp_path, base, files


def _run(tmp_path: Path, base: Path, *, apply: bool, containers: str = "", **kwargs):
    lines: list[str] = []

    def docker(*args, **_kwargs):
        return subprocess.CompletedProcess(args, 0, stdout=containers, stderr="")

    code = compact.run(
        "staging",
        apply=apply,
        base=base,
        proc=tmp_path / "proc",
        transactions=tmp_path / "transactions",
        docker=docker,
        emit=lines.append,
        **kwargs,
    )
    return code, lines


def _mode(path: Path) -> int:
    with sqlite3.connect(path) as db:
        return db.execute("PRAGMA auto_vacuum").fetchone()[0]


def _summary(lines: list[str]) -> dict:
    return next(json.loads(line)["summary"] for line in lines if line.startswith('{"summary"'))


def test_a_dry_run_lists_every_file_and_changes_nothing(host) -> None:
    tmp_path, base, files = host
    sizes = {name: path.stat().st_size for name, path in files.items()}

    code, lines = _run(tmp_path, base, apply=False)

    assert code == 0 and lines[-1] == "fetcher_state_compaction=dry_run"
    listed = {json.loads(line)["file"]["path"] for line in lines if line.startswith('{"file"')}
    assert listed == {str(path) for path in files.values()}
    summary = _summary(lines)
    assert summary["files"] == 4 and summary["convert"] == 4 and summary["refusals"] == []
    assert summary["free_bytes_in_files"] > 4 * 500 * PAGE
    assert {name: path.stat().st_size for name, path in files.items()} == sizes
    assert all(_mode(path) == 0 for path in files.values())


def test_apply_converts_every_file_and_keeps_its_rows(host) -> None:
    tmp_path, base, files = host
    before = {name: path.stat().st_size for name, path in files.items()}

    code, lines = _run(tmp_path, base, apply=True)

    assert code == 0 and lines[-1] == "fetcher_state_compaction=success"
    for name, path in files.items():
        assert _mode(path) == compact.INCREMENTAL, name
        assert path.stat().st_size < before[name] // 3, name
        with sqlite3.connect(path) as db:
            assert db.execute("SELECT count(*) FROM t").fetchone()[0] == 60
            assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert not (path.parent / f".compact-{path.name}").exists()
    # The WAL is written back and emptied.
    assert Path(f"{files['journal']}-wal").stat().st_size == 0
    assert json.loads(lines[-2])["released_bytes"] > 0
    # A second pass finds nothing left to convert.
    code, lines = _run(tmp_path, base, apply=True)
    assert code == 0 and _summary(lines)["convert"] == 0


@pytest.mark.parametrize("cause", ["containers", "open", "deployment", "space"])
def test_apply_refuses_outside_a_quiet_window(host, monkeypatch, cause) -> None:
    tmp_path, base, files = host
    containers = ""
    if cause == "containers":
        containers = "findb-full-market-finlab\nfindb-historical-taifex\n"
    elif cause == "open":
        fd_dir = tmp_path / "proc/4242/fd"
        fd_dir.mkdir(parents=True)
        (fd_dir / "3").symlink_to(files["governor"])
    elif cause == "deployment":
        (tmp_path / "transactions/1").mkdir()
        (tmp_path / "transactions/1/journal.json").write_text('{"phase": "prepared"}')
    else:
        usage = namedtuple("usage", "total used free")
        monkeypatch.setattr(compact.shutil, "disk_usage", lambda path: usage(10, 9, 1))
    sizes = {name: path.stat().st_size for name, path in files.items()}

    code, lines = _run(tmp_path, base, apply=True, containers=containers)

    assert code == 2 and lines[-1] == "fetcher_state_compaction=refused"
    reasons = _summary(lines)["refusals"]
    expected = {
        "containers": "containers_running:findb-full-market-finlab,findb-historical-taifex",
        "open": "files_open:1",
        "deployment": "deployment_in_progress",
        "space": "disk_space:",
    }[cause]
    assert any(reason.startswith(expected) for reason in reasons), reasons
    assert {name: path.stat().st_size for name, path in files.items()} == sizes
    assert all(_mode(path) == 0 for path in files.values())
    # The dry run reports the same block without failing.
    code, lines = _run(tmp_path, base, apply=False, containers=containers)
    assert code == 0 and lines[-1] == "fetcher_state_compaction=dry_run blocked"


def test_a_converted_file_with_little_free_space_is_left_alone(tmp_path: Path) -> None:
    path = tmp_path / "var-lib/findb-account/production/provider-work-fmp.sqlite3"
    _database(path, incremental=True, rows=20)
    (tmp_path / "proc").mkdir()
    (tmp_path / "transactions").mkdir()

    assert compact.describe(path)["convert"] is False


def test_discovery_skips_sidecars_caches_links_and_other_files(tmp_path: Path) -> None:
    base = tmp_path / "var-lib"
    real = base / "findb-account/staging/provider-work-twse.sqlite3"
    _database(real)
    (base / "findb-account/staging/notes.sqlite3").write_bytes(b"not a database")
    (base / "findb-account/staging/link.sqlite3").symlink_to(real)
    _database(base / "findb-full-market/cache/x.sqlite3")
    _database(base / "findb-fetcher/staging-pilot-v2/state.sqlite3")

    found = compact.discover(compact.roots("staging", base))

    assert found == [real]


def test_conversion_keeps_the_file_and_gives_sidecars_back_to_its_owner(tmp_path: Path) -> None:
    path = tmp_path / "var-lib/findb-full-market/state-twse.sqlite3"
    _database(path)
    before = path.stat()

    result = compact.convert(path)

    after = path.stat()
    assert (after.st_ino, after.st_uid, after.st_mode) == (
        before.st_ino,
        before.st_uid,
        before.st_mode,
    )
    assert result["auto_vacuum"] == compact.INCREMENTAL and result["sidecars_chowned"] == []
    # Run as root, a sidecar another user created is handed to the database's owner.
    for suffix in ("-wal", "-shm"):
        Path(f"{path}{suffix}").touch()
    calls = []
    owner = (before.st_uid + 1, before.st_gid + 1)
    fixed = compact.own_sidecars(
        path,
        *owner,
        chown=lambda target, uid, gid, **kw: calls.append((Path(target).name, uid, gid, kw)),
    )
    assert fixed == ["state-twse.sqlite3-wal", "state-twse.sqlite3-shm"]
    assert calls == [(name, *owner, {"follow_symlinks": False}) for name in fixed]


def test_a_failed_conversion_reports_the_child_error(tmp_path: Path) -> None:
    path = tmp_path / "var-lib/findb-full-market/state-twse.sqlite3"
    _database(path)
    path.write_bytes(b"SQLite format 3\x00" + b"\x00" * 4080)

    with pytest.raises(RuntimeError, match="conversion failed: .*state-twse.sqlite3 .*Error"):
        compact.convert(path)
    assert not (path.parent / ".compact-state-twse.sqlite3").exists()
