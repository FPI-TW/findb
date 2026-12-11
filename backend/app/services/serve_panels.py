"""Read-only Serve queries over canonical panel tables.

Rows live in Parquet objects of the canonical bucket: one object per table and
data date, merged into one object per table and month after the month ends.
The ``panel_partition`` index decides which objects a query reads, and a date
without an index row is never read.  A query is for one table and either one
symbol over a bounded range of dates or one date across symbols.  From a month
object a symbol's rows are fetched by the row groups that can hold it, never
the whole object.  Object reads run in worker threads under the same
per-process cap as intraday reads, and recently read rows are kept by object
version.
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
from app.services.intraday_partitions import IntradayStorageError
from app.services.intraday_reads import load_row_groups, open_object
from app.services.object_storage import (
    CanonicalReader,
    ObjectChangedError,
    ObjectNotFoundError,
    ObjectStorageConfigError,
    ObjectStorageError,
)
from app.services.panel_partitions import (
    MAX_DAY_OBJECT_BYTES,
    MAX_MONTH_OBJECT_BYTES,
    symbol_row_groups,
)
from app.services.serve import _decode_cursor, _encode_cursor, active_panel_datasets
from app.services.serve_errors import serve_error
from app.services.serve_intraday import (
    _read_with_slot,
    _ReadsBusyError,
    _unavailable,
    canonical_reader,
)

# Calendar days one symbol's query may span: a year is twelve month objects,
# plus the day objects of the months not merged yet.
MAX_SERIES_RANGE_DAYS = 366
# Objects one page of a symbol's series may read; more dates continue with a cursor.
MAX_OBJECTS_PER_PAGE = 40
CACHE_BYTES = 64 * 1024 * 1024
_LEADING = {column.name: column.type for column in LEADING_COLUMNS}


class _PanelObjectError(Exception):
    """A stored object is not what the index says; retried from the index once."""


@dataclass(frozen=True, slots=True)
class _IndexedDate:
    data_date: date
    row_count: int
    object_layout: str | None
    object_key: str | None
    object_etag: str | None
    source: str
    source_fetched_at: datetime


# An object version and the part of it that was read: "" for a whole day object,
# or the date or the symbol taken from a month object.
_CacheKey = tuple[str, str, str]


class _DateCache:
    """Recently read rows by object version, bounded by their in-memory size."""

    def __init__(self, max_bytes: int) -> None:
        self._max = max_bytes
        self._lock = threading.Lock()
        self._items: OrderedDict[_CacheKey, pa.Table] = OrderedDict()
        self._bytes = 0

    def get(self, key: _CacheKey) -> pa.Table | None:
        with self._lock:
            table = self._items.get(key)
            if table is not None:
                self._items.move_to_end(key)
            return table

    def put(self, key: _CacheKey, table: pa.Table) -> None:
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


def _in_panel_layout(table: pa.Table | pa.Schema) -> bool:
    schema = table if isinstance(table, pa.Schema) else table.schema
    types = {field.name: str(field.type) for field in schema}
    return all(types.get(name) == kind for name, kind in _LEADING.items())


def _parse(body: bytes) -> pa.Table:
    try:
        table = pq.read_table(io.BytesIO(body)).combine_chunks()
    except (pa.ArrowException, OSError, ValueError):
        raise _PanelObjectError("stored object is not readable") from None
    if not _in_panel_layout(table):
        raise _PanelObjectError("stored object is not in a panel layout")
    return table


def _read_date(reader: CanonicalReader, day: _IndexedDate) -> pa.Table:
    """Rows of one indexed date, exactly the version and count the index recorded.

    A day object is the date; from a month object the date is filtered out of
    the whole object, whose rows are ordered by symbol.
    """
    assert day.object_key is not None and day.object_etag is not None
    monthly = day.object_layout == "month"
    key = (day.object_key, day.object_etag, f"date={day.data_date}" if monthly else "")
    cached = _cache.get(key)
    if cached is not None:
        return cached
    stored = reader.read(
        day.object_key, max_bytes=MAX_MONTH_OBJECT_BYTES if monthly else MAX_DAY_OBJECT_BYTES
    )
    if stored.etag != day.object_etag:
        raise _PanelObjectError("object is not the indexed version")
    table = _parse(stored.body)
    if monthly:
        table = table.filter(
            pc.equal(table["data_date"], pa.scalar(day.data_date, pa.date32()))
        ).sort_by("symbol")
    if table.num_rows != day.row_count:
        raise _PanelObjectError("stored object does not match its index row")
    _cache.put(key, table)
    return table


def _read_month_symbol(
    reader: CanonicalReader, object_key: str, object_etag: str, symbol: str
) -> pa.Table:
    """One symbol's rows of a month object, read by the row groups that can hold it."""
    key = (object_key, object_etag, f"symbol={symbol}")
    cached = _cache.get(key)
    if cached is not None:
        return cached
    try:
        parquet, source = open_object(reader, object_key, object_etag)
        if not _in_panel_layout(parquet.schema_arrow):
            raise _PanelObjectError("stored object is not in a panel layout")
        groups = symbol_row_groups(parquet.metadata, symbol)
        load_row_groups(source, parquet.metadata, groups)
        table = (
            parquet.read_row_groups(groups) if groups else parquet.schema_arrow.empty_table()
        ).combine_chunks()
    except IntradayStorageError as exc:
        raise _PanelObjectError(str(exc)) from None
    except (pa.ArrowException, OSError, ValueError):
        raise _PanelObjectError("stored object is not readable") from None
    rows = table.filter(pc.equal(table["symbol"], symbol))
    _cache.put(key, rows)
    return rows


