"""Schedule publication is scoped configuration, independent of acquisition gates."""

import hashlib
import json
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.models.registry import SchedulerControl
from app.services import feed_schedule, provider_metadata
from app.services.feed_schedule import deadline_at, execution_config, feed_schedule_view
from app.services.source_clients import create_source_client
from scripts.seed_data import seed_datasets

URL = "/api/v1/source/execution-config"


async def credential(db, provider="finlab", datasets=None):
    return await create_source_client(
        db,
        name="config-reader",
        source_name=provider,
        allowed_datasets=datasets,
        rate_limit_requests=1000,
        rate_limit_window=60,
        commit=True,
    )


@pytest.mark.parametrize(
    "provider,count",
    # FMP publishes its three index feeds and, since #932, the US equity feed.
    [("finlab", 8), ("taifex", 1), ("fmp", 6)],
)
async def test_publication_is_credential_scoped_and_independent_of_running(
    client, test_session, monkeypatch, provider, count
):
    await seed_datasets(test_session)
    before = [
        (r.scheduler_key, r.desired_state, r.revision)
        for r in (await test_session.scalars(select(SchedulerControl))).all()
    ]
    _, key = await credential(test_session, provider)
    monkeypatch.setattr(
        feed_schedule, "get_settings", lambda: SimpleNamespace(APP_ENVIRONMENT="staging")
    )
    response = await client.get(
        URL,
        params={"execution_profile": "full_market", "schema_version": 1},
        headers={"X-API-Key": key},
    )
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert (body["provider"], body["environment"], body["execution_profile"]) == (
        provider,
        "staging",
        "full_market",
    )
    assert len(body["feeds"]) == count
    assert all(f["provider"] == provider for f in body["feeds"])
    assert all("slot_id" not in f for f in body["feeds"])
    digest = body.pop("schedule_digest")
    assert (
        hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        == digest
    )
    after = [
        (r.scheduler_key, r.desired_state, r.revision)
        for r in (await test_session.scalars(select(SchedulerControl))).all()
    ]
    assert after == before


async def test_a_credential_of_only_historical_feeds_has_no_schedule(client, test_session):
    """Twelve Data only fills gaps since #932: its consumers have no round to plan."""
    await seed_datasets(test_session)
    _, key = await credential(test_session, "twelve_data", datasets=["us_equity_eod"])
    response = await client.get(
        URL, params={"execution_profile": "full_market"}, headers={"X-API-Key": key}
    )
    assert response.status_code == 403


async def test_subset_does_not_publish_sibling_and_has_complete_snapshot(client, test_session):
    row, key = await credential(test_session, datasets=["tw_etf_eod"])
    first = await client.get(
        URL, params={"execution_profile": "full_market"}, headers={"X-API-Key": key}
    )
    assert first.status_code == 200
    assert [f["dataset_key"] for f in first.json()["feeds"]] == ["tw_etf_eod"]
    row.allowed_datasets = ["tw_equity_eod"]
    await test_session.commit()
    second = await client.get(
        URL, params={"execution_profile": "full_market"}, headers={"X-API-Key": key}
    )
    assert second.status_code == 200
    assert [f["dataset_key"] for f in second.json()["feeds"]] == ["tw_equity_eod"]
    assert second.json()["schedule_digest"] != first.json()["schedule_digest"]


@pytest.mark.parametrize(
    "scope", [None, [], ["tw_etf_eod", "tw_etf_eod"], ["us_equity_eod"], ["tw_etf_eod", "unknown"]]
)
async def test_malformed_or_stale_db_scope_fails_closed(client, test_session, scope):
    row, key = await credential(test_session)
    row.allowed_datasets = scope
    await test_session.commit()
    response = await client.get(
        URL, params={"execution_profile": "full_market"}, headers={"X-API-Key": key}
    )
    assert response.status_code == 403


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"execution_profile": "historical"},
        {"execution_profile": "pilot"},
        {"execution_profile": "full_market", "schema_version": 2},
        {"execution_profile": "full_market", "provider": "factset"},
        {"execution_profile": "full_market", "environment": "production"},
    ],
)
async def test_query_cannot_override_identity_or_version(client, test_session, params):
    _, key = await credential(test_session)
    response = await client.get(URL, params=params, headers={"X-API-Key": key})
    assert response.status_code == 422


async def test_auth_required_and_revoked_key_rejected(client, test_session):
    assert (await client.get(URL, params={"execution_profile": "full_market"})).status_code == 401
    row, key = await credential(test_session)
    row.revoked_at = datetime.now(timezone.utc)
    await test_session.commit()
    assert (
        await client.get(
            URL, params={"execution_profile": "full_market"}, headers={"X-API-Key": key}
        )
    ).status_code == 403


