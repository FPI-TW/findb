"""FinLab intraday partitions: one symbol's trading day of minute bars or ticks.

FinLab publishes intraday data as one Parquet partition per symbol and trade
date, listed by a manifest that also says when a day had no trades. The worker
takes the provider's own bytes (kept as evidence) and maps them to the row
layout ``intraday_partition`` publishes, so nothing downstream reads FinLab's
column names. Neither file is written to the SDK's local cache or the work
journal: both go straight to raw storage.
"""

from __future__ import annotations

import hashlib
import importlib
import io
import json
import os
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal

from findb_fetcher.acquisition import QuotaBlockedError
from findb_fetcher.finlab_credentials import sdk_credential_scope
from findb_fetcher.provider_worker import phase
from findb_fetcher.providers.finlab import (
    FinLabConfigError,
    FinLabNativeError,
    FinLabOperationalError,
    FinLabSdkError,
    FinLabSdkGateway,
    _log_sdk_failure,
    _select_api_token,
)

# FinLab dataset family per record kind of the contract.
FAMILIES: Mapping[str, str] = {"bar_1m": "tw_minute", "tick": "tw_tick"}
# One manifest request, one signing request and one download of well under 1 MiB.
FINLAB_INTRADAY_TIMEOUT_SECONDS = 3 * 60
_SYMBOL = re.compile(r"^[0-9A-Z]{4,10}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
# FinDB column <- FinLab column; ``symbol`` is the canonical symbol, not a column.
_COLUMN_SOURCES: Mapping[str, Mapping[str, str]] = {
    "bar_1m": {
        "trade_date": "trade_date",
        "bar_start_time": "timestamp",
        "session": "session",
        "open": "open",
        "high": "high",
        "low": "low",
        "close": "close",
        "volume": "volume",
        "trade_count": "tick_count",
        "vwap": "vwap",
    },
    "tick": {
        "trade_date": "trade_date",
        "trade_time": "timestamp",
        "sequence": "sequence",
        "price": "close",
        "volume": "volume",
        "tick_type": "tick_type",
        "bid_price": "bid_price",
        "bid_volume": "bid_volume",
        "ask_price": "ask_price",
        "ask_volume": "ask_volume",
        "session": "session",
    },
}
_NOT_READY = {"not_ready_calendar": "calendar", "not_ready_partition": "partition"}
# Times one partition is asked when its worker finds the grant already expired. The
# worker checks the grant before any FinLab request (``native_intraday`` authorizes
# first), so an expired grant means FinLab was never asked: the partition is asked
# again at once, with a fresh authorization, instead of deferring the whole round.
# A grant never outlives the minute it was issued in, so one issued at the end of a
# minute can expire on its way to the worker: six of production's seven expiries in
# a month backfill of ticks were two seconds after a full minute (2026-12-07).
FINLAB_INTRADAY_DISPATCH_ATTEMPTS = 3


class FinLabIntradayNotReadyError(FinLabSdkError):
    """FinLab does not serve this symbol's trading day (yet).

    ``scope`` is ``calendar`` when FinLab has not verified the trade date at all,
    so no symbol can be served, and ``partition`` when the date is verified but
    this symbol has no partition: not built yet, or a symbol FinLab does not carry.
    The two cannot be told apart from one answer.
    """

    def __init__(self, scope: Literal["calendar", "partition"]) -> None:
        super().__init__(f"FinLab intraday {scope} is not ready")
        self.scope = scope


class FinLabIntradaySymbolError(FinLabOperationalError):
    """One symbol's partition retrieval failed; ``code`` is the bounded failure class.

    Unlike a daily price table, which every member is read from, an intraday
    request asks for one symbol's trading day only. Whether the failure belongs to
    that symbol or to the provider is decided by ``code`` (see the adapter).
    """


@dataclass(frozen=True, slots=True)
class IntradayPartition:
    """What FinLab says about one symbol's trading day, with its files when it traded.

    ``absent``: FinLab has verified the date but holds no partition for the symbol.
    It does so for a day without a board-lot trade, and also while a partition is
    still being built, so only Source can accept it as no trade.
    """

    status: Literal["ready", "no_trades", "absent"]
    # The manifest entry (or its absence) as bounded evidence; never a signed URL.
    manifest: Mapping[str, Any]
    row_count: int = 0
    # The provider's own Parquet file and the rows mapped to the contract layout.
    original: bytes = dataclass_field(default=b"", repr=False)
    rows: bytes = dataclass_field(default=b"", repr=False)


# Partitions one governed acquisition fetches at once, each in its own reused
# worker (#753). FinLab answered two parallel requests of one account without
# refusing or slowing; the shared host has two vCPUs.
FINLAB_INTRADAY_PARALLEL = 2


def fetch_partition(
    gateway: FinLabSdkGateway,
    *,
    record_kind: str,
    provider_symbol: str,
    symbol: str,
    trade_date: date,
    layout: Sequence[Mapping[str, Any]],
    manifest_only: bool = False,
) -> IntradayPartition:
    """Fetch one partition through the supervised worker, governed like a table get.

    With ``manifest_only`` the worker only asks whether the partition exists: a
    ready one comes back without its files, and nothing is downloaded or billed.
    """
    [outcome] = fetch_partitions(
        gateway,
        record_kind=record_kind,
        members=((provider_symbol, symbol),),
        trade_date=trade_date,
        layout=layout,
        manifest_only=manifest_only,
    )
    if isinstance(outcome, BaseException):
        raise outcome
    return outcome


def fetch_partitions(
    gateway: FinLabSdkGateway,
    *,
    record_kind: str,
    members: Sequence[tuple[str, str]],
    trade_date: date,
    layout: Sequence[Mapping[str, Any]],
    manifest_only: bool = False,
) -> list[IntradayPartition | FinLabSdkError]:
    """Fetch the partitions of up to ``FINLAB_INTRADAY_PARALLEL`` symbols at once.

    ``members`` are ``(provider symbol, canonical symbol)`` pairs. One acquisition
    covers them all: one intent, one charge per partition, and every worker's
    dispatch still waits for its own fresh authorization (the checkpoints take
    turns). Each member gets its own outcome, in order: its partition, or its own
    failure (``FinLabIntradayNotReadyError`` or ``FinLabIntradaySymbolError``).
    A failure of the account or of the governed boundary raises for all of them.
    """
    if (
        not 1 <= len(members) <= FINLAB_INTRADAY_PARALLEL
        or len({provider_symbol for provider_symbol, _ in members}) != len(members)
        or not isinstance(trade_date, date)
    ):
        raise FinLabConfigError("FinLab intraday request is invalid")
    return _fetch_requests(
        gateway,
        record_kind=record_kind,
        requests=[(provider_symbol, symbol, trade_date) for provider_symbol, symbol in members],
        layout=layout,
        manifest_only=manifest_only,
    )


# Trading days of one symbol's month in flight at once in a month backfill (#731), each
# in its own reused worker. FinLab answered 16 parallel requests of one account with
# unchanged latency (staging, 2026-12-04). Four took 12.6 hours for a whole cohort's
# month of 1-minute bars, mostly waiting on five rounds of FinLab's latency (staging,
# 2026-12-05). Twelve in two rounds of 12 and 7 days spent 10.3 of a symbol's 16.3
# seconds waiting on each round's slowest day (production, 2026-12-07): a month is
# one acquisition whose next day starts as soon as any day answers.
FINLAB_INTRADAY_MONTH_PARALLEL = 12
# The most trading days a month can have: every weekday of a 31-day month.
FINLAB_INTRADAY_MONTH_DAYS = 23


def fetch_days(
    gateway: FinLabSdkGateway,
    *,
    record_kind: str,
    provider_symbol: str,
    symbol: str,
    days: Sequence[date],
    layout: Sequence[Mapping[str, Any]],
) -> list[IntradayPartition | FinLabSdkError]:
    """Fetch one symbol's partitions of a month's trading days, a few at a time.

    Each day is asked by itself: FinLab's latency grows with a request's date range,
    so one request per day in parallel is faster than one request for the month.
    One acquisition covers the month; ``FINLAB_INTRADAY_MONTH_PARALLEL`` days are in
    flight at once and the next day starts as soon as one answers, never waiting
    for a round's slowest day. Outcomes come back in the order of ``days``; an
    account or boundary failure raises for the whole call, like ``fetch_partitions``.
    """
    if not 1 <= len(days) <= FINLAB_INTRADAY_MONTH_DAYS or len(set(days)) != len(days):
        raise FinLabConfigError("FinLab intraday request is invalid")
    return _fetch_requests(
        gateway,
        record_kind=record_kind,
        requests=[(provider_symbol, symbol, day) for day in days],
        layout=layout,
        parallel=FINLAB_INTRADAY_MONTH_PARALLEL,
    )


def _fetch_requests(
    gateway: FinLabSdkGateway,
    *,
    record_kind: str,
    requests: Sequence[tuple[str, str, date]],
    layout: Sequence[Mapping[str, Any]],
    manifest_only: bool = False,
    parallel: int = FINLAB_INTRADAY_PARALLEL,
) -> list[IntradayPartition | FinLabSdkError]:
    """Fetch ``(provider symbol, canonical symbol, trade date)`` partitions.

    One governed acquisition covers them all, at most ``parallel`` in flight at
    once, each in its own reused worker.
    """
    family = FAMILIES.get(record_kind)
    if (
        family is None
        or not 1 <= parallel <= FINLAB_INTRADAY_MONTH_PARALLEL
        or not 1 <= len(requests) <= max(FINLAB_INTRADAY_PARALLEL, FINLAB_INTRADAY_MONTH_DAYS)
        or any(
            not isinstance(provider_symbol, str)
            or _SYMBOL.fullmatch(provider_symbol) is None
            or not isinstance(symbol, str)
            or not symbol
            or not isinstance(trade_date, date)
            for provider_symbol, symbol, trade_date in requests
        )
        or len({(provider_symbol, day) for provider_symbol, _, day in requests}) != len(requests)
    ):
        raise FinLabConfigError("FinLab intraday request is invalid")
    import contextvars
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from findb_fetcher.acquisition import Acquisition
    from findb_fetcher.provider_process import ProviderProcessError, supervised_call
    from findb_fetcher.provider_worker import failure_code

    columns = [dict(column) for column in layout]

    def one(
        provider_symbol: str, symbol: str, trade_date: date, checkpoint: Callable[[], float]
    ) -> tuple[str, Any, int, bytes, bytes] | FinLabSdkError:
        attempt = 1
        while True:
            try:
                return supervised_call(  # type: ignore[no-any-return]
                    "finlab.intraday",
                    {
                        "token": gateway.api_token,
                        "record_kind": record_kind,
                        "provider_symbol": provider_symbol,
                        "symbol": symbol,
                        "trade_date": trade_date.isoformat(),
                        "layout": columns,
                        "manifest_only": manifest_only,
                    },
                    checkpoint=checkpoint,
                    timeout=FINLAB_INTRADAY_TIMEOUT_SECONDS,
                    # One worker serves a whole round of partitions (#753).
                    reuse=True,
                )
            except QuotaBlockedError:
                raise
            except Exception as exc:
                code = exc.code if isinstance(exc, ProviderProcessError) else failure_code(exc)
                if code == "dispatch_expired" and attempt < FINLAB_INTRADAY_DISPATCH_ATTEMPTS:
                    _log_dispatch_retry(f"{family}:{provider_symbol}", attempt)
                    attempt += 1
                    continue
                if code in _NOT_READY:
                    return FinLabIntradayNotReadyError(_NOT_READY[code])  # type: ignore[arg-type]
                _log_sdk_failure(f"{family}:{provider_symbol}", code)
                return FinLabIntradaySymbolError("FinLab SDK intraday retrieval failed", code)

    try:
        with (
            sdk_credential_scope(),
            # Partitions never wait for a whole-table get of the account (#753).
            Acquisition(
                "finlab",
                credential=gateway._identity_credential,
                lock_scope="finlab_intraday",
                units=len(requests),
            ) as operation,
        ):
            turn = threading.Lock()

            def checkpoint() -> float:
                with turn:
                    return operation.dispatch_checkpoint()

            if len(requests) == 1:
                answers: list[Any] = [one(*requests[0], checkpoint)]
            else:
                with ThreadPoolExecutor(max_workers=min(parallel, len(requests))) as pool:
                    # Each worker thread runs in a copy of this context: the owner,
                    # the authorization policy and the whole-work descriptor.
                    futures = [
                        pool.submit(
                            contextvars.copy_context().run,
                            one,
                            provider_symbol,
                            symbol,
                            trade_date,
                            checkpoint,
                        )
                        for provider_symbol, symbol, trade_date in requests
                    ]
                errors = [future.exception() for future in futures]
                # The account's refusal outranks any other failure of the boundary.
                for error in sorted(
                    (error for error in errors if error is not None),
                    key=lambda error: not isinstance(error, QuotaBlockedError),
                ):
                    raise error
                answers = [future.result() for future in futures]
            if all(isinstance(answer, FinLabSdkError) for answer in answers):
                operation.outcome = "error"
    except QuotaBlockedError as exc:
        if exc.quota_wait and not exc.dispatched:
            raise
        raise FinLabOperationalError("FinLab acquisition failed", "account_quota") from None
    except FinLabSdkError:
        raise
    except Exception:
        # Never expose provider/credential context, including scope failures.
        raise FinLabOperationalError("FinLab acquisition failed", "acquisition") from None
    outcomes: list[IntradayPartition | FinLabSdkError] = []
    for answer in answers:
        if isinstance(answer, FinLabSdkError):
            outcomes.append(answer)
            continue
        status, manifest, row_count, original, rows = answer
        if gateway.on_response_bytes is not None and original:
            try:
                gateway.on_response_bytes(len(original))
            except Exception:
                raise FinLabOperationalError("FinLab response accounting failed") from None
        outcomes.append(IntradayPartition(status, manifest, row_count, original, rows))
    return outcomes


def _log_dispatch_retry(dataset: str, attempt: int) -> None:
    """One line per partition asked again after its grant expired before any request."""
    print(
        json.dumps(
            {"finlab_dispatch_retry": {"dataset": dataset, "attempt": attempt}},
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        flush=True,
    )


def native_intraday(
    payload: dict[str, Any], authorize: Callable[[], None]
) -> tuple[str, dict[str, Any], int, bytes, bytes]:
    """Worker-side manifest, download and mapping of one symbol's trading day.

    Returns ``(status, manifest entry, row count, provider file, mapped rows)``.
    A verified date without a partition for the symbol is the ``absent`` answer; a
    date FinLab has not verified, or a partition still being built, travel as the
    bounded codes ``not_ready_calendar`` and ``not_ready_partition``.
    """
    # Chosen before the SDK imports Arrow; see ``native_get``.
    os.environ.setdefault("ARROW_DEFAULT_MEMORY_POOL", "system")
    # Each step reports its duration to the parent's timing line (#753).
    with phase("sdk_import"):
        sdk = importlib.import_module("finlab")
        utils: Any = importlib.import_module("finlab.utils")
    utils.check_version = lambda: None
    seams = _intraday_seams(sdk)
    family = FAMILIES[payload["record_kind"]]
    provider_symbol, day = payload["provider_symbol"], payload["trade_date"]
    query = {"dataset": f"{family}:{provider_symbol}", "start": day, "end": day}
    authorize()
    _select_api_token(sdk, payload["token"])
    absent = {"date": day, "status": "absent"}
    try:
        try:
            with phase("manifest"):
                manifest = _signed_request(seams, {**query, "mode": "manifest"})
        except FinLabNativeError as exc:
            if exc.native_failure_code == "not_ready_partition":
                return "absent", absent, 0, b"", b""
            raise
        parts = [part for part in manifest.get("partitions", ()) if part.get("date") == day]
        if not parts:
            if day in (manifest.get("closed_dates") or ()):
                # FinLab calls the day closed: a calendar disagreement, not a quiet symbol.
                raise FinLabNativeError("not_ready_partition")
            return "absent", absent, 0, b"", b""
        if len(parts) != 1:
            raise FinLabNativeError("bad_response")
        part = parts[0]
        evidence = _manifest_evidence(part, manifest)
        if part.get("status") == "no_trades":
            return "no_trades", evidence, 0, b"", b""
        if part.get("status") != "ready" or not _described(part):
            raise FinLabNativeError("not_ready_partition")
        if payload.get("manifest_only"):
            return "ready", evidence, int(part["rows"]), b"", b""
        with phase("sign"):
            signed = _signed_request(
                seams,
                {
                    **query,
                    "mode": "download",
                    "request_id": uuid.uuid4().hex,
                    "partitions": [{"date": day, "generation": part["generation"]}],
                },
            )
        by_date = {item.get("date"): item for item in signed.get("partitions", ())}
        with phase("download"):
            original = seams.intraday._download(
                seams.intraday._verify_signed_partition(by_date.get(day), part)
            )
    except seams.quota_error:
        raise FinLabNativeError("quota") from None
    except seams.auth_error:
        raise FinLabNativeError("auth") from None
    except seams.data_error:
        # The SDK's own message can carry a signed URL; only the class survives.
        raise FinLabNativeError("bad_response") from None
    if len(original) != part["size"] or hashlib.sha256(original).hexdigest() != part["sha256"]:
        raise FinLabNativeError("bad_response")
    with phase("map"):
        rows = map_rows(
            original,
            record_kind=payload["record_kind"],
            provider_symbol=provider_symbol,
            symbol=payload["symbol"],
            trade_date=day,
            row_count=part["rows"],
            layout=payload["layout"],
            source_columns=tuple(
                seams.intraday.TICK_COLUMNS if family == "tw_tick" else seams.intraday.BAR_COLUMNS
            ),
        )
    return "ready", evidence, int(part["rows"]), original, rows


def _described(part: Mapping[str, Any]) -> bool:
    return (
        isinstance(part.get("generation"), str)
        and bool(part["generation"])
        and isinstance(part.get("sha256"), str)
        and _SHA256.fullmatch(part["sha256"]) is not None
        and type(part.get("size")) is int
        and part["size"] > 0
        and type(part.get("rows")) is int
        and part["rows"] > 0
    )


def _manifest_evidence(part: Mapping[str, Any], manifest: Mapping[str, Any]) -> dict[str, Any]:
    """The manifest fields that identify a published partition; nothing signed."""
    evidence = {
        name: part[name]
        for name in ("date", "status", "generation", "sha256", "size", "rows")
        if isinstance(part.get(name), (str, int)) and not isinstance(part.get(name), bool)
    }
    if isinstance(manifest.get("volume_unit"), str):
        evidence["volume_unit"] = manifest["volume_unit"]
    return evidence


def _signed_request(seams: _IntradaySeams, query: dict[str, Any]) -> dict[str, Any]:
    """One intraday API request, with FinLab's structured refusals kept apart.

    The SDK's own wrapper folds every refusal into one message; the fields that
    tell an unverified calendar from a missing partition are only in the reply.
    """
    result = seams.post("intraday", query, "Intraday")
    if not isinstance(result, Mapping):
        raise FinLabNativeError("bad_response")
    if "error" in result:
        code = result.get("code")
        if code == "not_ready":
            raise FinLabNativeError(
                "not_ready_calendar" if "available_through" in result else "not_ready_partition"
            )
        if isinstance(code, str) and "quota" in code:
            raise FinLabNativeError("quota")
        raise FinLabNativeError("bad_response")
    if result.get("schema_version") != 1 or result.get("dataset") != query["dataset"]:
        raise FinLabNativeError("bad_response")
    return dict(result)


@dataclass(frozen=True, slots=True)
class _IntradaySeams:
    """The pinned SDK's intraday names this worker relies on."""

    post: Callable[..., Any]
    intraday: Any
    quota_error: type[BaseException]
    auth_error: type[BaseException]
    data_error: type[BaseException]


def _intraday_seams(sdk: object) -> _IntradaySeams:
    """Fail closed when the installed SDK's intraday interface is not the reviewed one."""
    try:
        auth = importlib.import_module("finlab.data.auth")
        intraday = importlib.import_module("finlab.data.intraday")
        exceptions = importlib.import_module("finlab.exceptions")
    except ImportError:
        raise FinLabNativeError("sdk_contract") from None
    errors = [
        getattr(exceptions, name, None) for name in ("QuotaExceededError", "AuthError", "DataError")
    ]
    if not (
        callable(getattr(sdk, "login", None))
        and callable(getattr(sdk, "get_token", None))
        and callable(getattr(auth, "post_signing_request", None))
        and callable(getattr(intraday, "_download", None))
        and callable(getattr(intraday, "_verify_signed_partition", None))
        and all(
            isinstance(getattr(intraday, name, None), tuple)
            for name in ("BAR_COLUMNS", "TICK_COLUMNS")
        )
        and all(isinstance(error, type) and issubclass(error, BaseException) for error in errors)
    ):
        raise FinLabNativeError("sdk_contract")
    return _IntradaySeams(auth.post_signing_request, intraday, *errors)  # type: ignore[arg-type]


def verify_intraday_contract(contracts_dir: Path | None = None) -> None:
    """Offline check of the installed SDK's intraday interface and of the mapping.

    The second half matters across images: the installed Arrow must print the
    mapped columns exactly as the installed contract publishes them.
    """
    try:
        seams = _intraday_seams(importlib.import_module("finlab"))
    except FinLabNativeError:
        raise FinLabSdkError("FinLab SDK does not expose the reviewed intraday API") from None
    directory = contracts_dir or Path(os.getenv("FETCHER_CONTRACTS_DIR", "/app/contracts"))
    try:
        layouts = json.loads(
            (directory / "intraday_partition" / "v1.schema.json").read_text(encoding="utf-8")
        )["x-findb-row-layouts"]
        import pyarrow.parquet as pq

        for record_kind, family in FAMILIES.items():
            source_columns = tuple(
                seams.intraday.TICK_COLUMNS if family == "tw_tick" else seams.intraday.BAR_COLUMNS
            )
            layout = layouts[record_kind]["columns"]
            rows = map_rows(
                _sample_partition(source_columns),
                record_kind=record_kind,
                provider_symbol="2330",
                symbol="2330",
                trade_date="2026-01-02",
                row_count=1,
                layout=layout,
                source_columns=source_columns,
            )
            mapped = [
                (field.name, str(field.type), field.nullable)
                for field in pq.read_schema(io.BytesIO(rows))
            ]
            if mapped != [(c["name"], c["type"], c["nullable"]) for c in layout]:
                raise ValueError("mapped layout differs from the contract")
    except (FinLabNativeError, ImportError, OSError, KeyError, TypeError, ValueError):
        raise FinLabSdkError("FinLab intraday rows cannot be mapped to the contract") from None


def _sample_partition(source_columns: tuple[str, ...]) -> bytes:
    """One row shaped like a FinLab partition file, for the offline mapping check."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    integers = {"volume", "tick_count", "sequence", "ts", "bid_volume", "ask_volume"}
    values: dict[str, Any] = {}
    for name in source_columns:
        if name == "stock_id":
            values[name] = ["2330"]
        elif name == "trade_date":
            values[name] = ["2026-01-02"]
        elif name == "session":
            values[name] = ["regular"]
        elif name == "timestamp":
            values[name] = pa.array(
                [datetime(2026, 1, 2, 1, 0, tzinfo=timezone.utc)],
                type=pa.timestamp("ns", tz="Asia/Taipei"),
            )
        elif name == "tick_type":
            values[name] = pa.array([1], type=pa.int8())
        else:
            values[name] = [1] if name in integers else [1.0]
    sink = io.BytesIO()
    pq.write_table(pa.table(values), sink)
    return sink.getvalue()


def map_rows(
    original: bytes,
    *,
    record_kind: str,
    provider_symbol: str,
    symbol: str,
    trade_date: str,
    row_count: int,
    layout: Sequence[Mapping[str, Any]],
    source_columns: tuple[str, ...],
) -> bytes:
    """Map FinLab's partition file to the contract's row layout, as Parquet bytes.

    The file must be exactly what FinLab's manifest described: its columns, its
    row count, this symbol and this trade date only. Instants become UTC, the
    trade date a date, and the symbol the canonical one; values are not changed.
    """
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    types = {
        "string": pa.string(),
        "date32[day]": pa.date32(),
        "timestamp[us, tz=UTC]": pa.timestamp("us", tz="UTC"),
        "double": pa.float64(),
        "int64": pa.int64(),
        "int8": pa.int8(),
    }
    sources = _COLUMN_SOURCES[record_kind]
    try:
        table = pq.read_table(io.BytesIO(original))
        if tuple(table.column_names) != source_columns or table.num_rows != row_count:
            raise ValueError("partition file is not the manifest's")
        instant = table.schema.field("timestamp").type
        if not pa.types.is_timestamp(instant) or instant.tz is None:
            # A zone-less instant would be read as UTC and silently shift every row.
            raise ValueError("partition instants carry no time zone")
        if not (
            pc.all(pc.equal(table["stock_id"], provider_symbol)).as_py()
            and pc.all(pc.equal(pc.cast(table["trade_date"], pa.string()), trade_date)).as_py()
        ):
            raise ValueError("partition file holds another symbol or date")
        columns, fields = [], []
        for column in layout:
            name, kind = column["name"], types[column["type"]]
            if name == "symbol":
                values = pa.array([symbol] * table.num_rows, type=kind)
            elif name == "trade_date":
                values = pa.array([date.fromisoformat(trade_date)] * table.num_rows, type=kind)
            else:
                values = table[sources[name]].cast(kind)
            if not column["nullable"] and values.null_count:
                raise ValueError("required column has an empty value")
            columns.append(values)
            fields.append(pa.field(name, kind, nullable=bool(column["nullable"])))
        mapped = pa.Table.from_arrays(columns, schema=pa.schema(fields))
        sink = io.BytesIO()
        pq.write_table(mapped, sink, compression="zstd")
    except (pa.ArrowException, KeyError, TypeError, ValueError, OSError):
        raise FinLabNativeError("bad_response") from None
    return sink.getvalue()


def manifest_bytes(partition: IntradayPartition, *, dataset: str) -> bytes:
    """Canonical bytes of the manifest evidence, for raw storage."""
    return json.dumps(
        {"dataset": dataset, "manifest": dict(partition.manifest)},
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
