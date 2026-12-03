"""Whole-work host exclusion and fenced Source ownership.

The shared inode is independent of provider account/acquisition locks. Never
LOCK_UN a descriptor shared with a child: closing our copy lets an orphan keep
the provider locked until its last inherited descriptor closes.
"""

from __future__ import annotations

import base64
import fcntl
import gzip
import hashlib
import inspect
import json
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, is_dataclass
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Any, ParamSpec, TypeVar, cast

from findb_fetcher.sqlite_space import prefer_incremental_vacuum, release_free_pages

_current: ContextVar[ProviderWorkSession | None] = ContextVar("provider_work", default=None)
_fd: ContextVar[int | None] = ContextVar("provider_work_fd", default=None)
_fd_identity: ContextVar[tuple[int, int] | None] = ContextVar(
    "provider_work_fd_identity", default=None
)
_quarantine: list[int] = []
P = ParamSpec("P")
T = TypeVar("T")

# Source closes a work before its local journal is retired; raw provider bytes
# stay in R2 for 90 days, so this only bounds local recovery evidence.
CLOSED_WORK_RETENTION_SECONDS = 7 * 86400
CLOSED_WORK_PRUNE_INTERVAL_SECONDS = 86400
# A failed pass keeps what it already retired and is tried again this soon.
CLOSED_WORK_PRUNE_RETRY_SECONDS = 3600
# Every consumer on the host (all providers, daily and historical) writes the same
# journal, so a writer waits for the others as long as the Full checkpoint state does.
JOURNAL_BUSY_SECONDS = 30
CLOSED_WORK_PRUNE_BUSY_SECONDS = JOURNAL_BUSY_SECONDS
# Retention deletes in short transactions so a large work never holds the journal's
# write lock long enough to time out another consumer's write.
CLOSED_WORK_PRUNE_DELETE_BATCH = 64
CLOSED_LOOKUP_BATCH = 500
_PROVIDER_NAME = re.compile(r"[a-z][a-z0-9_]{0,49}")
_LANE_NAME = re.compile(r"[a-z][a-z0-9_]{0,29}")
# The default lane keeps every file name from before lanes existed.
DEFAULT_LANE = "default"
# Every work row lands in one of these (all keyed by work_key first): a work found in
# none of them was never journaled in that file.
_WORK_PRESENCE_TABLES = (
    "work_manifest",
    "work_budget",
    "work_delivery",
    "work_job",
    "work_cooldown",
    "work_response",
)
# Replay state that only an open work reads.
_JOURNAL_REPLAY_TABLES = (
    "work_delivery",
    "work_job",
    "work_budget",
    "work_cooldown",
    "work_source_error",
)
# These providers persist every journaled response body unchanged to Raw R2 while
# fetching it, so retention deletes the rows. Every other provider's closed work is
# archived to R2 first (``_archive_work``) and then deleted the same way.
_R2_BACKED_RESPONSES = frozenset({"twelve_data", "hkex", "fmp", "twse", "tpex"})
# Responses that are persisted to R2 inside the call that fetches them, so every
# journaled body has its copy whichever provider owns the work. Official exchange
# listings are by far the largest rows (one ISIN page is over 10 MB).
_R2_BACKED_RESPONSE_NAMES = ("official_snapshot",)
# One archive object holds a closed work's responses, observations and manifest as
# gzip JSON lines under the Raw R2 lifecycle; a large work is split into parts.
JOURNAL_ARCHIVE_DATASET = "provider_work_journal"
JOURNAL_ARCHIVE_FORMAT = "findb_provider_work_journal"
_DEFAULT_ARCHIVE_OBJECT_BYTES = 8 * 1024 * 1024
# Archive uploads run inside the Full worker's loop, before its cycle. A backlog
# (the first pass after this ships) drains this many works per pass, one pass an hour.
CLOSED_WORK_ARCHIVE_PER_PASS = 300
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class ProviderWorkWaitingError(RuntimeError):
    """Ordinary FIFO/cooldown wait; never an acquisition failure."""


class ProviderWorkRecoveryBlockedError(BaseException):
    """A process boundary cannot be proven safe; ordinary retries must not catch it.

    Like cancellation, this must cross adapter error sanitizers and reach the
    whole-work context, which quarantines the FD and retains the DB owner.
    """


class ProviderWorkAcquisitionStopped(BaseException):
    """Cross SDK sanitizers without recording a provider failure on stop/cancel."""


class ProviderWorkSourceUnavailableError(ProviderWorkRecoveryBlockedError):
    """A Source acquisition check failed; ownership still requires recovery."""


class ProviderWorkBasisMismatchError(RuntimeError):
    """A durable response predates the current request basis; neither replay nor refetch.

    Callers settle the affected work or member as failed/manual while retaining every
    original byte, so the provider owner is released instead of being quarantined.
    """


def enabled() -> bool:
    """Compatibility assertion for callers; there is no legacy execution mode."""
    from findb_fetcher.config import require_provider_work_protocol

    require_provider_work_protocol()
    return True


def inherited_fds() -> tuple[int, ...]:
    current = _fd.get()
    return (current,) if current is not None else ()


def require_acquisition(provider: str, *, local_only: bool = False) -> bool:
    """Check the work fence; a local-only check never performs blocking RPC/DB I/O.

    False means the prior remote check is too old and needs a fresh bounded
    authorization attempt. Missing or changed ownership always raises.
    """
    enabled()
    owner = active()
    fd = _fd.get()
    identity = _fd_identity.get()
    if owner is None or owner.provider != provider or fd is None or identity is None:
        raise ProviderWorkRecoveryBlockedError(
            "provider acquisition requires whole-work owner and host descriptor"
        )
    try:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != identity:
            raise ValueError
    except (OSError, ValueError):
        raise ProviderWorkRecoveryBlockedError("provider host descriptor differs") from None
    owner._check_local_fence()
    if local_only:
        return owner.authorization_fresh() and owner._authorization_fd == (fd, *identity)
    owner.authorize()
    owner._authorization_fd = (fd, *identity)
    return True


def acquisition_dispatch_deadline(provider: str, account_deadline: float) -> float:
    """Carry the tighter work bound through deferred SDK/IPC dispatch."""
    from findb_fetcher.acquisition import time as account_time

    if not require_acquisition(provider, local_only=True):
        return account_time.monotonic()
    owner = active()
    assert owner is not None and owner._authorization_deadline is not None
    return min(account_deadline, owner._authorization_deadline)


def active() -> ProviderWorkSession | None:
    return _current.get()


def require_owner(provider: str) -> ProviderWorkSession:
    """Require ownership even when resuming prepared bytes without new I/O."""
    enabled()
    owner = active()
    if owner is None or owner.provider != provider:
        raise ProviderWorkRecoveryBlockedError("provider execution requires a fenced work owner")
    owner._check_local_fence()
    return owner