@pytest.mark.parametrize("environment", ["local", "staging", "production"])
def test_digest_binds_environment(monkeypatch, environment):
    monkeypatch.setattr(
        feed_schedule, "get_settings", lambda: SimpleNamespace(APP_ENVIRONMENT=environment)
    )
    first = execution_config("fmp", ["us_equity_fmp_eod"], "full_market")
    assert first.environment == environment
    assert (
        first.schedule_digest
        == execution_config("fmp", ["us_equity_fmp_eod"], "full_market").schedule_digest
    )
    with pytest.raises(ValueError, match="no complete schedule"):
        execution_config("twelve_data", ["us_equity_eod"], "full_market")


@pytest.mark.parametrize(
    "clock,expected",
    [
        ("2026-03-07T22:30:00+00:00", "2026-03-08T21:30:00+00:00"),
        ("2026-10-31T21:30:00+00:00", "2026-11-01T22:30:00+00:00"),
        ("2026-12-31T22:30:00+00:00", "2027-01-01T22:30:00+00:00"),
        ("2026-11-09T22:29:59+00:00", "2026-11-09T22:30:00+00:00"),
    ],
)
def test_exchange_clock_dst_boundaries_and_year_rollover(clock, expected):
    view = feed_schedule_view("fmp", "us_equity_fmp_eod", datetime.fromisoformat(clock))
    assert view.next_scheduled_at == datetime.fromisoformat(expected)
    assert view.scheduled_time == "17:30" and view.source_timezone == "America/New_York"
    # A feed the catalog does not acquire daily has no schedule to show.
    assert feed_schedule_view("twelve_data", "us_equity_eod", datetime.fromisoformat(clock)) is None


def test_completion_and_bounded_deadlines_are_independent():
    view = feed_schedule_view("fmp", "us_equity_fmp_eod", datetime.now(timezone.utc))
    # 6 hours after 17:30 New York: 12:30 Taipei in winter, 11:30 in summer.
    assert (
        deadline_at(view.completion_deadline, date(2026, 12, 31)).isoformat()
        == "2027-01-01T04:30:00+00:00"
    )
    assert (
        deadline_at(view.completion_deadline, date(2026, 7, 15)).isoformat()
        == "2026-07-16T03:30:00+00:00"
    )
    assert view.bounded_monitor.deadline is None
    # The bounded monitor's clock is its own: 17:00 Taipei, before the 19:30 start.
    view = feed_schedule_view("finlab", "tw_equity_eod", datetime.now(timezone.utc))
    assert (
        deadline_at(view.bounded_monitor.deadline, date(2026, 12, 31)).isoformat()
        == "2026-12-31T09:00:00+00:00"
    )
    for provider, key, expected in [
        ("finlab", "tw_equity_eod", "2026-11-09T17:30:00+00:00"),
        ("finlab", "tw_equity_bar_1m", "2026-11-09T17:35:00+00:00"),
        ("fmp", "hk_equity_fmp_eod", "2026-11-09T20:30:00+00:00"),
        ("taifex", "tw_futures_eod", "2026-11-09T15:00:00+00:00"),
    ]:
        view = feed_schedule_view(provider, key, datetime.now(timezone.utc))
        assert deadline_at(view.completion_deadline, date(2026, 11, 9)).isoformat() == expected
    with pytest.raises(ValueError, match="timezone"):
        feed_schedule_view("finlab", "tw_equity_eod", datetime(2026, 11, 9))
    assert feed_schedule_view("shioaji", "tw_equity_minute", datetime.now(timezone.utc)) is None


def test_schedule_change_changes_snapshot_but_slot_does_not(monkeypatch):
    catalog = provider_metadata.provider_catalog().model_copy(deep=True)
    monkeypatch.setattr(provider_metadata, "provider_catalog", lambda: catalog)
    before = execution_config("fmp", ["us_equity_fmp_eod"], "full_market")
    feed = next(f for f in catalog.feeds if f.dataset_key == "us_equity_fmp_eod")
    feed.delivery.slot_id = "taiwan_market_window"
    assert execution_config("fmp", ["us_equity_fmp_eod"], "full_market") == before
    feed.schedule.local_time = "18:00"
    after = execution_config("fmp", ["us_equity_fmp_eod"], "full_market")
    assert after.schedule_digest != before.schedule_digest
    assert after.feeds[0].scheduled_time == "18:00"


def test_generated_metadata_rejects_corruption(monkeypatch, tmp_path):
    path = tmp_path / "metadata.json"
    data = json.loads(provider_metadata.METADATA_PATH.read_text())
    data["source_sha256"] = "0" * 64
    path.write_text(json.dumps(data))
    monkeypatch.setattr(provider_metadata, "METADATA_PATH", path)
    provider_metadata.provider_catalog.cache_clear()
    try:
        with pytest.raises(ValueError, match="Invalid generated"):
            provider_metadata.provider_catalog()
    finally:
        provider_metadata.provider_catalog.cache_clear()


