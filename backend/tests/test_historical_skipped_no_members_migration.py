"""A historical item may end ``skipped_no_members``; downgrade keeps such items (#731)."""

import subprocess
from datetime import date

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.utils import uuid7
from tests.migration_database import get_active_migration_database_factory, run_alembic

PREVIOUS = "b3d9f1a7c2e4"
REVISION = "e8a4c2f6b1d9"
FIRST, SECOND = date(2026, 10, 14), date(2026, 10, 15)


async def _item(engine, request_id, day: date, status: str) -> None:
    async with engine.begin() as db:
        await db.execute(
            text(
                "INSERT INTO historical_backfill_item(item_id,request_id,trade_date,status) "
                "VALUES(:item,:request,:day,:status)"
            ),
            {"item": uuid7(), "request": request_id, "day": day, "status": status},
        )


@pytest.mark.asyncio
async def test_skipped_no_members_status_and_its_downgrade():
    async with get_active_migration_database_factory().clone(
        "e0649188f071", "historical_skipped_no_members"
    ) as (url, engine):
        await run_alembic(url, PREVIOUS)
        request_id = uuid7()
        async with engine.begin() as db:
            await db.execute(
                text(
                    "INSERT INTO dataset_registry(dataset_key,name,asset_class,market,frequency,is_active,config,created_at,updated_at) VALUES ('tw_equity_bar_1m','TW','equity','TW','intraday',true,'{}',now(),now()) ON CONFLICT DO NOTHING"
                )
            )
            await db.execute(
                text(
                    "INSERT INTO historical_backfill_request(request_id,request_key,provider,dataset_key,market,start_date,end_date,status,created_by,created_at,updated_at) "
                    "VALUES(:request,'intraday-gaps','finlab','tw_equity_bar_1m','TW','2026-10-14','2026-10-15','completed','owner',now(),now())"
                ),
                {"request": request_id},
            )
        with pytest.raises(IntegrityError):
            await _item(engine, request_id, FIRST, "skipped_no_members")

        await run_alembic(url, REVISION)
        await _item(engine, request_id, FIRST, "skipped_no_members")
        with pytest.raises(IntegrityError):
            await _item(engine, request_id, SECOND, "skipped")

        # The older constraint cannot keep the item, so downgrade refuses.
        with pytest.raises(subprocess.CalledProcessError) as refused:
            await run_alembic(url, PREVIOUS, command="downgrade")
        assert "skipped for no members" in refused.value.stderr
        async with engine.begin() as db:
            await db.execute(text("DELETE FROM historical_backfill_item"))
        await run_alembic(url, PREVIOUS, command="downgrade")
        with pytest.raises(IntegrityError):
            await _item(engine, request_id, FIRST, "skipped_no_members")
        await _item(engine, request_id, FIRST, "skipped_calendar")
