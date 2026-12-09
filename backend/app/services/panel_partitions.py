"""Canonical panel objects: prove a delivered window and store the dates that changed.

A panel table's values live as Parquet objects in the canonical bucket, one
object per data date; PostgreSQL keeps one ``panel_partition`` row per
(dataset, table, data date) naming that object.  A delivery describes the
provider's whole differential (about forty recent dates) because that is what
the provider publishes; each date is compared with what is stored by a digest
of its rows and only a date whose rows changed is written again, so a
correction inside the differential reaches the store with the next delivery.

Every caller holds the dataset's normalization lock, so one writer at a time
touches a dataset's objects.  Writes are still conditional on the version last
observed.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal
from uuid import UUID

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.canonical import PanelPartition
from app.panel_dictionary import LEADING_COLUMNS, PanelTable
from app.services.object_storage import CanonicalPublisher, ObjectChangedError
from app.utils import utc_now

logger = logging.getLogger(__name__)

KEY_PREFIX = "panel/v1"
CONTENT_TYPE = "application/vnd.apache.parquet"
# Decoded size a delivered object may claim before it is read into memory.
MAX_DECODED_BYTES = 512 * 1024 * 1024

DateOutcome = Literal["written", "unchanged", "stale"]

_ARROW_TYPES: dict[str, pa.DataType] = {
    "string": pa.string(),
    "date32[day]": pa.date32(),
    "timestamp[us, tz=UTC]": pa.timestamp("us", tz="UTC"),
    "double": pa.float64(),
    "int64": pa.int64(),
    "bool": pa.bool_(),
}
_LEADING = tuple(column.name for column in LEADING_COLUMNS)


class RowsRejectedError(ValueError):
    """Delivered rows break the contract; no date of the window is stored."""

    def __init__(self, rule: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(rule)
        self.rule = rule
        self.detail = detail or {}


@dataclass(frozen=True, slots=True)
class WindowDelivery:
    """What one accepted delivery says about a table's recent dates."""

    dataset_key: str
    table: PanelTable
    data_date: date
    source: str
    source_raw_sha256: str
    source_rows_sha256: str
    fetched_at: datetime
    published_at: datetime
    run_id: UUID


@dataclass(frozen=True, slots=True)
class WindowOutcome:
    """What storing a window did: the delivery's own date, and how many dates changed."""

    data_date: DateOutcome
    written: int
    unchanged: int
    stale: int


def row_schema(table: PanelTable) -> pa.Schema:
    """The Arrow schema of the table's dictionary layout."""
    return pa.schema(
        [
            pa.field(column.name, _ARROW_TYPES[column.type], nullable=column.nullable)
            for column in table.row_layout()
        ]
    )


def day_key(dataset_key: str, table: str, data_date: date) -> str:
    return (
        f"{KEY_PREFIX}/{dataset_key}/table={table}/year={data_date.year:04d}"
        f"/month={data_date.month:02d}/day={data_date.day:02d}/part.parquet"
    )


def _all(expression: pa.ChunkedArray | pa.Array) -> bool:
    """True when every non-null value is true; an empty or all-null column passes."""
    return bool(pc.all(expression, min_count=0).as_py())


def read_window(
    body: bytes,
    *,
    table: PanelTable,
    days: dict[date, int],
) -> dict[date, pa.Table]:
    """Return the delivered rows of every declared date, or say which rule they break.

    The object must be exactly the table's dictionary layout, hold only the
    declared dates with the declared number of rows each, and name a symbol
    once per date.  A single bad row rejects the whole window.  The per-date
    counts add up to the proven total, so no row can sit on an undeclared date.
    """
    layout = table.row_layout()
    try:
        parquet = pq.ParquetFile(io.BytesIO(body))
        metadata = parquet.metadata
        actual = [(field.name, str(field.type)) for field in parquet.schema_arrow]
    except (pa.ArrowException, OSError, ValueError):
        raise RowsRejectedError("not_parquet") from None
    expected = [(column.name, column.type) for column in layout]
    if actual != expected:
        raise RowsRejectedError("layout", {"expected": expected[:32], "actual": actual[:32]})
    declared = sum(days.values())
    if metadata.num_rows != declared:
        raise RowsRejectedError(
            "row_count", {"declared": declared, "actual": int(metadata.num_rows)}
        )
    decoded = sum(
        metadata.row_group(index).total_byte_size for index in range(metadata.num_row_groups)
    )
    if decoded > MAX_DECODED_BYTES:
        raise RowsRejectedError("decoded_size", {"bytes": int(decoded)})
    try:
        rows = parquet.read().combine_chunks()
    except (pa.ArrowException, OSError, ValueError):
        raise RowsRejectedError("not_parquet") from None

    for name in _LEADING:
        if rows[name].null_count:
            raise RowsRejectedError("null_value", {"column": name})
    for name in ("symbol", "source_label"):
        if not _all(pc.greater(pc.utf8_length(pc.utf8_trim_whitespace(rows[name])), 0)):
            raise RowsRejectedError("empty_value", {"column": name})
    value_columns = [column.name for column in layout if column.name not in _LEADING]
    for name in value_columns:
        values = rows[name]
        if pa.types.is_floating(values.type) and not _all(pc.is_finite(values)):
            raise RowsRejectedError("not_finite", {"column": name})
    # A row exists because the provider published at least one value for it.
    has_value = pa.chunked_array([pa.array([False] * rows.num_rows, pa.bool_())])
    for name in value_columns:
        has_value = pc.or_(has_value, pc.is_valid(rows[name]))
    if not _all(has_value):
        raise RowsRejectedError("row_without_values")

    schema = row_schema(table)
    by_date: dict[date, pa.Table] = {}
    for data_date, row_count in days.items():
        day = rows.filter(pc.equal(rows["data_date"], pa.scalar(data_date, pa.date32())))
        if day.num_rows != row_count:
            raise RowsRejectedError(
                "day_row_count",
                {
                    "data_date": data_date.isoformat(),
                    "declared": row_count,
                    "actual": day.num_rows,
                },
            )
        if pc.count_distinct(day["symbol"]).as_py() != day.num_rows:
            raise RowsRejectedError("duplicate_symbol", {"data_date": data_date.isoformat()})
        # Nullability becomes part of the stored schema, whatever the producer's file declared.
        by_date[data_date] = day.cast(schema).sort_by("symbol")
    return by_date


