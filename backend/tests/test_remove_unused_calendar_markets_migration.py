"""Unused calendar market rows are removed; a calendar under one of them stops the upgrade."""

import subprocess

import pytest
from sqlalchemy import text

from tests.migration_database import get_active_migration_database_factory, run_alembic

PREVIOUS = "f2b4d6a8c0e1"
REVISION = "a3c5e7f9b1d2"
REMOVED = {"DE", "FX", "GLOBAL", "IN", "JP", "SE", "WTX"}
KEPT = {"CN", "CRYPTO", "HK", "MACRO", "TW", "US"}


async def _markets(engine) -> dict[str, tuple]:
    async with engine.connect() as connection:
        rows = await connection.execute(
            text(
                "SELECT market, display_name, timezone, weekend_days, default_session_open, "
                "default_session_close, active FROM calendar_market"
            )
        )
        return {row[0]: tuple(row[1:]) for row in rows}


@pytest.mark.asyncio
async def test_upgrade_removes_only_the_unused_markets_and_downgrade_restores_them():
    async with get_active_migration_database_factory().clone(
        "e0649188f071", "remove_unused_calendar_markets"
    ) as (url, engine):
        await run_alembic(url, PREVIOUS)
        before = await _markets(engine)
        assert set(before) == REMOVED | KEPT

        await run_alembic(url, REVISION)
        after = await _markets(engine)
        assert set(after) == KEPT
        assert after == {market: before[market] for market in KEPT}

        await run_alembic(url, PREVIOUS, command="downgrade")
        assert await _markets(engine) == before


@pytest.mark.asyncio
async def test_upgrade_stops_when_a_removed_market_still_has_a_calendar_revision():
    async with get_active_migration_database_factory().clone(
        "e0649188f071", "remove_unused_calendar_markets_used"
    ) as (url, engine):
        await run_alembic(url, PREVIOUS)
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO calendar_year_revision "
                    "(id, market, year, revision, status, expected_days, actual_days, timezone, "
                    "source_kind, created_at, updated_at) VALUES "
                    "(gen_random_uuid(), 'JP', 2026, 1, 'draft', 365, 365, 'Asia/Tokyo', "
                    "'manual', now(), now())"
                )
            )
        before = await _markets(engine)

        with pytest.raises(subprocess.CalledProcessError) as failure:
            await run_alembic(url, REVISION)

        assert "calendar_year_revision still has rows for calendar markets: JP (1)" in (
            failure.value.stderr
        )
        assert await _markets(engine) == before
