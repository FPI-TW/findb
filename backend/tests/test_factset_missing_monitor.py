"""Expected HK sessions count toward escalation; proved no-data resets a member."""

from datetime import date, datetime, timezone

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models.registry import (
    DatasetRegistry,
    IngestionRun,
    MissingDeliveryAlert,
    UniverseRelease,
)
from app.schemas.full_market import DeliveryOutcomeRequest, DeliveryPlanCreateRequest
from app.services.delivery_monitor import _scan_full_market_feed
from app.services.full_market import create_plan, record_outcome
from tests.full_market_fixtures import historical_admission
from tests.test_factset_historical import setup
from tests.test_full_market import _calendar


@pytest.mark.asyncio
async def test_five_expected_days_exclude_weekend_and_no_data_resets_streak(
    test_session, monkeypatch
):
    await setup(test_session, monkeypatch)
    days = [date(2026, 10, day) for day in (20, 21, 22, 23, 26)]
    # Past the last day's deadline, 12 hours after the 20:00 Hong Kong start.
    now = datetime(2026, 10, 27, 1, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.full_market.utc_now", lambda: now)
    monkeypatch.setattr("app.services.full_market_admission.utc_now", lambda: now)
    await _calendar(test_session, "HK", open_dates=days)
    dataset = await test_session.get(DatasetRegistry, "hk_equity_eod")
    release = await test_session.scalar(
        select(UniverseRelease).where(UniverseRelease.provider == "factset")
    )
    await historical_admission(test_session, dataset, release, days[0], None)
    plans = []
    for day in days:
        plans.append(
            await create_plan(
                test_session,
                DeliveryPlanCreateRequest(
                    version=1,
                    provider="factset",
                    dataset_key=dataset.dataset_key,
                    trade_date=day,
                    release_id=release.release_id,
                ),
                allowed_datasets=[dataset.dataset_key],
            )
        )
    reset_plan = plans[2]
    await record_outcome(
        test_session,
        reset_plan.plan_id,
        DeliveryOutcomeRequest(
            version=1,
            work_item_id=reset_plan.parts[0].work_item_id,
            member_key="00002",
            outcome="no_data",
            reason="no_trade",
            evidence={
                "url": "https://example.org/official/no-trade",
                "sha256": "a" * 64,
                "observed_at": now,
                "source_symbol": "BBBBBB-L",
                "trade_date": days[2],
                "source_status": "no_trade",
                "source_excerpt": "Official no-trade test fixture.",
            },
        ),
        provider="factset",
        allowed_datasets=[dataset.dataset_key],
    )
    await _scan_full_market_feed(
        test_session,
        dataset=dataset,
        source="factset",
        schema_id="market_eod",
        schema_version=2,
        evaluated_at=now,
    )
    alerts = list(
        await test_session.scalars(
            select(MissingDeliveryAlert).order_by(MissingDeliveryAlert.expected_data_date)
        )
    )
    assert [row.expected_data_date for row in alerts] == days
    assert alerts[-2].details["severity"] == "warning"
    assert alerts[-1].details["severity"] == "error"
    assert alerts[-1].details["long_gap_members"] == [
        {"member_key": "00001", "consecutive_trading_days": 5}
    ]
    monkeypatch.setattr(get_settings(), "EOD_LONG_GAP_TRADING_DAYS", 6)
    await _scan_full_market_feed(
        test_session,
        dataset=dataset,
        source="factset",
        schema_id="market_eod",
        schema_version=2,
        evaluated_at=now,
    )
    await test_session.refresh(alerts[-1])
    assert alerts[-1].details["severity"] == "warning"


def _historical_run(day: date, *, failed: int = 0) -> IngestionRun:
    return IngestionRun(
        dataset_key="hk_equity_eod",
        source="factset",
        schema_id="market_eod",
        schema_version=2,
        batch_data_date=day,
        is_rerun=False,
        status="completed",
        total_records=2,
        success_records=2 - failed,
        failed_records=failed,
    )


@pytest.mark.asyncio
async def test_backfilled_dates_before_the_first_plan_stay_resolved(test_session, monkeypatch):
    """A provider switch leaves dates before the first daily plan; backfill settles them."""
    await setup(test_session, monkeypatch)
    days = [date(2026, 10, day) for day in (20, 21, 22, 23, 26)]
    now = datetime(2026, 10, 27, 1, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.full_market.utc_now", lambda: now)
    monkeypatch.setattr("app.services.full_market_admission.utc_now", lambda: now)
    await _calendar(test_session, "HK", open_dates=days)
    dataset = await test_session.get(DatasetRegistry, "hk_equity_eod")
    release = await test_session.scalar(
        select(UniverseRelease).where(UniverseRelease.provider == "factset")
    )
    await historical_admission(test_session, dataset, release, days[0], None)
    for day in days[3:]:
        await create_plan(
            test_session,
            DeliveryPlanCreateRequest(
                version=1,
                provider="factset",
                dataset_key=dataset.dataset_key,
                trade_date=day,
                release_id=release.release_id,
            ),
            allowed_datasets=[dataset.dataset_key],
        )

    async def scan() -> dict[date, MissingDeliveryAlert]:
        await _scan_full_market_feed(
            test_session,
            dataset=dataset,
            source="factset",
            schema_id="market_eod",
            schema_version=2,
            evaluated_at=now,
        )
        rows = await test_session.scalars(
            select(MissingDeliveryAlert).execution_options(populate_existing=True)
        )
        return {row.expected_data_date: row for row in rows}

    before = await scan()
    assert [before[day].status for day in days[:3]] == ["open"] * 3

    # Days 1-2 are backfilled; day 3's only backfill run had a failed record.
    test_session.add_all(
        [_historical_run(days[0]), _historical_run(days[1]), _historical_run(days[2], failed=1)]
    )
    await test_session.flush()
    after = await scan()
    assert [after[day].status for day in days[:3]] == ["resolved", "resolved", "open"]
    # The backfilled days break the unplanned streak instead of escalating it.
    assert after[days[2]].details["consecutive_unplanned_days"] == 1

    again = await scan()
    assert [again[day].status for day in days[:2]] == ["resolved", "resolved"]
