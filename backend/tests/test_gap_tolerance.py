"""US equity daily gaps within 1% of the plan raise no alert but stay recorded (2027-01-01)."""

from datetime import datetime, timedelta, timezone
from fractions import Fraction

import pytest
from sqlalchemy import select

from app.execution_profiles import scheduler_key
from app.models.registry import (
    DatasetRegistry,
    FullMarketDatasetState,
    MissingDeliveryAlert,
    SchedulerControl,
)
from app.services import complement_backfill, gap_tolerance
from app.services.completeness_matrix import completeness_matrix
from app.services.delivery_monitor import _scan_full_market_feed
from app.services.delivery_plan_summary import refresh_plan_summary
from app.services.gap_tolerance import within_gap_tolerance
from app.services.market_freshness import _ConfiguredFeed, _profile_feed_freshness
from tests import test_member_historical
from tests.test_member_historical import FIRST, _plan, setup
from tests.test_us_equity_fmp_complement import COMPLEMENT, PRIMARY, _fmp_release, _fmp_row


@pytest.mark.parametrize(
    ("provider", "dataset_key", "gaps", "tolerated"),
    [
        ("fmp", "us_equity_fmp_eod", 0, False),
        ("fmp", "us_equity_fmp_eod", 1, True),
        # 1% of 5,849 members is 58.49.
        ("fmp", "us_equity_fmp_eod", 58, True),
        ("fmp", "us_equity_fmp_eod", 59, False),
        ("fmp", "hk_equity_fmp_eod", 1, False),
        ("twelve_data", "us_equity_eod", 1, False),
    ],
)
def test_only_the_fmp_us_equity_feed_tolerates_up_to_one_percent(
    provider, dataset_key, gaps, tolerated
):
    assert within_gap_tolerance(provider, dataset_key, expected=5849, gaps=gaps) is tolerated


@pytest.mark.asyncio
async def test_a_plan_within_the_tolerance_resolves_its_alert_and_keeps_the_gap_listed(
    test_session, monkeypatch, client, admin_headers
):
    db = test_session
    _, body, release = await setup(db, monkeypatch, "twelve_data")
    provider, key = COMPLEMENT
    monkeypatch.setitem(test_member_historical.SCOPES, provider, key)
    listed = await _fmp_release(db, release)
    plan = await _plan(db, provider, listed.release_id, FIRST, body.members[:2])
    plan.deadline_at = datetime(2026, 10, 16, 3, 30, tzinfo=timezone.utc)
    dataset = await db.get(DatasetRegistry, key)
    control = await db.get(SchedulerControl, scheduler_key(provider))
    control.desired_state = "running"
    db.add(FullMarketDatasetState(dataset_key=key, first_start_date=FIRST))
    await db.commit()
    # Twelve Data's fill has run and wrote only the first member.
    due = complement_backfill.complement_at(FIRST)
    [request] = await complement_backfill.schedule_due_complement_backfills(db, now=due)
    request.status = "completed"
    await _fmp_row(db, body.members[0].symbol, FIRST, feed=PRIMARY)
    await refresh_plan_summary(db, plan.plan_id)
    await db.commit()
    monkeypatch.setattr("app.api.v1.admin.utc_now", lambda: due)

    async def check(*, tolerated: bool) -> None:
        feed = await _profile_feed_freshness(
            db,
            _ConfiguredFeed(dataset, provider, "market_eod", 2, None, ()),
            "full_market",
            due,
            FIRST.isoformat(),
        )
        assert feed.status == "partial" and feed.overdue is not tolerated
        matrix = await completeness_matrix(
            db, date_from=FIRST, date_to=FIRST, dataset_key=key, now=due
        )
        cell = matrix.rows[0].cells[0]
        assert cell.state == ("incomplete" if tolerated else "late")
        assert cell.open_alert is not tolerated
        assert (cell.counts.data, cell.counts.missing) == (1, 1)
        summary = (
            await client.get(
                f"/api/v1/admin/delivery-plans/{plan.plan_id}/summary", headers=admin_headers
            )
        ).json()
        assert summary["gap_tolerated"] is tolerated and summary["is_late"] is not tolerated
        assert [gap["status"] for gap in summary["gaps"]] == ["missing"]

    async def scan(at: datetime) -> tuple[int, int]:
        result = await _scan_full_market_feed(
            db,
            dataset=dataset,
            source=provider,
            schema_id="market_eod",
            schema_version=2,
            evaluated_at=at,
        )
        await db.commit()
        return result

    # One gap in two members is above 1%: the monitor raises the alert.
    assert await scan(due) == (1, 0)
    await check(tolerated=False)

    monkeypatch.setitem(gap_tolerance.GAP_TOLERANCE, COMPLEMENT, Fraction(1, 2))
    assert await scan(due + timedelta(minutes=5)) == (0, 1)
    alert = await db.scalar(
        select(MissingDeliveryAlert).where(
            MissingDeliveryAlert.dataset_key == key,
            MissingDeliveryAlert.expected_data_date == FIRST,
        )
    )
    await db.refresh(alert)
    assert alert.status == "resolved"
    assert alert.details == {
        "code": "WITHIN_GAP_TOLERANCE",
        "execution_profile": "full_market",
        "plan_id": str(plan.plan_id),
        "expected": 2,
        "missing": 1,
        "blocked": 0,
    }
    await check(tolerated=True)
    # A later scan neither reopens the alert nor resolves it again.
    assert await scan(due + timedelta(minutes=10)) == (0, 0)
