"""Merge the day objects of finished months, in the Worker's idle time.

Intraday days are merged per symbol and panel dates per table.  What still
needs merging is read from the indexes, so nothing is scheduled or queued: a
pass that is skipped, interrupted or run twice changes nothing.  Normalization
keeps priority — a dataset with deliveries waiting is left alone, and each
month is merged under the same dataset lock normalization takes.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from sqlalchemy import exists, extract, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.db_engine import create_app_engine
from app.models.canonical import IntradayPartition, PanelPartition
from app.models.registry import DatasetRegistry, NormalizationJob
from app.services.ingress_contracts import parse_dataset_contract_declaration
from app.services.object_storage import ObjectStorageError
from app.utils import utc_now

if TYPE_CHECKING:
    from app.services.object_storage import CanonicalPublisher

logger = logging.getLogger(__name__)
settings = get_settings()

EXCHANGE_TIMEZONE = ZoneInfo("Asia/Taipei")
# Dataset, then the symbol (intraday) or the table (panel), then the month.
MonthUnit = tuple[str, str, int, int]


@dataclass(frozen=True, slots=True)
class _Merge:
    """One month to merge: what it is, and the store call that merges it."""

    dataset_key: str
    name: str
    run: Callable[[AsyncSession, CanonicalPublisher], Awaitable[list[str]]]


def merge_boundary(now: datetime, grace_days: int) -> date:
    """First day of the earliest month that is not yet merged.

    A month is merged once it ended more than ``grace_days`` calendar days ago
    in the exchange's time zone (not trading days), leaving time for late
    republication of its last days.
    """
    return (now.astimezone(EXCHANGE_TIMEZONE).date() - timedelta(days=grace_days)).replace(day=1)


async def pending_months(session: AsyncSession, *, boundary: date, limit: int) -> list[MonthUnit]:
    """Symbol-months before ``boundary`` that still have a day object."""
    year = extract("year", IntradayPartition.trade_date)
    month = extract("month", IntradayPartition.trade_date)
    rows = await session.execute(
        select(IntradayPartition.dataset_key, IntradayPartition.symbol, year, month)
        .where(
            IntradayPartition.object_layout == "day",
            IntradayPartition.trade_date < boundary,
        )
        .group_by(IntradayPartition.dataset_key, IntradayPartition.symbol, year, month)
        .order_by(IntradayPartition.dataset_key, year, month, IntradayPartition.symbol)
        .limit(limit)
    )
    return [(dataset_key, symbol, int(y), int(m)) for dataset_key, symbol, y, m in rows]


async def pending_panel_months(
    session: AsyncSession, *, boundary: date, limit: int
) -> list[MonthUnit]:
    """Table-months before ``boundary`` that still have a day object."""
    year = extract("year", PanelPartition.data_date)
    month = extract("month", PanelPartition.data_date)
    rows = await session.execute(
        select(PanelPartition.dataset_key, PanelPartition.table_name, year, month)
        .where(
            PanelPartition.object_layout == "day",
            PanelPartition.data_date < boundary,
        )
        .group_by(PanelPartition.dataset_key, PanelPartition.table_name, year, month)
        .order_by(PanelPartition.dataset_key, year, month, PanelPartition.table_name)
        .limit(limit)
    )
    return [(dataset_key, table, int(y), int(m)) for dataset_key, table, y, m in rows]


async def _deliveries_waiting(session: AsyncSession, dataset_key: str) -> bool:
    return bool(
        await session.scalar(
            select(
                exists().where(
                    NormalizationJob.dataset_key == dataset_key,
                    NormalizationJob.status.in_(("queued", "retrying", "processing")),
                )
            )
        )
    )


async def _record_kind(session: AsyncSession, dataset_key: str) -> str | None:
    dataset = await session.get(DatasetRegistry, dataset_key)
    try:
        declaration = parse_dataset_contract_declaration(dataset.config if dataset else None)
    except ValueError:
        return None
    return declaration.defaults.record_kind if declaration is not None else None


async def _merges(
    session: AsyncSession, intraday: list[MonthUnit], panel: list[MonthUnit]
) -> list[_Merge]:
    """The store call of every pending month; Parquet support is loaded only here."""
    from app.services import intraday_partitions, panel_partitions

    merges: list[_Merge] = []
    kinds: dict[str, str | None] = {}
    for dataset_key, symbol, year, month in intraday:
        if dataset_key not in kinds:
            kinds[dataset_key] = await _record_kind(session, dataset_key)
        kind = kinds[dataset_key]
        if kind is None:
            continue
        merges.append(
            _Merge(
                dataset_key,
                f"{symbol} {year:04d}-{month:02d}",
                partial(
                    intraday_partitions.merge_month,
                    dataset_key=dataset_key,
                    symbol=symbol,
                    year=year,
                    month=month,
                    kind=kind,
                ),
            )
        )
    for dataset_key, table, year, month in panel:
        merges.append(
            _Merge(
                dataset_key,
                f"table {table} {year:04d}-{month:02d}",
                partial(
                    panel_partitions.merge_month,
                    dataset_key=dataset_key,
                    table=table,
                    year=year,
                    month=month,
                ),
            )
        )
    return merges


async def merge_finished_months(
    *,
    database_url: str | None = None,
    now: datetime | None = None,
) -> int:
    """Run one pass and return how many symbol-months and table-months were merged."""
    engine = create_app_engine(
        database_url or settings.DATABASE_URL,
        application_name="findb-worker-intraday-merge",
        pool_size=1,
        max_overflow=0,
    )
    merged = 0
    try:
        # One connection for the whole pass: the dataset lock is session-level.
        async with engine.connect() as connection:
            factory = async_sessionmaker(
                bind=connection, class_=AsyncSession, expire_on_commit=False
            )
            async with factory() as session:
                boundary = merge_boundary(now or utc_now(), settings.INTRADAY_MERGE_GRACE_DAYS)
                limit = settings.INTRADAY_MERGE_BATCH_SIZE
                intraday = await pending_months(session, boundary=boundary, limit=limit)
                panel = await pending_panel_months(session, boundary=boundary, limit=limit)
                await session.commit()
                if not intraday and not panel:
                    return 0
                # Parquet and R2 support are loaded only when there is something to merge.
                from app.services.intraday_partitions import (
                    IntradayStorageError,
                    delete_superseded,
                )
                from app.services.normalize.intraday import canonical_publisher
                from app.services.panel_partitions import PanelStorageError

                merges = await _merges(session, intraday, panel)
                await session.commit()
                publisher = canonical_publisher()
                skipped: set[str] = set()
                for merge in merges:
                    dataset_key = merge.dataset_key
                    if dataset_key in skipped:
                        continue
                    if await _deliveries_waiting(session, dataset_key):
                        skipped.add(dataset_key)
                        await session.commit()
                        continue
                    locked = await session.scalar(
                        text("SELECT pg_try_advisory_lock(hashtext(:dataset_key))"),
                        {"dataset_key": dataset_key},
                    )
                    await session.commit()
                    if not locked:
                        skipped.add(dataset_key)
                        continue
                    try:
                        superseded = await merge.run(session, publisher)
                        await session.commit()
                    except (IntradayStorageError, PanelStorageError) as exc:
                        # This month waits for its pending delivery; others can go on.
                        await session.rollback()
                        logger.warning("Month not merged (%s %s): %s", dataset_key, merge.name, exc)
                        continue
                    except ObjectStorageError as exc:
                        await session.rollback()
                        logger.warning("Month merge pass stopped by object storage: %s", exc)
                        break
                    finally:
                        await session.execute(
                            text("SELECT pg_advisory_unlock(hashtext(:dataset_key))"),
                            {"dataset_key": dataset_key},
                        )
                        await session.commit()
                    await asyncio.to_thread(delete_superseded, publisher, superseded)
                    merged += 1
    finally:
        await engine.dispose()
    return merged
