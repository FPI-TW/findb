"""The deploy's catalog schedule preflight: the inspection it loads stays current.

``scripts/preflight_catalog_schedule.py`` runs one migration module's ``inspect``
against the database before every deployment.  Its frozen inputs must match the
live catalog, and a database at head must be fully compliant with it.
"""

from datetime import time

import pytest
from sqlalchemy import text

from scripts.preflight_catalog_schedule import migration_module
from tests.migration_database import get_active_migration_database_factory, run_alembic


def test_the_preflight_inspects_the_latest_schedule_revision():
    module = migration_module()
    assert module.revision == "24ce90bf5a17"
    assert module.FEEDS["tw_equity_eod"] == (
        "finlab",
        "Asia/Taipei",
        "19:30:00",
        (("Asia/Taipei", "18:00:00", 0, "finlab"),),
        "17:00:00",
        0,
    )
    assert module.CONTROLS["finlab"] == (
        "Asia/Taipei",
        "19:30:00",
        (("Asia/Taipei", "18:00:00"),),
    )
    assert module.FEEDS["tw_twse_index_eod"] == ("twse", "Asia/Taipei", "14:15:00", (), None, 0)
    assert module.FEEDS["tw_tpex_index_eod"] == ("tpex", "Asia/Taipei", "14:15:00", (), None, 0)
    assert module.CONTROLS["twse"] == module.CONTROLS["tpex"] == ("Asia/Taipei", "14:15:00", ())
    assert module.FEEDS["tw_twse_institutional_stock"] == (
        "twse",
        "Asia/Taipei",
        "16:45:00",
        (),
        None,
        0,
    )
    assert module.FEEDS["tw_tpex_institutional_summary"][2] == "17:30:00"
    for key in ("hk_index_constituents", "hk_index_changes"):
        assert module.FEEDS[key] == ("hkex", "Asia/Hong_Kong", "21:05:00", (), None, 0)
    assert module.FEEDS["tw_market_panel_early"] == (
        "finlab",
        "Asia/Taipei",
        "20:00:00",
        (),
        None,
        0,
    )
    assert module.FEEDS["tw_market_panel_late"] == (
        "finlab",
        "Asia/Taipei",
        "22:00:00",
        (),
        None,
        0,
    )
    # The earlier feeds keep the rules of the revisions that installed them.
    assert {"us_dollar_index_eod", "hk_index_eod", "us_index_eod", "us_equity_eod"} <= set(
        module.FEEDS
    )


def test_frozen_inputs_match_the_live_catalog():
    from app.services.provider_metadata import acquisition_feeds

    module = migration_module()
    for feed in acquisition_feeds():
        if feed.dataset_key in module.FEEDS:
            provider, zone, clock, *_ = module.FEEDS[feed.dataset_key]
            assert feed.schedule is not None
            assert (feed.provider, feed.schedule.timezone) == (provider, zone)
            assert time.fromisoformat(feed.schedule.local_time).isoformat() == clock


@pytest.mark.asyncio
async def test_a_database_at_head_is_compliant_with_the_preflight():
    module = migration_module()
    async with get_active_migration_database_factory().clone(
        "e0649188f071", "catalog_preflight"
    ) as (url, engine):
        await run_alembic(url, "head")
        async with engine.connect() as db:
            report, _, _ = await db.run_sync(module.inspect)
        assert report
        assert all(row["status"] == "already_compliant" for row in report)


@pytest.mark.asyncio
async def test_fmp_schedule_upgrade_and_downgrade_preserve_operator_settings():
    module = migration_module()
    async with get_active_migration_database_factory().clone("e0649188f071", "fmp_schedule") as (
        url,
        engine,
    ):
        await run_alembic(url, module.down_revision)
        async with engine.begin() as db:
            await db.execute(
                text(
                    "UPDATE dataset_registry SET config = jsonb_set(config, '{delivery_expectation,schedule,enabled}', 'true') "
                    "WHERE dataset_key = 'us_index_eod'"
                )
            )
            report, _, _ = await db.run_sync(module.inspect)
            old = [
                r["status"] for r in report if r["key"] in {"us_index_eod", "full_market_fmp_v1"}
            ]
            assert old == ["known_old_default", "known_old_default"]
        schedule_query = text(
            "SELECT config FROM dataset_registry WHERE dataset_key = 'us_index_eod'"
        )
        control_query = text(
            "SELECT timezone, scheduled_local_time, slot_id, desired_state, revision "
            "FROM scheduler_control WHERE scheduler_key = 'full_market_fmp_v1'"
        )
        async with engine.connect() as db:
            original_config = await db.scalar(schedule_query)
            original_control = (await db.execute(control_query)).one()
        await run_alembic(url, module.revision)
        async with engine.connect() as db:
            config = await db.scalar(schedule_query)
            assert config["delivery_expectation"]["schedule"] == {
                **original_config["delivery_expectation"]["schedule"],
                "timezone": "America/New_York",
                "local_time": "19:15:00",
                "target_date_lag_days": 0,
            }
            assert (await db.execute(control_query)).one() == (
                "Asia/Hong_Kong",
                time(20),
                "asia_pacific_markets_window",
                *original_control[3:],
            )
        await run_alembic(url, module.down_revision, command="downgrade")
        async with engine.connect() as db:
            assert await db.scalar(schedule_query) == original_config
            assert (await db.execute(control_query)).one() == original_control
