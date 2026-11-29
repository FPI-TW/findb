"""A provider work claim reads only what can change its answer (#791)."""

import re
from datetime import date, timedelta

import pytest
from sqlalchemy import select, text

from app.models.provider_work import ProviderWorkAttempt
from app.models.registry import HistoricalBackfillItem, HistoricalBackfillRequest, IngestionRun
from app.services import provider_work
from app.services.historical_backfill import reconcile_cancelled_queue
from tests.query_budget import count_statements
from tests.test_full_market import _dataset

DATASET, PROVIDER = "tw_futures_eod", "taifex"


async def _cancelled_dates(db, request, start: date, count: int, *, work_state: str):
    """Cancelled dates of a terminal request, each with its historical work."""
    works = []
    for offset in range(count):
        item = HistoricalBackfillItem(
            request_id=request.request_id,
            trade_date=start + timedelta(days=offset),
            status="cancelled",
        )
        db.add(item)
        await db.flush()
        work = await provider_work.enqueue(
            db,
            provider=PROVIDER,
            stable_key=f"historical:{item.item_id}",
            kind="historical",
            dataset_key=DATASET,
            trade_date=item.trade_date,
            scope={"item_id": str(item.item_id)},
        )
        work.state = work_state
        works.append(work)
    await db.flush()
    return works


@pytest.mark.asyncio
async def test_reconcile_reads_only_cancelled_dates_whose_work_is_still_queued(test_session):
    await _dataset(test_session, DATASET)
    request = HistoricalBackfillRequest(
        request_key="cancelled-year",
        provider=PROVIDER,
        dataset_key=DATASET,
        market="TAIFEX",
        start_date=date(2025, 1, 1),
        end_date=date(2025, 12, 31),
        status="cancelled",
        created_by="owner",
    )
    test_session.add(request)
    await test_session.flush()

    await _cancelled_dates(test_session, request, date(2025, 1, 1), 1, work_state="cancelled")
    with count_statements(test_session) as few:
        await reconcile_cancelled_queue(test_session, provider=PROVIDER)
    await _cancelled_dates(test_session, request, date(2025, 2, 1), 40, work_state="cancelled")
    with count_statements(test_session) as many:
        await reconcile_cancelled_queue(test_session, provider=PROVIDER)
    # Already projected dates stay cancelled forever; they must not cost a statement each.
    assert len(many) == len(few), many.summary()

    (queued,) = await _cancelled_dates(
        test_session, request, date(2025, 4, 1), 1, work_state="queued"
    )
    await reconcile_cancelled_queue(test_session, provider=PROVIDER)
    await test_session.refresh(queued)
    assert queued.state == "cancelled"
    attempts = await test_session.scalars(
        select(ProviderWorkAttempt.state).where(ProviderWorkAttempt.work_id == queued.work_id)
    )
    assert "queued" not in set(attempts)


def test_in_flight_predicate_matches_the_partial_index():
    index = next(i for i in IngestionRun.__table__.indexes if i.name == "idx_run_active")
    predicate = str(index.dialect_options["postgresql"]["where"])
    assert set(re.findall(r"'(\w+)'", predicate)) == provider_work.TERMINAL_RUNS


@pytest.mark.asyncio
async def test_in_flight_runs_are_read_through_the_partial_index(test_session):
    # A bound array would hide the predicate and force a scan of every run.
    statement = select(IngestionRun.run_id).where(provider_work.run_in_flight())
    rendered = str(
        statement.compile(test_session.bind, compile_kwargs={"render_postcompile": True})
    )
    assert "NOT IN ('cancelled', 'completed', 'completed_with_errors', 'failed')" in rendered
    await test_session.execute(text("SET LOCAL enable_seqscan = off"))
    plan = "\n".join(await test_session.scalars(text("EXPLAIN " + rendered)))
    assert "idx_run_active" in plan, plan
