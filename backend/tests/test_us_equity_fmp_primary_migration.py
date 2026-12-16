"""FMP's US equity dataset moves to its own lane, schedule and control binding (#932)."""

import json
import subprocess
from importlib import import_module
from uuid import uuid4

import pytest
from sqlalchemy import text

from tests.migration_database import get_active_migration_database_factory, run_alembic

module = import_module("migrations.versions.a4c6e8f0b2d5_us_equity_fmp_primary")
PREVIOUS = module.down_revision
REVISION = module.revision
DATASET = "us_equity_fmp_eod"
CONTROL = "full_market_fmp_v1"
CONFIG = text("SELECT config FROM dataset_registry WHERE dataset_key = :key")
BOUND = text(
    "SELECT dataset_key FROM scheduler_dataset WHERE scheduler_key = :key ORDER BY dataset_key"
)
LANES = text(
    "SELECT stable_key, lane FROM provider_work WHERE provider = 'fmp' ORDER BY stable_key"
)
UNTOUCHED = text(
    "SELECT (SELECT config FROM dataset_registry WHERE dataset_key = 'us_equity_eod'), "
    "(SELECT row_to_json(c)::text FROM scheduler_control c "
    "WHERE c.scheduler_key = 'full_market_twelve_data_v1')"
)


async def _work(db, key: str, *, dataset: str = DATASET, state: str, lane: str = "default"):
    work_id = uuid4()
    await db.execute(
        text(
            "INSERT INTO provider_work(work_id,environment,provider,lane,stable_key,kind,"
            "dataset_key,scope,state,created_at) VALUES (:id,'staging','fmp',:lane,:key,"
            "'historical',:dataset,'{}'::jsonb,:state,now())"
        ),
        {"id": work_id, "lane": lane, "key": key, "dataset": dataset, "state": state},
    )
    return work_id


async def _attempt(db, work_id, state: str):
    attempt_id = uuid4()
    await db.execute(
        text(
            "INSERT INTO provider_work_attempt(attempt_id,work_id,attempt_number,state,"
            "not_before,drain_only) VALUES (:id,:work,1,:state,now(),false)"
        ),
        {"id": attempt_id, "work": work_id, "state": state},
    )
    return attempt_id


async def _owner(db, lane: str, *, attempt_id=None, generation: int = 0) -> None:
    await db.execute(
        text(
            "INSERT INTO provider_work_owner(environment,provider,lane,attempt_id,generation) "
            "VALUES ('staging','fmp',:lane,:attempt,:generation) "
            "ON CONFLICT (environment,provider,lane) DO UPDATE SET "
            "attempt_id = EXCLUDED.attempt_id, generation = EXCLUDED.generation"
        ),
        {"lane": lane, "attempt": attempt_id, "generation": generation},
    )


@pytest.mark.asyncio
async def test_upgrade_moves_the_dataset_and_downgrade_restores_it():
    async with get_active_migration_database_factory().clone(
        "e0649188f071", "us_equity_fmp_primary"
    ) as (url, engine):
        await run_alembic(url, PREVIOUS)
        async with engine.begin() as db:
            # Finished and never-started work of the dataset, and an index backfill.
            await _work(db, "equity-done", state="completed")
            queued = await _work(db, "equity-queued", state="queued")
            await _attempt(db, queued, "queued")
            await _work(db, "index-queued", dataset="us_index_eod", state="queued")
            original = (await db.execute(CONFIG, {"key": DATASET})).scalar_one()
            bound = list(await db.scalars(BOUND, {"key": CONTROL}))
            untouched = (await db.execute(UNTOUCHED)).one()
            report, updates, _ = await db.run_sync(module.inspect)
        assert DATASET not in bound and "full_market" not in original
        assert {r["key"]: r["status"] for r in report}[DATASET] == "known_old_default"
        assert [row["key"] for row in updates if row["key"] == DATASET] == [DATASET]

        await run_alembic(url, REVISION)
        async with engine.connect() as db:
            config = (await db.execute(CONFIG, {"key": DATASET})).scalar_one()
            # Only the schedule's clock and the Full declaration differ.
            assert config == {
                **original,
                "full_market": {
                    "enabled": False,
                    "required": True,
                    "activation_date": None,
                    "calendar_market": "US",
                },
                "delivery_expectation": {
                    **original["delivery_expectation"],
                    "schedule": {
                        **original["delivery_expectation"]["schedule"],
                        "timezone": "America/New_York",
                        "local_time": "17:30:00",
                        "target_date_lag_days": 0,
                        "expected_sources": ["fmp"],
                    },
                },
            }
            assert list(await db.scalars(BOUND, {"key": CONTROL})) == sorted([*bound, DATASET])
            assert dict((await db.execute(LANES)).all()) == {
                "equity-done": "equity",
                "equity-queued": "equity",
                "index-queued": "default",
            }
            # Twelve Data's dataset and control are left as the inspection accepts them.
            assert (await db.execute(UNTOUCHED)).one() == untouched
            report, updates, controls = await db.run_sync(module.inspect)
        assert all(row["status"] == "already_compliant" for row in report)
        assert updates == [] and controls == []

        await run_alembic(url, PREVIOUS, command="downgrade")
        async with engine.connect() as db:
            assert (await db.execute(CONFIG, {"key": DATASET})).scalar_one() == original
            assert list(await db.scalars(BOUND, {"key": CONTROL})) == bound
            assert set(dict((await db.execute(LANES)).all()).values()) == {"default"}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["running", "owned", "started"])
