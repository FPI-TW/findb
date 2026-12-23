from datetime import date, datetime, timedelta, timezone
from uuid import UUID

import pytest
from sqlalchemy import delete, func, null, select, update

from app.config import get_settings
from app.models.canonical import CalendarRevisionDay, CalendarYearRevision
from app.models.registry import (
    DatasetRegistry,
    HistoricalBackfillItem,
    HistoricalBackfillRequest,
    IngestionRun,
    MissingDeliveryAlert,
    SchedulerControl,
    SchedulerDataset,
    SourceClient,
)
from app.services import historical_backfill
from app.services.historical_backfill import (
    MAX_BACKFILL_DAYS,
    HistoricalBackfillConflictError,
    HistoricalBackfillError,
    HistoricalBackfillValidationError,
    authorize_item,
    cancel_request,
    complete_item,
    create_request,
    list_requests,
    preview_request,
)
from app.services.normalize.base import BaseNormalizer
from app.services.provider_work import ProviderWorkError
from app.services.source_clients import create_source_client
from app.utils import uuid7
from tests.owned_history import claim_next_item

# Twelve Data/FinLab requests freeze a published Full release cohort.
pytestmark = pytest.mark.usefixtures("full_release_cohort")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope",
    [
        None,
        [],
        "tw_equity_eod",
        [None],
        [1],
        [""],
        ["tw_etf_eod"],
        ["us_equity_eod"],
        ["tw_equity_eod", "tw_equity_eod"],
    ],
)
async def test_live_historical_acquisition_denies_invalid_db_credential_scope(
    client, test_session, historical_backfill_clock, scope
):
    today = historical_backfill_clock.date()
    await _seed_scope(test_session, today)
    await create_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=today,
        end_date=today,
        request_key="invalid-historical-probe",
        created_by="operator",
        today=today,
    )
    source, key = await create_source_client(
        test_session,
        name="invalid-historical-probe",
        source_name="finlab",
        allowed_datasets=["tw_equity_eod"],
        rate_limit_requests=100,
        rate_limit_window=60,
        commit=False,
    )
    item = await claim_next_item(
        test_session, provider="finlab", allowed_datasets=["tw_equity_eod"]
    )
    assert item is not None
    path = f"/api/v1/source/historical-backfills/{item.item_id}/authorization"
    body, headers = {"lease_token": str(item.lease_token)}, {"X-API-Key": key}
    token, expiry = item.lease_token, item.lease_expires_at
    assert (await client.post(path, json=body, headers=headers)).json()[
        "acquisition_allowed"
    ] is True
    await test_session.execute(
        update(SourceClient)
        .where(SourceClient.client_id == source.client_id)
        .values(allowed_datasets=null() if scope is None else scope)
        .execution_options(synchronize_session=False)
    )
    denied = await client.post(path, json=body, headers=headers)
    assert denied.status_code in {403, 404}
    assert "acquisition_allowed" not in denied.json()
    with pytest.raises(HistoricalBackfillError):
        await historical_backfill.authorize_item(
            test_session,
            item.item_id,
            provider="finlab",
            allowed_datasets=scope,
            lease_token=token,
        )
    await test_session.refresh(item)
    assert (
        item.status == "running" and item.lease_token == token and item.lease_expires_at == expiry
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("environment", ["staging", "production"])
@pytest.mark.parametrize("deny", [None, "cancel", "expired", "token", "revoked", "scope"])
async def test_historical_acquisition_probe_is_current_scoped_and_never_renews(
    client, test_session, historical_backfill_clock, deny, monkeypatch, environment
):
    monkeypatch.setenv("APP_ENVIRONMENT", environment)
    from app.services.source_clients import revoke_source_client

    today = historical_backfill_clock.date()
    await _seed_scope(test_session, today)
    request, _ = await create_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=today,
        end_date=today,
        request_key="current-acquisition-probe",
        created_by="operator",
        today=today,
    )
    source, key = await create_source_client(
        test_session,
        name="probe-worker",
        owner="tests",
        source_name="finlab",
        allowed_datasets=["tw_equity_eod"],
        rate_limit_requests=100,
        rate_limit_window=60,
        commit=False,
    )
    item = await claim_next_item(
        test_session, provider="finlab", allowed_datasets=["tw_equity_eod"]
    )
    assert item is not None
    expires, token = item.lease_expires_at, item.lease_token
    if deny == "cancel":
        await cancel_request(test_session, request.request_id, actor="operator")
    elif deny == "expired":
        item.lease_expires_at = historical_backfill_clock
    elif deny == "token":
        item.lease_token = uuid7()
    elif deny == "revoked":
        await revoke_source_client(test_session, source.client_id, commit=False)
    elif deny == "scope":
        source.allowed_datasets = ["tw_etf_eod"]
    await test_session.flush()
    actual_expiry, actual_token = item.lease_expires_at, item.lease_token
    response = await client.post(
        f"/api/v1/source/historical-backfills/{item.item_id}/authorization",
        json={"lease_token": str(token)},
        headers={"X-API-Key": key},
    )
    if deny in {"revoked", "scope"}:
        assert response.status_code in {401, 403, 404}
    else:
        assert response.status_code == 200
        assert response.json()["acquisition_allowed"] is (deny in {None, "expired", "token"})
        assert response.json()["max_age_seconds"] == 5
        assert datetime.fromisoformat(response.json()["checked_at"]) == datetime.fromisoformat(
            response.headers["X-FinDB-Acquisition-Checked-At"]
        )
        assert response.headers["Cache-Control"] == "no-store"
    await test_session.refresh(item)
    assert item.lease_expires_at == actual_expiry and item.lease_token == actual_token
    if deny is None:
        assert item.lease_expires_at == expires and item.lease_token == token


class _StatusOnlyNormalizer(BaseNormalizer):
    def map_fields(self, raw_data: dict) -> list:
        return []


@pytest.fixture
def historical_backfill_clock(monkeypatch: pytest.MonkeyPatch) -> datetime:
    # 19:45 Taipei: past both the TW close and the FinLab 19:30 scheduled start.
    now = datetime(2026, 9, 1, 11, 45, tzinfo=timezone.utc)
    monkeypatch.setattr(historical_backfill, "utc_now", lambda: now)
    return now


