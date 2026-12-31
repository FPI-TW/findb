"""HK equity acceptance across the service boundaries, with the production catalog (#1012)."""

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import select

from app.models.canonical import EODFieldCorrection, Instrument, MarketDataEOD
from app.models.raw import RawMarketPayload
from app.models.registry import DQIssue, IngestionRun, NormalizationJob
from app.schemas.admin import PatchEODRequest
from app.services.admin import patch_eod_record
from app.services.delivery_plan_summary import stored_summary_response
from app.services.official_halts import HK_FMP
from tests.test_canonical_ingest_api import _execute_run
from tests.test_eod_field_correction import QUOTED, _served, write_provider
from tests.test_exchange_daily_quote import DAY, FETCHED, deliver, quote, seed_dataset, stub_stores
from tests.test_full_market import _activated_plan, _dataset, _source_headers
from tests.test_full_market_lateness import _block
from tests.test_hk_equity_fmp import write
from tests.test_official_halts import _halt, _hkex_plan, _members
from tests.test_provider_work import attest_cutover


@pytest.mark.parametrize("traded,volume", [(True, 42), (True, 42.25), (False, 42)])
async def test_source_queue_and_serve_require_confirmed_trade(
    owned_client, test_engine, test_session, monkeypatch, traded, volume
):
    """A valid FMP payload arriving first stays invisible, even on redelivery."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "fetcher/src"))
    from findb_fetcher.providers.fmp import hk_equity_row

    db = test_session
    monkeypatch.setattr("tests.test_full_market.DAY", DAY)
    _, _, plan = await _activated_plan(db, HK_FMP, count=1, open_dates=[DAY])
    await seed_dataset(db)
    await attest_cutover(db)
    headers = await _source_headers(db, "fmp", [HK_FMP])
    await db.commit()
    raw = json.dumps(
        [
            {
                "symbol": "0001.HK",
                "date": DAY.isoformat(),
                "adjOpen": 345,
                "adjHigh": 355,
                "adjLow": 334,
                "adjClose": 342,
                "volume": volume,
            }
        ]
    ).encode()
    row = hk_equity_row(raw, symbol="00001", day=DAY, currency="HKD")

    async def submit(key):
        response = await owned_client.post(
            "/api/v1/source/ingest",
            headers=headers,
            json={
                "dataset_key": HK_FMP,
                "source": "fmp",
                "schema_id": "market_eod",
                "schema_version": 2,
                "delivery": {
                    "slot_id": "asia_pacific_markets_window",
                    "scheduled_for": FETCHED.isoformat(),
                    "target_data_date": DAY.isoformat(),
                    "work_item_id": plan.parts[0].work_item_id,
                },
                "idempotency_key": key,
                "request_key": key,
                "fetched_at": FETCHED.isoformat(),
                "payload": {
                    "batch": {
                        "data_date": DAY.isoformat(),
                        "declared_record_count": 1,
                        "delivery_mode": "incremental",
                    },
                    "data": [row],
                },
            },
        )
        assert response.status_code == 202, response.text
        run_id = UUID(response.json()["run_id"])
        run = await db.get(IngestionRun, run_id)
        saved = await db.get(RawMarketPayload, run.raw_payload_id)
        assert saved.payload["data"][0]["source_symbol"] == "0001.HK"
        assert await db.scalar(select(NormalizationJob).where(NormalizationJob.run_id == run_id))
        assert run.delivery_part_id == plan.parts[0].part_id
        return run_id

    first = await submit("fmp-early")
    await _execute_run(db, test_engine, first)
    iid = await db.scalar(
        select(Instrument.instrument_id).where(
            Instrument.symbol == "00001", Instrument.market == "HK"
        )
    )
    assert iid is not None

    async def served():
        r = await owned_client.get("/api/v1/serve/eod", params={"instruments": str(iid)})
        assert r.status_code == 200, r.text
        return r.json()["data"]

    assert await served() == []
    assert await db.scalar(
        select(DQIssue).where(DQIssue.run_id == first, DQIssue.issue_type == "HKEX_PENDING")
    )
    official = (
        quote("00001")
        if traded
        else quote("00001", volume=0, turnover=0, trading_status="no_trade")
    )
    await deliver(db, stub_stores(monkeypatch), [official])
    assert await served() == []
    second = await submit("fmp-confirmation")
    await _execute_run(db, test_engine, second)
    if not traded:
        assert await served() == []
        assert await db.scalar(
            select(DQIssue).where(
                DQIssue.run_id == second, DQIssue.issue_type == "HKEX_NOT_TRADING"
            )
        )
        return
    bar = await _served(owned_client, iid)
    assert bar["source"] == "fmp" and Decimal(bar["open"]) == 345
    assert {key: Decimal(str(bar[key])) for key in QUOTED} == QUOTED
    assert bar["field_sources"] == dict.fromkeys(QUOTED, "hkex")
    correction = (await db.scalars(select(EODFieldCorrection))).one()
    assert correction.run_id == second and correction.before["close"] == "342"
    assert correction.before.get("volume") == ("42" if volume == 42 else None)
    assert correction.archive_id is not None
    assert (await stored_summary_response(db, plan)).data == 1


async def test_plan_keeps_traded_gap_and_reconciles_late_halts(test_session, client, monkeypatch):
    db = test_session
    _, _, plan = await _activated_plan(db, HK_FMP, count=3)
    exchange = await _hkex_plan(db)
    members = await _members(db, plan)
    from app.services import provider_work

    await attest_cutover(db)
    headers = await _source_headers(db, "fmp", [HK_FMP])
    await provider_work.enqueue(
        db,
        provider="fmp",
        dataset_key=HK_FMP,
        kind="daily",
        stable_key=f"daily:full_market:{HK_FMP}:{plan.trade_date}",
        trade_date=plan.trade_date,
        execution_profile="full_market",
    )
    await db.commit()
    base = "/api/v1/source/provider-work"
    resp = await client.post(
        f"{base}/claim",
        headers=headers,
        json={
            "protocol": "provider-work-v1",
            "host_lock_identity": "local:1:23",
            "lane": "equity",
            "recover": True,
        },
    )
    assert resp.status_code == 200 and resp.json()["work"], resp.text
    work = resp.json()["work"]
    fence = {k: work[k] for k in ("generation", "token")}

    async def call(action, **kwargs):
        r = await client.post(
            f"{base}/{work['work_id']}/{action}", headers=headers, json={**fence, **kwargs}
        )
        assert r.status_code == 200, r.text
        return r.json()

    await call(
        "manifest",
        manifest={
            "mode": "canonical",
            "plan_id": str(plan.plan_id),
            "members": [{"key": k} for k in members],
        },
    )
    auth = await client.post(f"{base}/{work['work_id']}/official-status", json=fence)
    assert auth.status_code == 401
    assert (await call("official-status"))["statuses"] == dict.fromkeys(members, "pending")
    await deliver(
        db,
        stub_stores(monkeypatch),
        [quote("00003", trade_date=plan.trade_date.isoformat())],
        day=plan.trade_date,
    )
    assert (await call("official-status"))["statuses"]["00003"] == "traded"
    await _block(db, plan, "fmp", members["00001"], "hkex_pending")
    await _block(db, plan, "fmp", members["00003"], "no_source_row")
    await _halt(db, exchange, "00001")
    await _halt(db, exchange, "00002", "no_trade")
    summary = await stored_summary_response(db, plan)
    assert (summary.data, summary.no_data, summary.blocked, summary.missing) == (0, 2, 1, 0)
    from app.services.full_market import get_plan

    summary = (await get_plan(db, plan.plan_id, provider="fmp", allowed_datasets=[HK_FMP])).summary
    assert [(gap["member_key"], gap["reason"]) for gap in summary.gaps] == [
        ("00003", "no_source_row")
    ]
    assert (await call("official-status"))["statuses"] == {
        "00001": "halted",
        "00002": "no_trade",
        "00003": "traded",
    }
    assert await db.scalar(select(MarketDataEOD)) is None
    await call("close")
    assert (await call("settle", outcome="partial", proof={}))["state"] == "partial"


async def test_rmb_absence_is_visible_without_blocking_delivery(test_session, monkeypatch):
    from app.services.delivery_monitor import advance_gap_streaks
    from app.services.full_market import plan_complete, reconcile_plan
    from tests import test_full_market as fixtures

    universe = fixtures._universe(HK_FMP, 1)
    universe.members[0].symbol = "80020"
    universe.members[0].provider_symbol = "80020.HK"
    universe.members[0].currency = "CNY"
    monkeypatch.setattr(fixtures, "_universe", lambda *args, **kwargs: universe)
    db = test_session
    _, _, plan = await _activated_plan(db, HK_FMP, count=1)
    await seed_dataset(db)
    member = (await _members(db, plan))["80020"]
    await deliver(
        db,
        stub_stores(monkeypatch),
        [quote("80020", currency="CNY", trade_date=plan.trade_date.isoformat())],
        day=plan.trade_date,
    )
    assert (await reconcile_plan(db, plan)).missing == 1
    await _block(db, plan, "fmp", member, "no_source_row")
    stored = await stored_summary_response(db, plan)
    assert plan_complete(stored)
    assert (stored.unavailable, stored.mapping_gap, stored.data, stored.no_data) == (1, 0, 0, 0)
    summary = await reconcile_plan(db, plan)
    assert summary.gaps == [
        {"member_key": "80020", "status": "unavailable", "reason": "rmb_counter_missing"}
    ]
    assert advance_gap_streaks({"80020": 2}, summary.gaps) == {}
    assert member.outcome_reason == "no_source_row"
    assert await db.scalar(select(MarketDataEOD)) is None


async def test_fmp_cannot_replace_factset_or_manual_history(test_session, monkeypatch, client):
    db = test_session
    await _dataset(db, HK_FMP)
    await _dataset(db, "hk_equity_eod")
    await seed_dataset(db)
    await write_provider(db)
    bar = (await db.scalars(select(MarketDataEOD))).one()
    iid, original = bar.instrument_id, bar.run_id
    await deliver(db, stub_stores(monkeypatch))
    for manual in (False, True):
        if manual:
            await patch_eod_record(
                db,
                iid,
                DAY,
                PatchEODRequest(close=Decimal("343.90"), correction_reason="verified manually"),
                "admin-key",
            )
        await write(db, open="345")
        bar = await _served(client, iid)
        assert bar["source"] == "factset" and Decimal(bar["open"]) == 350
        assert Decimal(bar["close"]) == (Decimal("343.90") if manual else QUOTED["close"])
        assert await db.scalar(select(MarketDataEOD.run_id)) == original


async def test_serve_exposes_history_exception_until_exchange_verification(
    test_session, client, monkeypatch
):
    db = test_session
    await _dataset(db, HK_FMP)
    await seed_dataset(db)
    day = date(2026, 9, 28)
    assert (await write(db, day, historical=True)).success_records == 1
    iid = await db.scalar(select(MarketDataEOD.instrument_id))
    assert (await _served(client, iid))["flags"] == ["hkex_unverified"]
    await deliver(db, stub_stores(monkeypatch), [quote(trade_date=day.isoformat())], day=day)
    assert not (await _served(client, iid)).get("flags")


async def test_fmp_gap_escalates_only_after_five_expected_sessions(test_session, monkeypatch):
    from datetime import datetime, timezone

    from app.config import get_settings
    from app.execution_profiles import scheduler_key
    from app.models.registry import MissingDeliveryAlert, SchedulerDataset
    from app.schemas.full_market import DeliveryPlanCreateRequest
    from app.services.delivery_monitor import _scan_full_market_feed
    from app.services.full_market import create_plan
    from tests.full_market_fixtures import historical_admission
    from tests.test_full_market import _baseline, _calendar

    db = test_session
    days = [date(2026, 10, d) for d in (20, 21, 22, 23, 26)]
    now = datetime(2026, 10, 27, 1, tzinfo=timezone.utc)
    monkeypatch.setattr("app.services.full_market.utc_now", lambda: now)
    monkeypatch.setattr("app.services.full_market_admission.utc_now", lambda: now)
    ds = await _dataset(db, HK_FMP)
    await _calendar(db, "HK", open_dates=days + [date(2026, 10, d) for d in (27, 28, 29, 30)])
    monkeypatch.setattr(get_settings(), "HK_T3_ALERT_MODE", "shadow")
    _, release = await _baseline(db, HK_FMP, 1, days[0])
    await historical_admission(db, ds, release, days[0], None)
    for day in days:
        plan = await create_plan(
            db,
            DeliveryPlanCreateRequest(
                version=1,
                dataset_key=HK_FMP,
                provider="fmp",
                trade_date=day,
                release_id=release.release_id,
            ),
            allowed_datasets=[HK_FMP],
        )
        await _block(db, plan, "fmp", (await _members(db, plan))["00001"], "no_source_row")
    # Only the fifth gap has official trading evidence to allow a retry.
    await seed_dataset(db)
    db.add(SchedulerDataset(scheduler_key=scheduler_key("fmp"), dataset_key=HK_FMP))
    await db.commit()
    await deliver(
        db,
        stub_stores(monkeypatch),
        [quote("00001", trade_date=days[-1].isoformat())],
        day=days[-1],
    )

    async def scan(at):
        await _scan_full_market_feed(
            db, dataset=ds, source="fmp", schema_id="market_eod", schema_version=2, evaluated_at=at
        )

    await scan(now)
    alerts = list(
        await db.scalars(
            select(MissingDeliveryAlert).order_by(MissingDeliveryAlert.expected_data_date)
        )
    )
    assert [a.expected_data_date for a in alerts] == days
    assert [a.details["severity"] for a in alerts] == ["warning"] * 4 + ["error"]
    assert alerts[-1].details["long_gap_members"] == [
        {"member_key": "00001", "consecutive_trading_days": 5}
    ]

    last = alerts[-1]
    assert last.details["hk_t3"]["pending_t3_count"] == 1
    monkeypatch.setattr(get_settings(), "HK_T3_ALERT_MODE", "active")
    await scan(now)
    await db.refresh(last)
    assert last.status == "resolved"
    await scan(datetime(2026, 10, 29, 16, tzinfo=timezone.utc))
    await db.refresh(last)
    assert last.status == "open" and last.details["severity"] == "error"
    assert last.details["long_gap_members"] == [
        {"member_key": "00001", "consecutive_trading_days": 5}
    ]
