"""FinLab daily panel tables: one table's recent dates per request (``panel_table``).

A panel table is a set of FinLab keys that share an index of dates and a set of
column labels (securities or named series).  FinLab publishes, beside each
key's whole history, a differential of its latest index dates; a daily
acquisition downloads only those, maps them to the table's dictionary layout
and delivers every date they hold, so the Backend can tell which dates changed.

The mapping (which key feeds which field, how a column label becomes a symbol,
types and units) is the published panel dictionary; nothing here names a table.
"""

from __future__ import annotations

import hashlib
import importlib
import io
import json
import math
import os
import re
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from findb_fetcher.acquisition import QuotaBlockedError
from findb_fetcher.finlab_credentials import sdk_credential_scope
from findb_fetcher.full_market_universe import FINLAB_REVISION_INDEX_URL
from findb_fetcher.provider_worker import phase
from findb_fetcher.providers.finlab import (
    FinLabConfigError,
    FinLabNativeError,
    FinLabOperationalError,
    FinLabSdkError,
    FinLabSdkGateway,
    _log_sdk_failure,
    _observe_api_usage,
    _record_usage,
    _select_api_token,
)

if TYPE_CHECKING:
    from findb_fetcher.raw_storage import RawObject

PANEL_DICTIONARY = Path("source") / "panel_dictionary.v1.json"
# FinLab's public index of what it has published; read without the account token.
REVISION_INDEX_URL = FINLAB_REVISION_INDEX_URL
REVISION_INDEX_MAX_BYTES = 8 * 1024 * 1024
FINLAB_PANEL_TIMEOUT_SECONDS = 10 * 60
# The Backend's bound on one rows object and on the dates one delivery lists.
PANEL_MAX_ROWS_BYTES = 16 * 1024 * 1024
PANEL_MAX_DAYS = 120
# Dates kept from a key that publishes no differential, to match the others' range.
PANEL_FULL_TABLE_DAYS = 40
LEADING_COLUMNS = ("data_date", "symbol", "source_label")
_SECURITY = re.compile(r"^[0-9A-Za-z]{1,20}$")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# FinLab's text-typed date keys spell a missing date as one of these.
_NO_DATE = frozenset({"", "None", "NaT"})
_FAILURES = frozenset({"not_published", "label_conflict", "value_type", "bad_label", "too_large"})


class FinLabPanelNotPublishedError(FinLabSdkError):
    """FinLab has not published the table for the trade date yet; it may later."""


class FinLabPanelMappingError(FinLabSdkError):
    """The published values cannot be mapped to the dictionary layout; ``code`` says why."""

    def __init__(self, code: str) -> None:
        super().__init__(f"FinLab panel table cannot be mapped: {code}")
        self.code = code


@dataclass(frozen=True, slots=True)
class PanelField:
    field: str
    source_key: str
    type: str
    differential: str


@dataclass(frozen=True, slots=True)
class PanelTable:
    """One table of the published dictionary, as a producer needs it."""

    table: str
    dataset_key: str
    column_kind: str
    label_format: str
    non_trading_days: bool
    mapping_sha256: str
    fields: tuple[PanelField, ...]
    # ``(name, Arrow type)`` of the rows object, leading columns first.
    columns: tuple[tuple[str, str], ...]
    # Some trade dates have no row at all, and FinLab then publishes nothing for them.
    sparse_days: bool = False


@dataclass(frozen=True, slots=True)
class PanelWindow:
    """One table's mapped recent dates and the provider files they came from."""

    # ``(ISO date, row count)`` in date order, ending at the trade date.
    days: tuple[tuple[str, int], ...]
    row_count: int
    rows: bytes = dataclass_field(repr=False)
    # ``(provider blob name, bytes)`` of every file read, as FinLab served them.
    originals: tuple[tuple[str, bytes], ...] = dataclass_field(repr=False)
    published_at: datetime