def test_production_keeps_one_year_eod_and_retained_shioaji_window(monkeypatch) -> None:
    monkeypatch.setenv("APP_ENVIRONMENT", "production")
    assert historical_backfill._max_backfill_days() == 366
    assert historical_backfill._max_backfill_days("shioaji") == 31
    assert historical_backfill.expiry_cutoff(
        "shioaji", "tw_equity_minute", datetime(2026, 8, 31, 16, 1, tzinfo=timezone.utc)
    ) == date(2026, 8, 2)
    assert historical_backfill._supports_backfill("twelve_data", "us_equity_eod") is True
    assert historical_backfill._supports_backfill("finlab", "tw_equity_eod") is True
    assert historical_backfill._supports_backfill("shioaji", "tw_equity_minute") is False
    assert historical_backfill._supports_backfill("shioaji", "tw_etf_minute") is False


def test_a_feed_may_extend_only_the_production_window(monkeypatch) -> None:
    extended = {("fmp", "hk_index_eod"): 731}
    monkeypatch.setattr(
        historical_backfill,
        "historical_lookback_days",
        lambda provider, dataset_key: extended.get((provider, dataset_key)),
    )
    now = datetime(2026, 11, 24, 10, 0, tzinfo=timezone.utc)
    monkeypatch.setenv("APP_ENVIRONMENT", "production")
    assert historical_backfill._max_backfill_days("fmp", "hk_index_eod") == 731
    assert historical_backfill._max_backfill_days("fmp", "us_index_eod") == 366
    assert historical_backfill._max_backfill_days("fmp") == 366
    assert historical_backfill.expiry_cutoff("fmp", "hk_index_eod", now) == date(2024, 11, 24)
    assert historical_backfill.expiry_cutoff("fmp", "us_index_eod", now) == date(2025, 11, 24)
    monkeypatch.setenv("APP_ENVIRONMENT", "staging")
    assert historical_backfill._max_backfill_days("fmp", "hk_index_eod") == 31


def test_catalog_reaches_the_owner_targets_with_a_rolling_margin() -> None:
    """#754: back to 2000, or to the earliest date the source or the accepted format allows."""
    from app.services.provider_metadata import historical_lookback_days

    targets = {
        ("twelve_data", "us_equity_eod"): date(2000, 1, 1),
        # FMP fills Twelve Data gaps on the same dates, so it needs the same window.
        ("fmp", "us_equity_fmp_eod"): date(2000, 1, 1),
        ("factset", "hk_equity_eod"): date(2000, 1, 1),
        ("finlab", "tw_equity_eod"): date(2007, 4, 23),
        ("finlab", "tw_etf_eod"): date(2007, 4, 23),
        ("taifex", "tw_futures_eod"): date(2000, 1, 1),
        ("fmp", "us_index_eod"): date(2000, 1, 1),
        ("fmp", "hk_index_eod"): date(2000, 1, 1),
        ("fmp", "us_dollar_index_eod"): date(2000, 1, 1),
        ("twse", "tw_twse_index_eod"): date(2000, 1, 1),
        ("tpex", "tw_tpex_index_eod"): date(2000, 1, 1),
        # The institutional tables reach back only to their current format.
        ("twse", "tw_twse_institutional_summary"): date(2017, 12, 18),
        ("twse", "tw_twse_institutional_stock"): date(2017, 12, 18),
        ("tpex", "tw_tpex_institutional_summary"): date(2018, 1, 15),
        ("tpex", "tw_tpex_institutional_stock"): date(2018, 1, 15),
    }
    for (provider, dataset_key), target in targets.items():
        days = historical_lookback_days(provider, dataset_key)
        assert days is not None
        # The target stays inside the rolling window until at least late 2027.
        assert target + timedelta(days=days - 1) >= date(2027, 11, 1), (provider, dataset_key)
    # HKEX keeps the production default: its archive starts in 2026-09.
    assert historical_lookback_days("hkex", "hk_equity_official_eod") is None


@pytest.mark.asyncio
async def test_an_extended_window_still_caps_one_request_at_366_days(
    test_session, monkeypatch
) -> None:
    today = date(2026, 9, 2)
    await _seed_scope(test_session, today)
    monkeypatch.setenv("APP_ENVIRONMENT", "production")
    monkeypatch.setattr(
        historical_backfill, "historical_lookback_days", lambda provider, dataset_key: 3000
    )
    start, end = date(2020, 1, 1), date(2021, 1, 1)
    _, reason, days = await preview_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=start,
        end_date=end,
        today=today,
    )
    assert reason == "range_exceeds_366_days" and not any(valid for _, valid, _ in days)
    with pytest.raises(HistoricalBackfillError, match="range exceeds 366 days"):
        await create_request(
            test_session,
            provider="finlab",
            dataset_key="tw_equity_eod",
            start_date=start,
            end_date=end,
            request_key="too-long-segment",
            created_by="operator",
            today=today,
        )
    # A segment of the latest-year size is inside the window and passes the span check.
    _, reason, _ = await preview_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=start,
        end_date=date(2020, 12, 31),
        today=today,
    )
    assert reason != "range_exceeds_366_days"


@pytest.mark.parametrize(
    ("historical", "days", "message"),
    [
        ("unsupported", 731, "only historical feeds may extend the backfill window"),
        ("executable", 366, "greater than or equal to 367"),
        ("executable", 10951, "less than or equal to 10950"),
    ],
)
def test_catalog_bounds_the_extended_backfill_window(historical, days, message) -> None:
    from pydantic import ValidationError

    from app.provider_catalog import FeedDefinition
    from app.services.provider_metadata import catalog_feed

    feed = catalog_feed("fmp", "hk_index_eod")
    assert feed is not None
    data = feed.model_dump(mode="json")
    data["historical_lookback_days"] = days
    if historical == "unsupported":
        data["capabilities"]["historical"] = "unsupported"
        data.update(historical_cohort=None, historical_requests_per_date=None)
    with pytest.raises(ValidationError, match=message):
        FeedDefinition.model_validate(data)


