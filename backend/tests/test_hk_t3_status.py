"""T+3 defers eligible members only. The delivery evidence remains unchanged."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.api.v1 import admin
from app.config import get_settings
from app.execution_profiles import scheduler_key
from app.models.registry import (
    DailyDeliveryPlan,
    DatasetRegistry,
    MissingDeliveryAlert,
    SchedulerControl,
)
from app.services import hk_t3, hk_t3_status
from app.services.completeness_matrix import completeness_matrix
from app.services.delivery_monitor import _scan_full_market_feed
from app.services.delivery_plan_queries import list_delivery_plans
from app.services.full_market import reconcile_plan
from app.services.official_halts import HK_FMP
from tests.test_hk_t3 import DAY, DAYS, NOW, setup


async def _scan(db, now=NOW):
    await _scan_full_market_feed(
        db,
        dataset=await db.get(DatasetRegistry, HK_FMP),
        source="fmp",
        schema_id="market_eod",
        schema_version=2,
        evaluated_at=now,
    )
    return await db.scalar(
        select(MissingDeliveryAlert)
        .where(
            MissingDeliveryAlert.dataset_key == HK_FMP,
            MissingDeliveryAlert.expected_data_date == DAY,
            MissingDeliveryAlert.status == "open",
        )
        .execution_options(populate_existing=True)
    )


async def _plan(db):
    return await db.scalar(select(DailyDeliveryPlan).where(DailyDeliveryPlan.dataset_key == HK_FMP))


@pytest.mark.parametrize("active", [False, True])
async def test_mixed_monitor_list_detail_and_matrix(test_session, monkeypatch, active):
    db = test_session
    report = await setup(db, monkeypatch)
    monkeypatch.setattr(get_settings(), "HK_T3_ALERT_MODE", "active" if active else "shadow")
    monkeypatch.setattr(get_settings(), "EOD_LONG_GAP_TRADING_DAYS", 1)
    plan = await _plan(db)
    summary = await reconcile_plan(db, plan, now=NOW)
    waiting = await hk_t3_status.assess(db, plan, summary, NOW)
    assert waiting.phase == "reports_pending"
    assert waiting.pending_t3_count == 2
    await report(DAYS[-1])
    alert = await _scan(db)
    assert alert.details["blocked"] == 5
    view = alert.details["hk_t3"]
    assert view["phase"] == "awaiting_dispatch"
    assert view["pending_t3_count"] == 2 and view["actionable_gap_count"] == 3
    assert len(alert.details["long_gap_members"]) == (3 if active else 5)
    listed = await list_delivery_plans(
        db,
        dataset_key=HK_FMP,
        trade_date=DAY,
        limit=20,
        page=None,
        page_size=None,
        summary_only=True,
        now=NOW,
    )
    row = listed.data[0]
    assert row.hk_t3.model_dump(mode="json") == view
    assert row.summary.blocked == 5 and row.summary.is_late and row.complement_at is None
    matrix = await completeness_matrix(db, date_from=DAY, date_to=DAY, dataset_key=HK_FMP, now=NOW)
    cell = matrix.rows[0].cells[0]
    assert cell.state == "late" and cell.hk_t3 == row.hk_t3
    monkeypatch.setattr(admin, "utc_now", lambda: NOW)
    detail = await admin.get_full_market_delivery_summary(plan.plan_id, ["pending_t3"], 2, 1, db=db)
    assert detail.gaps_total == 2 and detail.gaps[0]["member_key"] == "00004"
    assert detail.gaps[0]["status"] == "blocked" and detail.gaps[0]["t3_pending"]
    detail = await admin.get_full_market_delivery_summary(
        plan.plan_id, ["actionable"], 1, 20, db=db
    )
    assert {g["member_key"] for g in detail.gaps} == {"00002", "00003", "00005"}
    assert not hk_t3_status.stored_status(view, gaps=4, now=NOW)
    assert not hk_t3_status.stored_status(view, gaps=5, now=NOW + timedelta(days=1))


async def test_frozen_selection_and_terminal_retry(test_session, monkeypatch):
    db = test_session
    report = await setup(db, monkeypatch)
    await report(DAYS[-1])
    monkeypatch.setattr(get_settings(), "HK_T3_ALERT_MODE", "active")
    req = await hk_t3.schedule_due_hk_t3(db, now=NOW)
    plan = await _plan(db)
    summary = await reconcile_plan(db, plan, now=NOW)
    status = await hk_t3_status.assess(db, plan, summary, NOW)
    assert status.phase == "queued" and status.pending_t3_count == 2
    req.status = "partial"
    await db.flush()
    status = await hk_t3_status.assess(db, plan, summary, NOW)
    assert status.pending_t3_count == 0 and status.actionable_gap_count == 5
    assert not await hk_t3_status.assess(db, plan, summary, NOW + timedelta(days=1))
    control = await db.get(SchedulerControl, scheduler_key("fmp"))
    control.desired_state = "stopped"
    await db.flush()
    assert not await hk_t3_status.assess(db, plan, summary, NOW)


async def test_only_pending_defers_until_expiry_without_hiding_raw_gap(test_session, monkeypatch):
    from app.services.market_freshness import _ConfiguredFeed, _feed_snapshots, _profile_feed_row

    db = test_session
    report = await setup(db, monkeypatch, count=1)
    monkeypatch.setattr(get_settings(), "HK_T3_ALERT_MODE", "shadow")
    before = NOW - timedelta(days=5)
    alert = await _scan(db, before)
    assert alert.details["hk_t3"]["phase"] == "scheduled"
    monkeypatch.setattr(get_settings(), "HK_T3_ALERT_MODE", "active")
    assert await _scan(db, before) is None
    cell = (
        (await completeness_matrix(db, date_from=DAY, date_to=DAY, dataset_key=HK_FMP, now=before))
        .rows[0]
        .cells[0]
    )
    assert cell.state == "pending_complement" and cell.complement_at == NOW
    assert cell.counts.blocked == 1 and cell.hk_t3.actionable_gap_count == 0
    snapshot = (await _feed_snapshots(db, "full_market", [(HK_FMP, "fmp", DAY, DAY)], before))[
        (HK_FMP, "fmp")
    ]
    feed = _ConfiguredFeed(await db.get(DatasetRegistry, HK_FMP), "fmp", "market_eod", 2, None, ())
    result = _profile_feed_row(feed, before, DAY, snapshot, False, None)
    assert result.status == "pending_complement" and not result.overdue
    assert result.hk_t3 == cell.hk_t3 and result.complement_at == NOW
    await report(DAYS[-1])
    req = await hk_t3.schedule_due_hk_t3(db, now=NOW)
    assert req
    assert not await _scan(db, NOW)
    expired = await _scan(db, cell.hk_t3.expires_at)
    assert expired.alert_id == alert.alert_id
    assert "hk_t3" not in expired.details and expired.details["blocked"] == 1


async def test_disabling_or_losing_calendar_keeps_the_alert(test_session, monkeypatch):
    from app.models.canonical import CalendarRevisionDay

    db = test_session
    await setup(db, monkeypatch, count=1)
    monkeypatch.setattr(get_settings(), "HK_T3_ALERT_MODE", "active")
    assert await _scan(db) is None
    monkeypatch.setattr(get_settings(), "HK_T3_ALERT_MODE", "off")
    assert await _scan(db)
    monkeypatch.setattr(get_settings(), "HK_T3_ALERT_MODE", "active")
    assert not await _scan(db)
    await db.delete(
        await db.scalar(
            select(CalendarRevisionDay).where(CalendarRevisionDay.trade_date == DAYS[1])
        )
    )
    await db.flush()
    assert await _scan(db)


async def test_dispatch_delay_and_stop_do_not_leave_waiting_counts(
    test_session, monkeypatch, caplog
):
    from app.models.registry import DailyDeliveryPlanSummary

    db = test_session
    report = await setup(db, monkeypatch, count=1)
    await report(DAYS[-1])
    monkeypatch.setattr(get_settings(), "HK_T3_ALERT_MODE", "active")
    for n in range(6):
        assert not await _scan(db, NOW + timedelta(minutes=n))
    assert caplog.text.count("HK T+3 dispatch delayed") == 1
    plan = await _plan(db)
    stored = select(DailyDeliveryPlanSummary.hk_t3).where(
        DailyDeliveryPlanSummary.plan_id == plan.plan_id
    )
    assert (await db.scalar(stored))["dispatch_wait_scans"] == 6
    control = await db.get(SchedulerControl, scheduler_key("fmp"))
    control.desired_state = "stopped"
    await db.flush()
    assert not await _scan(db)
    assert await db.scalar(stored) is None


async def test_58_blocked_are_52_pending_and_6_temporary(test_session, monkeypatch):
    """Replay the Dec 30 shape with synthetic prices and actual temporary ranges."""
    from tests import test_full_market

    db = test_session
    temporary = {"02986", "02988", "02994", "02995", "08590", "08593"}
    keys = [f"{n:05d}" for n in range(100, 152)] + sorted(temporary)
    original = test_full_market._universe

    def universe(*args, **kwargs):
        body = original(*args, **kwargs)
        return body.model_copy(
            update={
                "members": [
                    member.model_copy(update={"symbol": key, "provider_symbol": key[1:] + ".HK"})
                    for key, member in zip(keys, body.members, strict=True)
                ]
            }
        )

    monkeypatch.setattr(test_full_market, "_universe", universe)
    monkeypatch.setattr(get_settings(), "HK_T3_ALERT_MODE", "active")
    report = await setup(db, monkeypatch, count=len(keys))
    before = NOW - timedelta(days=5)
    alert = await _scan(db, before)
    assert alert.details["blocked"] == 58
    assert alert.details["hk_t3"]["pending_t3_count"] == 52
    assert alert.details["hk_t3"]["actionable_gap_count"] == 6
    plan = await _plan(db)
    monkeypatch.setattr(admin, "utc_now", lambda: before)
    detail = await admin.get_full_market_delivery_summary(
        plan.plan_id, ["actionable"], 1, 10, db=db
    )
    assert detail.gaps_total == 6
    assert {g["member_key"] for g in detail.gaps} == temporary
    assert all(g["t3_reason"] == "temporary" for g in detail.gaps)
    await report(DAYS[-1])
    request = await hk_t3.schedule_due_hk_t3(db, now=NOW)
    assert (
        set(request.universe_snapshot["dates"][DAY.isoformat()]["selected"])
        == set(keys) - temporary
    )


async def test_late_delivery_reduces_only_pending_before_partial_settlement(
    test_session, monkeypatch
):
    from app.models.provider_work import ProviderWork
    from app.services.historical_backfill import frozen_cohort
    from tests.test_hk_t3 import ingest

    db = test_session
    report = await setup(db, monkeypatch)
    await report(DAYS[-1])
    monkeypatch.setattr(get_settings(), "HK_T3_ALERT_MODE", "active")
    monkeypatch.setattr(hk_t3, "utc_now", lambda: NOW)
    request = await hk_t3.schedule_due_hk_t3(db)
    work = await db.scalar(select(ProviderWork).where(ProviderWork.kind == "historical"))
    # A historical repair counts only with the worker's frozen contract and mapping.
    cohort = await frozen_cohort(db, request.items[0])
    work.manifest = {
        "contract": {"schema_id": "market_eod", "schema_version": 2},
        "members": [
            {
                "key": row["member_key"],
                "source_symbol": row["provider_symbol"],
                "mapping_status": row["mapping_status"],
            }
            for row in cohort["members"]
        ],
    }
    assert (await ingest(db, work.work_id)).success_records == 1
    alert = await _scan(db)
    assert (alert.details["data"], alert.details["blocked"]) == (1, 4)
    view = alert.details["hk_t3"]
    assert (view["pending_t3_count"], view["actionable_gap_count"]) == (1, 3)
    request.status = "partial"
    await db.flush()
    alert = await _scan(db)
    assert alert.details["data"] == 1
    view = alert.details["hk_t3"]
    assert (view["pending_t3_count"], view["actionable_gap_count"]) == (0, 4)