def _plain(value: Any) -> Any:
    return value.isoformat() if isinstance(value, (date, datetime)) else value


def rows_digest(day: pa.Table) -> str:
    """Identity of one date's rows, the same for the same values on any release.

    It is computed from the values, in symbol order, rather than from the
    stored bytes: a Parquet writer may encode equal rows differently after an
    upgrade, and that must not look like a change of every stored date.
    """
    digest = hashlib.sha256()
    digest.update(json.dumps(day.column_names, separators=(",", ":")).encode("utf-8"))
    for row in zip(*(column.to_pylist() for column in day.columns), strict=True):
        digest.update(b"\n")
        digest.update(
            json.dumps(
                [_plain(value) for value in row], ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
        )
    return digest.hexdigest()


def encode_rows(day: pa.Table) -> bytes:
    """Serialize one date's rows in symbol order."""
    sink = io.BytesIO()
    pq.write_table(
        day.sort_by("symbol"),
        sink,
        compression="zstd",
        use_dictionary=True,
        write_statistics=True,
        data_page_version="2.0",
    )
    return sink.getvalue()


def _put(publisher: CanonicalPublisher, key: str, body: bytes, expected_etag: str | None) -> str:
    """Write ``key`` at the indexed version; adopt a version no index row recorded.

    An attempt that wrote the object and then failed to commit leaves a version
    the index never learned.  Only this dataset's lock holder writes here, so
    that version is replaced once at the version actually stored; a second
    conflict means another writer is active and is not overridden.
    """
    try:
        return publisher.write(key, body, content_type=CONTENT_TYPE, expected_etag=expected_etag)
    except ObjectChangedError:
        stored = publisher.version(key)
        if stored == expected_etag:
            raise
        logger.warning("Replacing an unindexed version of canonical object %s", key)
        return publisher.write(key, body, content_type=CONTENT_TYPE, expected_etag=stored)


async def store_window(
    db: AsyncSession,
    publisher: CanonicalPublisher,
    delivery: WindowDelivery,
    days: dict[date, pa.Table],
) -> WindowOutcome:
    """Make every delivered date the stored one unless the index holds it or something newer.

    A date whose rows equal the stored ones is left alone; only the delivery's
    own data date then takes this run as its evidence.  A date whose stored
    rows come from a later publication or fetch is not replaced.  An object is
    written before its index row, in the caller's transaction: a failure in
    between leaves an object the retry replaces, never an index row that names
    rows which were not stored.
    """
    table = delivery.table
    layout, mapping = table.layout_sha256(), table.mapping_sha256()
    counts = {"written": 0, "unchanged": 0, "stale": 0}
    own: DateOutcome = "unchanged"
    for data_date in sorted(days):
        day = days[data_date]
        digest = await asyncio.to_thread(rows_digest, day)
        row = await db.get(
            PanelPartition,
            (delivery.dataset_key, table.table, data_date),
            with_for_update=True,
        )
        if row is not None and row.rows_digest == digest and row.layout_sha256 == layout:
            outcome: DateOutcome = "unchanged"
            if data_date == delivery.data_date:
                # The same rows again: the stored date stands, this run becomes its evidence.
                row.run_id = delivery.run_id
                row.source_fetched_at = max(row.source_fetched_at, delivery.fetched_at)
                row.source_published_at = max(row.source_published_at, delivery.published_at)
        elif row is not None and (delivery.published_at, delivery.fetched_at) < (
            row.source_published_at,
            row.source_fetched_at,
        ):
            outcome = "stale"
        else:
            outcome = "written"
            key = etag = None
            if day.num_rows:
                key = day_key(delivery.dataset_key, table.table, data_date)
                body = await asyncio.to_thread(encode_rows, day)
                expected = (
                    row.object_etag if row is not None and row.object_layout == "day" else None
                )
                etag = await asyncio.to_thread(_put, publisher, key, body, expected)
            if row is None:
                row = PanelPartition(
                    dataset_key=delivery.dataset_key,
                    table_name=table.table,
                    data_date=data_date,
                )
                db.add(row)
            row.row_count = day.num_rows
            row.source = delivery.source
            row.rows_digest = digest
            row.layout_sha256 = layout
            row.mapping_sha256 = mapping
            row.source_raw_sha256 = delivery.source_raw_sha256
            row.source_rows_sha256 = delivery.source_rows_sha256
            row.source_fetched_at = delivery.fetched_at
            row.source_published_at = delivery.published_at
            # A date the provider now publishes without rows names no object; the
            # object it had is left unnamed and is not read.
            row.object_layout = "day" if key is not None else None
            row.object_key = key
            row.object_etag = etag
            row.run_id = delivery.run_id
            row.updated_at = utc_now()
            await db.flush()
        counts[outcome] += 1
        if data_date == delivery.data_date:
            own = outcome
    return WindowOutcome(own, counts["written"], counts["unchanged"], counts["stale"])