def load_panel_tables(contracts_dir: Path | None = None) -> dict[str, PanelTable]:
    """The installed dictionary's tables by name; a malformed artifact fails closed."""
    directory = contracts_dir or Path(os.getenv("FETCHER_CONTRACTS_DIR", "/app/contracts"))
    try:
        document = json.loads((directory / PANEL_DICTIONARY).read_text(encoding="utf-8"))
        if document["artifact"] != "panel_dictionary" or document["version"] != 1:
            raise ValueError("unsupported panel dictionary")
        tables: dict[str, PanelTable] = {}
        for item in document["tables"]:
            fields = tuple(
                PanelField(
                    str(field["field"]),
                    str(field["source_key"]),
                    str(field["type"]),
                    str(field["differential"]),
                )
                for field in item["fields"]
            )
            columns = tuple(
                (str(column["name"]), str(column["type"])) for column in item["columns"]
            )
            if (
                not fields
                or tuple(name for name, _ in columns[: len(LEADING_COLUMNS)]) != LEADING_COLUMNS
                or [name for name, _ in columns[len(LEADING_COLUMNS) :]]
                != [field.field for field in fields]
                or item["column_kind"] not in {"security", "series"}
                or item["label_format"] not in {"code", "code_name"}
                or any(field.differential not in {"recent", "full"} for field in fields)
                or re.fullmatch(r"[0-9a-f]{64}", str(item["mapping_sha256"])) is None
            ):
                raise ValueError("invalid panel table")
            table = PanelTable(
                table=str(item["table"]),
                dataset_key=str(item["dataset_key"]),
                column_kind=str(item["column_kind"]),
                label_format=str(item["label_format"]),
                non_trading_days=bool(item["non_trading_days"]),
                mapping_sha256=str(item["mapping_sha256"]),
                fields=fields,
                columns=columns,
                sparse_days=item.get("sparse_days", False) is True,
            )
            if table.table in tables:
                raise ValueError("duplicate panel table")
            tables[table.table] = table
    except (OSError, ValueError, KeyError, TypeError):
        raise FinLabConfigError("FinLab panel dictionary is unavailable") from None
    return tables


def blob_name(source_key: str) -> str:
    """The name FinLab's index gives the published file of ``source_key``."""
    return source_key.replace(":", "#") + ".feather"


def publication(
    index: Mapping[str, Any], table: PanelTable, trade_date: date
) -> tuple[bool | None, datetime | None]:
    """What the public index says about the table for ``trade_date``.

    ``False``: at least one key is published only through an earlier date, so
    nothing is downloaded.  ``True``: every key reaches the date.  ``None``:
    the index does not say for some key, and only the files can tell.  The
    second value is the newest publication time among the table's keys.
    """
    try:
        datasets, publications = index["datasets"], index["publications"]
        profiles = index["publication_profiles"]
    except (KeyError, TypeError):
        return None, None
    ready: bool | None = True
    newest: float | None = None
    for field in table.fields:
        name = blob_name(field.source_key)
        entry = datasets.get(name) if isinstance(datasets, Mapping) else None
        if not isinstance(entry, Sequence) or not entry or isinstance(entry, (str, bytes)):
            return None, None
        revision = entry[0]
        if isinstance(revision, (int, float)) and not isinstance(revision, bool):
            newest = float(revision) if newest is None else max(newest, float(revision))
        label = _label_date(publications, profiles, name)
        if label is None:
            ready = None if ready is not False else False
        elif label < trade_date:
            ready = False
    return ready, (datetime.fromtimestamp(newest, timezone.utc) if newest is not None else None)


def finished_without_date(index: Mapping[str, Any], table: PanelTable, trade_date: date) -> bool:
    """Whether FinLab has done its last check of ``trade_date`` for every key that lags.

    On a trade date without any row, FinLab publishes nothing new and a key's
    date stays on an earlier day.  Its own schedule says when it last checks a
    day; once that check has completed, the date is known to have no rows.  A
    schedule this cannot read, or a key the index does not describe, keeps the
    table waiting as unpublished.
    """
    try:
        publications, profiles = index["publications"], index["publication_profiles"]
        for field in table.fields:
            name = blob_name(field.source_key)
            label = _label_date(publications, profiles, name)
            if label is None:
                return False
            if label >= trade_date:
                continue
            source = _profile(publications, profiles, name)["evidence"]["sources"][0]
            last = _last_check(
                str(source["schedule"]), str(source["schedule_timezone"]), trade_date
            )
            completed = datetime.fromisoformat(str(source["completed_at"]))
            if last is None or completed.tzinfo is None or completed < last:
                return False
    except (KeyError, TypeError, ValueError, IndexError, AttributeError):
        return False
    return True