async def _seed_scope(session, today: date, *, dataset_key: str = "tw_equity_eod") -> None:
    session.add(
        DatasetRegistry(
            dataset_key=dataset_key,
            name="TW",
            asset_class="etf" if dataset_key == "tw_etf_eod" else "equity",
            market="TW",
            is_active=True,
        )
    )
    session.add(
        SchedulerControl(
            scheduler_key="finlab-tw",
            provider="finlab",
            slot_id="taiwan_market_window",
            timezone="Asia/Taipei",
        )
    )
    session.add(SchedulerDataset(scheduler_key="finlab-tw", dataset_key=dataset_key))
    await session.flush()
    revision = CalendarYearRevision(
        id=uuid7(),
        market="TW",
        year=today.year,
        revision=1,
        status="published",
        expected_days=366 if today.year % 4 == 0 else 365,
        actual_days=366 if today.year % 4 == 0 else 365,
        timezone="Asia/Taipei",
        source_kind="test",
    )
    session.add(revision)
    await session.flush()
    for offset in range(31):
        session.add(
            CalendarRevisionDay(
                id=uuid7(),
                calendar_revision_id=revision.id,
                trade_date=today - timedelta(days=offset),
                day_status="open",
                is_open=True,
                source_kind="test",
            )
        )
    await session.flush()


async def _seed_twelve_scope(session, today: date) -> None:
    session.add(
        DatasetRegistry(
            dataset_key="us_equity_eod",
            name="US",
            asset_class="equity",
            market="US",
            is_active=True,
        )
    )
    session.add(
        SchedulerControl(
            scheduler_key="twelve-us",
            provider="twelve_data",
            slot_id="western_markets_window",
            timezone="America/New_York",
        )
    )
    session.add(SchedulerDataset(scheduler_key="twelve-us", dataset_key="us_equity_eod"))
    await session.flush()
    revision = CalendarYearRevision(
        id=uuid7(),
        market="US",
        year=today.year,
        revision=1,
        status="published",
        expected_days=365,
        actual_days=365,
        timezone="America/New_York",
        source_kind="test",
    )
    session.add(revision)
    await session.flush()
    session.add(
        CalendarRevisionDay(
            id=uuid7(),
            calendar_revision_id=revision.id,
            trade_date=today,
            day_status="open",
            is_open=True,
            source_kind="test",
        )
    )
    await session.flush()


@pytest.mark.asyncio
async def test_historical_backfill_rejects_out_of_window_and_is_idempotent(test_session) -> None:
    today = date(2026, 9, 1)
    await _seed_scope(test_session, today)
    with pytest.raises(HistoricalBackfillError, match="latest 31"):
        await create_request(
            test_session,
            provider="finlab",
            dataset_key="tw_equity_eod",
            start_date=today - timedelta(days=31),
            end_date=today,
            request_key="historic-window",
            created_by="operator",
            today=today,
        )
    first, duplicate = await create_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=today - timedelta(days=1),
        end_date=today,
        request_key="historic-duplicate",
        created_by="operator",
        today=today,
    )
    repeated, repeated_duplicate = await create_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=today - timedelta(days=1),
        end_date=today,
        request_key="historic-duplicate",
        created_by="operator",
        today=today,
    )
    assert duplicate is False
    assert repeated_duplicate is True
    assert repeated.request_id == first.request_id


@pytest.mark.asyncio
async def test_creation_and_preview_use_the_provider_local_date(test_session, monkeypatch) -> None:
    taipei_today = date(2026, 9, 2)
    await _seed_scope(test_session, taipei_today)
    await _seed_twelve_scope(test_session, date(2026, 9, 1))
    # Taipei is already 2026-09-02 while UTC and New York are still 2026-09-01.
    monkeypatch.setattr(
        historical_backfill, "utc_now", lambda: datetime(2026, 9, 1, 17, tzinfo=timezone.utc)
    )
    _, reason, _ = await preview_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=taipei_today,
        end_date=taipei_today,
    )
    assert reason is None
    request, _ = await create_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=taipei_today,
        end_date=taipei_today,
        request_key="historic-taipei-today",
        created_by="operator",
    )
    assert [item.trade_date for item in request.items] == [taipei_today]
    # New York evening: UTC is already 2026-09-02, which is tomorrow for the US feed.
    monkeypatch.setattr(
        historical_backfill, "utc_now", lambda: datetime(2026, 9, 2, 1, tzinfo=timezone.utc)
    )
    _, reason, _ = await preview_request(
        test_session,
        provider="twelve_data",
        dataset_key="us_equity_eod",
        start_date=date(2026, 9, 2),
        end_date=date(2026, 9, 2),
    )
    assert reason == "outside_latest_31_days"
    with pytest.raises(HistoricalBackfillError, match="latest 31"):
        await create_request(
            test_session,
            provider="twelve_data",
            dataset_key="us_equity_eod",
            start_date=date(2026, 9, 2),
            end_date=date(2026, 9, 2),
            request_key="historic-new-york-tomorrow",
            created_by="operator",
        )


@pytest.mark.asyncio
async def test_calendar_gap_defaults_without_blocking_request(
    test_session,
) -> None:
    today = date(2026, 9, 1)
    await _seed_scope(test_session, today)
    missing = today - timedelta(days=1)
    await test_session.execute(
        delete(CalendarRevisionDay).where(CalendarRevisionDay.trade_date == missing)
    )
    market, reason, days = await preview_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=missing,
        end_date=today,
        today=today,
    )
    assert market == "TW" and reason is None
    assert [(value, valid, day_reason) for value, valid, day_reason in days] == [
        (missing, True, None),
        (today, True, None),
    ]
    request, _ = await create_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=missing,
        end_date=today,
        request_key="historic-calendar-gap",
        created_by="operator",
        today=today,
    )
    assert [item.trade_date for item in request.items] == [missing, today]
    assert request.items[0].calendar_snapshot["calendar_source"] == "weekday_default"


@pytest.mark.asyncio
async def test_closed_days_acquired_when_skip_disabled(
    test_session,
    monkeypatch,
) -> None:
    monkeypatch.setattr(get_settings(), "FINLAB_SKIP_NON_TRADING_DAYS", False)
    today = date(2026, 9, 1)
    await _seed_scope(test_session, today)
    closed = today - timedelta(days=1)
    await test_session.execute(
        delete(CalendarRevisionDay).where(CalendarRevisionDay.trade_date == closed)
    )
    revision = await test_session.scalar(
        select(CalendarYearRevision).where(CalendarYearRevision.market == "TW")
    )
    assert revision is not None
    test_session.add(
        CalendarRevisionDay(
            id=uuid7(),
            calendar_revision_id=revision.id,
            trade_date=closed,
            day_status="closed",
            is_open=False,
            source_kind="test",
        )
    )
    await test_session.flush()

    request, duplicate = await create_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=closed,
        end_date=today,
        request_key="historic-calendar-mixed",
        created_by="operator",
        today=today,
    )
    assert duplicate is False
    assert (request.start_date, request.end_date) == (closed, today)
    assert [item.trade_date for item in request.items] == [closed, today]

    closed_request, _ = await create_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=closed,
        end_date=closed,
        request_key="historic-calendar-all-closed",
        created_by="operator",
        today=today,
    )
    assert closed_request.items[0].status == "pending"
    assert closed_request.items[0].calendar_snapshot["is_open"] is False


