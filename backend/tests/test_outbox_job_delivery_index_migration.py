"""Outbox rows get a job and delivery index; downgrade removes only that index (#894)."""

import pytest
from sqlalchemy import text

from tests.migration_database import get_active_migration_database_factory, run_alembic

PREVIOUS = "ff42ba86adc0"
REVISION = "c4e8a2d6f1b3"


async def _index(engine) -> str | None:
    async with engine.connect() as connection:
        return await connection.scalar(
            text(
                "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' "
                "AND tablename = 'normalization_outbox' "
                "AND indexname = 'idx_normalization_outbox_job_delivery'"
            )
        )


@pytest.mark.asyncio
async def test_upgrade_indexes_outbox_by_job_and_delivery_and_downgrade_drops_it():
    async with get_active_migration_database_factory().clone(
        "e0649188f071", "outbox_job_delivery"
    ) as (url, engine):
        await run_alembic(url, PREVIOUS)
        assert await _index(engine) is None

        await run_alembic(url, REVISION)
        assert await _index(engine) == (
            "CREATE INDEX idx_normalization_outbox_job_delivery ON public.normalization_outbox "
            "USING btree (job_id, delivery_id)"
        )

        await run_alembic(url, PREVIOUS, command="downgrade")
        assert await _index(engine) is None
