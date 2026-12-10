"""The unused WTX calendar market row is removed; a WTX calendar stops the upgrade."""

import subprocess

import pytest
from sqlalchemy import text

from tests.migration_database import get_active_migration_database_factory, run_alembic

PREVIOUS = "f2b4d6a8c0e1"
REVISION = "a3c5e7f9b1d2"


async def _markets(engine) -> dict[str, str]:
    async with engine.connect() as connection:
        rows = await connection.execute(text("SELECT market, display_name FROM calendar_market"))
        return dict(rows.tuples().all())


@pytest.mark.asyncio
async def test_upgrade_removes_only_wtx_and_downgrade_restores_it():
    async with get_active_migration_database_factory().clone(
        "e0649188f071", "remove_wtx_calendar_market"
    ) as (url, engine):
        await run_alembic(url, PREVIOUS)
        before = await _markets(engine)
        assert before["WTX"] == "臺灣期貨"

        await run_alembic(url, REVISION)
        after = await _markets(engine)
        assert "WTX" not in after
        assert after == {market: name for market, name in before.items() if market != "WTX"}

        await run_alembic(url, PREVIOUS, command="downgrade")
        assert await _markets(engine) == before


@pytest.mark.asyncio
async def test_upgrade_stops_when_wtx_still_has_a_calendar_revision():
    async with get_active_migration_database_factory().clone(
        "e0649188f071", "remove_wtx_calendar_market_used"
    ) as (url, engine):
        await run_alembic(url, PREVIOUS)
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO calendar_year_revision "
                    "(id, market, year, revision, status, expected_days, actual_days, timezone, "
                    "source_kind, created_at, updated_at) VALUES "
                    "(gen_random_uuid(), 'WTX', 2026, 1, 'draft', 365, 365, 'Asia/Taipei', "
                    "'manual', now(), now())"
                )
            )

        with pytest.raises(subprocess.CalledProcessError) as failure:
            await run_alembic(url, REVISION)

        assert "calendar_year_revision still has 1 row(s) for calendar market WTX" in (
            failure.value.stderr
        )
        assert "WTX" in await _markets(engine)
