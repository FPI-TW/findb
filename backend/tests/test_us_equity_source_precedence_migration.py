"""Both US equity datasets declare the precedence their rows already carry."""

import json

import pytest
from sqlalchemy import text

from tests.migration_database import get_active_migration_database_factory, run_alembic

PREVIOUS = "b7d9e1f3a5c8"
REVISION = "741a8915182d"
DECLARED = {"fmp": 1, "twelve_data": 1000}
KEYS = ("us_equity_eod", "us_equity_fmp_eod", "hk_equity_eod")


async def _precedence(engine) -> dict[str, object]:
    async with engine.connect() as db:
        rows = await db.execute(
            text(
                "SELECT dataset_key, config -> 'source_precedence' FROM dataset_registry "
                "WHERE dataset_key = ANY(:keys)"
            ),
            {"keys": list(KEYS)},
        )
        return dict(rows.all())


async def _set(engine, values: dict[str, object | None]) -> None:
    async with engine.begin() as db:
        for key, precedence in values.items():
            config = {"schema_id": "market_eod"}
            if precedence is not None:
                config["source_precedence"] = precedence
            await db.execute(
                text(
                    "INSERT INTO dataset_registry(dataset_key,name,asset_class,market,"
                    "frequency,is_active,config,created_at,updated_at) VALUES "
                    "(:key,:key,'equity','US','daily',true,CAST(:config AS jsonb),now(),now()) "
                    "ON CONFLICT (dataset_key) DO UPDATE SET config = EXCLUDED.config"
                ),
                {"key": key, "config": json.dumps(config)},
            )


@pytest.mark.asyncio
async def test_both_datasets_declare_the_stored_priorities_and_downgrade_restores_them():
    async with get_active_migration_database_factory().clone(
        "e0649188f071", "us_equity_precedence"
    ) as (url, engine):
        await run_alembic(url, PREVIOUS)
        before = {
            "us_equity_eod": None,
            "us_equity_fmp_eod": ["twelve_data", "fmp"],
            # Another dataset is never touched.
            "hk_equity_eod": {"factset": -1, "twelve_data": 0},
        }
        await _set(engine, before)

        await run_alembic(url, REVISION)
        assert await _precedence(engine) == {
            "us_equity_eod": DECLARED,
            "us_equity_fmp_eod": DECLARED,
            "hk_equity_eod": {"factset": -1, "twelve_data": 0},
        }

        await run_alembic(url, PREVIOUS, command="downgrade")
        assert await _precedence(engine) == before


@pytest.mark.asyncio
async def test_an_operators_own_precedence_is_kept_both_ways():
    async with get_active_migration_database_factory().clone(
        "e0649188f071", "us_equity_precedence_operator"
    ) as (url, engine):
        await run_alembic(url, PREVIOUS)
        own = {
            "us_equity_eod": ["twelve_data"],
            "us_equity_fmp_eod": ["fmp", "twelve_data"],
            "hk_equity_eod": None,
        }
        await _set(engine, own)

        await run_alembic(url, REVISION)
        assert await _precedence(engine) == own

        await run_alembic(url, PREVIOUS, command="downgrade")
        assert await _precedence(engine) == own