@pytest.mark.asyncio
async def test_historical_backfill_requests_are_newest_first_and_paginated(test_session) -> None:
    today = date(2026, 9, 1)
    await _seed_scope(test_session, today)
    for index in range(3):
        await create_request(
            test_session,
            provider="finlab",
            dataset_key="tw_equity_eod",
            start_date=today,
            end_date=today,
            request_key=f"historic-pagination-{index}",
            created_by="operator",
            today=today,
        )
    first, total = await list_requests(test_session, page=1, page_size=2)
    second, second_total = await list_requests(test_session, page=2, page_size=2)
    assert total == second_total == 3
    assert len(first) == 2 and len(second) == 1
    assert [row.request_key for row in first + second] == [
        "historic-pagination-2",
        "historic-pagination-1",
        "historic-pagination-0",
    ]


@pytest.mark.asyncio
async def test_failure_stops_later_dates_without_manually_resolving_delivery_alerts(
    test_session,
    monkeypatch,
) -> None:
    today = date(2026, 9, 1)
    monkeypatch.setattr(
        historical_backfill, "utc_now", lambda: datetime(2026, 9, 1, 0, tzinfo=timezone.utc)
    )
    await _seed_scope(test_session, today)
    request, _ = await create_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=today - timedelta(days=2),
        end_date=today,
        request_key="historic-stop",
        created_by="operator",
        today=today,
    )
    alert = MissingDeliveryAlert(
        dataset_key="tw_equity_eod",
        source="finlab",
        schema_id="market_eod",
        schema_version=1,
        expected_data_date=today,
        status="open",
    )
    test_session.add(alert)
    await test_session.flush()
    item = await claim_next_item(
        test_session,
        provider="finlab",
        allowed_datasets=["tw_equity_eod"],
        now=datetime(2026, 9, 1, 0, tzinfo=timezone.utc),
    )
    assert item is not None and item.trade_date == today - timedelta(days=2)
    assert item.lease_token is not None
    await complete_item(
        test_session,
        item.item_id,
        provider="finlab",
        outcome="failed",
        lease_token=item.lease_token,
        run_id=None,
        failure_code="PROVIDER_FAILED",
        failure_message="safe",
    )
    await test_session.refresh(request)
    await test_session.refresh(alert)
    assert request.status == "failed"
    assert alert.status == "open"
    statuses = (
        (
            await test_session.execute(
                select(HistoricalBackfillItem.status).where(
                    HistoricalBackfillItem.request_id == request.request_id
                )
            )
        )
        .scalars()
        .all()
    )
    assert all(value != "pending" for value in statuses)


def _equity_eod_in_lane(monkeypatch, lane: str) -> None:
    """Move FinLab's equity EOD feed, a historical one, into its own lane."""
    from app.provider_catalog import ProviderCatalog
    from app.services import provider_metadata

    data = provider_metadata.provider_catalog().model_dump(mode="json")
    for feed in data["feeds"]:
        if feed["dataset_key"] == "tw_equity_eod":
            feed["lane"] = lane
    catalog = ProviderCatalog.model_validate(data)
    monkeypatch.setattr(provider_metadata, "provider_catalog", lambda: catalog)