def _last_check(schedule: str, timezone_name: str, day: date) -> datetime | None:
    """The last time of ``day`` a cron schedule (``|`` between entries) runs at.

    Only plain minute and hour lists with any day of month and month are read;
    anything else gives ``None``.
    """
    try:
        zone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    weekday = (day.weekday() + 1) % 7  # cron counts from Sunday = 0 (or 7)
    times: list[time] = []
    for entry in schedule.split("|"):
        parts = entry.split()
        if len(parts) != 5 or parts[2] != "*" or parts[3] != "*":
            return None
        try:
            minutes = [int(value) for value in parts[0].split(",")]
            hours = [int(value) for value in parts[1].split(",")]
            days = _weekdays(parts[4])
        except ValueError:
            return None
        if not all(0 <= m < 60 for m in minutes) or not all(0 <= h < 24 for h in hours):
            return None
        if weekday in days:
            times.extend(time(h, m) for h in hours for m in minutes)
    return datetime.combine(day, max(times), zone) if times else None


def _weekdays(field: str) -> set[int]:
    if field == "*":
        return set(range(7))
    days: set[int] = set()
    for part in field.split(","):
        first, _, last = part.partition("-")
        low, high = int(first), int(last or first)
        if not 0 <= low <= high <= 7:
            raise ValueError("weekday out of range")
        days.update(value % 7 for value in range(low, high + 1))
    return days


def _profile(publications: Any, profiles: Any, name: str) -> Any:
    _, position = publications[name]
    return profiles[position]


def _label_date(publications: Any, profiles: Any, name: str) -> date | None:
    try:
        profile = _profile(publications, profiles, name)
        period = profile.get("data_period") or {}
        value = period.get("label_date")
        if value is None:
            sources = (profile.get("evidence") or {}).get("sources") or ()
            value = sources[0].get("data_date") if sources else None
        return date.fromisoformat(str(value)) if value else None
    except (KeyError, TypeError, ValueError, IndexError, AttributeError):
        return None


def fetch_revision_index(
    gateway: FinLabSdkGateway,
    client: Any,
    *,
    on_observed_bytes: Callable[[int], None] | None = None,
) -> tuple[dict[str, Any], bytes]:
    """FinLab's public publication index, read without the token and never billed."""
    import httpx

    from findb_fetcher.acquisition import http_acquisition
    from findb_fetcher.http_response import BoundedResponseError, read_identity_response

    try:
        with (
            http_acquisition(
                "finlab",
                client,
                url=REVISION_INDEX_URL,
                credential=gateway._identity_credential,
            ) as (_, extensions),
            client.stream(
                "GET",
                REVISION_INDEX_URL,
                headers={"Accept": "application/json", "Accept-Encoding": "identity"},
                extensions=extensions,
                timeout=30,
            ) as response,
        ):
            body = read_identity_response(response, bound=REVISION_INDEX_MAX_BYTES)
            if response.status_code != 200:
                raise FinLabOperationalError("FinLab publication index is unavailable", "network")
        if on_observed_bytes is not None:
            on_observed_bytes(len(body))
        index = json.loads(body)
        if not isinstance(index, dict) or index.get("version") != 1:
            raise ValueError("unsupported index")
    except QuotaBlockedError as exc:
        if exc.quota_wait and not exc.dispatched:
            raise
        raise FinLabOperationalError("FinLab acquisition failed", "account_quota") from None
    except FinLabSdkError:
        raise
    except (httpx.HTTPError, BoundedResponseError):
        raise FinLabOperationalError("FinLab publication index is unavailable", "network") from None
    except (ValueError, UnicodeDecodeError):
        raise FinLabOperationalError(
            "FinLab publication index is malformed", "bad_response"
        ) from None
    return index, body


