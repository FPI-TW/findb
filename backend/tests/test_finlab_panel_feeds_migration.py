"""The panel feeds join the FinLab control and widen its credential (e3a5c7d9f1b4)."""

import json
import subprocess
from copy import deepcopy
from importlib import import_module

import pytest
from sqlalchemy import text

from scripts.seed_data import DATASETS
from tests.migration_database import get_active_migration_database_factory, run_alembic

BEFORE = "d1f3a5c7e9b2"
REVISION = "e3a5c7d9f1b4"
DATASETS_ADDED = ("tw_market_panel_early", "tw_market_panel_late")
FINLAB = [
    "tw_equity_bar_1m",
    "tw_equity_eod",
    "tw_equity_tick",
    "tw_etf_bar_1m",
    "tw_etf_eod",
    "tw_etf_tick",
]
IN_ADDED = "('tw_market_panel_early', 'tw_market_panel_late')"


async def _client(db, label, scope, *, name="fetcher-finlab", owner="deployment", revoked=False):
    # Key hashes distinguish credentials even when operators reuse the Fetcher's name.
    await db.execute(
        text(
            "INSERT INTO source_client(client_id,name,owner,source_name,key_hash,allowed_datasets,"
            "rate_limit_requests,rate_limit_window,usage_count,created_at,updated_at,revoked_at) "
            "VALUES(gen_random_uuid(),:name,:owner,'finlab',:hash,CAST(:scope AS jsonb),"
            "100,60,0,now(),now(),CASE WHEN :revoked THEN now() END)"
        ),
        dict(name=name, owner=owner, hash=label, scope=json.dumps(scope), revoked=revoked),
    )


async def _scopes(engine) -> dict[str, list[str]]:
    async with engine.connect() as db:
        rows = await db.execute(text("SELECT key_hash, allowed_datasets FROM source_client"))
        return dict(rows.all())


async def _report(engine) -> dict[str, str]:
    async with engine.connect() as db:
        report, _, _ = await db.run_sync(
            import_module("migrations.versions.e3a5c7d9f1b4_finlab_panel_feeds").inspect
        )
    return {f"{row['kind']}:{row['key']}": row["status"] for row in report}


def test_panel_schedule_inspection_extends_its_predecessor() -> None:
    module = import_module("migrations.versions.e3a5c7d9f1b4_finlab_panel_feeds")

    assert module.revision == REVISION
    assert set(DATASETS_ADDED) <= set(module.FEEDS)
    # Every earlier feed is still judged by the earlier revisions' frozen rules.
    assert set(module._previous_revision().FEEDS) < set(module.FEEDS)


