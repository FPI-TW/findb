"""Symbol change candidates migrate in and out unless the Owner decided one (#919)."""

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.registry import DatasetRegistry, UniverseRelease
from app.utils import utc_now, uuid7
from tests.migration_database import get_active_migration_database_factory, run_alembic
from tests.test_serve_api import dataset

BEFORE = "93eebf193729"
REVISION = "b4e7c2a9d1f6"


async def _candidate(engine, status: str) -> None:
    release_id = uuid7()
    async with AsyncSession(engine, expire_on_commit=False) as db:
        if not await db.get(DatasetRegistry, "us_equity_eod"):
            db.add(
                dataset("us_equity_eod", market="US", asset_class="equity", schema_id="market_eod")
            )
            await db.flush()
        db.add(
            UniverseRelease(
                release_id=release_id,
                dataset_key="us_equity_eod",
                provider="twelve_data",
                effective_date=date(2026, 12, 1),
                observed_at=utc_now(),
                source_timezone="America/New_York",
                evidence=[],
                member_sha256=release_id.hex * 2,
                semantic_member_sha256=release_id.hex * 2,
                member_count=1,
                change_count=0,
                change_ratio=Decimal(0),
                status="published",
            )
        )
        await db.commit()
    decided = status != "open"
    async with engine.begin() as conn:
        await conn.execute(
            text("""
                INSERT INTO symbol_change_candidate (
                    candidate_id, market, asset_class, exchange, old_symbol, new_symbol,
                    old_name, new_name, effective_date, provider, dataset_key,
                    previous_release_id, release_id, detected_at, status,
                    decided_by, decided_at, decision_note
                ) VALUES (
                    :id, 'US', 'equity', 'XNAS', 'OLDCO', 'NEWCO', 'Acme', 'Acme',
                    '2026-12-01', 'twelve_data', 'us_equity_eod', :release, :release, now(),
                    :status, :by, CASE WHEN :decided THEN now() END, :note
                )
            """),
            {
                "id": uuid7(),
                "release": release_id,
                "status": status,
                "by": "owner" if decided else None,
                "decided": decided,
                "note": "Different funds." if decided else None,
            },
        )


@pytest.mark.asyncio
async def test_open_candidates_downgrade_and_decided_ones_block_it():
    async with get_active_migration_database_factory().clone("741a8915182d", "candidates") as (
        url,
        engine,
    ):
        await run_alembic(url, REVISION)
        await _candidate(engine, "open")
        await run_alembic(url, BEFORE, command="downgrade")
        async with engine.connect() as conn:
            assert (
                await conn.scalar(text("SELECT to_regclass('public.symbol_change_candidate')"))
                is None
            )

        await run_alembic(url, REVISION)
        await _candidate(engine, "dismissed")
        with pytest.raises(Exception):
            await run_alembic(url, BEFORE, command="downgrade")
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT count(*) FROM symbol_change_candidate")) == 1
