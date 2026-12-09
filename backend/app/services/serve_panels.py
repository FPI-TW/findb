"""Read-only Serve queries over canonical panel tables.

Rows live in Parquet objects of the canonical bucket, one object per table and
data date; the ``panel_partition`` index decides which objects a query reads,
and a date without an index row is never read.  A query is for one table and
either one symbol over a bounded range of dates or one date across symbols.
Object reads run in worker threads under the same per-process cap as intraday
reads, and recently read dates are kept by object version.
"""

from __future__ import annotations

import asyncio
import io
import threading
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, cast
from uuid import UUID

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.canonical import Instrument, PanelPartition
from app.panel_dictionary import LEADING_COLUMNS, PanelTable, load_panel_dictionary
from app.schemas.serve import (
    CursorPaginationInfo,
    PanelCoverageResponse,
    PanelFieldResponse,
    PanelRowListResponse,
    PanelRowResponse,
    PanelTableListResponse,
    PanelTableResponse,
    ResolvedDateRangeResponse,
)
from app.services.object_storage import (
    CanonicalReader,
    ObjectNotFoundError,
    ObjectStorageConfigError,
    ObjectStorageError,
)
from app.services.serve import _decode_cursor, _encode_cursor, active_panel_datasets
from app.services.serve_errors import serve_error
from app.services.serve_intraday import (
    _read_with_slot,
    _ReadsBusyError,
    _unavailable,
    canonical_reader,
)

# Calendar days one symbol's query may span while every date is its own object.
MAX_SERIES_RANGE_DAYS = 31
# Objects one page of a symbol's series may read; more dates continue with a cursor.
MAX_OBJECTS_PER_PAGE = 40
MAX_DAY_OBJECT_BYTES = 64 * 1024 * 1024
CACHE_BYTES = 64 * 1024 * 1024
_LEADING = {column.name: column.type for column in LEADING_COLUMNS}


class _PanelObjectError(Exception):
    """A stored object is not what the index says; retried from the index once."""


@dataclass(frozen=True, slots=True)
class _IndexedDate:
    data_date: date
    row_count: int
    object_key: str | None
    object_etag: str | None
    source: str
    source_fetched_at: datetime


class _DateCache:
    """Recently read dates by object version, bounded by their in-memory size."""

    def __init__(self, max_bytes: int) -> None:
        self._max = max_bytes
        self._lock = threading.Lock()
        self._items: OrderedDict[tuple[str, str], pa.Table] = OrderedDict()
        self._bytes = 0

    def get(self, key: tuple[str, str]) -> pa.Table | None:
        with self._lock:
            table = self._items.get(key)
            if table is not None:
                self._items.move_to_end(key)
            return table

    def put(self, key: tuple[str, str], table: pa.Table) -> None:
        size = table.nbytes
        if size > self._max:
            return
        with self._lock:
            if key in self._items:
                return
            self._items[key] = table
            self._bytes += size
            while self._bytes > self._max:
                _, evicted = self._items.popitem(last=False)
                self._bytes -= evicted.nbytes

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._bytes = 0


_cache = _DateCache(CACHE_BYTES)


def reset_read_state() -> None:
    """Forget the cached dates (tests and configuration reloads)."""
    _cache.clear()


def _read_date(reader: CanonicalReader, day: _IndexedDate) -> pa.Table:
    """Rows of one indexed date, exactly the version and count the index recorded."""
    assert day.object_key is not None and day.object_etag is not None
    key = (day.object_key, day.object_etag)
    cached = _cache.get(key)
    if cached is not None:
        return cached
    stored = reader.read(day.object_key, max_bytes=MAX_DAY_OBJECT_BYTES)
    if stored.etag != day.object_etag:
        raise _PanelObjectError("object is not the indexed version")
    try:
        table = pq.read_table(io.BytesIO(stored.body)).combine_chunks()
    except (pa.ArrowException, OSError, ValueError):
        raise _PanelObjectError("stored object is not readable") from None
    types = {field.name: str(field.type) for field in table.schema}
    if table.num_rows != day.row_count or any(
        types.get(name) != kind for name, kind in _LEADING.items()
    ):
        raise _PanelObjectError("stored object does not match its index row")
    _cache.put(key, table)
    return table


def _read_dates(reader: CanonicalReader, days: Sequence[_IndexedDate]) -> dict[date, pa.Table]:
    return {day.data_date: _read_date(reader, day) for day in days}


async def _indexed(
    db: AsyncSession, dataset_key: str, table: str, first: date, last: date
) -> list[_IndexedDate]:
    rows = await db.execute(
        select(
            PanelPartition.data_date,
            PanelPartition.row_count,
            PanelPartition.object_key,
            PanelPartition.object_etag,
            PanelPartition.source,
            PanelPartition.source_fetched_at,
        )
        .where(
            PanelPartition.dataset_key == dataset_key,
            PanelPartition.table_name == table,
            PanelPartition.data_date.between(first, last),
        )
        .order_by(PanelPartition.data_date)
    )
    return [_IndexedDate(*row) for row in rows]


