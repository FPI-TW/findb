"""The deploy's catalog schedule preflight: the inspection it loads stays current.

``scripts/preflight_catalog_schedule.py`` runs one migration module's ``inspect``
against the database before every deployment.  Its frozen inputs must match the
live catalog, and a database at head must be fully compliant with it.
"""

from datetime import time
from importlib import import_module

import pytest
from sqlalchemy import text

from scripts.preflight_catalog_schedule import migration_module
from tests.migration_database import get_active_migration_database_factory, run_alembic


def test_the_preflight_inspects_the_latest_schedule_revision():
    module = migration_module()
    assert module.revision == "567a2df20b6e"
    # FMP's US equity feed joined the daily feeds (#932): 17:30 New York, no monitor clock.
    assert module.FEEDS["us_equity_fmp_eod"] == (
        "fmp",
        "America/New_York",
        "17:30:00",
        (("Asia/Taipei", "17:00:00", 0, "fmp"),),
        None,
        0,
    )
    # Twelve Data's feed is no longer acquired; its rows keep the shape accepted before.
    previous = import_module("migrations.versions.b7d9e1f3a5c8_tw_index_volume_schedule")
    assert module.FEEDS["us_equity_eod"] == previous.FEEDS["us_equity_eod"]
    moved = {"twse", "tpex"}
    assert {k: v for k, v in module.CONTROLS.items() if k not in moved} == {
        k: v for k, v in previous.CONTROLS.items() if k not in moved
    }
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
    for key, provider in (("tw_twse_index_eod", "twse"), ("tw_tpex_index_eod", "tpex")):
        assert module.FEEDS[key] == (
            provider,
            "Asia/Taipei",
            "18:15:00",
            (("Asia/Taipei", "14:15:00", 0, provider),),
            None,
            0,
        )
    # The institutional feeds wait for the same-day revisions (#948); each control keeps
    # its earliest feed's clock, the index's again.
    # The rollback floor still holds 14:15, which b7d9e1f3a5c8 moves in the same upgrade.
    assert module.CONTROLS["twse"] == (
        "Asia/Taipei",
        "18:15:00",
        (("Asia/Taipei", "14:15:00"), ("Asia/Taipei", "15:30:00")),
    )
    assert module.CONTROLS["tpex"] == (
        "Asia/Taipei",
        "18:15:00",
        (("Asia/Taipei", "14:15:00"), ("Asia/Taipei", "17:30:00")),
    )
    for key, provider, old in (
        ("tw_twse_institutional_summary", "twse", "15:30:00"),
        ("tw_twse_institutional_stock", "twse", "16:45:00"),
        ("tw_tpex_institutional_summary", "tpex", "17:30:00"),
        ("tw_tpex_institutional_stock", "tpex", "17:30:00"),
    ):
        assert module.FEEDS[key] == (
            provider,
            "Asia/Taipei",
            "22:00:00",
            (("Asia/Taipei", old, 0, provider),),
            None,
            0,
        )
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
    module = import_module("migrations.versions.24ce90bf5a17_fmp_us_index_schedule")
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


@pytest.mark.asyncio
async def test_tw_index_schedule_upgrade_and_downgrade_preserve_operator_settings():
    module = import_module("migrations.versions.b7d9e1f3a5c8_tw_index_volume_schedule")
    keys = ("tw_twse_index_eod", "tw_tpex_index_eod")
    controls = ("full_market_twse_v1", "full_market_tpex_v1")
    async with get_active_migration_database_factory().clone("e0649188f071", "tw_index_volume") as (
        url,
        engine,
    ):
        await run_alembic(url, module.down_revision)
        async with engine.begin() as db:
            await db.execute(
                text(
                    "UPDATE dataset_registry SET config = jsonb_set(config, "
                    "'{delivery_expectation,schedule,enabled}', 'true') WHERE dataset_key = ANY(:keys)"
                ),
                {"keys": list(keys)},
            )
            report, _, _ = await db.run_sync(module.inspect)
            old = {r["key"]: r["status"] for r in report if r["key"] in {*keys, *controls}}
            assert old == dict.fromkeys((*keys, *controls), "known_old_default")
        schedule_query = text(
            "SELECT dataset_key, config FROM dataset_registry WHERE dataset_key = ANY(:keys) "
            "ORDER BY dataset_key"
        )
        control_query = text(
            "SELECT scheduler_key, timezone, scheduled_local_time, slot_id, desired_state, revision "
            "FROM scheduler_control WHERE scheduler_key = ANY(:keys) ORDER BY scheduler_key"
        )
        async with engine.connect() as db:
            original = dict((await db.execute(schedule_query, {"keys": list(keys)})).all())
            original_controls = (await db.execute(control_query, {"keys": list(controls)})).all()
        await run_alembic(url, module.revision)
        async with engine.connect() as db:
            configs = dict((await db.execute(schedule_query, {"keys": list(keys)})).all())
            for key in keys:
                assert configs[key]["delivery_expectation"]["schedule"] == {
                    **original[key]["delivery_expectation"]["schedule"],
                    "local_time": "18:15:00",
                }
            moved = (await db.execute(control_query, {"keys": list(controls)})).all()
            assert [(row[0], row[2]) for row in moved] == [
                ("full_market_tpex_v1", time(17, 30)),
                ("full_market_twse_v1", time(15, 30)),
            ]
            assert [row[:2] + row[3:] for row in moved] == [
                row[:2] + row[3:] for row in original_controls
            ]
            report, _, _ = await db.run_sync(module.inspect)
            assert all(row["status"] == "already_compliant" for row in report)
        await run_alembic(url, module.down_revision, command="downgrade")
        async with engine.connect() as db:
            assert dict((await db.execute(schedule_query, {"keys": list(keys)})).all()) == original
            assert (await db.execute(control_query, {"keys": list(controls)})).all() == [
                tuple(row) for row in original_controls
            ]