async def test_admin_feed_projection_uses_same_resolver(client, admin_headers, test_session):
    await seed_datasets(test_session)
    response = await client.get("/api/v1/admin/schedulers", headers=admin_headers)
    assert response.status_code == 200
    rows = response.json()["data"]
    for provider in (row.provider for row in provider_metadata.provider_catalog().providers):
        row = next(r for r in rows if r["scheduler_key"] == f"full_market_{provider}_v1")
        if provider == "factset":
            assert (row["dataset_keys"], row["feed_schedules"]) == (["hk_equity_eod"], [])
            continue
        if provider == "twelve_data":
            # Its control stays for gap backfills; none of its feeds is scheduled (#932).
            assert (row["dataset_keys"], row["feed_schedules"]) == (["us_equity_eod"], [])
            continue
        expected = execution_config(provider, row["dataset_keys"], "full_market")
        assert [
            {k: v for k, v in f.items() if k != "next_scheduled_at"} for f in row["feed_schedules"]
        ] == [f.model_dump(mode="json") for f in expected.feeds]

    freshness = await client.get("/api/v1/admin/market-freshness", headers=admin_headers)
    assert freshness.status_code == 200
    published = {
        (f["provider"], f["dataset_key"]): {k: v for k, v in f.items() if k != "next_scheduled_at"}
        for row in rows
        for f in row["feed_schedules"]
    }
    for row in freshness.json()["data"]:
        for feed in row["feeds"]:
            if (feed["source"], feed["dataset_key"]) in published:
                assert {
                    k: v for k, v in feed["schedule"].items() if k != "next_scheduled_at"
                } == published[(feed["source"], feed["dataset_key"])]


async def test_unavailable_schedule_does_not_return_partial_or_stale_snapshot(
    client, test_session, monkeypatch
):
    _, key = await credential(test_session)
    headers = {"X-API-Key": key}
    assert (
        await client.get(URL, params={"execution_profile": "full_market"}, headers=headers)
    ).status_code == 200
    catalog = provider_metadata.provider_catalog().model_copy(deep=True)
    catalog.feeds = [f for f in catalog.feeds if f.dataset_key != "tw_etf_eod"]
    monkeypatch.setattr(provider_metadata, "provider_catalog", lambda: catalog)
    response = await client.get(URL, params={"execution_profile": "full_market"}, headers=headers)
    assert response.status_code == 503
    assert response.json() == {"detail": "Execution configuration unavailable"}


@pytest.mark.parametrize(
    "clock, expected",
    [
        ("2026-03-09T21:29:59+00:00", "2026-03-08"),
        ("2026-03-09T21:30:00+00:00", "2026-03-09"),
        ("2026-11-02T22:29:59+00:00", "2026-11-01"),
        ("2026-11-02T22:30:00+00:00", "2026-11-02"),
        ("2027-01-01T00:00:00+00:00", "2026-12-31"),
    ],
)
def test_catalog_trigger_boundary_and_dst(clock, expected):
    from app.services.feed_schedule import latest_due_date

    due = latest_due_date("us_equity_fmp_eod", datetime.fromisoformat(clock))
    assert due.isoformat() == expected
    with pytest.raises(ValueError, match="no acquisition schedule"):
        latest_due_date("us_equity_eod", datetime.fromisoformat(clock))


@pytest.mark.parametrize(
    ("provider", "dataset", "calendar", "expected"),
    [
        # Later of the 16:00 close and the 20:00 FactSet start.
        ("fmp", "hk_equity_fmp_eod", ("16:00:00", "Asia/Hong_Kong"), "2026-11-20T14:30:00+00:00"),
        # TAIFEX waits for its 17:00 start, not the 13:45 close.
        ("taifex", "tw_futures_eod", ("13:45:00", "Asia/Taipei"), "2026-11-20T09:00:00+00:00"),
        ("finlab", "tw_equity_eod", ("13:30:00", "Asia/Taipei"), "2026-11-20T11:30:00+00:00"),
        # FMP's first fetch is 1.5 hours after the close.
        (
            "fmp",
            "us_equity_fmp_eod",
            ("16:00:00", "America/New_York"),
            "2026-11-20T22:30:00+00:00",
        ),
        # Twelve Data has no daily schedule since #932: its backfill is ready at the close.
        (
            "twelve_data",
            "us_equity_eod",
            ("16:00:00", "America/New_York"),
            "2026-11-20T21:00:00+00:00",
        ),
        # A retained dataset without a catalog schedule is ready at the close.
        ("finlab", "tw_equity_minute", ("13:30:00", "Asia/Taipei"), "2026-11-20T05:30:00+00:00"),
        # The corporate action calendar is read before the open (#606): its start alone.
        (
            "fmp",
            "us_corporate_action",
            ("16:00:00", "America/New_York"),
            "2026-11-20T13:00:00+00:00",
        ),
    ],
)
def test_every_provider_waits_for_the_later_of_close_and_schedule(
    provider, dataset, calendar, expected
):
    close, zone = calendar
    ready = feed_schedule.data_ready_at(
        provider, dataset, date(2026, 11, 20), {"regular_close": close, "timezone": zone}
    )
    assert ready.astimezone(timezone.utc).isoformat() == expected