def fetch_table(
    gateway: FinLabSdkGateway,
    table: PanelTable,
    trade_date: date,
    *,
    published_at: datetime | None,
    empty_allowed: bool = False,
) -> PanelWindow:
    """Download and map one table through the supervised worker, governed like a table get.

    ``empty_allowed``: FinLab is known to have nothing for the trade date, so a
    key may end before it and the date is delivered without rows.
    """
    from findb_fetcher.acquisition import Acquisition
    from findb_fetcher.provider_process import ProviderProcessError, supervised_call
    from findb_fetcher.provider_worker import failure_code

    try:
        with (
            sdk_credential_scope(),
            Acquisition(
                "finlab",
                credential=gateway._identity_credential,
                units=len(table.fields),
            ) as operation,
        ):
            try:
                days, row_count, rows, originals, usage = supervised_call(
                    "finlab.panel",
                    {
                        "token": gateway.api_token,
                        "table": table.table,
                        "column_kind": table.column_kind,
                        "label_format": table.label_format,
                        "fields": [
                            {
                                "field": field.field,
                                "source_key": field.source_key,
                                "type": field.type,
                                "differential": field.differential,
                            }
                            for field in table.fields
                        ],
                        "columns": [list(column) for column in table.columns],
                        "trade_date": trade_date.isoformat(),
                        "empty_allowed": empty_allowed,
                    },
                    checkpoint=operation.dispatch_checkpoint,
                    timeout=FINLAB_PANEL_TIMEOUT_SECONDS,
                )
            except QuotaBlockedError:
                raise
            except Exception as exc:
                code = exc.code if isinstance(exc, ProviderProcessError) else failure_code(exc)
                if code == "not_published":
                    raise FinLabPanelNotPublishedError(
                        "FinLab has not published the panel table for the date"
                    ) from None
                if code in _FAILURES:
                    raise FinLabPanelMappingError(code) from None
                _log_sdk_failure(table.table, code)
                raise FinLabOperationalError("FinLab SDK panel retrieval failed", code) from None
            if usage is not None:
                _record_usage(operation, table.table, usage)
    except QuotaBlockedError as exc:
        if exc.quota_wait and not exc.dispatched:
            raise
        raise FinLabOperationalError("FinLab acquisition failed", "account_quota") from None
    except FinLabSdkError:
        raise
    except Exception:
        # Never expose provider/credential context, including scope failures.
        raise FinLabOperationalError("FinLab acquisition failed", "acquisition") from None
    if gateway.on_response_bytes is not None:
        try:
            gateway.on_response_bytes(sum(len(body) for _, body in originals))
        except Exception:
            raise FinLabOperationalError("FinLab response accounting failed") from None
    return PanelWindow(
        days=tuple((str(day), int(count)) for day, count in days),
        row_count=int(row_count),
        rows=rows,
        originals=tuple((str(name), body) for name, body in originals),
        published_at=published_at or datetime.now(timezone.utc),
    )


def native_panel(
    payload: dict[str, Any], authorize: Callable[[], None]
) -> tuple[list[tuple[str, int]], int, bytes, list[tuple[str, bytes]], dict[str, float] | None]:
    """Worker-side download of a table's keys and their mapping to the dictionary layout.

    Returns ``(days, row count, mapped rows, provider files, account usage)``.
    Each key is its own signed request, authorized on its own.  A key whose
    differential FinLab does not publish is read whole.
    """
    # Chosen before the SDK imports Arrow; see ``native_get``.
    os.environ.setdefault("ARROW_DEFAULT_MEMORY_POOL", "system")
    with phase("sdk_import"):
        sdk = importlib.import_module("finlab")
        utils: Any = importlib.import_module("finlab.utils")
    utils.check_version = lambda: None
    seams = _panel_seams(sdk)
    usage = _observe_api_usage(seams.metadata)
    frames: dict[str, Any] = {}
    originals: list[tuple[str, bytes]] = []
    selected = False
    try:
        for field in payload["fields"]:
            key = field["source_key"]
            names = [key] if field["differential"] == "full" else [f"{key}.recent", key]
            for position, name in enumerate(names):
                authorize()
                if not selected:
                    _select_api_token(sdk, payload["token"])
                    selected = True
                with phase("sign"):
                    result = seams.metadata.fetch_metadata_batch(OrderedDict({name: None}))
                metadata = result.get(name) if isinstance(result, Mapping) else None
                if metadata is None:
                    raise FinLabNativeError("bad_response")
                try:
                    with phase("download"):
                        frame, raw = seams.metadata._download_result_dataframe(metadata, name)
                except FileNotFoundError:
                    # No differential for this key: the whole history is the only file.
                    if position + 1 < len(names):
                        continue
                    raise FinLabNativeError("bad_response") from None
                if raw is None:
                    sink = io.BytesIO()
                    frame.to_feather(sink)
                    raw = sink.getvalue()
                frames[key] = frame
                originals.append((name, raw))
                break
    except seams.quota_error:
        raise FinLabNativeError("quota") from None
    except seams.auth_error:
        raise FinLabNativeError("auth") from None
    except seams.data_error:
        # The SDK's own message can carry a signed URL; only the class survives.
        raise FinLabNativeError("bad_response") from None
    with phase("map"):
        try:
            days, rows = map_window(
                frames,
                column_kind=payload["column_kind"],
                label_format=payload["label_format"],
                fields=payload["fields"],
                columns=payload["columns"],
                trade_date=date.fromisoformat(payload["trade_date"]),
                empty_allowed=payload.get("empty_allowed") is True,
            )
        except FinLabPanelNotPublishedError:
            raise FinLabNativeError("not_published") from None
        except FinLabPanelMappingError as exc:
            raise FinLabNativeError(exc.code) from None
    return days, sum(count for _, count in days), rows, originals, usage or None


