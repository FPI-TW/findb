"""In-flight runs get a partial index, and downgrade removes only that index (#791)."""

import pytest
from sqlalchemy import text

from tests.migration_database import get_active_migration_database_factory, run_alembic

PREVIOUS = "21e8f89c680b"
REVISION = "6c4672ffadf3"


async def _index(engine) -> str | None:
    async with engine.connect() as connection:
        return await connection.scalar(
            text(
                "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' "
                "AND tablename = 'ingestion_run' AND indexname = 'idx_run_active'"
            )
        )


@pytest.mark.asyncio
async def test_upgrade_indexes_in_flight_runs_and_downgrade_drops_it():
    async with get_active_migration_database_factory().clone("1587769858c0", "active_run") as (
        url,
        engine,
    ):
        await run_alembic(url, PREVIOUS)
        assert await _index(engine) is None

        await run_alembic(url, REVISION)
        assert await _index(engine) == (
            "CREATE INDEX idx_run_active ON public.ingestion_run USING btree (run_id) "
            "WHERE ((status)::text <> ALL ((ARRAY['completed'::character varying, "
            "'completed_with_errors'::character varying, 'failed'::character varying, "
            "'cancelled'::character varying])::text[]))"
        )

        await run_alembic(url, PREVIOUS, command="downgrade")
        assert await _index(engine) is None