async def _work_lanes(session, request) -> set[str]:
    from app.models.provider_work import ProviderWork

    keys = [f"historical:{item.item_id}" for item in request.items]
    return set(
        (
            await session.scalars(
                select(ProviderWork.lane).where(ProviderWork.stable_key.in_(keys))
            )
        ).all()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("split_checked", [False, True])
async def test_a_split_checked_date_waits_for_every_earlier_date_of_its_request(
    test_session, monkeypatch, split_checked
) -> None:
    """A US equity date anchors on the previous date's verified bars (#606)."""
    from app.models.provider_work import ProviderWork, ProviderWorkAttempt
    from app.services import split_checks

    if split_checked:
        monkeypatch.setattr(
            split_checks,
            "SPLIT_CHECKED_DATASETS",
            {
                **split_checks.SPLIT_CHECKED_DATASETS,
                "tw_equity_eod": split_checks.SplitCheck(restore=True),
            },
        )
    now = datetime(2026, 9, 1, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(historical_backfill, "utc_now", lambda: now)
    today = date(2026, 9, 1)
    await _seed_scope(test_session, today)
    request, _ = await create_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=today - timedelta(days=2),
        end_date=today,
        request_key="historic-oldest-first",
        created_by="operator",
        today=today,
    )
    first = min(request.items, key=lambda item: item.trade_date)
    # The oldest date's retry is delayed past later runnable dates.
    await test_session.execute(
        update(ProviderWorkAttempt)
        .where(
            ProviderWorkAttempt.work_id
            == select(ProviderWork.work_id)
            .where(ProviderWork.stable_key == f"historical:{first.item_id}")
            .scalar_subquery()
        )
        .values(not_before=now + timedelta(hours=1))
    )
    item = await claim_next_item(
        test_session, provider="finlab", allowed_datasets=["tw_equity_eod"], now=now
    )
    if split_checked:
        assert item is None
    else:
        assert item is not None and item.trade_date == today - timedelta(days=1)

    # Once the oldest date has settled, the next one runs.
    first.status = "completed"
    await test_session.flush()
    if split_checked:
        item = await claim_next_item(
            test_session, provider="finlab", allowed_datasets=["tw_equity_eod"], now=now
        )
        assert item is not None and item.trade_date == today - timedelta(days=1)


@pytest.mark.asyncio
async def test_a_historical_date_runs_in_its_feeds_lane(test_session, monkeypatch) -> None:
    _equity_eod_in_lane(monkeypatch, "tables")
    now = datetime(2026, 9, 1, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(historical_backfill, "utc_now", lambda: now)
    today = date(2026, 9, 1)
    await _seed_scope(test_session, today)
    request, _ = await create_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=today - timedelta(days=2),
        end_date=today,
        request_key="historic-own-lane",
        created_by="operator",
        today=today,
    )
    assert await _work_lanes(test_session, request) == {"tables"}
    datasets = ["tw_equity_eod"]
    # The default lane's consumers never see a date of a feed that left it.
    assert (
        await claim_next_item(test_session, provider="finlab", allowed_datasets=datasets, now=now)
        is None
    )
    item = await claim_next_item(
        test_session, provider="finlab", allowed_datasets=datasets, now=now, lane="tables"
    )
    assert item is not None and item.trade_date == today - timedelta(days=2)
    allowed, *_ = await authorize_item(
        test_session,
        item.item_id,
        provider="finlab",
        allowed_datasets=datasets,
        lease_token=item.lease_token,
    )
    assert allowed
    await complete_item(
        test_session,
        item.item_id,
        provider="finlab",
        outcome="failed",
        lease_token=item.lease_token,
        run_id=None,
        failure_code="PROVIDER_FAILED",
        failure_message="safe",
    )
    await test_session.refresh(request)
    await test_session.refresh(item)
    assert request.status == "failed"
    assert item.failure_code == "PROVIDER_FAILED"


@pytest.mark.asyncio
async def test_a_lane_expires_and_cancels_only_its_own_dates(
    test_session, historical_backfill_clock, monkeypatch
) -> None:
    from app.models.provider_work import ProviderWork

    _equity_eod_in_lane(monkeypatch, "tables")
    today = historical_backfill_clock.date()
    await _seed_scope(test_session, today)

    async def request_for(key: str):
        request, _ = await create_request(
            test_session,
            provider="finlab",
            dataset_key="tw_equity_eod",
            start_date=today,
            end_date=today,
            request_key=key,
            created_by="operator",
            today=today,
        )
        return request

    expired = await request_for("historic-lane-expired")
    expired.items[0].trade_date = today - timedelta(days=MAX_BACKFILL_DAYS + 1)
    await test_session.flush()
    # The default lane's claim leaves another lane's date to that lane.
    assert await claim_next_item(test_session, provider="finlab", allowed_datasets=None) is None
    await test_session.refresh(expired)
    assert expired.status == "queued"
    assert (
        await claim_next_item(test_session, provider="finlab", allowed_datasets=None, lane="tables")
        is None
    )
    await test_session.refresh(expired)
    assert expired.status == "failed"
    assert (
        await test_session.scalar(
            select(HistoricalBackfillItem.failure_code).where(
                HistoricalBackfillItem.request_id == expired.request_id
            )
        )
        == "BACKFILL_EXPIRED"
    )

    cancelled = await request_for("historic-lane-cancelled")
    await cancel_request(test_session, cancelled.request_id, actor="operator")
    states = (
        await test_session.scalars(
            select(ProviderWork.state).where(
                ProviderWork.stable_key == f"historical:{cancelled.items[0].item_id}"
            )
        )
    ).all()
    assert states == ["cancelled"]


@pytest.mark.asyncio
async def test_a_matching_run_alone_never_completes_a_cohort_date(
    test_session, historical_backfill_clock
) -> None:
    today = historical_backfill_clock.date()
    await _seed_scope(test_session, today)
    request, _ = await create_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=today,
        end_date=today,
        request_key="historic-source-run-validation",
        created_by="operator",
        today=today,
    )
    item = await claim_next_item(
        test_session, provider="finlab", allowed_datasets=["tw_equity_eod"]
    )
    assert item is not None and item.lease_token is not None
    # A matching completed run no longer stands in for the frozen members' evidence.
    successful_run = IngestionRun(
        run_id=uuid7(),
        dataset_key="tw_equity_eod",
        source="finlab",
        schema_id="market_eod",
        schema_version=1,
        batch_data_date=today,
        delivery_mode="sequenced_snapshot",
        snapshot_id="snapshot",
        daily_update_id="daily",
        sequence=1,
        sequence_count=1,
        status="completed",
        total_records=1,
        success_records=1,
        failed_records=0,
    )
    alert = MissingDeliveryAlert(
        dataset_key="tw_equity_eod",
        source="finlab",
        schema_id="market_eod",
        schema_version=1,
        expected_data_date=today,
        status="open",
    )
    test_session.add_all([successful_run, alert])
    await test_session.flush()
    item_id, token = item.item_id, item.lease_token
    for run_id in (None, successful_run.run_id):
        with pytest.raises(HistoricalBackfillValidationError, match="EOD completion evidence"):
            async with test_session.begin_nested():
                await complete_item(
                    test_session,
                    item_id,
                    provider="finlab",
                    outcome="completed",
                    lease_token=token,
                    run_id=run_id,
                    failure_code=None,
                    failure_message=None,
                )
    await test_session.refresh(request)
    await test_session.refresh(item)
    await test_session.refresh(alert)
    assert request.status == item.status == "running"
    assert alert.status == "open"


@pytest.mark.asyncio
async def test_full_snapshot_alert_waits_for_normalizer_terminal_success(test_session) -> None:
    today = date(2026, 9, 1)
    await _seed_scope(test_session, today)
    alert = MissingDeliveryAlert(
        dataset_key="tw_equity_eod",
        source="finlab",
        schema_id="market_eod",
        schema_version=1,
        expected_data_date=today,
        status="open",
    )
    failed_run = IngestionRun(
        run_id=uuid7(),
        dataset_key="tw_equity_eod",
        source="finlab",
        schema_id="market_eod",
        schema_version=1,
        batch_data_date=today,
        delivery_mode="full_snapshot",
        status="pending",
    )
    test_session.add_all([alert, failed_run])
    await test_session.flush()
    normalizer = _StatusOnlyNormalizer(test_session)

    # Source acceptance left the run pending; a terminal normalization failure
    # must leave the missing-delivery alert open.
    await normalizer.update_run_status(failed_run.run_id, "failed", 1, 0, 1, "safe")
    await test_session.refresh(alert)
    assert alert.status == "open"

    successful_run = IngestionRun(
        run_id=uuid7(),
        dataset_key="tw_equity_eod",
        source="finlab",
        schema_id="market_eod",
        schema_version=1,
        batch_data_date=today,
        delivery_mode="full_snapshot",
        status="pending",
    )
    test_session.add(successful_run)
    await test_session.flush()
    await normalizer.update_run_status(successful_run.run_id, "completed", 1, 1, 0)
    await test_session.refresh(alert)
    assert alert.status == "resolved"