@dataclass(frozen=True, slots=True)
class _PanelSeams:
    """The pinned SDK's names this worker relies on."""

    metadata: Any
    quota_error: type[BaseException]
    auth_error: type[BaseException]
    data_error: type[BaseException]


def _panel_seams(sdk: object) -> _PanelSeams:
    """Fail closed when the installed SDK's download interface is not the reviewed one."""
    try:
        metadata = importlib.import_module("finlab.data.get")
        exceptions = importlib.import_module("finlab.exceptions")
    except ImportError:
        raise FinLabNativeError("sdk_contract") from None
    errors = [
        getattr(exceptions, name, None) for name in ("QuotaExceededError", "AuthError", "DataError")
    ]
    if not (
        callable(getattr(sdk, "login", None))
        and callable(getattr(sdk, "get_token", None))
        and callable(getattr(metadata, "fetch_metadata_batch", None))
        and callable(getattr(metadata, "_download_result_dataframe", None))
        and all(isinstance(error, type) and issubclass(error, BaseException) for error in errors)
    ):
        raise FinLabNativeError("sdk_contract")
    return _PanelSeams(metadata, *errors)  # type: ignore[arg-type]


def _symbol(label: object, *, column_kind: str, label_format: str) -> str:
    """The symbol a provider column label stands for."""
    text = str(label).strip()
    if column_kind == "series":
        if not text or len(text) > 100:
            raise FinLabPanelMappingError("bad_label")
        return text
    code = text.split()[0] if label_format == "code_name" and text else text
    if _SECURITY.fullmatch(code) is None:
        raise FinLabPanelMappingError("bad_label")
    return code


def _value(value: object, kind: str) -> object:
    """One provider value as the dictionary type, or ``None`` when it is empty."""
    if value is None:
        return None
    if kind == "string":
        text = str(value).strip()
        return text or None
    if kind == "bool":
        if isinstance(value, float) and math.isnan(value):
            return None
        if value in (True, False, 0, 1):
            return bool(value)
        raise FinLabPanelMappingError("value_type")
    if kind in {"int64", "double"}:
        if isinstance(value, bool):
            raise FinLabPanelMappingError("value_type")
        try:
            number = float(value)  # type: ignore[arg-type]  # numpy scalars included
        except (TypeError, ValueError):
            raise FinLabPanelMappingError("value_type") from None
        if math.isnan(number):
            return None
        if math.isinf(number):
            raise FinLabPanelMappingError("value_type")
        if kind == "double":
            return number
        if number != math.floor(number) or abs(number) >= 2**63:
            raise FinLabPanelMappingError("value_type")
        return int(number)
    if kind == "date32[day]":
        return _date_value(value)
    if kind == "timestamp[us, tz=UTC]":
        return _timestamp_value(value)
    raise FinLabPanelMappingError("value_type")