@pytest.mark.asyncio
async def test_the_feeds_join_the_finlab_control_with_the_config_seed_declares():
    async with get_active_migration_database_factory().clone("e0649188f071", "panel_feeds") as (
        url,
        engine,
    ):
        await run_alembic(url, BEFORE)
        async with engine.begin() as db:
            await _client(db, "managed", list(reversed(FINLAB)))
            await _client(db, "different-name", FINLAB, name="operator-finlab")
            await _client(db, "different-owner", FINLAB, owner="operator")
            await _client(db, "narrow", ["tw_equity_eod", "tw_etf_eod"])
            await _client(db, "retired", FINLAB, revoked=True)
            await _client(db, "duplicate", [*FINLAB, FINLAB[0]])
            await _client(db, "expiring", FINLAB)
            await db.execute(
                text(
                    "UPDATE source_client SET expires_at = now() + interval '1 day' WHERE key_hash = 'expiring'"
                )
            )
            clock_before = (
                await db.execute(
                    text(
                        "SELECT count(*), min(scheduled_local_time::text) FROM scheduler_control "
                        "WHERE scheduler_key = 'full_market_finlab_v1'"
                    )
                )
            ).one()
        # The deploy preflight runs the new inspection before the upgrade.
        assert all(status == "already_compliant" for status in (await _report(engine)).values())

        await run_alembic(url, REVISION)

        async with engine.connect() as db:
            rows = {
                row["dataset_key"]: row
                for row in (
                    await db.execute(
                        text(
                            "SELECT dataset_key, name, description, asset_class, market, "
                            "frequency, is_active, config FROM dataset_registry "
                            f"WHERE dataset_key IN {IN_ADDED}"
                        )
                    )
                ).mappings()
            }
            bound = set(
                await db.scalars(
                    text(
                        "SELECT dataset_key FROM scheduler_dataset "
                        "WHERE scheduler_key = 'full_market_finlab_v1'"
                    )
                )
            )
            control = (
                await db.execute(
                    text(
                        "SELECT count(*), min(scheduled_local_time::text) FROM scheduler_control "
                        "WHERE scheduler_key = 'full_market_finlab_v1'"
                    )
                )
            ).one()
        # Exactly what seed declares, so registry provisioning has nothing to repair.
        for key in DATASETS_ADDED:
            definition = next(item for item in DATASETS if item["dataset_key"] == key)
            row = rows[key]
            fields = ("name", "description", "asset_class", "market", "frequency")
            assert {field: row[field] for field in fields} == {
                field: definition[field] for field in fields
            }
            assert (row["asset_class"], row["market"], row["frequency"]) == (
                "equity",
                "TW",
                "daily",
            )
            assert row["is_active"] is True and row["config"] == definition["config"]
            assert row["config"]["schema_id"] == "panel_table"
        # One FinLab control, its clock unchanged, now holding the panel feeds too.
        assert set(DATASETS_ADDED) <= bound
        assert tuple(control) == tuple(clock_before)
        # Only a Fetcher scope of exactly the six datasets is widened; others stay.
        scopes = await _scopes(engine)
        assert scopes["managed"] == sorted([*FINLAB, *DATASETS_ADDED])
        assert scopes["different-name"] == scopes["different-owner"] == FINLAB
        assert scopes["narrow"] == ["tw_equity_eod", "tw_etf_eod"]
        assert scopes["retired"] == FINLAB
        assert scopes["duplicate"] == [*FINLAB, FINLAB[0]]
        assert scopes["expiring"] == FINLAB
        report = await _report(engine)
        assert all(report[f"dataset:{key}"] == "already_compliant" for key in DATASETS_ADDED)
        assert all(status == "already_compliant" for status in report.values())

        # A clock this revision did not install is an unknown difference.
        definition = next(
            item for item in DATASETS if item["dataset_key"] == "tw_market_panel_late"
        )
        changed = deepcopy(definition["config"])
        changed["delivery_expectation"]["schedule"]["local_time"] = "23:30:00"
        async with engine.begin() as db:
            await db.execute(
                text(
                    "UPDATE dataset_registry SET config = CAST(:config AS jsonb) "
                    "WHERE dataset_key = 'tw_market_panel_late'"
                ),
                {"config": json.dumps(changed)},
            )
        report = await _report(engine)
        assert report["dataset:tw_market_panel_late"] == "unknown_difference"
        assert report["dataset:tw_market_panel_early"] == "already_compliant"
        async with engine.begin() as db:
            await db.execute(
                text(
                    "UPDATE dataset_registry SET config = CAST(:config AS jsonb) "
                    "WHERE dataset_key = 'tw_market_panel_late'"
                ),
                {"config": json.dumps(definition["config"])},
            )

        # Once a dataset has been used, a schema rollback would orphan its history.
        async with engine.begin() as db:
            await db.execute(
                text(
                    "INSERT INTO ingestion_run (run_id, dataset_key, source, status, raw_records, "
                    "total_records, success_records, failed_records, created_at) "
                    "VALUES (gen_random_uuid(), 'tw_market_panel_early', 'finlab', 'completed', "
                    "0, 0, 0, 0, now())"
                )
            )
        with pytest.raises(subprocess.CalledProcessError) as blocked:
            await run_alembic(url, BEFORE, command="downgrade")
        assert "downgrade is blocked" in blocked.value.stderr
        async with engine.begin() as db:
            await db.execute(text("DELETE FROM ingestion_run"))
            await _client(db, "mixed", ["tw_equity_eod", DATASETS_ADDED[0]], owner="operator")
            await _client(db, "panels", list(DATASETS_ADDED), owner="operator")
            await _client(db, "history", [DATASETS_ADDED[1]], revoked=True)

        await run_alembic(url, BEFORE, command="downgrade")
        async with engine.connect() as db:
            remaining = await db.scalar(
                text(
                    f"SELECT (SELECT count(*) FROM dataset_registry WHERE dataset_key IN {IN_ADDED})"
                    f" + (SELECT count(*) FROM scheduler_dataset WHERE dataset_key IN {IN_ADDED})"
                )
            )
            revoked = set(
                await db.scalars(
                    text("SELECT key_hash FROM source_client WHERE revoked_at IS NOT NULL")
                )
            )
        assert remaining == 0
        scopes = await _scopes(engine)
        assert scopes["managed"] == FINLAB
        assert scopes["mixed"] == ["tw_equity_eod"]
        assert scopes["panels"] == []
        assert scopes["history"] == [DATASETS_ADDED[1]]
        assert "panels" in revoked
        assert "mixed" not in revoked and "managed" not in revoked
