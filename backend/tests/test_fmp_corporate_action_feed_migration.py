"""The corporate action feed joins the FMP control and widens its credential (7062738ebc37)."""

import json
import subprocess
from copy import deepcopy

import pytest
from sqlalchemy import text

from scripts.preflight_catalog_schedule import migration_module
from scripts.seed_data import DATASETS
from tests.migration_database import get_active_migration_database_factory, run_alembic

BEFORE = "c9a3e7b21f06"
REVISION = "7062738ebc37"
DATASET = "us_corporate_action"
FMP = ["hk_index_eod", "us_dollar_index_eod", "us_equity_fmp_eod", "us_index_eod"]
CONTROL = (
    "SELECT count(*), min(scheduled_local_time::text) FROM scheduler_control "
    "WHERE scheduler_key = 'full_market_fmp_v1'"
)


async def _client(db, label, scope, *, source="fmp", revoked=False):
    # Key hashes distinguish credentials even when operators reuse the Fetcher's name.
    await db.execute(
        text(
            "INSERT INTO source_client(client_id,name,owner,source_name,key_hash,allowed_datasets,"
            "rate_limit_requests,rate_limit_window,usage_count,created_at,updated_at,revoked_at) "
            "VALUES(gen_random_uuid(),'fetcher-fmp','deployment',:source,:hash,"
            "CAST(:scope AS jsonb),100,60,0,now(),now(),CASE WHEN :revoked THEN now() END)"
        ),
        dict(source=source, hash=label, scope=json.dumps(scope), revoked=revoked),
    )


async def _scopes(engine) -> dict[str, list[str]]:
    async with engine.connect() as db:
        rows = await db.execute(text("SELECT key_hash, allowed_datasets FROM source_client"))
        return dict(rows.all())


async def _report(engine) -> dict[str, str]:
    async with engine.connect() as db:
        report, _, _ = await db.run_sync(migration_module().inspect)
    return {f"{row['kind']}:{row['key']}": row["status"] for row in report}


def test_the_deploy_preflight_and_seed_inspect_this_revision() -> None:
    module = migration_module().previous

    assert module.revision == REVISION
    assert DATASET in module.FEEDS
    # Every earlier feed is still judged by the earlier revisions' frozen rules.
    assert set(module._previous_revision().FEEDS) < set(module.FEEDS)


@pytest.mark.asyncio
async def test_the_feed_joins_the_fmp_control_with_the_config_seed_declares():
    async with get_active_migration_database_factory().clone("741a8915182d", "ca_feed") as (
        url,
        engine,
    ):
        await run_alembic(url, BEFORE)
        async with engine.begin() as db:
            await _client(db, "managed", list(reversed(FMP)))
            await _client(db, "narrow", ["us_index_eod"])
            await _client(db, "wider", [*FMP, "us_equity_eod"])
            await _client(db, "retired", FMP, revoked=True)
            await _client(db, "other-provider", FMP, source="twelve_data")
            clock_before = (await db.execute(text(CONTROL))).one()
        # The deploy preflight runs the new inspection before the upgrade.
        assert all(status == "already_compliant" for status in (await _report(engine)).values())

        await run_alembic(url, REVISION)

        async with engine.connect() as db:
            row = (
                (
                    await db.execute(
                        text(
                            "SELECT name, description, asset_class, market, frequency, is_active, "
                            "config FROM dataset_registry WHERE dataset_key = :key"
                        ),
                        {"key": DATASET},
                    )
                )
                .one()
                ._mapping
            )
            bound = set(
                await db.scalars(
                    text(
                        "SELECT dataset_key FROM scheduler_dataset "
                        "WHERE scheduler_key = 'full_market_fmp_v1'"
                    )
                )
            )
            control = (await db.execute(text(CONTROL))).one()
        # Exactly what seed declares, so registry provisioning has nothing to repair.
        definition = next(item for item in DATASETS if item["dataset_key"] == DATASET)
        fields = ("name", "description", "asset_class", "market", "frequency")
        assert {field: row[field] for field in fields} == {
            field: definition[field] for field in fields
        }
        assert (row["asset_class"], row["market"], row["frequency"]) == ("equity", "US", "daily")
        assert row["is_active"] is True and row["config"] == definition["config"]
        assert row["config"]["schema_id"] == "corporate_action_calendar"
        # One FMP control, its clock unchanged, now holding the calendars too.
        assert DATASET in bound
        assert tuple(control) == tuple(clock_before)
        # Only a scope of exactly the four FMP datasets is widened; others stay.
        scopes = await _scopes(engine)
        assert scopes["managed"] == sorted([*FMP, DATASET])
        assert scopes["narrow"] == ["us_index_eod"]
        assert scopes["wider"] == [*FMP, "us_equity_eod"]
        assert scopes["retired"] == scopes["other-provider"] == FMP
        report = await _report(engine)
        assert report[f"dataset:{DATASET}"] == "already_compliant"
        assert all(status == "already_compliant" for status in report.values())

        # A clock this revision did not install is an unknown difference.
        changed = deepcopy(definition["config"])
        changed["delivery_expectation"]["schedule"]["local_time"] = "09:30:00"
        update = text(
            "UPDATE dataset_registry SET config = CAST(:config AS jsonb) WHERE dataset_key = :key"
        )
        async with engine.begin() as db:
            await db.execute(update, {"key": DATASET, "config": json.dumps(changed)})
        assert (await _report(engine))[f"dataset:{DATASET}"] == "unknown_difference"
        async with engine.begin() as db:
            await db.execute(update, {"key": DATASET, "config": json.dumps(definition["config"])})

        # Once the dataset has been used, a schema rollback would orphan its history.
        async with engine.begin() as db:
            await db.execute(
                text(
                    "INSERT INTO ingestion_run (run_id, dataset_key, source, status, raw_records, "
                    "total_records, success_records, failed_records, created_at) "
                    "VALUES (gen_random_uuid(), :key, 'fmp', 'completed', 0, 0, 0, 0, now())"
                ),
                {"key": DATASET},
            )
        with pytest.raises(subprocess.CalledProcessError) as blocked:
            await run_alembic(url, BEFORE, command="downgrade")
        assert "downgrade is blocked" in blocked.value.stderr
        async with engine.begin() as db:
            await db.execute(text("DELETE FROM ingestion_run"))
            await _client(db, "calendar-only", [DATASET])
            await _client(db, "history", [DATASET], revoked=True)

        await run_alembic(url, BEFORE, command="downgrade")
        async with engine.connect() as db:
            remaining = await db.scalar(
                text(
                    "SELECT (SELECT count(*) FROM dataset_registry WHERE dataset_key = :key)"
                    " + (SELECT count(*) FROM scheduler_dataset WHERE dataset_key = :key)"
                ),
                {"key": DATASET},
            )
            revoked = set(
                await db.scalars(
                    text("SELECT key_hash FROM source_client WHERE revoked_at IS NOT NULL")
                )
            )
        assert remaining == 0
        scopes = await _scopes(engine)
        assert scopes["managed"] == FMP
        assert scopes["calendar-only"] == []
        assert scopes["history"] == [DATASET]
        assert "calendar-only" in revoked and "managed" not in revoked