async def _read(
    db: AsyncSession, dataset_key: str, table: str, days: Sequence[_IndexedDate]
) -> tuple[list[_IndexedDate], dict[date, pa.Table]]:
    """Rows of ``days``; when an object moved under the index, read the index again once."""
    try:
        reader = canonical_reader()
    except ObjectStorageConfigError:
        raise _unavailable("PANEL_STORAGE_UNAVAILABLE", "Panel storage is not available") from None
    for attempt in range(2):
        chosen = [day for day in days if day.row_count and day.object_key]
        try:
            rows = await asyncio.to_thread(_read_with_slot, lambda: _read_dates(reader, chosen))
            return list(days), rows
        except _ReadsBusyError:
            raise _unavailable(
                "PANEL_READS_BUSY", "Too many panel reads in progress", retry_after=1
            ) from None
        except (ObjectNotFoundError, _PanelObjectError):
            if attempt == 1 or not days:
                break
            wanted = {day.data_date for day in days}
            fresh = await _indexed(db, dataset_key, table, min(wanted), max(wanted))
            days = [day for day in fresh if day.data_date in wanted]
        except ObjectStorageError:
            raise _unavailable(
                "PANEL_STORAGE_UNAVAILABLE", "Panel storage is not available", 5
            ) from None
    raise _unavailable("PANEL_DATA_CHANGING", "Panel data is being replaced; retry shortly", 5)


def _table_response(
    table: PanelTable, coverage: PanelCoverageResponse | None = None
) -> PanelTableResponse:
    return PanelTableResponse(
        table=table.table,
        dataset_key=table.dataset_key,
        name_en=table.name_en,
        name_zh=table.name_zh,
        column_kind=table.column_kind,
        fields=[
            PanelFieldResponse(
                field=field.field,
                type=field.type,
                unit=field.unit,
                description_en=field.description_en,
                description_zh=field.description_zh,
            )
            for field in table.fields
        ],
        coverage=coverage,
    )


async def _active_tables(db: AsyncSession) -> dict[str, PanelTable]:
    """Tables of the active panel datasets, by name, in dictionary order."""
    active = {scope.dataset_key for scope in await active_panel_datasets(db)}
    return {
        table.table: table
        for table in load_panel_dictionary().tables
        if table.dataset_key in active
    }


async def _coverage(
    db: AsyncSession, tables: Sequence[PanelTable]
) -> dict[str, PanelCoverageResponse]:
    if not tables:
        return {}
    rows = await db.execute(
        select(
            PanelPartition.table_name,
            func.min(PanelPartition.data_date),
            func.max(PanelPartition.data_date),
            func.count(),
        )
        .where(PanelPartition.dataset_key.in_({table.dataset_key for table in tables}))
        .group_by(PanelPartition.dataset_key, PanelPartition.table_name)
    )
    return {
        name: PanelCoverageResponse(first_date=first, latest_date=latest, dates=dates)
        for name, first, latest, dates in rows
    }


async def list_panel_tables(db: AsyncSession) -> PanelTableListResponse:
    tables = await _active_tables(db)
    coverage = await _coverage(db, list(tables.values()))
    return PanelTableListResponse(
        data=[_table_response(table, coverage.get(name)) for name, table in tables.items()]
    )


def _selected_fields(table: PanelTable, fields: Sequence[str] | None) -> list[str]:
    known = [field.field for field in table.fields]
    if not fields:
        return known
    unknown = sorted(set(fields) - set(known))
    if unknown:
        raise serve_error(
            422,
            "INVALID_PARAMETER",
            "Invalid parameter: fields",
            details={
                "errors": [
                    {
                        "location": "query",
                        "param": "fields",
                        "reason": f"unknown fields: {', '.join(unknown[:10])}",
                    }
                ]
            },
        )
    wanted = set(fields)
    return [name for name in known if name in wanted]


def _rows(
    stored: pa.Table,
    table: PanelTable,
    fields: Sequence[str],
    day: _IndexedDate,
) -> list[dict[str, Any]]:
    """Rows of one date with the wanted fields; a field the stored date lacks is null.

    A date written before a field was added to the dictionary keeps its older
    columns until it is delivered again.
    """
    types = {field.field: field.type for field in table.fields}
    present = {field.name: str(field.type) for field in stored.schema}
    readable = [name for name in fields if present.get(name) == types[name]]
    plain = stored.select(["symbol", "source_label", *readable]).to_pylist()
    return [
        {
            "data_date": day.data_date,
            "symbol": row["symbol"],
            "source_label": row["source_label"],
            "values": {name: row.get(name) for name in fields},
            "source": day.source,
            "source_fetched_at": day.source_fetched_at,
        }
        for row in plain
    ]


async def _instrument_ids(
    db: AsyncSession, table: PanelTable, symbols: set[str]
) -> dict[str, UUID]:
    """The one TW equity or ETF each symbol names; none for a series or an ambiguous symbol."""
    if table.column_kind != "security" or not symbols:
        return {}
    rows = await db.execute(
        select(Instrument.symbol, Instrument.instrument_id).where(
            Instrument.market == "TW",
            Instrument.asset_class.in_(("equity", "etf")),
            Instrument.symbol.in_(symbols),
        )
    )
    found: dict[str, list[UUID]] = {}
    for symbol, instrument_id in rows:
        found.setdefault(symbol, []).append(instrument_id)
    return {symbol: ids[0] for symbol, ids in found.items() if len(ids) == 1}