def scoped_identity(seed: bytes) -> bytes:
    """Scope only newly constructed requests; prepared bytes are never rewritten."""
    owner = active()
    return seed + b"\0provider-work:" + owner.work["work_id"].encode() if owner else seed


def _lane_suffix(lane: str) -> str:
    """File-name suffix of a lane: none for the default lane, ``-<lane>`` otherwise."""
    if _LANE_NAME.fullmatch(lane) is None:
        raise ValueError("lane name is invalid")
    return "" if lane == DEFAULT_LANE else f"-{lane}"


def host_lock_path(provider: str, lane: str = DEFAULT_LANE, *, root: Path | None = None) -> Path:
    """One lock file per (environment, provider, lane); Source fences each lane's owner by it."""
    env = os.getenv("APP_ENVIRONMENT", "local")
    folder = (
        root
        or Path(
            os.getenv("FETCHER_ACCOUNT_STATE_PATH", "/var/lib/findb-account/governor.sqlite3")
        ).parent
    )
    return folder / f"provider-work-{env}-{provider}{_lane_suffix(lane)}.lock"


def _open_host_lock(provider: str, lane: str = DEFAULT_LANE, *, root: Path | None = None) -> int:
    path = host_lock_path(provider, lane, root=root)
    path.parent.mkdir(parents=True, exist_ok=True)
    return os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)


def initialize_host_lock(
    provider: str, lane: str = DEFAULT_LANE, *, root: Path | None = None
) -> None:
    """Ensure the shared inode exists without acquiring or releasing ownership.

    A separate open file description can be closed while a sibling consumer
    owns the inode. Never truncate, replace, unlink or LOCK_UN the holder's file.
    """
    os.close(_open_host_lock(provider, lane, root=root))


@contextmanager
def host_lock(
    provider: str, lane: str = DEFAULT_LANE, *, root: Path | None = None
) -> Iterator[tuple[int, str]]:
    env = os.getenv("APP_ENVIRONMENT", "local")
    fd = _open_host_lock(provider, lane, root=root)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ProviderWorkWaitingError("provider host owner is active") from None
        os.set_inheritable(fd, True)
        stat = os.fstat(fd)
        identity = f"{env}:{stat.st_dev}:{stat.st_ino}"
        token = _fd.set(fd)
        identity_token = _fd_identity.set((stat.st_dev, stat.st_ino))
        try:
            yield fd, identity
        except ProviderWorkRecoveryBlockedError:
            _quarantine.append(fd)
            fd = -1
            raise
        finally:
            _fd.reset(token)
            _fd_identity.reset(identity_token)
    finally:
        # Reused SDK workers inherited this descriptor; they end before it closes,
        # or the lane's next claim would find its host owner still active.
        from findb_fetcher.provider_process import close_reusable

        try:
            close_reusable()
        finally:
            if fd >= 0:
                os.close(fd)


