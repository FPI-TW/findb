"""The metric publisher's empty-snapshot and DQ-error counts get partial indexes (#725)."""

import pytest
from sqlalchemy import text

from tests.migration_database import get_active_migration_database_factory, run_alembic

PREVIOUS = "6c4672ffadf3"
REVISION = "b3d9f1a7c2e4"


async def _indexes(engine) -> dict[str, str]:
    async with engine.connect() as connection:
        rows = await connection.execute(
            text(
                "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public' "
                "AND indexname IN ('idx_run_empty_snapshot', 'idx_dq_error_created')"
            )
        )
        return dict(rows.tuples().all())


@pytest.mark.asyncio
async def test_upgrade_indexes_the_counted_rows_and_downgrade_drops_them():
    async with get_active_migration_database_factory().clone(
        "1587769858c0", "metric_publisher"
    ) as (url, engine):
        await run_alembic(url, PREVIOUS)
        assert await _indexes(engine) == {}

        await run_alembic(url, REVISION)
        assert await _indexes(engine) == {
            "idx_run_empty_snapshot": (
                "CREATE INDEX idx_run_empty_snapshot ON public.ingestion_run USING btree "
                "(COALESCE(completed_at, started_at)) "
                "WHERE ((is_rerun IS FALSE) AND (total_records = 0))"
            ),
            "idx_dq_error_created": (
                "CREATE INDEX idx_dq_error_created ON public.dq_issue USING btree (created_at) "
                "WHERE ((severity)::text = 'error'::text)"
            ),
        }

        await run_alembic(url, PREVIOUS, command="downgrade")
        assert await _indexes(engine) == {}