def _date_value(value: object) -> date | None:
    """A calendar date: a midnight datetime without a zone, or ``YYYY-MM-DD`` text.

    A datetime with a time of day or a zone is not a date, and is rejected
    rather than cut to one.
    """
    if isinstance(value, str):
        text = value.strip()
        if text in _NO_DATE:
            return None
        if _ISO_DATE.fullmatch(text) is None:
            raise FinLabPanelMappingError("value_type")
        try:
            return date.fromisoformat(text)
        except ValueError:
            raise FinLabPanelMappingError("value_type") from None
    if isinstance(value, datetime):
        if value.tzinfo is not None or value.time() != time(0):
            raise FinLabPanelMappingError("value_type")
        return date(value.year, value.month, value.day)
    if isinstance(value, date):
        return value
    raise FinLabPanelMappingError("value_type")


def _timestamp_value(value: object) -> datetime | None:
    """An instant in UTC; a time without a zone names no instant and is rejected."""
    if isinstance(value, str):
        text = value.strip()
        if text in _NO_DATE:
            return None
        try:
            value = datetime.fromisoformat(text)
        except ValueError:
            raise FinLabPanelMappingError("value_type") from None
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise FinLabPanelMappingError("value_type")
    to_pydatetime = getattr(value, "to_pydatetime", None)
    if callable(to_pydatetime):  # pandas keeps nanoseconds; Arrow stores microseconds
        plain = to_pydatetime(warn=False)
        if not isinstance(plain, datetime):
            raise FinLabPanelMappingError("value_type")
        value = plain
    return value.astimezone(timezone.utc)


def map_window(
    frames: Mapping[str, Any],
    *,
    column_kind: str,
    label_format: str,
    fields: Sequence[Mapping[str, Any]],
    columns: Sequence[Sequence[str]],
    trade_date: date,
    empty_allowed: bool = False,
) -> tuple[list[tuple[str, int]], bytes]:
    """Map each key's frame (a ``date`` column and one column per label) to rows.

    The window is every date the keys hold up to ``trade_date``, starting where
    all differentials overlap.  Every key must reach ``trade_date`` unless
    ``empty_allowed`` says FinLab has nothing for it; a date without a value in
    any key is listed with no rows.  A code that appears
    under several labels (a renamed security) takes the one label that has a
    value on that date; two different values for one code reject the table.
    """
    import pandas as pd
    import pyarrow as pa
    import pyarrow.parquet as pq

    values: dict[tuple[date, str], dict[str, object]] = {}
    labels: dict[tuple[date, str], str] = {}
    dates: set[date] = set()
    starts: list[date] = []
    for field in fields:
        frame = frames[field["source_key"]]
        if "date" not in frame.columns:
            raise FinLabPanelMappingError("bad_label")
        frame = frame.assign(date=pd.to_datetime(frame["date"]).dt.date)
        frame = frame[frame["date"] <= trade_date]
        if frame.empty or frame["date"].max() != trade_date:
            if not empty_allowed:
                raise FinLabPanelNotPublishedError("FinLab panel key does not reach the trade date")
            if frame.empty:
                continue
        held = sorted(set(frame["date"]))
        if field["differential"] == "full":
            held = held[-PANEL_FULL_TABLE_DAYS:]
        else:
            starts.append(held[0])
        dates.update(held)
        symbols = {
            label: _symbol(label, column_kind=column_kind, label_format=label_format)
            for label in frame.columns
            if label != "date"
        }
        for record in frame[frame["date"] >= held[0]].to_dict("records"):
            day = record.pop("date")
            for label, raw in record.items():
                value = _value(None if pd.isna(raw) else raw, field["type"])
                if value is None:
                    continue
                key = (day, symbols[label])
                row = values.setdefault(key, {})
                if field["field"] in row and row[field["field"]] != value:
                    raise FinLabPanelMappingError("label_conflict")
                row[field["field"]] = value
                labels.setdefault(key, str(label).strip())
    if empty_allowed:
        dates.add(trade_date)
    start = max(starts) if starts else min(dates)
    window = sorted(day for day in dates if start <= day <= trade_date)
    if len(window) > PANEL_MAX_DAYS:
        window = window[-PANEL_MAX_DAYS:]
    kept = set(window)
    keys = sorted(key for key in values if key[0] in kept)
    arrow_types = {
        "string": pa.string(),
        "date32[day]": pa.date32(),
        "timestamp[us, tz=UTC]": pa.timestamp("us", tz="UTC"),
        "double": pa.float64(),
        "int64": pa.int64(),
        "bool": pa.bool_(),
    }
    data: dict[str, list[object]] = {
        "data_date": [day for day, _ in keys],
        "symbol": [symbol for _, symbol in keys],
        "source_label": [labels[key] for key in keys],
    }
    for field in fields:
        data[field["field"]] = [values[key].get(field["field"]) for key in keys]
    try:
        table = pa.table(
            data, schema=pa.schema([(name, arrow_types[kind]) for name, kind in columns])
        )
    except (pa.ArrowException, KeyError, TypeError, ValueError):
        raise FinLabPanelMappingError("value_type") from None
    sink = io.BytesIO()
    pq.write_table(table, sink, compression="zstd")
    rows = sink.getvalue()
    if len(rows) > PANEL_MAX_ROWS_BYTES:
        raise FinLabPanelMappingError("too_large")
    counts = {day: 0 for day in window}
    for day, _ in keys:
        counts[day] += 1
    return [(day.isoformat(), counts[day]) for day in window], rows