@pytest.mark.asyncio
async def test_expired_legacy_projection_never_reclaims_whole_work_owner(
    test_session, historical_backfill_clock
) -> None:
    today = historical_backfill_clock.date()
    await _seed_scope(test_session, today)
    await create_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=today,
        end_date=today,
        request_key="historic-lease-reclaim",
        created_by="operator",
        today=today,
    )
    first = await claim_next_item(
        test_session, provider="finlab", allowed_datasets=["tw_equity_eod"]
    )
    assert first is not None and first.lease_token is not None
    first_token = first.lease_token
    first.lease_expires_at = historical_backfill_clock - timedelta(seconds=1)
    await test_session.flush()
    from app.models.provider_work import ProviderWorkOwner
    from app.services import provider_work

    owner = await test_session.get(
        ProviderWorkOwner, (provider_work.environment(), "finlab", "default")
    )
    owner.expires_at = historical_backfill_clock - timedelta(seconds=1)
    owner_identity = (owner.attempt_id, owner.generation, owner.token)
    assert (
        await claim_next_item(test_session, provider="finlab", allowed_datasets=["tw_equity_eod"])
        is None
    )
    assert (owner.attempt_id, owner.generation, owner.token) == owner_identity
    assert first.lease_token == first_token
    assert owner.recovery_reason == "heartbeat_missing"


@pytest.mark.asyncio
async def test_cancelled_request_rejects_inflight_completion(
    test_session, historical_backfill_clock
) -> None:
    today = historical_backfill_clock.date()
    await _seed_scope(test_session, today)
    request, _ = await create_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=today,
        end_date=today,
        request_key="historic-cancel-race",
        created_by="operator",
        today=today,
    )
    item = await claim_next_item(
        test_session, provider="finlab", allowed_datasets=["tw_equity_eod"]
    )
    assert item is not None and item.lease_token is not None
    await cancel_request(test_session, request.request_id, actor="operator")
    with pytest.raises((HistoricalBackfillConflictError, ProviderWorkError)):
        await complete_item(
            test_session,
            item.item_id,
            provider="finlab",
            outcome="completed",
            lease_token=item.lease_token,
            run_id=uuid7(),
            failure_code=None,
            failure_message=None,
        )
    with pytest.raises((HistoricalBackfillConflictError, ProviderWorkError)):
        await complete_item(
            test_session,
            item.item_id,
            provider="finlab",
            outcome="failed",
            lease_token=item.lease_token,
            run_id=None,
            failure_code="PROVIDER_FAILED",
            failure_message="safe",
        )


@pytest.mark.asyncio
async def test_claim_fails_expired_historical_item_and_cancels_following_dates(
    test_session, historical_backfill_clock
) -> None:
    today = historical_backfill_clock.date()
    await _seed_scope(test_session, today)
    request, _ = await create_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=today - timedelta(days=1),
        end_date=today,
        request_key="historic-claim-expired",
        created_by="operator",
        today=today,
    )
    request.items[0].trade_date = today - timedelta(days=MAX_BACKFILL_DAYS + 1)
    request.items[1].trade_date = today - timedelta(days=MAX_BACKFILL_DAYS + 2)
    await test_session.flush()
    assert await claim_next_item(test_session, provider="finlab", allowed_datasets=None) is None
    await test_session.refresh(request)
    expired_item = await test_session.scalar(
        select(HistoricalBackfillItem)
        .where(
            HistoricalBackfillItem.request_id == request.request_id,
            HistoricalBackfillItem.trade_date < today - timedelta(days=MAX_BACKFILL_DAYS),
        )
        .order_by(HistoricalBackfillItem.trade_date)
        .limit(1)
    )
    assert request.status == "failed"
    assert expired_item is not None and expired_item.failure_code == "BACKFILL_EXPIRED"
    statuses = (
        await test_session.scalars(
            select(HistoricalBackfillItem.status)
            .where(HistoricalBackfillItem.request_id == request.request_id)
            .order_by(HistoricalBackfillItem.trade_date)
        )
    ).all()
    assert statuses == ["failed", "cancelled"]


@pytest.mark.asyncio
async def test_claim_uses_finlab_market_date_at_utc_taipei_boundary(test_session) -> None:
    taipei_today = date(2026, 9, 2)
    # This is still 2026-09-01 in UTC, but already 2026-09-02 in Taiwan.
    utc_previous_day = datetime(2026, 9, 1, 16, 30, tzinfo=timezone.utc)
    await _seed_scope(test_session, taipei_today)
    expired_request, _ = await create_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=taipei_today,
        end_date=taipei_today,
        request_key="historic-taipei-expired",
        created_by="operator",
        today=taipei_today,
    )
    valid_request, _ = await create_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=taipei_today,
        end_date=taipei_today,
        request_key="historic-taipei-valid",
        created_by="operator",
        today=taipei_today,
    )
    expired_item = expired_request.items[0]
    expired_item.trade_date = taipei_today - timedelta(days=MAX_BACKFILL_DAYS)
    # Inclusive: the oldest Taipei date a new request may still include.
    valid_request.items[0].trade_date = taipei_today - timedelta(days=MAX_BACKFILL_DAYS - 1)
    valid_request.items[0].calendar_snapshot = {
        **valid_request.items[0].calendar_snapshot,
        "trade_date": valid_request.items[0].trade_date.isoformat(),
    }
    from app.models.provider_work import ProviderWork, ProviderWorkAttempt

    queued = await test_session.scalar(
        select(ProviderWork).where(
            ProviderWork.stable_key == f"historical:{valid_request.items[0].item_id}"
        )
    )
    queued.trade_date = valid_request.items[0].trade_date
    attempt = await test_session.scalar(
        select(ProviderWorkAttempt).where(ProviderWorkAttempt.work_id == queued.work_id)
    )
    attempt.not_before = utc_previous_day
    await test_session.flush()

    claimed = await claim_next_item(
        test_session,
        provider="finlab",
        allowed_datasets=["tw_equity_eod"],
        now=utc_previous_day,
    )
    await test_session.refresh(expired_request)
    await test_session.refresh(expired_item)
    assert expired_request.status == "failed"
    assert expired_item.failure_code == "BACKFILL_EXPIRED"
    assert claimed is not None
    assert claimed.request_id == valid_request.request_id
    assert claimed.trade_date == taipei_today - timedelta(days=MAX_BACKFILL_DAYS - 1)