@pytest.mark.asyncio
async def test_tw_institutional_schedule_upgrade_and_downgrade_preserve_operator_settings():
    module = migration_module()
    keys = (
        "tw_tpex_institutional_stock",
        "tw_tpex_institutional_summary",
        "tw_twse_institutional_stock",
        "tw_twse_institutional_summary",
    )
    controls = ("full_market_twse_v1", "full_market_tpex_v1")
    async with get_active_migration_database_factory().clone(
        "e0649188f071", "tw_institutional_schedule"
    ) as (url, engine):
        await run_alembic(url, module.down_revision)
        async with engine.begin() as db:
            await db.execute(
                text(
                    "UPDATE dataset_registry SET config = jsonb_set(config, "
                    "'{delivery_expectation,schedule,enabled}', 'true') WHERE dataset_key = ANY(:keys)"
                ),
                {"keys": list(keys)},
            )
            report, _, _ = await db.run_sync(module.inspect)
            old = {r["key"]: r["status"] for r in report if r["key"] in {*keys, *controls}}
            assert old == dict.fromkeys((*keys, *controls), "known_old_default")
        schedule_query = text(
            "SELECT dataset_key, config FROM dataset_registry WHERE dataset_key = ANY(:keys) "
            "ORDER BY dataset_key"
        )
        control_query = text(
            "SELECT scheduler_key, timezone, scheduled_local_time, slot_id, desired_state, revision "
            "FROM scheduler_control WHERE scheduler_key = ANY(:keys) ORDER BY scheduler_key"
        )
        async with engine.connect() as db:
            original = dict((await db.execute(schedule_query, {"keys": list(keys)})).all())
            original_controls = (await db.execute(control_query, {"keys": list(controls)})).all()
        await run_alembic(url, module.revision)
        async with engine.connect() as db:
            configs = dict((await db.execute(schedule_query, {"keys": list(keys)})).all())
            for key in keys:
                assert configs[key]["delivery_expectation"]["schedule"] == {
                    **original[key]["delivery_expectation"]["schedule"],
                    "local_time": "22:00:00",
                }
            moved = (await db.execute(control_query, {"keys": list(controls)})).all()
            assert [(row[0], row[2]) for row in moved] == [
                ("full_market_tpex_v1", time(18, 15)),
                ("full_market_twse_v1", time(18, 15)),
            ]
            assert [row[:2] + row[3:] for row in moved] == [
                row[:2] + row[3:] for row in original_controls
            ]
            report, _, _ = await db.run_sync(module.inspect)
            assert all(row["status"] == "already_compliant" for row in report)
        await run_alembic(url, module.down_revision, command="downgrade")
        async with engine.connect() as db:
            assert dict((await db.execute(schedule_query, {"keys": list(keys)})).all()) == original
            assert (await db.execute(control_query, {"keys": list(controls)})).all() == [
                tuple(row) for row in original_controls
            ]


@pytest.mark.asyncio
async def test_the_preflight_accepts_a_database_at_the_rollback_floor():
    """A deploy upgrades from as old as the floor, before b7d9e1f3a5c8 moved the controls."""
    module = migration_module()
    async with get_active_migration_database_factory().clone(
        "e0649188f071", "tw_institutional_floor"
    ) as (url, engine):
        await run_alembic(url, "e28706e77614")
        async with engine.connect() as db:
            report, _, controls = await db.run_sync(module.inspect)
        assert not [row for row in report if row["status"] == "unknown_difference"]
        moved = {row["key"]: row["clock"] for row in controls}
        assert moved["full_market_twse_v1"] == moved["full_market_tpex_v1"] == time(18, 15)
