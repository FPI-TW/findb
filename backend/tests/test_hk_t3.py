"""T+3 retries are narrow, exchange-verified and insert-only."""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.execution_profiles import scheduler_key
from app.models.canonical import CalendarRevisionDay, ExchangeDailyQuote, MarketDataEOD
from app.models.provider_work import ProviderWork, ProviderWorkAttempt, ProviderWorkReceipt
from app.models.registry import SchedulerControl, SchedulerDataset
from app.services import hk_t3
from app.services.historical_backfill import frozen_cohort
from app.services.ingestion import IngestionService
from app.services.normalize.contracts import MarketEODV2ContractNormalizer
from app.services.official_halts import HK_FMP
from scripts.seed_data import DATASETS
from tests.test_eod_field_correction import provider_row
from tests.test_exchange_daily_quote import FETCHED, deliver, quote, seed_dataset, stub_stores
from tests.test_full_market import DAY, _activated_plan
from tests.test_full_market_lateness import _block
from tests.test_official_halts import _members

DAYS = [DAY + timedelta(days=n) for n in (0, 1, 3, 6)]
NOW = datetime.combine(DAYS[-1], hk_t3.RETRY_AT, hk_t3.HK)


async def setup(db, monkeypatch):
    _, _, plan = await _activated_plan(
        db, HK_FMP, count=5, open_dates=DAYS + [DAYS[-1] + timedelta(days=1)]
    )
    await seed_dataset(db)
    db.add(SchedulerDataset(scheduler_key=scheduler_key("fmp"), dataset_key=HK_FMP))
    await db.commit()
    members = await _members(db, plan)
    for symbol in ("00001", "00002", "00003", "00004"):
        await _block(db, plan, "fmp", members[symbol], "no_source_row")
    await _block(db, plan, "fmp", members["00005"], "hkex_pending")
    stores = stub_stores(monkeypatch)

    async def report(day):
        rows = [
            quote(
                symbol,
                trade_date=day.isoformat(),
                previous_close="172" if day == DAYS[1] and symbol == "00002" else "344",
                **({"high": None, "low": None} if symbol == "00004" else {}),
            )
            for symbol in members
            if not (symbol == "00003" and day == DAYS[2])
        ]
        _, result = await deliver(db, stores, rows, day=day, report=day.isoformat().encode() * 50)
        assert result.success_records == len(rows)

    for day in DAYS[:-1]:
        await report(day)
    return report


async def test_queue_uses_trading_days_and_waits_for_hkex(test_session, monkeypatch):
    db = test_session
    report = await setup(db, monkeypatch)
    assert await hk_t3.session_window(db, NOW.date()) == DAYS
    assert not await hk_t3.schedule_due_hk_t3(db, now=NOW)
    await report(DAYS[-1])
    assert not await hk_t3.schedule_due_hk_t3(db, now=NOW - timedelta(seconds=1))
    control = await db.get(SchedulerControl, scheduler_key("fmp"))
    control.desired_state = "stopped"
    await db.commit()
    assert not await hk_t3.schedule_due_hk_t3(db, now=NOW)
    control.desired_state = "running"
    await db.commit()
    request = await hk_t3.schedule_due_hk_t3(db, now=NOW)
    assert request and request.start_date == request.end_date == DAY
    assert request.created_by == hk_t3.CREATED_BY
    cohort = await frozen_cohort(db, request.items[0])
    assert [r["member_key"] for r in cohort["members"]] == ["00001", "00004"]
    assert not await hk_t3.schedule_due_hk_t3(db, now=NOW)
    assert (
        len((await db.scalars(select(ProviderWork).where(ProviderWork.kind == "historical"))).all())
        == 1
    )
    await db.delete(
        await db.scalar(
            select(CalendarRevisionDay).where(
                CalendarRevisionDay.trade_date == DAY + timedelta(days=2)
            )
        )
    )
    await db.flush()
    assert await hk_t3.session_window(db, NOW.date()) == []


@pytest.mark.parametrize("symbol", ["02900", "02931", "02999", "08551", "08590", "08600", "82900"])
def test_temporary_counter_ranges(symbol):
    assert hk_t3.temporary(symbol)
    assert not hk_t3.temporary("08601")


async def ingest(db, work_id, symbol="00001", **values):
    run = await IngestionService(db).create_ingestion_run(
        HK_FMP,
        source="fmp",
        raw_records=1,
        schema_id="market_eod",
        schema_version=2,
        batch_data_date=DAY,
        delivery_mode="backfill",
    )
    attempt = await db.scalar(
        select(ProviderWorkAttempt).where(ProviderWorkAttempt.work_id == work_id)
    )
    db.add(
        ProviderWorkReceipt(
            work_id=work_id,
            attempt_id=attempt.attempt_id,
            run_id=run.run_id,
            member_key=symbol,
            payload_sha256="a" * 64,
        )
    )
    await db.commit()
    config = next(x["config"] for x in DATASETS if x["dataset_key"] == HK_FMP)
    normalizer = MarketEODV2ContractNormalizer(
        db, {**config, "_ingest_source": "fmp", "_ingest_fetched_at": FETCHED}
    )
    row = provider_row(
        symbol=symbol,
        source_symbol=f"{int(symbol):04d}.HK",
        trade_date=DAY.isoformat(),
        **{"open": "345", "volume": 0, **values},
    )
    return await normalizer.process(
        {
            "batch": {
                "data_date": DAY.isoformat(),
                "delivery_mode": "backfill",
                "declared_record_count": 1,
            },
            "data": [row],
        },
        run.run_id,
    )


async def test_retry_rechecks_evidence_and_never_replaces_a_bar(test_session, monkeypatch):
    db = test_session
    report = await setup(db, monkeypatch)
    await report(DAYS[-1])
    monkeypatch.setattr(hk_t3, "utc_now", lambda: NOW)
    await hk_t3.schedule_due_hk_t3(db)
    work = await db.scalar(select(ProviderWork).where(ProviderWork.kind == "historical"))
    work_id = work.work_id
    assert work.scope["hk_t3_days"] == [d.isoformat() for d in DAYS]
    # An open just outside the HKEX range passes the normal 1.8x scale test.
    # The automatic retry requires stronger evidence.
    assert (await ingest(db, work_id, open="350")).failed_records == 1
    assert await db.scalar(select(MarketDataEOD)) is None
    assert (await ingest(db, work_id)).success_records == 1
    assert (await ingest(db, work_id, open="346")).precedence_rejected_records == 1
    bar = (await db.scalars(select(MarketDataEOD))).one()
    iid = bar.instrument_id
    assert (bar.open, bar.close, bar.volume) == (345, 344, 41094469)
    assert (await ingest(db, work_id, "00004")).failed_records == 1
    flat = dict.fromkeys(("open", "high", "low", "close"), "344")
    assert (await ingest(db, work_id, "00004", **flat)).success_records == 1
    row = await db.get(ExchangeDailyQuote, (iid, DAYS[1]))
    row.previous_close = Decimal("229.33")
    await db.commit()
    result = await ingest(db, work_id)
    assert "HK_T3_UNVERIFIED" in {issue.issue_type for issue in result.dq_issues}
    monkeypatch.setattr(hk_t3, "utc_now", lambda: NOW + timedelta(days=1))
    assert (await ingest(db, work_id, "00004", **flat)).failed_records == 1