@pytest.mark.asyncio
async def test_finlab_claim_does_not_expire_still_valid_twelve_request(test_session) -> None:
    taipei_today = date(2026, 9, 2)
    new_york_today = date(2026, 9, 1)
    utc_previous_day = datetime(2026, 9, 1, 16, 30, tzinfo=timezone.utc)
    await _seed_scope(test_session, taipei_today)
    await _seed_twelve_scope(test_session, new_york_today)
    twelve_request, _ = await create_request(
        test_session,
        provider="twelve_data",
        dataset_key="us_equity_eod",
        start_date=new_york_today,
        end_date=new_york_today,
        request_key="historic-twelve-ny-still-valid",
        created_by="operator",
        today=new_york_today,
    )
    twelve_item = twelve_request.items[0]
    # New York's inclusive day-31 is valid, even though Taipei has advanced
    # to the next date and would otherwise use a stricter expiry boundary.
    twelve_item.trade_date = new_york_today - timedelta(days=MAX_BACKFILL_DAYS)
    await test_session.flush()

    assert (
        await claim_next_item(
            test_session,
            provider="finlab",
            allowed_datasets=["tw_equity_eod"],
            now=utc_previous_day,
        )
    ) is None
    await test_session.refresh(twelve_request)
    await test_session.refresh(twelve_item)
    assert twelve_request.status == "queued"
    assert twelve_item.status == "pending"
    assert twelve_item.failure_code is None


@pytest.mark.asyncio
async def test_preview_explains_open_and_unpublished_dates_before_create(test_session) -> None:
    today = date(2026, 9, 1)
    await _seed_scope(test_session, today)
    market, reason, days = await preview_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=today - timedelta(days=1),
        end_date=today + timedelta(days=1),
        today=today,
    )
    assert market == "TW"
    assert reason == "outside_latest_31_days"
    assert [item[2] for item in days] == ["outside_latest_31_days"] * 3


@pytest.mark.asyncio
async def test_source_claim_and_terminal_failure_are_authenticated_and_serial(
    client, test_session, historical_backfill_clock
) -> None:
    today = historical_backfill_clock.date()
    await _seed_scope(test_session, today)
    await create_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=today - timedelta(days=1),
        end_date=today,
        request_key="historic-source-lease",
        created_by="operator",
        today=today,
    )
    _, key = await create_source_client(
        test_session,
        name="finlab-worker",
        owner="tests",
        source_name="finlab",
        allowed_datasets=["tw_equity_eod"],
        rate_limit_requests=20,
        rate_limit_window=60,
        commit=False,
    )
    assert (await client.post("/api/v1/source/historical-backfills/claim")).status_code == 401
    claim = await client.post(
        "/api/v1/source/historical-backfills/claim", headers={"X-API-Key": key}
    )
    assert claim.status_code == 200
    item_id = claim.json()["item_id"]
    lease_token = claim.json()["lease_token"]
    assert item_id is not None
    assert lease_token
    assert claim.json()["trade_date"] == (today - timedelta(days=1)).isoformat()
    complete = await client.post(
        f"/api/v1/source/historical-backfills/{item_id}/complete",
        headers={"X-API-Key": key},
        json={
            "status": "failed",
            "lease_token": lease_token,
            "failure_code": "PROVIDER_FAILED",
            "failure_message": "safe",
        },
    )
    assert complete.status_code == 200
    assert (
        await client.post("/api/v1/source/historical-backfills/claim", headers={"X-API-Key": key})
    ).status_code == 409


@pytest.mark.asyncio
async def test_source_complete_requires_member_evidence_not_a_run(
    client, test_session, historical_backfill_clock
) -> None:
    today = historical_backfill_clock.date()
    await _seed_scope(test_session, today)
    await create_request(
        test_session,
        provider="finlab",
        dataset_key="tw_equity_eod",
        start_date=today,
        end_date=today,
        request_key="historic-source-complete-validation",
        created_by="operator",
        today=today,
    )
    _, key = await create_source_client(
        test_session,
        name="finlab-worker-complete",
        owner="tests",
        source_name="finlab",
        allowed_datasets=["tw_equity_eod"],
        rate_limit_requests=20,
        rate_limit_window=60,
        commit=False,
    )
    headers = {"X-API-Key": key}
    claim = await client.post("/api/v1/source/historical-backfills/claim", headers=headers)
    assert claim.status_code == 200
    item_id, lease_token = claim.json()["item_id"], claim.json()["lease_token"]
    assert item_id is not None
    assert lease_token
    assert claim.json()["trade_date"] == today.isoformat()
    missing_run = await client.post(
        f"/api/v1/source/historical-backfills/{item_id}/complete",
        headers=headers,
        json={"status": "completed", "lease_token": lease_token},
    )
    assert missing_run.status_code == 422
    # A matching completed run no longer stands in for the frozen members' evidence.
    run = IngestionRun(
        run_id=uuid7(),
        dataset_key="tw_equity_eod",
        source="finlab",
        schema_id="market_eod",
        schema_version=1,
        batch_data_date=today,
        delivery_mode="sequenced_snapshot",
        snapshot_id="source-route-snapshot",
        daily_update_id="source-route-daily",
        sequence=1,
        sequence_count=1,
        status="completed",
        total_records=1,
        success_records=1,
        failed_records=0,
    )
    test_session.add(run)
    await test_session.flush()
    complete = await client.post(
        f"/api/v1/source/historical-backfills/{item_id}/complete",
        headers=headers,
        json={"status": "completed", "lease_token": lease_token, "run_id": str(run.run_id)},
    )
    assert complete.status_code == 422 and "EOD completion evidence" in complete.text
    item = await test_session.get(HistoricalBackfillItem, UUID(item_id))
    await test_session.refresh(item)
    assert item.status == "running" and str(item.lease_token) == lease_token


@pytest.mark.asyncio
async def test_operator_historical_endpoints_reject_viewer(client, test_session) -> None:
    from app.config import get_settings
    from app.services.api_keys import create_api_key

    _, viewer_key = await create_api_key(
        test_session,
        owner="viewer",
        tier="standard",
        scopes=["admin"],
        rate_limit_requests=20,
        rate_limit_window=60,
        page_size_limit=100,
        kind="admin",
        name="historical-viewer",
        role="viewer",
        commit=False,
    )
    headers = {get_settings().API_KEY_HEADER: viewer_key}
    body = {
        "provider": "finlab",
        "dataset_key": "tw_equity_eod",
        "start_date": "2026-09-01",
        "end_date": "2026-09-01",
        "request_key": "historic-viewer-denied",
    }
    assert (
        await client.get("/api/v1/admin/historical-backfills", headers=headers)
    ).status_code == 403
    assert (
        await client.get("/api/v1/admin/historical-backfills/scopes", headers=headers)
    ).status_code == 403
    assert (
        await client.post("/api/v1/admin/historical-backfills/preview", headers=headers, json=body)
    ).status_code == 403
    assert (
        await client.post("/api/v1/admin/historical-backfills", headers=headers, json=body)
    ).status_code == 403
    assert (
        await client.post(f"/api/v1/admin/historical-backfills/{uuid7()}/cancel", headers=headers)
    ).status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("environment", ["staging", "production"])