def _read_dates(
    reader: CanonicalReader, days: Sequence[_IndexedDate], symbol: str | None
) -> dict[date, pa.Table]:
    """Rows of each date: all of them, or only ``symbol``'s when one is given.

    From a month object only the dates the index assigns to it are taken; it
    may still hold rows of a date that was published again later.
    """
    if symbol is None:
        return {day.data_date: _read_date(reader, day) for day in days}
    result: dict[date, pa.Table] = {}
    months: dict[tuple[str, str], pa.Table] = {}
    for day in days:
        if day.object_layout != "month":
            held = _read_date(reader, day)
            result[day.data_date] = held.filter(pc.equal(held["symbol"], symbol))
            continue
        assert day.object_key is not None and day.object_etag is not None
        version = (day.object_key, day.object_etag)
        if version not in months:
            months[version] = _read_month_symbol(reader, *version, symbol)
        held = months[version]
        result[day.data_date] = held.filter(
            pc.equal(held["data_date"], pa.scalar(day.data_date, pa.date32()))
        )
    return result


async def _indexed(
    db: AsyncSession, dataset_key: str, table: str, first: date, last: date
) -> list[_IndexedDate]:
    rows = await db.execute(
        select(
            PanelPartition.data_date,
            PanelPartition.row_count,
            PanelPartition.object_layout,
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
    db: AsyncSession,
    dataset_key: str,
    table: str,
    days: Sequence[_IndexedDate],
    symbol: str | None = None,
) -> tuple[list[_IndexedDate], dict[date, pa.Table]]:
    """Rows of ``days``; when an object moved under the index, read the index again once.

    A month merge or a date published again replaces the object a date is
    indexed to.  The second attempt follows the committed index; a second
    disagreement is reported as temporary rather than answered in part.
    """
    try:
        reader = canonical_reader()
    except ObjectStorageConfigError:
        raise _unavailable("PANEL_STORAGE_UNAVAILABLE", "Panel storage is not available") from None
    for attempt in range(2):
        chosen = [day for day in days if day.row_count and day.object_key]
        try:
            rows = await asyncio.to_thread(
                _read_with_slot, lambda: _read_dates(reader, chosen, symbol)
            )
            return list(days), rows
        except _ReadsBusyError:
            raise _unavailable(
                "PANEL_READS_BUSY", "Too many panel reads in progress", retry_after=1
            ) from None
        except (ObjectChangedError, ObjectNotFoundError, _PanelObjectError):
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


def _page(days: Sequence[_IndexedDate], page_size: int) -> list[_IndexedDate]:
    """The dates one page holds: the first ``page_size``, from a bounded number of objects."""
    chosen: list[_IndexedDate] = []
    objects: set[str] = set()
    for day in days:
        if len(chosen) == page_size:
            break
        if day.object_key is not None and day.object_key not in objects:
            if len(objects) == MAX_OBJECTS_PER_PAGE:
                break
            objects.add(day.object_key)
        chosen.append(day)
    return chosen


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
            paged = _page(days, page_size)
            chosen, stored = await _read(db, panel.dataset_key, panel.table, paged, symbol)
            for day in chosen:
                held = stored.get(day.data_date)
                if held is not None:
                    rows.extend(_rows(held, panel, selected, day))
            if len(days) > len(paged) and chosen:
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
