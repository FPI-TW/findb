"""``panel_partition`` is created by its migration and kept while it indexes objects."""

import subprocess
from datetime import date, datetime, timezone

import pytest
from sqlalchemy import text

from tests.migration_database import get_active_migration_database_factory, run_alembic

PREVIOUS = "c4e8a2d6f1b3"
REVISION = "d1f3a5c7e9b2"
DIGEST = "a" * 64


async def _table_exists(engine) -> bool:
    async with engine.connect() as connection:
        return bool(await connection.scalar(text("SELECT to_regclass('public.panel_partition')")))


async def _insert(engine, *, row_count: int, object_key: str | None) -> None:
    now = datetime(2026, 12, 8, 14, tzinfo=timezone.utc)
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "INSERT INTO dataset_registry "
                "(dataset_key, name, asset_class, market, frequency, is_active, "
                "created_at, updated_at) "
                "VALUES ('tw_market_panel_late', 'panels', 'equity', 'TW', 'daily', true, "
                ":now, :now) ON CONFLICT DO NOTHING"
            ),
            {"now": now},
        )
        await connection.execute(
            text(
                "INSERT INTO panel_partition (dataset_key, table_name, data_date, row_count, "
                "source, rows_digest, layout_sha256, mapping_sha256, source_raw_sha256, "
                "source_rows_sha256, "
                "source_fetched_at, source_published_at, object_layout, object_key, object_etag, "
                "created_at, updated_at) VALUES ('tw_market_panel_late', 'margin_transactions', "
                ":data_date, :row_count, 'finlab', :digest, :digest, :digest, :digest, :digest, "
                ":now, :now, "
                ":layout, :object_key, :etag, :now, :now)"
            ),
            {
                "data_date": date(2026, 12, 8),
                "row_count": row_count,
                "digest": DIGEST,
                "now": now,
                "layout": None if object_key is None else "day",
                "object_key": object_key,
                "etag": None if object_key is None else "v1",
            },
        )


@pytest.mark.asyncio
async def test_upgrade_creates_the_index_and_downgrade_removes_it_only_while_empty():
    async with get_active_migration_database_factory().clone("e0649188f071", "panel_partition") as (
        url,
        engine,
    ):
        await run_alembic(url, PREVIOUS)
        assert not await _table_exists(engine)

        await run_alembic(url, REVISION)
        assert await _table_exists(engine)
        # A date with rows names its object; a date published without rows names none.
        with pytest.raises(Exception, match="panel_partition_object_matches_rows"):
            await _insert(engine, row_count=3, object_key=None)
        with pytest.raises(Exception, match="panel_partition_object_matches_rows"):
            await _insert(engine, row_count=0, object_key="panel/v1/x/part.parquet")
        await _insert(engine, row_count=0, object_key=None)

        with pytest.raises(subprocess.CalledProcessError) as blocked:
            await run_alembic(url, PREVIOUS, command="downgrade")
        assert "downgrade is blocked" in blocked.value.stderr
        assert await _table_exists(engine)

        async with engine.begin() as connection:
            await connection.execute(text("DELETE FROM panel_partition"))
        await run_alembic(url, PREVIOUS, command="downgrade")
        assert not await _table_exists(engine)
