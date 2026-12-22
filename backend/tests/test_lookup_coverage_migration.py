"""Projection backfill, cutover, correction and downgrade on a real PostgreSQL schema."""

from datetime import date

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.registry import DatasetRegistry, IngestionRun
from app.utils import uuid7
from tests.intraday_support import Stores, bars
from tests.migration_database import get_active_migration_database_factory, run_alembic
from tests.test_serve_api import dataset, eod, instrument, intraday_dataset
from tests.test_serve_intraday import stored_day


@pytest.mark.asyncio
async def test_lookup_migration_backfills_existing_days_and_tracks_owner_changes():
    before = "567a2df20b6e"
    revision = "c9a3e7b21f06"
    async with get_active_migration_database_factory().clone("741a8915182d", "lookup") as (
        url,
        engine,
    ):
        await run_alembic(url, before)
        twelve, fmp = "us_equity_eod", "us_equity_fmp_eod"
        intraday = "tw_equity_bar_1m"
        member = uuid7()
        first, middle, last = date(2026, 7, 20), date(2026, 7, 21), date(2026, 7, 22)
        async with AsyncSession(engine, expire_on_commit=False) as db:
            for key in (twelve, fmp, intraday):
                if not await db.get(DatasetRegistry, key):
                    db.add(
                        intraday_dataset(key, "bar_1m")
                        if key == intraday
                        else dataset(key, market="US", asset_class="equity", schema_id="market_eod")
                    )
            db.add(instrument(member, "LKPTEST", market="US"))
            await db.flush()
            runs = {twelve: uuid7(), fmp: uuid7()}
            for key, run_id in runs.items():
                db.add(
                    IngestionRun(
                        run_id=run_id,
                        dataset_key=key,
                        source="test",
                        status="completed",
                        raw_records=1,
                        total_records=1,
                        success_records=1,
                        failed_records=0,
                    )
                )
            await db.flush()
            for day in (middle, last):
                bar = eod(member, day)
                bar.run_id = runs[twelve]
                db.add(bar)
            await stored_day(db, Stores(), intraday, bars(day=first))

        await run_alembic(url, revision)
        async with engine.begin() as conn:

            async def ranges():
                return (
                    await conn.execute(
                        text("""
                    SELECT dataset_key,first_date,latest_date FROM lookup_coverage
                    WHERE member IN (:member,'2330') ORDER BY dataset_key
                """),
                        {"member": str(member)},
                    )
                ).all()

            assert await ranges() == [(intraday, first, first), (twelve, middle, last)]
            async with AsyncSession(conn) as db:
                older = eod(member, first)
                older.run_id = runs[twelve]
                db.add(older)
                await db.flush()
                assert await ranges() == [(intraday, first, first), (twelve, first, last)]
                # Replace the interior day, then both endpoints. Removing the last
                # Twelve Data day must not leave a phantom instrument.
                for day in (middle, last, first):
                    await db.execute(
                        text(
                            "UPDATE market_data_eod SET run_id=:run WHERE trade_date=:day AND instrument_id=:id"
                        ),
                        {"id": member, "day": day, "run": runs[fmp]},
                    )
                    if day == last:
                        assert await ranges() == [
                            (intraday, first, first),
                            (twelve, first, first),
                            (fmp, middle, last),
                        ]
                assert await ranges() == [(intraday, first, first), (fmp, first, last)]
                await db.execute(text("DELETE FROM intraday_partition WHERE symbol='2330'"))
                await db.execute(
                    text("DELETE FROM market_data_eod WHERE instrument_id=:id"), {"id": member}
                )
                assert await ranges() == []
                await db.commit()
        await run_alembic(url, before, command="downgrade")
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT to_regclass('lookup_coverage')")) is None
            assert (
                await conn.scalar(
                    text("SELECT count(*) FROM pg_trigger WHERE tgname='track_coverage'")
                )
                == 0
            )
