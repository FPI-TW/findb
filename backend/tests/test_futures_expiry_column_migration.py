"""The retired futures expiry date leaves the schema; downgrade restores it empty (#733)."""

import pytest
from sqlalchemy import text

from tests.migration_database import get_active_migration_database_factory, run_alembic

PREVIOUS = "e8a4c2f6b1d9"
REVISION = "7f2aee5ed129"


async def _schema(engine) -> tuple[str | None, str | None]:
    async with engine.connect() as connection:
        column = await connection.scalar(
            text(
                "SELECT data_type FROM information_schema.columns WHERE table_schema = 'public' "
                "AND table_name = 'futures_contract' AND column_name = 'expiry_date'"
            )
        )
        index = await connection.scalar(
            text(
                "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' "
                "AND tablename = 'futures_contract' AND indexname = 'idx_futures_expiry'"
            )
        )
        return column, index


INDEX = "CREATE INDEX idx_futures_expiry ON public.futures_contract USING btree (expiry_date)"


@pytest.mark.asyncio
async def test_upgrade_drops_the_expiry_column_and_downgrade_restores_it():
    async with get_active_migration_database_factory().clone("e0649188f071", "futures_expiry") as (
        url,
        engine,
    ):
        await run_alembic(url, PREVIOUS)
        assert await _schema(engine) == ("date", INDEX)

        await run_alembic(url, REVISION)
        assert await _schema(engine) == (None, None)

        await run_alembic(url, PREVIOUS, command="downgrade")
        assert await _schema(engine) == ("date", INDEX)
