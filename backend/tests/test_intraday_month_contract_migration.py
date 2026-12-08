"""The intraday datasets accept month deliveries; downgrade restores version 1 alone (#731)."""

import json

import pytest
from sqlalchemy import text

from tests.migration_database import get_active_migration_database_factory, run_alembic

PREVIOUS = "17f1a045f163"
REVISION = "ff42ba86adc0"
KEYS = ("tw_equity_bar_1m", "tw_etf_bar_1m", "tw_equity_tick", "tw_etf_tick", "tw_equity_eod")


def _config(versions: list[int], schema_id: str = "intraday_partition") -> str:
    return json.dumps(
        {
            "schema_id": schema_id,
            "accepted_schema_versions": versions,
            "current_schema_version": 1,
            "defaults": {"market": "TW", "asset_class": "equity", "record_kind": "bar_1m"},
        }
    )


async def _versions(engine) -> dict[str, list[int]]:
    async with engine.connect() as db:
        rows = await db.execute(
            text(
                "SELECT dataset_key, config -> 'accepted_schema_versions' FROM dataset_registry "
                "WHERE dataset_key = ANY(:keys)"
            ),
            {"keys": list(KEYS)},
        )
        return {key: versions for key, versions in rows}


@pytest.mark.asyncio
async def test_intraday_datasets_accept_months_and_downgrade_restores_days():
    async with get_active_migration_database_factory().clone(
        "e0649188f071", "intraday_month_contract"
    ) as (url, engine):
        await run_alembic(url, PREVIOUS)
        async with engine.begin() as db:
            for key, config in (
                ("tw_equity_bar_1m", _config([1])),
                ("tw_etf_bar_1m", _config([1])),
                ("tw_equity_tick", _config([1])),
                # An operator's own declaration is left as it is.
                ("tw_etf_tick", _config([1, 3])),
                # Another contract is never touched.
                ("tw_equity_eod", _config([1], "market_eod")),
            ):
                await db.execute(
                    text(
                        "INSERT INTO dataset_registry(dataset_key,name,asset_class,market,"
                        "frequency,is_active,config,created_at,updated_at) VALUES "
                        "(:key,:key,'equity','TW','minute',true,CAST(:config AS jsonb),now(),now()) "
                        "ON CONFLICT (dataset_key) DO UPDATE SET config = EXCLUDED.config"
                    ),
                    {"key": key, "config": config},
                )

        await run_alembic(url, REVISION)
        assert await _versions(engine) == {
            "tw_equity_bar_1m": [1, 2],
            "tw_etf_bar_1m": [1, 2],
            "tw_equity_tick": [1, 2],
            "tw_etf_tick": [1, 3],
            "tw_equity_eod": [1],
        }

        await run_alembic(url, PREVIOUS, command="downgrade")
        assert await _versions(engine) == {
            "tw_equity_bar_1m": [1],
            "tw_etf_bar_1m": [1],
            "tw_equity_tick": [1],
            "tw_etf_tick": [1, 3],
            "tw_equity_eod": [1],
        }