async def test_upgrade_refuses_work_the_default_consumer_still_holds_or_began(case):
    async with get_active_migration_database_factory().clone(
        "e0649188f071", f"us_equity_fmp_primary_{case}"
    ) as (url, engine):
        await run_alembic(url, PREVIOUS)
        async with engine.begin() as db:
            if case == "running":
                await _work(db, "equity", state="running")
            elif case == "owned":
                work = await _work(db, "equity", state="queued")
                await _owner(db, "default", attempt_id=await _attempt(db, work, "queued"))
            else:
                # Its round's progress is in the default consumer's local state.
                work = await _work(db, "equity", state="queued")
                await _attempt(db, work, "retry_wait")
        with pytest.raises(subprocess.CalledProcessError) as refused:
            await run_alembic(url, REVISION)
        assert "default lane" in refused.value.stderr
        async with engine.connect() as db:
            assert dict((await db.execute(LANES)).all()) == {"equity": "default"}
            assert "full_market" not in (await db.execute(CONFIG, {"key": DATASET})).scalar_one()


@pytest.mark.asyncio
async def test_an_operators_schedule_is_never_replaced():
    async with get_active_migration_database_factory().clone(
        "e0649188f071", "us_equity_fmp_primary_operator"
    ) as (url, engine):
        await run_alembic(url, PREVIOUS)
        async with engine.begin() as db:
            await db.execute(
                text(
                    "UPDATE dataset_registry SET config = jsonb_set(config, "
                    "'{delivery_expectation,schedule,local_time}', '\"18:00:00\"') "
                    "WHERE dataset_key = :key"
                ),
                {"key": DATASET},
            )
            own = (await db.execute(CONFIG, {"key": DATASET})).scalar_one()
            report, _, _ = await db.run_sync(module.inspect)
        assert {r["key"]: r["status"] for r in report}[DATASET] == "unknown_difference"
        with pytest.raises(subprocess.CalledProcessError) as refused:
            await run_alembic(url, REVISION)
        assert "unknown differences" in refused.value.stderr
        async with engine.connect() as db:
            assert (await db.execute(CONFIG, {"key": DATASET})).scalar_one() == own


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["enabled", "lane_used"])
async def test_downgrade_refuses_once_the_feed_or_its_lane_was_used(case):
    async with get_active_migration_database_factory().clone(
        "e0649188f071", f"us_equity_fmp_primary_down_{case}"
    ) as (url, engine):
        await run_alembic(url, REVISION)
        async with engine.begin() as db:
            if case == "enabled":
                # An Owner start enables the declaration; the rows it leaves stay.
                enabled = {**module.FULL_MARKET, "enabled": True, "activation_date": "2026-12-17"}
                await db.execute(
                    text(
                        "UPDATE dataset_registry SET config = jsonb_set(config, '{full_market}', "
                        "CAST(:declared AS jsonb)) WHERE dataset_key = :key"
                    ),
                    {"declared": json.dumps(enabled), "key": DATASET},
                )
            else:
                await _owner(db, "equity", generation=1)
        with pytest.raises(subprocess.CalledProcessError) as refused:
            await run_alembic(url, PREVIOUS, command="downgrade")
        reason = "unknown differences" if case == "enabled" else "equity lane was used"
        assert reason in refused.value.stderr
        async with engine.connect() as db:
            assert DATASET in list(await db.scalars(BOUND, {"key": CONTROL}))