def evidence_bytes(
    table: PanelTable,
    trade_date: date,
    originals: Sequence[tuple[str, str, int, Sequence[RawObject]]],
) -> bytes:
    """The list of provider files one delivery was mapped from, as stored evidence.

    ``originals`` holds ``(provider blob name, sha256, bytes, stored objects)``. A
    file stored as one object is listed with its reference; a larger one lists its
    parts in order, whose bytes joined are the file named by ``sha256``.
    """

    def entry(name: str, sha256: str, size: int, stored: Sequence[RawObject]) -> dict[str, Any]:
        if len(stored) == 1:
            return {"name": name, "ref": stored[0].ref, "sha256": sha256, "bytes": size}
        return {
            "name": name,
            "sha256": sha256,
            "bytes": size,
            "parts": [
                {"ref": part.ref, "sha256": part.sha256, "bytes": part.size_bytes}
                for part in stored
            ],
        }

    return json.dumps(
        {
            "provider": "finlab",
            "table": table.table,
            "trade_date": trade_date.isoformat(),
            "mapping_sha256": table.mapping_sha256,
            "files": [entry(*original) for original in originals],
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def verify_panel_contract(contracts_dir: Path | None = None) -> None:
    """Offline check of the SDK names used here and of the mapping against every table."""
    try:
        _panel_seams(importlib.import_module("finlab"))
    except (ImportError, FinLabNativeError):
        raise FinLabSdkError("FinLab SDK does not expose the reviewed panel API") from None
    import pandas as pd
    import pyarrow.parquet as pq

    day = date(2026, 1, 5)
    samples: dict[str, object] = {
        "int64": 3.0,
        "double": 1.5,
        "string": " a ",
        "bool": True,
        "date32[day]": pd.Timestamp("2026-01-02"),
        "timestamp[us, tz=UTC]": pd.Timestamp("2026-01-05 09:00", tz="Asia/Taipei"),
    }
    for table in load_panel_tables(contracts_dir).values():
        label = "2330 台積電" if table.label_format == "code_name" else "2330"
        if table.column_kind == "series":
            label = "series"
        try:
            frames = {
                field.source_key: pd.DataFrame(
                    {"date": [pd.Timestamp(day)], label: [samples[field.type]]}
                )
                for field in table.fields
            }
            days, rows = map_window(
                frames,
                column_kind=table.column_kind,
                label_format=table.label_format,
                fields=[
                    {
                        "field": field.field,
                        "source_key": field.source_key,
                        "type": field.type,
                        "differential": field.differential,
                    }
                    for field in table.fields
                ],
                columns=table.columns,
                trade_date=day,
            )
            schema = pq.read_schema(io.BytesIO(rows))
        except (FinLabSdkError, KeyError):
            raise FinLabSdkError("FinLab panel mapping does not fit the dictionary") from None
        if days != [(day.isoformat(), 1)] or [
            (name, str(schema.field(name).type)) for name in schema.names
        ] != [tuple(column) for column in table.columns]:
            raise FinLabSdkError("FinLab panel mapping does not fit the dictionary")


def sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()