class WorkJournal:
    """Stable-work frozen scope, prepared bytes and receipts survive queue retry."""

    def __init__(self, path: Path, stable_key: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        os.chmod(path, 0o600)
        self.path, self.key = path, stable_key
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS work_manifest(work_key TEXT PRIMARY KEY, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS work_cooldown(work_key TEXT PRIMARY KEY, not_before REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS work_delivery(work_key TEXT NOT NULL, member_key TEXT NOT NULL,
                    body BLOB NOT NULL, sha256 TEXT NOT NULL, receipt TEXT, terminal TEXT,
                    PRIMARY KEY(work_key,member_key));
                -- Written only by the retired legacy historical executor; retention and purge clear it.
                CREATE TABLE IF NOT EXISTS work_job(work_key TEXT NOT NULL, job_key TEXT NOT NULL,
                    prepared TEXT NOT NULL, PRIMARY KEY(work_key,job_key));
                CREATE TABLE IF NOT EXISTS work_budget(work_key TEXT NOT NULL, operation_key TEXT NOT NULL, attempts INTEGER NOT NULL, PRIMARY KEY(work_key,operation_key));
                CREATE TABLE IF NOT EXISTS work_response(work_key TEXT NOT NULL, response_key TEXT NOT NULL,
                    body BLOB NOT NULL, sha256 TEXT NOT NULL, PRIMARY KEY(work_key,response_key));
                CREATE TABLE IF NOT EXISTS work_response_observation(work_key TEXT NOT NULL, response_key TEXT NOT NULL,
                    observed_at REAL NOT NULL, origin TEXT NOT NULL, body BLOB NOT NULL, sha256 TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS work_source_error(work_key TEXT NOT NULL, delivery_key TEXT NOT NULL,
                    observed_at REAL NOT NULL, status INTEGER NOT NULL, code TEXT, body_sha256 TEXT NOT NULL);
            """)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=JOURNAL_BUSY_SECONDS)
        try:
            prefer_incremental_vacuum(db)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db
        finally:
            db.close()

    def freeze(self, manifest: dict[str, Any]) -> dict[str, Any]:
        encoded = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
        with self.connection() as db:
            db.execute("INSERT OR IGNORE INTO work_manifest VALUES(?,?)", (self.key, encoded))
            row = db.execute(
                "SELECT body FROM work_manifest WHERE work_key=?", (self.key,)
            ).fetchone()
        return json.loads(row[0])

    def manifest(self) -> dict[str, Any] | None:
        with self.connection() as db:
            row = db.execute(
                "SELECT body FROM work_manifest WHERE work_key=?", (self.key,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def source_error(self, delivery, status: int, code: str | None) -> None:
        with self.connection() as db:
            db.execute(
                "INSERT INTO work_source_error VALUES(?,?,?,?,?,?)",
                (
                    self.key,
                    delivery.idempotency_key,
                    time.time(),
                    status,
                    code,
                    hashlib.sha256(delivery.body).hexdigest(),
                ),
            )

    def latest_source_error(self) -> dict | None:
        with self.connection() as db:
            row = db.execute(
                "SELECT delivery_key,status,code,body_sha256 FROM work_source_error WHERE work_key=? ORDER BY rowid DESC LIMIT 1",
                (self.key,),
            ).fetchone()
        return (
            dict(zip(("delivery_key", "http_status", "code", "body_sha256"), row, strict=True))
            if row
            else None
        )

    def prepare(self, member: str, body: bytes) -> None:
        digest = hashlib.sha256(body).hexdigest()
        with self.connection() as db:
            db.execute(
                "INSERT OR IGNORE INTO work_delivery(work_key,member_key,body,sha256) VALUES(?,?,?,?)",
                (self.key, member, body, digest),
            )
            row = db.execute(
                "SELECT sha256 FROM work_delivery WHERE work_key=? AND member_key=?",
                (self.key, member),
            ).fetchone()
            if row[0] != digest:
                raise ProviderWorkRecoveryBlockedError("prepared delivery bytes changed")

    def receipt(self, member: str, value: dict) -> None:
        with self.connection() as db:
            db.execute(
                "UPDATE work_delivery SET receipt=? WHERE work_key=? AND member_key=?",
                (json.dumps(value), self.key, member),
            )

    def response(self, key: str, body: bytes | None = None) -> bytes | None:
        with self.connection() as db:
            if body is not None:
                db.execute(
                    "INSERT OR IGNORE INTO work_response VALUES(?,?,?,?)",
                    (self.key, key, body, hashlib.sha256(body).hexdigest()),
                )
            row = db.execute(
                "SELECT body,sha256 FROM work_response WHERE work_key=? AND response_key=?",
                (self.key, key),
            ).fetchone()
            if row:
                raw = bytes(row[0])
                if hashlib.sha256(raw).hexdigest() != row[1]:
                    raise ProviderWorkRecoveryBlockedError(
                        "durable provider response checksum differs"
                    )
                return raw
        return None

    def response_keys(self, prefix: str) -> list[str]:
        """This work's journaled response keys that start with ``prefix``."""
        with self.connection() as db:
            return [
                row[0]
                for row in db.execute(
                    "SELECT response_key FROM work_response WHERE work_key=? "
                    "AND substr(response_key, 1, ?) = ? ORDER BY response_key",
                    (self.key, len(prefix), prefix),
                )
            ]

    def pre_basis_raw_sha256(self, name: str) -> dict[str, tuple[str, bytes]]:
        """Map raw SHA-256 to the pre-basis response that carried those native bytes.

        Pre-basis keys are ``name:<digest>`` or ``name:<digest>:validated-target-v1``;
        every basis-scoped key has another segment. Only matching bodies are read.
        """
        pattern = re.compile(re.escape(name) + r":[0-9a-f]{64}(:validated-target-v1)?")
        with self.connection() as db:
            keys = [
                row[0]
                for row in db.execute(
                    "SELECT response_key FROM work_response WHERE work_key=? "
                    "AND substr(response_key,1,?)=?",
                    (self.key, len(name) + 1, name + ":"),
                )
                if pattern.fullmatch(row[0])
            ]
        shas: dict[str, tuple[str, bytes]] = {}
        for key in sorted(keys):
            body = self.response(key)
            if body is None:
                continue
            try:
                raw = base64.b64decode(json.loads(body)["data"]["raw_bytes"], validate=True)
            except (KeyError, TypeError, ValueError) as exc:
                raise ProviderWorkRecoveryBlockedError(
                    "durable provider response shape is unsupported"
                ) from exc
            shas.setdefault(hashlib.sha256(raw).hexdigest(), (key, body))
        return shas

    def observe_response(self, key: str, body: bytes, *, origin: str) -> None:
        """Keep rejected target observations without making them replay authority.

        A poll that observes exactly what the previous one did adds no row: the
        evidence is unchanged, and an unpublished date is polled many times.
        """
        sha256 = hashlib.sha256(body).hexdigest()
        with self.connection() as db:
            latest = db.execute(
                "SELECT sha256 FROM work_response_observation WHERE work_key=? "
                "AND response_key=? AND origin=? ORDER BY rowid DESC LIMIT 1",
                (self.key, key, origin),
            ).fetchone()
            if latest is not None and latest[0] == sha256:
                return
            db.execute(
                "INSERT INTO work_response_observation VALUES(?,?,?,?,?,?)",
                (self.key, key, time.time(), origin, body, sha256),
            )

    def has_response_observation(
        self, key: str, *, prefix: bool = False, origin: str | None = None
    ) -> bool:
        with self.connection() as db:
            row = db.execute(
                "SELECT 1 FROM work_response_observation "
                "WHERE work_key=? AND "
                + ("substr(response_key,1,?)=?" if prefix else "response_key=?")
                + (" AND origin=?" if origin is not None else "")
                + " LIMIT 1",
                ((self.key, len(key), key) if prefix else (self.key, key))
                + ((origin,) if origin is not None else ()),
            ).fetchone()
        return row is not None

    def cooldown_until(self) -> float:
        with self.connection() as db:
            row = db.execute(
                "SELECT not_before FROM work_cooldown WHERE work_key=?", (self.key,)
            ).fetchone()
        return float(row[0]) if row else 0.0

    def observe_cooldown(self, timestamp: float) -> None:
        with self.connection() as db:
            db.execute(
                "INSERT INTO work_cooldown VALUES(?,?) ON CONFLICT(work_key) DO UPDATE SET not_before=MAX(not_before,excluded.not_before)",
                (self.key, timestamp),
            )

    def reserve_attempt(self, operation_key: str, maximum: int) -> int:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO work_budget VALUES(?,?,0)", (self.key, operation_key))
            count = db.execute(
                "SELECT attempts FROM work_budget WHERE work_key=? AND operation_key=?",
                (self.key, operation_key),
            ).fetchone()[0]
            if count >= maximum:
                raise ValueError("original provider operation budget exhausted")
            db.execute(
                "UPDATE work_budget SET attempts=attempts+1 WHERE work_key=? AND operation_key=?",
                (self.key, operation_key),
            )
            return count + 1

    def release_wait_attempt(self, operation_key: str) -> None:
        with self.connection() as db:
            db.execute(
                "UPDATE work_budget SET attempts=MAX(0,attempts-1) WHERE work_key=? AND operation_key=?",
                (self.key, operation_key),
            )


def _response_keys(
    name: str, identity: dict[str, Any], *, validated: bool, basis: str | None
) -> tuple[str, str, tuple[str, ...]]:
    """Return current, unvalidated and pre-basis journal keys for one request identity."""
    encoded = json.dumps(identity, sort_keys=True, default=str, separators=(",", ":"))
    base = name + ":" + hashlib.sha256(encoded.encode()).hexdigest()
    pre_basis = (base + ":validated-target-v1", base) if validated else (base,)
    legacy_key = base if basis is None else base + ":" + basis
    key = legacy_key + ":validated-target-v1" if validated else legacy_key
    return key, legacy_key, pre_basis if basis is not None else ()


def _block_pre_basis(journal: "WorkJournal", name: str, basis: str, key: str, body: bytes) -> None:
    record_incompatible_basis(journal, basis, key, body)
    raise ProviderWorkBasisMismatchError(
        f"durable {name} response predates request basis {basis}; manual review required"
    )


def record_incompatible_basis(journal: "WorkJournal", basis: str, key: str, body: bytes) -> None:
    """Copy pre-basis bytes to one evidence observation; the original row stays intact."""
    origin = "incompatible_basis:" + basis
    if not journal.has_response_observation(key, origin=origin):
        journal.observe_response(key, body, origin=origin)


def require_current_basis(
    name: str, identity: dict[str, Any], *, validated: bool, basis: str
) -> None:
    """Block replay of bytes acquired under an older request basis.

    Pre-basis bytes stay in the journal as immutable evidence and are copied to an
    ``incompatible_basis`` observation once. The work is settled for manual review
    and a new request re-acquires under the current basis; nothing refetches silently.
    """
    owner = active()
    if owner is None:
        return
    key, legacy_key, pre_basis = _response_keys(name, identity, validated=validated, basis=basis)
    if owner.journal.response(key) is not None or owner.journal.response(legacy_key) is not None:
        return
    for previous in pre_basis:
        saved = owner.journal.response(previous)
        if saved is not None:
            _block_pre_basis(owner.journal, name, basis, previous, saved)


def durable_response(
    name: str,
    fields: tuple[str, ...],
    *,
    target_valid: Callable[[Any, dict[str, Any]], bool] | None = None,
    native_guard: Callable[..., Any] | None = None,
    basis: str | None = None,
) -> Callable[[Callable[P, T]], Callable[P, T]]:
    """Only target-valid native snapshots authorize replay; validation performs no I/O.

    ``basis`` names request semantics that change response bytes without changing
    call arguments (for example a provider price adjustment mode).
    """

    def decorate(method: Callable[P, T]) -> Callable[P, T]:
        signature = inspect.signature(method)

        def encode(value: T) -> bytes:
            kind = type(value).__name__
            if isinstance(value, bytes):
                data: Any = base64.b64encode(value).decode()
            elif hasattr(value, "raw_bytes"):
                data = {
                    "payload": value,
                    "raw_bytes": base64.b64encode(cast(Any, value).raw_bytes).decode(),
                }
            elif is_dataclass(value) and not isinstance(value, type):
                data = asdict(value)
                if kind == "FinLabDatasetTable" and not data.get("unlisted"):
                    # Reviewed-only tables keep the bytes they were journaled with.
                    data.pop("unlisted", None)
            else:
                data = value

            def pack(item):
                if isinstance(item, bytes):
                    return {"__bytes__": base64.b64encode(item).decode()}
                if isinstance(item, dict):
                    return {key: pack(value) for key, value in item.items()}
                if isinstance(item, (list, tuple)):
                    return [pack(value) for value in item]
                return item

            encoded = json.dumps(
                {"type": kind, "data": pack(data)},
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode()
            return encoded

        def decode(saved: bytes) -> T:
            def unpack(item):
                if isinstance(item, dict) and set(item) == {"__bytes__"}:
                    return base64.b64decode(item["__bytes__"], validate=True)
                if isinstance(item, dict):
                    return {key: unpack(value) for key, value in item.items()}
                if isinstance(item, list):
                    return [unpack(value) for value in item]
                return item

            snapshot = unpack(json.loads(saved))
            kind, data = snapshot["type"], snapshot["data"]
            if kind == "bytes":
                result: Any = base64.b64decode(data, validate=True)
            elif kind == "TwelveDataResponse":
                from findb_fetcher.providers.twelve_data import TwelveDataResponse

                result = TwelveDataResponse(
                    data["payload"], raw_bytes=base64.b64decode(data["raw_bytes"], validate=True)
                )
            elif kind == "FinLabDatasetTable":
                from findb_fetcher.providers.finlab import FinLabDatasetTable

                result = FinLabDatasetTable(
                    tuple(data["dates"]),
                    tuple(data["symbols"]),
                    tuple(tuple(row) for row in data["values"]),
                    # Rows saved before these fields existed carry neither.
                    tuple(tuple(item) for item in data.get("previous", ())),
                    tuple(data.get("observed", ())),
                    tuple(data.get("unlisted", ())),
                )
            elif kind in {"dict", "list", "tuple"}:
                result = tuple(data) if kind == "tuple" else data
            else:
                raise ProviderWorkRecoveryBlockedError(
                    "durable provider response type is unsupported"
                )
            return cast(T, result)

        @wraps(method)
        def call(*args: P.args, **kwargs: P.kwargs) -> T:
            owner = active()
            if owner is None:
                return method(*args, **kwargs)
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()
            identity = {key: bound.arguments[key] for key in fields}
            if basis is not None:
                require_current_basis(
                    name, identity, validated=target_valid is not None, basis=basis
                )
            key, legacy_key, _ = _response_keys(
                name, identity, validated=target_valid is not None, basis=basis
            )
            saved = owner.journal.response(key)
            if saved is None and target_valid:
                # Pre-upgrade valid cache remains byte-for-byte authoritative.
                # Invalid legacy bytes remain in place as immutable evidence.
                saved = owner.journal.response(legacy_key)
            rejected = None
            if saved is not None:
                result = decode(saved)
                if target_valid is None or target_valid(result, bound.arguments):
                    owner.journal.response(key, saved)
                    return result
                owner.journal.observe_response(legacy_key, saved, origin="legacy_cache")
                rejected = result
            from contextlib import nullcontext

            with native_guard(bound.arguments, rejected) if native_guard else nullcontext():
                value = method(*args, **kwargs)
            encoded = encode(value)
            if target_valid is not None and not target_valid(value, bound.arguments):
                owner.journal.observe_response(legacy_key, encoded, origin="native")
            else:
                owner.journal.response(key, encoded)
            # The existing mapper classifies not-published vs permanent format;
            # neither its budget nor its public error contract changes here.
            return value

        return call

    return decorate


class ProviderWorkSession:
    def __init__(self, source, provider: str, work: dict[str, Any], journal: WorkJournal) -> None:
        self.source, self.provider, self.work, self.journal = source, provider, work, journal
        self._fence = {"generation": work["generation"], "token": work["token"]}
        self._work_identity = (provider, work["work_id"])
        self._authorization_started: float | None = None
        self._authorization_deadline: float | None = None
        self._authorization_checked: float | None = None
        self._authorization_expires: float | None = None
        self._authorization_fd: tuple[int, int, int] | None = None
        self.settled = False
        # Prepared ledger keys whose bodies were mapped from pre-basis native bytes.
        self.basis_blocked: set[str] = set()
        self._pre_basis: dict[str, tuple[str, bytes]] | None = None
        # Only current-reservation evidence; durable budgets/account debt remain
        # in their existing journals and survive a new session or process.
        self.dispatch_observations = 0
        # Preparation stages already acknowledged for identical bytes. Source
        # treats a repeated stage as a no-op fence check and ingest re-checks the
        # fence itself, so one acknowledgement per stage is the durable evidence.
        self._acknowledged: set[tuple[str, str, str | None]] = set()
        self.failed = threading.Event()
        self._stop = threading.Event()
        self._heartbeat = threading.Thread(target=self._beat, daemon=True)
        self._heartbeat.start()

    @property
    def fence(self) -> dict[str, Any]:
        return dict(self._fence)

    def _check_local_fence(self) -> None:
        if (
            self.failed.is_set()
            or (self.provider, self.work["work_id"]) != self._work_identity
            or any(self.work[key] != value for key, value in self._fence.items())
        ):
            raise ProviderWorkRecoveryBlockedError(
                "provider work heartbeat or generation is unavailable"
            )

    def request(self, action: str, **body) -> dict:
        return self.source.request(
            "POST", f"provider-work/{self.work['work_id']}/{action}", {**self.fence, **body}
        )

    def publish_cooldown(self) -> None:
        self._check_local_fence()
        from findb_fetcher.acquisition import time as account_time

        remaining = self.journal.cooldown_until() - account_time.time()
        if remaining > 0:
            try:
                self.request(
                    "heartbeat",
                    acquisition_not_before=(
                        datetime.now(timezone.utc) + timedelta(seconds=remaining)
                    ).isoformat(),
                )
            except Exception as exc:
                raise ProviderWorkRecoveryBlockedError(
                    "account cooldown acknowledgement is unavailable"
                ) from exc

    def _beat(self) -> None:
        while not self._stop.wait(20):
            try:
                self.request("heartbeat")
            except Exception:
                self.failed.set()
                return

    def authorization_fresh(self) -> bool:
        """Whether the last remote check still bounds work without another RPC."""
        from findb_fetcher.acquisition import REMOTE_AGE_SECONDS
        from findb_fetcher.acquisition import time as account_time

        return (
            self._authorization_started is not None
            and self._authorization_expires is not None
            and self._authorization_checked is not None
            and self._authorization_deadline is not None
            and self._authorization_started
            <= account_time.monotonic()
            < self._authorization_deadline
            and -0.250 <= account_time.time() - self._authorization_checked < REMOTE_AGE_SECONDS
            and account_time.time() < self._authorization_expires
        )

    def authorize(self) -> None:
        self._check_local_fence()
        from findb_fetcher.acquisition import REMOTE_AGE_SECONDS
        from findb_fetcher.acquisition import time as account_time
        from findb_fetcher.full_market_client import FullMarketProtocolError

        self._authorization_started = None
        started, started_utc = account_time.monotonic(), account_time.time()
        try:
            response = self.request("authorize")
        except FullMarketProtocolError as exc:
            if exc.code == "PROVIDER_WORK_SUSPENDED":
                raise ProviderWorkAcquisitionStopped("provider acquisition is stopped") from None
            from findb_fetcher.source_recovery import transient_source_error

            error = (
                ProviderWorkSourceUnavailableError
                if transient_source_error(exc)
                else ProviderWorkRecoveryBlockedError
            )
            raise error("provider acquisition fence is unavailable") from exc
        try:
            if not isinstance(response, dict) or type(response.get("generation")) is not int:
                raise ValueError
            if any(
                response.get(key) != value
                for key, value in {
                    "work_id": self._work_identity[1],
                    "provider": self.provider,
                    **self.fence,
                }.items()
            ):
                raise ValueError
            checked = datetime.fromisoformat(response["checked_at"])
            expires = datetime.fromisoformat(response["expires_at"])
            if checked.tzinfo is None or expires.tzinfo is None or expires <= checked:
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ProviderWorkRecoveryBlockedError(
                "provider work authorization evidence is invalid"
            ) from None
        # The Source RPC itself can block while heartbeat/recovery changes.
        self._check_local_fence()
        from findb_fetcher.full_market_state import QuotaBlockedError

        if self.journal.cooldown_until() > account_time.time():
            raise QuotaBlockedError("original provider work cooldown is pending", quota_wait=True)
        # Anchor before the RPC: a delayed response cannot refresh an old check.
        self._authorization_started = started
        self._authorization_checked = checked.timestamp()
        self._authorization_expires = expires.timestamp()
        self._authorization_deadline = started + min(
            REMOTE_AGE_SECONDS,
            expires.timestamp() - started_utc,
            (expires - checked).total_seconds(),
            REMOTE_AGE_SECONDS - max(0.0, started_utc - checked.timestamp()),
        )

    def headers(self, prepared) -> dict[str, str]:
        if self.failed.is_set():
            raise ProviderWorkRecoveryBlockedError("provider work heartbeat is unavailable")
        self.journal.prepare(prepared.idempotency_key, prepared.body)
        self.acknowledge(prepared.body.decode(), "confirm")
        return {
            "X-FinDB-Work-Id": self.work["work_id"],
            "X-FinDB-Work-Generation": str(self.work["generation"]),
            "X-FinDB-Work-Token": self.work["token"],
            "X-FinDB-Work-Member": prepared.idempotency_key,
        }

    def freeze(self, manifest: dict[str, Any]) -> dict[str, Any]:
        frozen = self.journal.freeze(self.work.get("manifest") or manifest)
        self.request("manifest", manifest=frozen)
        self.work["manifest"] = frozen
        return frozen

    def reserve(self, request: dict, *, job_key: str | None = None) -> None:
        body = json.dumps(
            request, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
        )
        self.acknowledge(body, "intent", job_key=job_key)

    def acknowledge(self, body: str, stage: str, *, job_key: str | None = None) -> None:
        """Send one durable preparation stage once per session for identical bytes."""
        identity = (stage, hashlib.sha256(body.encode()).hexdigest(), job_key)
        if identity in self._acknowledged:
            self._check_local_fence()
            return
        self._preparation_request("prepare", body=body, stage=stage, job_key=job_key)
        self._acknowledged.add(identity)

    def drain_prepared(self, *, pending_only: bool = False, skip: set[str] | None = None) -> list:
        """Replay only server-retained original bytes; never reconstruct or fetch."""
        from findb_fetcher.client import PreparedDelivery, SourceAPIClient
        from findb_fetcher.contracts import ContractRegistry

        receipts = []
        pending: set[str] | None = None
        with SourceAPIClient(
            self.source.config,
            ContractRegistry(self.source.config.contracts_dir),
            client=self.source.client,
        ) as delivery:
            for key in self.prepared_keys(pending_only=pending_only):
                if key in (skip or set()):
                    continue
                bodies = self._preparation_request("prepared", delivery_key=key)["bodies"]
                if len(bodies) != 1:
                    raise ProviderWorkRecoveryBlockedError(
                        "original prepared identity is ambiguous"
                    )
                body = bodies[0]
                request = json.loads(body)
                if self.prepared_predates_basis(request):
                    if pending is None:
                        pending = set(self.prepared_keys(pending_only=True))
                    # An accepted body replays only its existing receipt. An unaccepted
                    # one stays retained; settle() turns it into a manual-review waiver.
                    if key in pending:
                        self.basis_blocked.add(key)
                        continue
                prepared = PreparedDelivery(
                    body.encode(),
                    request["idempotency_key"],
                    request["dataset_key"],
                    request["schema_id"],
                    request["schema_version"],
                )
                receipts.append(delivery.deliver(prepared))
        return receipts

    def prepared_keys(self, *, pending_only: bool = False) -> list[str]:
        options = {"pending_only": True} if pending_only else {}
        return self._preparation_request("prepared", keys_only=True, **options)["member_keys"]

    def restore(self, *, job_key: str | None = None, member_key: str | None = None) -> list[str]:
        return self._preparation_request("prepared", job_key=job_key, member_key=member_key)[
            "bodies"
        ]

    def _preparation_request(self, action: str, **body) -> dict:
        from findb_fetcher.full_market_client import FullMarketProtocolError

        try:
            return self.request(action, **body)
        except FullMarketProtocolError as exc:
            if exc.status_code is None or exc.status_code >= 500:
                raise ProviderWorkRecoveryBlockedError(
                    "durable preparation acknowledgement is unavailable"
                ) from exc
            raise

    def settle(
        self,
        outcome: str,
        *,
        proof: dict | None = None,
        delay: int = 60,
        failure_code: str | None = None,
    ) -> None:
        self.publish_cooldown()
        self.request("close")
        body: dict[str, Any] = {
            "outcome": outcome,
            "proof": proof or {},
            "failure_code": failure_code,
        }
        if outcome == "retry":
            import math

            from findb_fetcher.acquisition import time as account_time

            if not body["proof"].get("pending_source_errors"):
                delay = max(delay, math.ceil(self.journal.cooldown_until() - account_time.time()))
            body["retry_at"] = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
        from findb_fetcher.full_market_client import FullMarketProtocolError

        while True:
            if self.failed.is_set():
                raise ProviderWorkRecoveryBlockedError("provider work heartbeat is unavailable")
            if (
                self.basis_blocked
                and (body["outcome"] != "retry" or self.work.get("drain_only"))
                # Source accepts unreported member errors only on retry; report first.
                and not body["proof"].get("pending_source_errors")
            ):
                outcome = self._basis_manual_settlement(body)
            if outcome == "retry":
                body["retry_at"] = (
                    datetime.now(timezone.utc) + timedelta(seconds=delay)
                ).isoformat()
            try:
                self.request("settle", **body)
                self.settled = True
                return
            except FullMarketProtocolError as exc:
                if exc.code == "PROVIDER_WORK_PREPARED_DRAINING":
                    self.drain_prepared()
                    continue
                if exc.code != "PROVIDER_WORK_DRAINING":
                    raise ProviderWorkRecoveryBlockedError(
                        "provider settlement requires recovery"
                        + (f" ({exc.code})" if exc.code else "")
                    ) from exc
                # Retain the host descriptor and DB owner through every accepted
                # normalization, including historical retries and raw reruns.
                time.sleep(2)

    def prepared_predates_basis(self, request: dict[str, Any]) -> bool:
        """True when a Twelve Data body was mapped from pre-basis native bytes."""
        if self.provider != "twelve_data" or request.get("source") != "twelve_data":
            return False
        from findb_fetcher.providers.twelve_data import (
            TWELVE_DATA_DAILY_RESPONSE,
            TWELVE_DATA_RESPONSE_BASIS,
        )

        if self._pre_basis is None:
            # New acquisitions always use basis-scoped keys, so the set never grows.
            self._pre_basis = self.journal.pre_basis_raw_sha256(TWELVE_DATA_DAILY_RESPONSE)
        payload = request.get("payload")
        batch = payload.get("batch") if isinstance(payload, dict) else None
        sha = batch.get("source_raw_sha256") if isinstance(batch, dict) else None
        match = self._pre_basis.get(sha) if isinstance(sha, str) else None
        if match is None:
            return False
        record_incompatible_basis(self.journal, TWELVE_DATA_RESPONSE_BASIS, *match)
        return True

    def _basis_manual_settlement(self, body: dict[str, Any]) -> str:
        """Settle failed with an explicit waiver; original prepared bytes stay retained."""
        from findb_fetcher.providers.twelve_data import TWELVE_DATA_RESPONSE_BASIS

        if body["outcome"] != "failed" or not body.get("failure_code"):
            body["failure_code"] = "PRICE_BASIS_MANUAL_REVIEW"
        body["outcome"] = "failed"
        body.pop("retry_at", None)
        proof = dict(body["proof"])
        proof["manual_pending_prepared"] = sorted(
            set(proof.get("manual_pending_prepared", [])) | set(self.prepared_keys())
        )
        proof.setdefault("manual_reason", "pre_basis_prepared_requires_manual_review")
        proof["price_basis_blocked"] = sorted(self.basis_blocked)
        proof["price_basis"] = TWELVE_DATA_RESPONSE_BASIS
        body["proof"] = proof
        return "failed"

    def stop(self) -> None:
        self._stop.set()
        # An in-flight heartbeat finishes its Source request, retries included,
        # before the thread sees the stop; a slow Source must not look like a stuck
        # thread.
        self._heartbeat.join(timeout=heartbeat_join_seconds(getattr(self.source, "config", None)))
        if self._heartbeat.is_alive():
            raise ProviderWorkRecoveryBlockedError("heartbeat thread has not stopped")


def heartbeat_join_seconds(config: Any) -> float:
    """How long one Source request can take: every attempt times out and waits."""
    try:
        attempts = int(config.max_attempts)
        timeout = float(config.request_timeout_seconds)
        retry_after = float(config.max_retry_after_seconds)
    except (AttributeError, TypeError, ValueError):
        return 30.0
    # httpx applies the timeout per phase; connect and read can each take it.
    return max(30.0, attempts * 2 * timeout + max(0, attempts - 1) * retry_after + 5)


def journal_path(
    root: Path | None = None, provider: str | None = None, lane: str = DEFAULT_LANE
) -> Path:
    """A provider lane's work journal, beside the shared account ledger.

    Without ``provider`` this is the host-wide journal every provider shared before
    each got its own; the works journaled there keep using it until retention
    retires them (see ``work_journal_path``). The default lane keeps the provider's
    pre-lane file name.
    """
    folder = (
        root
        or Path(
            os.getenv("FETCHER_ACCOUNT_STATE_PATH", "/var/lib/findb-account/governor.sqlite3")
        ).parent
    )
    if provider is None:
        return folder / "provider-work.sqlite3"
    if _PROVIDER_NAME.fullmatch(provider) is None:
        raise ValueError("provider name is invalid")
    return folder / f"provider-work-{provider}{_lane_suffix(lane)}.sqlite3"


def _journal_has_work(path: Path, work_id: str) -> bool:
    if not path.is_file():
        return False
    query = " UNION ALL ".join(
        f"SELECT 1 FROM {table} WHERE work_key=?" for table in _WORK_PRESENCE_TABLES
    )
    db = sqlite3.connect(path, timeout=JOURNAL_BUSY_SECONDS)
    try:
        return (
            db.execute(f"{query} LIMIT 1", (work_id,) * len(_WORK_PRESENCE_TABLES)).fetchone()
            is not None
        )
    finally:
        db.close()


def work_journal_path(
    provider: str, work_id: str, *, lane: str = DEFAULT_LANE, root: Path | None = None
) -> Path:
    """The journal holding this work: an older file if it already has it, else the lane's own.

    Each provider (and each of its lanes) writing its own file keeps one owner's
    lock or retention from timing out another's writes. Works already journaled in
    an older file stay there so nothing is moved: the host-wide file, and for a
    non-default lane the provider's default-lane file, which held the lane's works
    before the lane existed. Each stops being written once its works are retired.
    """
    older = [journal_path(root)]
    if lane != DEFAULT_LANE:
        older.append(journal_path(root, provider))
    for path in older:
        if _journal_has_work(path, work_id):
            return path
    return journal_path(root, provider, lane)


def closed_work_times(
    source: Any, *, work_ids: list[str] | None = None, stable_keys: list[str] | None = None
) -> dict[str, float]:
    """Source completion time keyed by work id and stable key; open works are absent."""
    items = [("work_ids", key) for key in work_ids or []] + [
        ("stable_keys", key) for key in stable_keys or []
    ]
    closed: dict[str, float] = {}
    for start in range(0, len(items), CLOSED_LOOKUP_BATCH):
        chunk = items[start : start + CLOSED_LOOKUP_BATCH]
        body = {
            field: [key for kind, key in chunk if kind == field]
            for field in ("work_ids", "stable_keys")
        }
        for row in source.request("POST", "provider-work/closed", body).get("data", []):
            completed = datetime.fromisoformat(row["completed_at"]).timestamp()
            closed[str(row["work_id"])] = completed
            closed[str(row["stable_key"])] = completed
    return closed


def _delete_in_batches(
    db: sqlite3.Connection, table: str, condition: str, params: tuple[Any, ...]
) -> int:
    """Delete matching rows, at most one batch per write transaction."""
    deleted = 0
    while True:
        with db:
            db.execute("BEGIN IMMEDIATE")
            count = db.execute(
                f"DELETE FROM {table} WHERE rowid IN "
                f"(SELECT rowid FROM {table} WHERE {condition} LIMIT ?)",
                (*params, CLOSED_WORK_PRUNE_DELETE_BATCH),
            ).rowcount
        deleted += count
        if count < CLOSED_WORK_PRUNE_DELETE_BATCH:
            return deleted


def prune_closed_journal(
    source: Any,
    provider: str,
    *,
    lane: str = DEFAULT_LANE,
    root: Path | None = None,
    now: float | None = None,
    archive: Any | None = None,
) -> dict[str, int] | None:
    """Retire journal replay state of this provider's works Source closed a week ago.

    Runs at most once a day per provider and file: the provider's own journal, then
    the host-wide one while it still holds works. Source answers only for the
    caller's own scope, so in the shared file each provider retires only its own
    works. A work with any delivery lacking a receipt keeps everything, since its
    acceptance is not proven locally. A pass that fails partway keeps the works it
    already retired and runs again within the hour.

    A non-default lane prunes only its own file: the default lane's consumer
    already retires every provider work left in the older files, whichever lane
    it ran in, since Source answers for the whole provider.

    ``archive`` is the Raw R2 store. A provider whose responses are not already in
    R2 has each closed work archived there before its responses and manifest are
    deleted; without a store those rows stay in the journal.
    """
    now = time.time() if now is None else now
    paths = (
        (journal_path(root, provider), journal_path(root))
        if lane == DEFAULT_LANE
        else (journal_path(root, provider, lane),)
    )
    passes = [
        removed
        for path in paths
        if (removed := _prune_journal_file(path, source, provider, now, archive)) is not None
    ]
    if not passes:
        return None
    return {key: sum(removed[key] for removed in passes) for key in passes[0]}


def _prune_journal_file(
    path: Path, source: Any, provider: str, now: float, archive: Any | None
) -> dict[str, int] | None:
    if not path.is_file():
        return None
    db = sqlite3.connect(path, timeout=CLOSED_WORK_PRUNE_BUSY_SECONDS)
    claimed = False
    try:
        db.execute("PRAGMA journal_mode=WAL")
        # Debian's SQLite zeroes every page a delete frees, and the statement keeps
        # the old pages in a temporary file until it ends: a work's snapshots are
        # larger than the 16 MiB /tmp. Freed pages are left as they are instead.
        db.execute("PRAGMA secure_delete=OFF")
        with db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS work_retention(provider TEXT PRIMARY KEY, next_at REAL NOT NULL)"
            )
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT next_at FROM work_retention WHERE provider=?", (provider,)
            ).fetchone()
            if row is not None and now < row[0]:
                return None
            # Claim before any lookup so sibling consumers skip; a failure retries tomorrow.
            db.execute(
                "INSERT INTO work_retention VALUES(?,?) ON CONFLICT(provider) DO UPDATE SET next_at=excluded.next_at",
                (provider, now + CLOSED_WORK_PRUNE_INTERVAL_SECONDS),
            )
        claimed = True
        # The scan reads every provider's rows; under WAL a reader never blocks a
        # writer, so it runs after the claim is committed, outside the write lock.
        keys = sorted(
            str(key)
            for (key,) in db.execute(
                "SELECT work_key FROM work_manifest UNION SELECT work_key FROM work_delivery "
                "UNION SELECT work_key FROM work_job UNION SELECT work_key FROM work_response"
            )
            if _UUID.fullmatch(str(key))
        )
        closed = closed_work_times(source, work_ids=keys)
        cutoff = now - CLOSED_WORK_RETENTION_SECONDS
        removed = {
            "works": 0,
            "unreceipted": 0,
            "responses": 0,
            "archived": 0,
            "archive_oversized": 0,
            "archive_deferred": 0,
        }
        archived_works = 0
        for key in keys:
            if closed.get(key, now) >= cutoff:
                continue
            if db.execute(
                "SELECT 1 FROM work_delivery WHERE work_key=? AND receipt IS NULL LIMIT 1",
                (key,),
            ).fetchone():
                removed["unreceipted"] += 1
                continue
            retire_responses = provider in _R2_BACKED_RESPONSES
            if not retire_responses and archive is not None:
                if archived_works >= CLOSED_WORK_ARCHIVE_PER_PASS:
                    removed["archive_deferred"] += 1
                    continue
                # The archive is written and verified before any row of the work goes;
                # a failed upload stops the pass and the next one archives it again.
                objects = _archive_work(db, archive, provider, key)
                if objects is None:
                    removed["archive_oversized"] += 1
                else:
                    removed["archived"] += objects
                    archived_works += 1
                    retire_responses = True
            # Source closed the work a week ago, so no consumer writes it any more and
            # its rows can go over several transactions. The manifest goes last: a pass
            # stopped partway leaves the work's key for the next pass to find.
            tables = _JOURNAL_REPLAY_TABLES + (
                ("work_response", "work_response_observation", "work_manifest")
                if retire_responses
                else ()
            )
            for table in tables:
                deleted = _delete_in_batches(db, table, "work_key=?", (key,))
                if table == "work_response":
                    removed["responses"] += deleted
            if not retire_responses:
                for name in _R2_BACKED_RESPONSE_NAMES:
                    prefix = name + ":"
                    removed["responses"] += _delete_in_batches(
                        db,
                        "work_response",
                        "work_key=? AND substr(response_key,1,?)=?",
                        (key, len(prefix), prefix),
                    )
            removed["works"] += 1
        if removed["archive_deferred"]:
            # Works left for the archive budget come back within the hour.
            with db:
                db.execute(
                    "UPDATE work_retention SET next_at=? WHERE provider=?",
                    (now + CLOSED_WORK_PRUNE_RETRY_SECONDS, provider),
                )
        # A file with incremental vacuum gives the freed pages back to the disk;
        # one without it reuses them and reports how much of it is already free.
        removed.update(release_free_pages(db))
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        removed["file_bytes"] = db.execute("PRAGMA page_count").fetchone()[0] * page_size
        removed["free_bytes"] = db.execute("PRAGMA freelist_count").fetchone()[0] * page_size
        return removed
    except Exception:
        if claimed:
            # The claim held the whole day; a failed pass gives most of it back.
            try:
                db.rollback()
                with db:
                    db.execute(
                        "UPDATE work_retention SET next_at=? WHERE provider=?",
                        (now + CLOSED_WORK_PRUNE_RETRY_SECONDS, provider),
                    )
            except sqlite3.Error:
                pass
        raise
    finally:
        db.close()


def _archive_work(db: sqlite3.Connection, archive: Any, provider: str, key: str) -> int | None:
    """Persist a closed work's responses, observations and manifest to Raw R2.

    Returns how many objects hold them (0 when the work journaled none), or None
    when one row alone exceeds the object size limit; that work keeps its rows.
    Official snapshots already have their own R2 copy and are left out. Bytes
    are deterministic, so a pass repeated after a failure writes the same objects.
    """
    snapshots = tuple(name + ":" for name in _R2_BACKED_RESPONSE_NAMES)
    lines: list[bytes] = []
    for response_key, body, sha256 in db.execute(
        "SELECT response_key,body,sha256 FROM work_response WHERE work_key=? ORDER BY rowid",
        (key,),
    ):
        if str(response_key).startswith(snapshots):
            continue
        lines.append(
            _archive_line(
                table="work_response", response_key=response_key, sha256=sha256, body=body
            )
        )
    for response_key, observed_at, origin, body, sha256 in db.execute(
        "SELECT response_key,observed_at,origin,body,sha256 FROM work_response_observation "
        "WHERE work_key=? ORDER BY rowid",
        (key,),
    ):
        lines.append(
            _archive_line(
                table="work_response_observation",
                response_key=response_key,
                observed_at=observed_at,
                origin=origin,
                sha256=sha256,
                body=body,
            )
        )
    for (body,) in db.execute("SELECT body FROM work_manifest WHERE work_key=?", (key,)):
        lines.append(_archive_line(table="work_manifest", body=body))
    if not lines:
        return 0
    limit = getattr(archive, "max_object_bytes", _DEFAULT_ARCHIVE_OBJECT_BYTES)
    # Parts are cut on uncompressed size with room for the header, so every
    # compressed part fits the store's limit.
    budget = limit - 1024
    parts: list[list[bytes]] = [[]]
    size = 0
    for line in lines:
        if len(line) > budget:
            return None
        if size + len(line) > budget and parts[-1]:
            parts.append([])
            size = 0
        parts[-1].append(line)
        size += len(line)
    for index, part in enumerate(parts, start=1):
        header = json.dumps(
            {
                "format": JOURNAL_ARCHIVE_FORMAT,
                "version": 1,
                "provider": provider,
                "work_key": key,
                "part": index,
                "parts": len(parts),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        data = gzip.compress(b"\n".join([header, *part]) + b"\n", mtime=0)
        if len(data) > limit:
            return None
        archive.persist(
            data,
            dataset_key=JOURNAL_ARCHIVE_DATASET,
            source_symbol=key,
            provider=provider,
            payload_format="jsonl_gzip",
        )
    return len(parts)


def _archive_line(*, table: str, body: Any, **fields: Any) -> bytes:
    raw = body.encode() if isinstance(body, str) else bytes(body)
    record = {"table": table, **fields, "body": base64.b64encode(raw).decode()}
    return json.dumps(record, sort_keys=True, separators=(",", ":")).encode()


def work_lane(work: dict[str, Any]) -> str:
    """The lane Source claimed a work in; a response without one (default claims) is default."""
    lane = work.get("lane", DEFAULT_LANE)
    return lane if isinstance(lane, str) else ""


@contextmanager
def claimed_work(
    source,
    provider: str,
    *,
    work_id: str | None = None,
    accepted_kinds: list[str] | None = None,
    execution_profile: str | None = None,
    lane: str = DEFAULT_LANE,
    root: Path | None = None,
) -> Iterator[ProviderWorkSession | None]:
    """Claim the next work of one provider lane under that lane's host lock.

    The default lane sends exactly the pre-lane request; only another lane names
    itself, so an older Source never sees a field it does not know from a default
    consumer. Whether the claimed work belongs here is the caller's check
    (``work_lane``), so a mismatch still settles through the fenced owner.
    """
    enabled()
    with host_lock(provider, lane, root=root) as (_, inode):
        claimed = source.request(
            "POST",
            "provider-work/claim",
            {
                "protocol": "provider-work-v1",
                "host_lock_identity": inode,
                "recover": True,
                "requested_work_id": work_id,
                "accepted_kinds": accepted_kinds,
                "execution_profile": execution_profile,
                **({"lane": lane} if lane != DEFAULT_LANE else {}),
            },
        )
        work = claimed.get("work")
        if work is None:
            yield None
            return
        journal = WorkJournal(
            work_journal_path(provider, work["work_id"], lane=lane, root=root), work["work_id"]
        )
        session = ProviderWorkSession(source, provider, work, journal)
        token = _current.set(session)
        try:
            session.publish_cooldown()
            yield session
        finally:
            _current.reset(token)
            session.stop()
            if not session.settled:
                raise ProviderWorkRecoveryBlockedError(
                    "provider work exited before durable settlement"
                )