def _cursor(cursor: str | None, expected: dict[str, Any]) -> str | None:
    """The position a cursor continues from; it must have been issued for this query."""
    if cursor is None:
        return None
    payload = _decode_cursor(cursor)
    after = payload.pop("after", None)
    if payload != expected or not isinstance(after, str) or not after:
        raise serve_error(422, "INVALID_CURSOR", "Cursor does not match this query")
    return after


async def list_panel_rows(
    db: AsyncSession,
    *,
    table: str,
    symbol: str | None,
    data_date: date | None,
    start_date: date | None,
    end_date: date | None,
    fields: Sequence[str] | None,
    cursor: str | None,
    page_size: int,
) -> PanelRowListResponse:
    panel = (await _active_tables(db)).get(table)
    if panel is None:
        raise serve_error(404, "PANEL_TABLE_NOT_FOUND", "Panel table not found")
    if (symbol is None) == (data_date is None):
        raise serve_error(
            422,
            "QUERY_SCOPE_REQUIRED",
            "Give either symbol (a series over dates) or date (all symbols of one date)",
        )
    if (start_date is None) != (end_date is None) or (data_date and start_date):
        raise serve_error(
            422,
            "INVALID_DATE_RANGE",
            "start_date and end_date go together, and only with symbol",
        )
    selected = _selected_fields(panel, fields)
    units: dict[str, str] = {
        field.field: field.unit for field in panel.fields if field.field in selected
    }
    coverage = (await _coverage(db, [panel])).get(panel.table)
    response_table = _table_response(panel, coverage)

    if data_date is not None:
        expected = {
            "kind": "panel_date",
            "table": table,
            "date": data_date.isoformat(),
            "fields": selected,
        }
        after = _cursor(cursor, expected)
        days = await _indexed(db, panel.dataset_key, panel.table, data_date, data_date)
        days, stored = await _read(db, panel.dataset_key, panel.table, days)
        rows: list[dict[str, Any]] = []
        next_cursor = None
        if days and days[0].data_date in stored:
            day_rows = stored[days[0].data_date]
            if after is not None:
                day_rows = day_rows.filter(pc.greater(day_rows["symbol"], after))
            page = day_rows.slice(0, page_size)
            rows = _rows(page, panel, selected, days[0])
            if day_rows.num_rows > page_size and rows:
                next_cursor = _encode_cursor({**expected, "after": rows[-1]["symbol"]})
        resolved = ResolvedDateRangeResponse(
            start_date=data_date, end_date=data_date, anchor="explicit"
        )
    else:
        assert symbol is not None
        anchor = "explicit"
        if start_date is None or end_date is None:
            latest = coverage.latest_date if coverage else None
            start_date = end_date = latest
            anchor = "latest_available"
        elif start_date > end_date or (end_date - start_date).days >= MAX_SERIES_RANGE_DAYS:
            raise serve_error(
                422,
                "INVALID_DATE_RANGE",
                f"A symbol's range is at most {MAX_SERIES_RANGE_DAYS} calendar days",
            )
        resolved = ResolvedDateRangeResponse(
            start_date=start_date, end_date=end_date, anchor=cast(Any, anchor)
        )
        rows, next_cursor = [], None
        if start_date is not None and end_date is not None:
            expected = {
                "kind": "panel_symbol",
                "table": table,
                "symbol": symbol,
                "start": start_date.isoformat(),
                "end": end_date.isoformat(),
                "fields": selected,
            }
            after = _cursor(cursor, expected)
            first = start_date
            if after is not None:
                try:
                    first = date.fromisoformat(after) + timedelta(days=1)
                except ValueError:
                    raise serve_error(422, "INVALID_CURSOR", "Cursor is invalid") from None
            days = (
                await _indexed(db, panel.dataset_key, panel.table, first, end_date)
                if first <= end_date
                else []
            )
            limit = min(page_size, MAX_OBJECTS_PER_PAGE)
            chosen, stored = await _read(db, panel.dataset_key, panel.table, days[:limit])
            for day in chosen:
                held = stored.get(day.data_date)
                if held is None:
                    continue
                match = held.filter(pc.equal(held["symbol"], symbol))
                rows.extend(_rows(match, panel, selected, day))
            if len(days) > limit and chosen:
                next_cursor = _encode_cursor(
                    {**expected, "after": chosen[-1].data_date.isoformat()}
                )

    ids = await _instrument_ids(db, panel, {row["symbol"] for row in rows})
    return PanelRowListResponse(
        table=response_table,
        units=units,
        data=[PanelRowResponse(**row, instrument_id=ids.get(row["symbol"])) for row in rows],
        pagination=CursorPaginationInfo(page_size=page_size, next_cursor=next_cursor),
        range=resolved,
    )