@pytest.mark.parametrize("dataset_key", ["tw_equity_eod"])
async def test_operator_can_preview_create_list_scope_and_cancel_historical_backfill(
    client,
    test_session,
    admin_headers,
    historical_backfill_clock,
    monkeypatch,
    environment,
    dataset_key,
) -> None:
    monkeypatch.setenv("APP_ENVIRONMENT", environment)
    today = historical_backfill_clock.date()
    await _seed_scope(test_session, today, dataset_key=dataset_key)
    body = {
        "provider": "finlab",
        "dataset_key": dataset_key,
        "start_date": today.isoformat(),
        "end_date": today.isoformat(),
        "request_key": "historic-operator-flow",
    }
    scopes = await client.get("/api/v1/admin/historical-backfills/scopes", headers=admin_headers)
    assert scopes.status_code == 200
    assert any(
        scope["provider"] == "finlab" and scope["dataset_key"] == dataset_key
        for scope in scopes.json()["data"]
    )
    preview = await client.post(
        "/api/v1/admin/historical-backfills/preview", headers=admin_headers, json=body
    )
    # No release is published before creation here, so the date has no member count yet.
    assert preview.status_code == 200 and preview.json()["days"] == [
        {"trade_date": today.isoformat(), "valid": True, "reason": None, "members": None}
    ]
    created = await client.post(
        "/api/v1/admin/historical-backfills", headers=admin_headers, json=body
    )
    assert created.status_code == 202
    replay = await client.post(
        "/api/v1/admin/historical-backfills", headers=admin_headers, json=body
    )
    assert replay.status_code == 202
    assert replay.json()["request_id"] == created.json()["request_id"]
    assert (
        await client.get("/api/v1/admin/historical-backfills", headers=admin_headers)
    ).status_code == 200
    assert (
        await client.post(
            f"/api/v1/admin/historical-backfills/{created.json()['request_id']}/cancel",
            headers=admin_headers,
        )
    ).status_code == 200


@pytest.mark.asyncio
async def test_operator_lists_historical_backfills_with_requested_pagination(
    client, test_session, admin_headers
) -> None:
    today = date(2026, 9, 1)
    await _seed_scope(test_session, today)
    for index in range(3):
        await create_request(
            test_session,
            provider="finlab",
            dataset_key="tw_equity_eod",
            start_date=today,
            end_date=today,
            request_key=f"historic-api-pagination-{index}",
            created_by="operator",
            today=today,
        )
    response = await client.get(
        "/api/v1/admin/historical-backfills?page=2&page_size=2",
        headers=admin_headers,
    )
    assert response.status_code == 200
    assert response.json()["pagination"] | {"next_cursor": None} == {
        "page": 2,
        "page_size": 2,
        "total_records": 3,
        "total_pages": 2,
        "next_cursor": None,
    }
    assert [row["request_key"] for row in response.json()["data"]] == ["historic-api-pagination-0"]


@pytest.mark.asyncio
async def test_create_endpoint_acquires_closed_dates_by_default(
    client, test_session, admin_headers, monkeypatch
) -> None:
    today = date(2026, 9, 1)
    monkeypatch.setattr(
        historical_backfill, "utc_now", lambda: datetime(2026, 9, 1, 0, tzinfo=timezone.utc)
    )
    closed = today - timedelta(days=1)
    await _seed_scope(test_session, today)
    await test_session.execute(
        delete(CalendarRevisionDay).where(CalendarRevisionDay.trade_date == closed)
    )
    revision = await test_session.scalar(
        select(CalendarYearRevision).where(CalendarYearRevision.market == "TW")
    )
    assert revision is not None
    test_session.add(
        CalendarRevisionDay(
            id=uuid7(),
            calendar_revision_id=revision.id,
            trade_date=closed,
            day_status="closed",
            is_open=False,
            source_kind="test",
        )
    )
    await test_session.flush()

    response = await client.post(
        "/api/v1/admin/historical-backfills",
        headers=admin_headers,
        json={
            "provider": "finlab",
            "dataset_key": "tw_equity_eod",
            "start_date": closed.isoformat(),
            "end_date": today.isoformat(),
            "request_key": "historic-api-mixed-closed-open",
        },
    )
    assert response.status_code == 202
    assert response.json()["start_date"] == closed.isoformat()
    assert response.json()["end_date"] == today.isoformat()
    assert [item["trade_date"] for item in response.json()["items"]] == [
        closed.isoformat(),
        today.isoformat(),
    ]
    assert (
        await test_session.scalar(select(func.count()).select_from(HistoricalBackfillRequest)) == 1
    )
    assert await test_session.scalar(select(func.count()).select_from(HistoricalBackfillItem)) == 2


@pytest.mark.asyncio
async def test_create_endpoint_calendar_gap_uses_default(
    client, test_session, admin_headers, historical_backfill_clock
) -> None:
    today = historical_backfill_clock.date()
    await _seed_scope(test_session, today)
    await test_session.execute(
        delete(CalendarRevisionDay).where(
            CalendarRevisionDay.trade_date == today - timedelta(days=1)
        )
    )
    response = await client.post(
        "/api/v1/admin/historical-backfills",
        headers=admin_headers,
        json={
            "provider": "finlab",
            "dataset_key": "tw_equity_eod",
            "start_date": (today - timedelta(days=1)).isoformat(),
            "end_date": today.isoformat(),
            "request_key": "historic-api-calendar-gap",
        },
    )
    assert response.status_code == 202
    assert (
        await test_session.scalar(select(func.count()).select_from(HistoricalBackfillRequest))
    ) == 1
    assert await test_session.scalar(select(func.count()).select_from(HistoricalBackfillItem)) == 2


@pytest.fixture(autouse=True)
def queue_clock(monkeypatch):
    from app.services import historical_backfill, provider_work

    monkeypatch.setattr(provider_work, "utc_now", lambda: historical_backfill.utc_now())


@pytest.fixture
def client(client, test_session):
    from tests.owned_history import OwnedHistoricalClient

    return OwnedHistoricalClient(client, test_session)
