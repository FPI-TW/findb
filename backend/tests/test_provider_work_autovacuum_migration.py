"""Provider work delivery tables vacuum on a fixed row count; downgrade restores the defaults."""

import pytest
from sqlalchemy import text

from tests.migration_database import get_active_migration_database_factory, run_alembic

PREVIOUS = "e3a5c7d9f1b4"
REVISION = "f2b4d6a8c0e1"
SETTINGS = {
    "autovacuum_vacuum_scale_factor": "0",
    "autovacuum_vacuum_threshold": "1000",
    "autovacuum_vacuum_insert_scale_factor": "0",
    "autovacuum_vacuum_insert_threshold": "1000",
}


async def _settings(engine) -> dict[str, dict[str, str]]:
    async with engine.connect() as connection:
        rows = await connection.execute(
            text(
                "SELECT relname, reloptions FROM pg_class "
                "WHERE relnamespace = 'public'::regnamespace "
                "AND relname IN ('provider_work_prepared', 'provider_work_receipt')"
            )
        )
        return {
            name: dict(option.split("=", 1) for option in options or []) for name, options in rows
        }


@pytest.mark.asyncio
async def test_upgrade_sets_fixed_vacuum_thresholds_and_downgrade_restores_defaults():
    async with get_active_migration_database_factory().clone(
        "e0649188f071", "provider_work_autovacuum"
    ) as (url, engine):
        await run_alembic(url, PREVIOUS)
        unset = {"provider_work_prepared": {}, "provider_work_receipt": {}}
        assert await _settings(engine) == unset

        await run_alembic(url, REVISION)
        assert await _settings(engine) == {
            "provider_work_prepared": SETTINGS,
            "provider_work_receipt": SETTINGS,
        }

        await run_alembic(url, PREVIOUS, command="downgrade")
        assert await _settings(engine) == unset
