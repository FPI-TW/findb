"""Write-time completeness, atomicity, backfill and summary-only freshness reads."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, event, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.registry import (
    DailyDeliveryMember,
    DailyDeliveryPart,
    DailyDeliveryPlan,
    DailyDeliveryPlanSummary,
    SchedulerDataset,
)
from app.schemas.full_market import DeliveryOutcomeRequest
from app.services.delivery_plan_summary import (
    backfill_missing_summaries,
    refresh_plan_summary,
)
from app.services.full_market import classify_plan, record_outcome
from app.services.ingestion import IngestionService
from app.services.market_freshness import list_market_freshness
from app.services.normalize.contracts import (
    FuturesEODContractNormalizer,
    MarketMinuteContractNormalizer,
)
from app.utils import utc_now, uuid7
from tests.test_full_market import DAY, EVIDENCE, _activated_plan, _quote
from tests.test_minute_normalize import _minute_request


async def summary(db, plan_id):
    return await db.scalar(
        select(DailyDeliveryPlanSummary)
        .where(DailyDeliveryPlanSummary.plan_id == plan_id)
        .execution_options(populate_existing=True)
    )


@pytest.mark.asyncio
async def test_outcome_and_actual_write_override_update_summary(test_session):
    dataset, _, plan = await _activated_plan(test_session, count=1)
    stored = await summary(test_session, plan.plan_id)
    assert (stored.expected_count, stored.missing_count, stored.data_count) == (2, 2, 0)
    member = await test_session.scalar(
        select(DailyDeliveryMember)
        .where(DailyDeliveryMember.plan_id == plan.plan_id)
        .order_by(DailyDeliveryMember.member_key)
    )
    blocked = DeliveryOutcomeRequest(
        version=1,
        work_item_id=plan.parts[0].work_item_id,
        member_key=member.member_key,
        outcome="blocked",
        reason="source_error",
    )
    await record_outcome(
        test_session,
        plan.plan_id,
        blocked,
        provider="taifex",
        allowed_datasets=[dataset.dataset_key],
    )
    stored = await summary(test_session, plan.plan_id)
    assert (stored.blocked_count, stored.missing_count) == (1, 1)
    no_data = DeliveryOutcomeRequest(
        version=1,
        work_item_id=plan.parts[0].work_item_id,
        member_key=member.member_key,
        outcome="no_data",
        reason="no_trade",
        evidence={
            **EVIDENCE,
            "observed_at": utc_now(),
            "source_symbol": member.provider_symbol,
            "trade_date": DAY,
            "session": member.session,
            "source_status": "no_trade",
            "source_excerpt": "Official report confirms no trades for this contract.",
        },
    )
    await record_outcome(
        test_session,
        plan.plan_id,
        no_data,
        provider="taifex",
        allowed_datasets=[dataset.dataset_key],
    )
    stored = await summary(test_session, plan.plan_id)
    assert (stored.no_data_count, stored.blocked_count) == (1, 0)
    run = await IngestionService(test_session).create_ingestion_run(
        dataset.dataset_key,
        source="taifex",
        delivery_part_id=plan.parts[0].part_id,
        schema_id="futures_eod",
        schema_version=1,
        batch_data_date=DAY,
    )
    normalizer = FuturesEODContractNormalizer(test_session, dataset.config)
    await normalizer.process({"data": [_quote(session=member.session)]}, run.run_id)
    stored = await summary(test_session, plan.plan_id)
    assert (stored.data_count, stored.no_data_count, stored.missing_count) == (1, 0, 1)
    assert stored.latest_run_id == run.run_id and stored.last_completed_at is not None
    assert member.outcome == "no_data"  # Original durable evidence remains immutable.


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["no_source_row", "normalization_failed"])
async def test_a_blocked_member_keeps_the_reason_it_was_reported_with(test_session, reason):
    """No row in the provider's file and a row Source refused are not source errors (#932)."""
    dataset, _, plan = await _activated_plan(test_session, count=1)
    member = await test_session.scalar(
        select(DailyDeliveryMember)
        .where(DailyDeliveryMember.plan_id == plan.plan_id)
        .order_by(DailyDeliveryMember.member_key)
    )
    blocked = DeliveryOutcomeRequest(
        version=1,
        work_item_id=plan.parts[0].work_item_id,
        member_key=member.member_key,
        outcome="blocked",
        reason=reason,
    )
    await record_outcome(
        test_session,
        plan.plan_id,
        blocked,
        provider="taifex",
        allowed_datasets=[dataset.dataset_key],
    )
    stored = await summary(test_session, plan.plan_id)
    assert (stored.blocked_count, stored.missing_count) == (1, 1)
    stored_plan = await test_session.get(DailyDeliveryPlan, plan.plan_id)
    states = {
        item.member.member_key: (item.state, item.reason)
        for item in await classify_plan(test_session, stored_plan)
    }
    assert states[member.member_key] == ("blocked", reason)


@pytest.mark.parametrize("reason", ["no_source_row", "normalization_failed"])
def test_the_new_reasons_only_block(reason):
    with pytest.raises(ValueError, match="no_data requires"):
        DeliveryOutcomeRequest(
            version=1,
            work_item_id="part",
            member_key="MPU",
            outcome="no_data",
            reason=reason,
            evidence=None,
        )


@pytest.mark.asyncio
async def test_minute_retry_invalidates_complete_group_until_recovery(test_session):
    dataset, _, plan = await _activated_plan(test_session, "tw_equity_minute", count=1)
    await test_session.execute(
        text(
            "CREATE TABLE summary_minute PARTITION OF market_data_minute FOR VALUES FROM ('2026-07-01') TO ('2026-08-01')"
        )
    )
    payload = _minute_request("tw_equity_minute", symbol="0001", source_symbol="0001")["payload"]
    payload["batch"]["data_date"] = DAY.isoformat()
    payload["batch"]["sequence_count"] = 2
    for key in ("trade_date", "bar_start_time", "bar_end_time", "signal_time"):
        payload["data"][0][key] = payload["data"][0][key].replace("2026-07-30", DAY.isoformat())
    normalizer = MarketMinuteContractNormalizer(
        test_session, {**dataset.config, "_ingest_source": "shioaji"}
    )

    dataset_key = dataset.dataset_key

    async def create(sequence):
        return await IngestionService(test_session).create_ingestion_run(
            dataset_key,
            source="shioaji",
            delivery_part_id=plan.parts[0].part_id,
            schema_id="market_minute",
            schema_version=1,
            batch_data_date=DAY,
            delivery_mode="sequenced_snapshot",
            snapshot_id="summary-snapshot",
            daily_update_id="summary-update",
            sequence=sequence,
            sequence_count=2,
            status="queued",
        )

    for sequence in (1, 2):
        run = await create(sequence)
        await normalizer.process(payload, run.run_id)
        stored = await summary(test_session, plan.plan_id)
        assert stored.data_count == (1 if sequence == 2 else 0)
    retry = await create(1)
    stored = await summary(test_session, plan.plan_id)
    assert stored.data_count == 0 and stored.missing_count == 1
    await normalizer.update_run_status(retry.run_id, "failed", 1, 0, 1)
    await test_session.commit()
    assert (await summary(test_session, plan.plan_id)).data_count == 0
    recovered = await create(1)
    await normalizer.process(payload, recovered.run_id)
    stored = await summary(test_session, plan.plan_id)
    assert stored.data_count == 1 and stored.missing_count == 0


@pytest.mark.asyncio
async def test_rollback_keeps_canonical_evidence_and_summary_atomic(test_session):
    dataset, _, plan = await _activated_plan(test_session, count=1)
    run = await IngestionService(test_session).create_ingestion_run(
        dataset.dataset_key,
        source="taifex",
        schema_id="futures_eod",
        schema_version=1,
        delivery_part_id=plan.parts[0].part_id,
        batch_data_date=DAY,
    )
    await test_session.commit()
    transaction = await test_session.begin_nested()
    await FuturesEODContractNormalizer(test_session, dataset.config).process(
        {"data": [_quote()]},
        run.run_id,
        commit=False,
    )
    assert (await summary(test_session, plan.plan_id)).data_count == 1
    await transaction.rollback()
    assert (await summary(test_session, plan.plan_id)).data_count == 0
    assert await test_session.scalar(text("SELECT count(*) FROM delivery_member_evidence")) == 0
    assert await test_session.scalar(text("SELECT count(*) FROM futures_contract_eod")) == 0


@pytest.mark.asyncio
async def test_backfill_is_bounded_and_pending_get_never_reconciles(test_session, monkeypatch):
    _, _, plan = await _activated_plan(test_session, count=1)
    test_session.add(
        SchedulerDataset(scheduler_key="full_market_taifex_v1", dataset_key=plan.dataset_key)
    )
    await test_session.execute(delete(DailyDeliveryPlanSummary))
    await test_session.commit()
    from app.services import full_market

    async def unexpected(*args, **kwargs):
        raise AssertionError("GET must not reconcile historical plans")

    with monkeypatch.context() as patch:
        patch.setattr(full_market, "reconcile_plan", unexpected)
        rows = await list_market_freshness(
            test_session, profile="full_market", now=datetime(2026, 7, 21, 12, tzinfo=timezone.utc)
        )
        assert "delivery_summary_pending" in rows[0].feeds[0].configuration_error
        assert await summary(test_session, plan.plan_id) is None
    assert await backfill_missing_summaries(test_session, limit=1) == 1
    assert await backfill_missing_summaries(test_session, limit=1) == 0
    assert (await summary(test_session, plan.plan_id)).expected_count == 2


@pytest.mark.asyncio
async def test_rebuild_tool_defaults_to_dry_run_and_applies_only_matching_scope(
    test_session, test_engine, monkeypatch, capsys
):
    from scripts import rebuild_delivery_plan_summaries as tool

    _, _, plan = await _activated_plan(test_session, count=1)
    await test_session.execute(delete(DailyDeliveryPlanSummary))
    await test_session.commit()
    monkeypatch.setattr(tool, "engine", test_engine)
    args = SimpleNamespace(
        dataset=plan.dataset_key,
        provider=plan.provider,
        profile=plan.execution_profile,
        apply=False,
        batch_size=1,
    )
    await tool.rebuild(args)
    assert json.loads(capsys.readouterr().out) == {"apply": False, "matching_plans": 1}
    assert await summary(test_session, plan.plan_id) is None
    args.apply = True
    await tool.rebuild(args)
    assert json.loads(capsys.readouterr().out)["rebuilt"] == 1
    assert (await summary(test_session, plan.plan_id)).missing_count == 2


@pytest.mark.asyncio
async def test_summary_only_read_is_bounded_and_read_only_with_history(
    test_session, test_engine, monkeypatch
):
    _, _, plan = await _activated_plan(test_session, count=1)
    test_session.add(
        SchedulerDataset(scheduler_key="full_market_taifex_v1", dataset_key=plan.dataset_key)
    )
    await test_session.commit()
    base = await test_session.get(DailyDeliveryPlan, plan.plan_id)
    original_members = list(
        await test_session.scalars(
            select(DailyDeliveryMember).where(DailyDeliveryMember.plan_id == plan.plan_id)
        )
    )
    # A history with no complete day previously forced reconciliation of every plan.
    from app.services import full_market

    async def unexpected(*args, **kwargs):
        raise AssertionError("freshness cannot reconcile")

    monkeypatch.setattr(full_market, "reconcile_plan", unexpected)
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    queries = []

    def observe(conn, cursor, statement, parameters, context, executemany):
        queries.append(statement.lower())

    async def read():
        queries.clear()
        async with factory() as db:
            await db.execute(text("SET TRANSACTION READ ONLY"))
            result = await list_market_freshness(
                db, profile="full_market", now=datetime(2026, 7, 21, 12, tzinfo=timezone.utc)
            )
        assert not any(
            table in q
            for q in queries
            for table in (
                "daily_delivery_member",
                "market_data_minute",
                "delivery_member_evidence",
                "raw.market_payload",
            )
        )
        return result, len(queries)

    event.listen(test_engine.sync_engine, "before_cursor_execute", observe)
    try:
        before, before_count = await read()
        for offset in range(1, 87):
            clone = DailyDeliveryPlan(
                plan_id=uuid7(),
                dataset_key=base.dataset_key,
                provider=base.provider,
                trade_date=base.trade_date - timedelta(days=offset),
                release_id=base.release_id,
                execution_profile="full_market",
                activation_cutoff=base.activation_cutoff,
                deadline_at=base.deadline_at - timedelta(days=offset),
                member_sha256=base.member_sha256,
                expected_count=2,
            )
            test_session.add(clone)
            await test_session.flush()
            part = DailyDeliveryPart(
                part_id=uuid7(),
                plan_id=clone.plan_id,
                part_number=1,
                work_item_id="fp1:" + uuid7().hex,
                member_sha256=clone.member_sha256,
                expected_count=2,
            )
            test_session.add(part)
            await test_session.flush()
            for member in original_members:
                test_session.add(
                    DailyDeliveryMember(
                        member_id=uuid7(),
                        plan_id=clone.plan_id,
                        part_id=part.part_id,
                        member_key=member.member_key,
                        symbol=member.symbol,
                        provider_symbol=member.provider_symbol,
                        product_code=member.product_code,
                        contract_code=member.contract_code,
                        session=member.session,
                        mapping_status="mapped",
                    )
                )
            test_session.add(
                DailyDeliveryPlanSummary(
                    plan_id=clone.plan_id,
                    expected_count=2,
                    data_count=0,
                    no_data_count=0,
                    missing_count=2,
                    blocked_count=0,
                    updated_at=utc_now(),
                )
            )
        await test_session.commit()
        after, after_count = await read()
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", observe)
    assert before_count == after_count
    assert after[0].feeds[0].total_records == before[0].feeds[0].total_records == 2
    assert after[0].feeds[0].latest_successful_data_date is None


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["plan", "part"])
async def test_competing_outcome_writers_serialize_summaries(test_session, test_engine, scope):
    from app.services.delivery_plan_summary import refresh_part_summary

    _, _, plan = await _activated_plan(test_session, count=1)

    async def refresh(db, plan_id):
        if scope == "plan":
            return await refresh_plan_summary(db, plan_id)
        # Both members share one part; the waiter must apply its own difference
        # on top of the counts the first writer committed.
        return await refresh_part_summary(db, plan_id, plan.parts[0].part_id)

    members = list(
        await test_session.scalars(
            select(DailyDeliveryMember)
            .where(DailyDeliveryMember.plan_id == plan.plan_id)
            .order_by(DailyDeliveryMember.member_key)
        )
    )
    ids = [m.member_id for m in members]
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    entered = asyncio.Event()
    async with factory() as first:
        row = await first.get(DailyDeliveryMember, ids[0])
        row.outcome = "blocked"
        await refresh(first, plan.plan_id)

        async def writer():
            async with factory() as second:
                row = await second.get(DailyDeliveryMember, ids[1])
                row.outcome = "blocked"
                await second.flush()
                entered.set()
                await refresh(second, plan.plan_id)
                await second.commit()

        task = asyncio.create_task(writer())
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), timeout=0.1)
            await first.commit()
            await asyncio.wait_for(task, timeout=5)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    async with factory() as db:
        stored = await summary(db, plan.plan_id)
        assert stored.blocked_count == 2 and stored.missing_count == 0
        await _part_counts_match(db, plan.plan_id)


@pytest.mark.asyncio
async def test_failed_retry_updates_plan_summary_and_freshness(test_session):
    from app.services.normalization_queue import _schedule_retry

    dataset, _, full = await _activated_plan(test_session, count=1)
    test_session.add(
        SchedulerDataset(scheduler_key="full_market_taifex_v1", dataset_key=dataset.dataset_key)
    )
    await test_session.commit()
    service = IngestionService(test_session)
    run = await service.create_ingestion_run(
        dataset.dataset_key,
        source="taifex",
        schema_id="futures_eod",
        schema_version=1,
        batch_data_date=DAY,
        delivery_part_id=full.parts[0].part_id,
        status="queued",
    )
    job = await service.create_normalization_job(run)
    job.attempt_count = job.max_attempts
    await _schedule_retry(test_session, job.job_id, run.run_id, RuntimeError("test exhaustion"))
    assert (await summary(test_session, full.plan_id)).last_failure_code == "RETRY_EXHAUSTED"
    now = datetime(2026, 7, 21, 12, tzinfo=timezone.utc)
    full_feed = (await list_market_freshness(test_session, profile="full_market", now=now))[
        0
    ].feeds[0]
    assert full_feed.latest_successful_data_date is None
    assert full_feed.last_run_id == run.run_id and full_feed.last_failure_code == "RETRY_EXHAUSTED"


def _count_reconciles(monkeypatch, parts=None):
    """Record full-cohort classifications; part-scoped ones go to ``parts``."""
    from app.services import full_market

    calls = []
    original = full_market.classify_plan

    async def counted(db, plan, members=None):
        if members is None:
            calls.append(plan.plan_id)
        elif parts is not None:
            parts.append(len(members))
        return await original(db, plan, members)

    async def reconcile(db, plan, **kwargs):
        return full_market.summarize_states(plan, await original(db, plan), **kwargs)

    monkeypatch.setattr(full_market, "classify_plan", counted)
    return calls, reconcile


async def _part_counts_match(db, plan_id):
    stored = await summary(db, plan_id)
    parts = list(
        await db.scalars(
            select(DailyDeliveryPart)
            .where(DailyDeliveryPart.plan_id == plan_id)
            .execution_options(populate_existing=True)
        )
    )
    for key in ("data_count", "no_data_count", "missing_count", "blocked_count"):
        assert sum(getattr(part, key) for part in parts) == getattr(stored, key)
    assert stored.parts_synced_at == stored.updated_at


async def _assert_matches_reconcile(db, plan_id, reconcile):
    stored = await summary(db, plan_id)
    expected = await reconcile(db, await db.get(DailyDeliveryPlan, plan_id), gap_limit=0)
    assert (
        stored.expected_count,
        stored.data_count,
        stored.no_data_count,
        stored.missing_count,
        stored.blocked_count,
    ) == (expected.expected, expected.data, expected.no_data, expected.missing, expected.blocked)
    return stored


@pytest.mark.asyncio
async def test_queued_run_advances_metadata_without_reconcile(test_session, monkeypatch):
    dataset, _, plan = await _activated_plan(test_session, count=1)
    calls, reconcile = _count_reconciles(monkeypatch)
    service = IngestionService(test_session)
    runs = [
        await service.create_ingestion_run(
            dataset.dataset_key,
            source="taifex",
            delivery_part_id=plan.parts[0].part_id,
            schema_id="futures_eod",
            schema_version=1,
            batch_data_date=DAY,
            policy_outcome="warn",
        )
        for _ in range(2)
    ]
    assert calls == []
    stored = await _assert_matches_reconcile(test_session, plan.plan_id, reconcile)
    assert (stored.latest_run_id, stored.policy_outcome) == (runs[-1].run_id, "warn")
    assert stored.missing_count == 2


@pytest.mark.asyncio
async def test_deferred_normalizer_leaves_one_terminal_refresh_to_caller(test_session, monkeypatch):
    from app.services.delivery_plan_summary import refresh_summaries_for_run

    dataset, _, plan = await _activated_plan(test_session, count=1)
    member = await test_session.scalar(
        select(DailyDeliveryMember)
        .where(DailyDeliveryMember.plan_id == plan.plan_id)
        .order_by(DailyDeliveryMember.member_key)
    )
    run = await IngestionService(test_session).create_ingestion_run(
        dataset.dataset_key,
        source="taifex",
        delivery_part_id=plan.parts[0].part_id,
        schema_id="futures_eod",
        schema_version=1,
        batch_data_date=DAY,
    )
    parts: list[int] = []
    calls, reconcile = _count_reconciles(monkeypatch, parts)
    normalizer = FuturesEODContractNormalizer(
        test_session, {**dataset.config, "_defer_summary_refresh": True}
    )
    await normalizer.process({"data": [_quote(session=member.session)]}, run.run_id, commit=False)
    size = len(plan.parts[0].member_keys)
    # Nothing has classified the part yet; the caller settles summary and alert.
    assert parts == [] and (await summary(test_session, plan.plan_id)).data_count == 0
    await refresh_summaries_for_run(test_session, run)
    # The terminal refresh reclassifies only the run's part, never the cohort.
    assert calls == [] and parts == [size]
    stored = await _assert_matches_reconcile(test_session, plan.plan_id, reconcile)
    assert stored.data_count == 1 and stored.last_completed_at is not None
    assert stored.latest_run_id == run.run_id
    await _part_counts_match(test_session, plan.plan_id)


@pytest.mark.asyncio
async def test_full_refresh_never_regresses_newer_latest_run(test_session):
    dataset, _, plan = await _activated_plan(test_session, count=1)
    await IngestionService(test_session).create_ingestion_run(
        dataset.dataset_key,
        source="taifex",
        delivery_part_id=plan.parts[0].part_id,
        schema_id="futures_eod",
        schema_version=1,
        batch_data_date=DAY,
    )
    # A run recorded without the plan lock after this refresh observed the scope.
    newer_id, newer_at = uuid7(), utc_now() + timedelta(seconds=1)
    stored = await summary(test_session, plan.plan_id)
    stored.latest_run_id, stored.latest_run_created_at = newer_id, newer_at
    stored.policy_outcome = "warn"
    member = await test_session.scalar(
        select(DailyDeliveryMember).where(DailyDeliveryMember.plan_id == plan.plan_id).limit(1)
    )
    member.outcome = "blocked"
    await refresh_plan_summary(test_session, plan.plan_id)
    stored = await summary(test_session, plan.plan_id)
    assert (stored.latest_run_id, stored.latest_run_created_at) == (newer_id, newer_at)
    assert stored.policy_outcome == "warn" and stored.blocked_count == 1


async def _first_member(db, plan_id):
    return await db.scalar(
        select(DailyDeliveryMember)
        .where(DailyDeliveryMember.plan_id == plan_id)
        .order_by(DailyDeliveryMember.member_key)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("untrusted", ["never_initialized", "other_release"])
async def test_untrusted_part_counts_take_one_full_refresh(test_session, monkeypatch, untrusted):
    from app.services.delivery_plan_summary import refresh_summaries_for_run

    dataset, _, plan = await _activated_plan(test_session, count=1)
    if untrusted == "never_initialized":
        # Plans created before part counts existed.
        await test_session.execute(
            text(
                "UPDATE daily_delivery_part SET data_count = NULL, no_data_count = NULL, "
                "missing_count = NULL, blocked_count = NULL, unavailable_count = NULL, "
                "mapping_gap_count = NULL "
                "WHERE plan_id = :plan_id"
            ),
            {"plan_id": plan.plan_id},
        )
    else:
        # A rolled-back release rewrites the summary without maintaining parts.
        await test_session.execute(
            text(
                "UPDATE daily_delivery_plan_summary SET updated_at = now() WHERE plan_id = :plan_id"
            ),
            {"plan_id": plan.plan_id},
        )
    member = await _first_member(test_session, plan.plan_id)
    run = await IngestionService(test_session).create_ingestion_run(
        dataset.dataset_key,
        source="taifex",
        delivery_part_id=plan.parts[0].part_id,
        schema_id="futures_eod",
        schema_version=1,
        batch_data_date=DAY,
    )
    parts: list[int] = []
    calls, reconcile = _count_reconciles(monkeypatch, parts)
    normalizer = FuturesEODContractNormalizer(
        test_session, {**dataset.config, "_defer_summary_refresh": True}
    )
    await normalizer.process({"data": [_quote(session=member.session)]}, run.run_id, commit=False)
    await refresh_summaries_for_run(test_session, run)
    # Untrusted counts make the refresh classify the cohort, once.
    assert calls == [plan.plan_id]
    await _assert_matches_reconcile(test_session, plan.plan_id, reconcile)
    await _part_counts_match(test_session, plan.plan_id)
    # Counts are trusted again, so the next write is part-scoped.
    calls.clear()
    blocked = DeliveryOutcomeRequest(
        version=1,
        work_item_id=plan.parts[0].work_item_id,
        member_key=(
            await test_session.scalars(
                select(DailyDeliveryMember.member_key)
                .where(DailyDeliveryMember.plan_id == plan.plan_id)
                .order_by(DailyDeliveryMember.member_key.desc())
            )
        ).first(),
        outcome="blocked",
        reason="source_error",
    )
    await record_outcome(
        test_session,
        plan.plan_id,
        blocked,
        provider="taifex",
        allowed_datasets=[dataset.dataset_key],
    )
    assert calls == []


@pytest.mark.asyncio
async def test_outcome_updates_its_part_and_responds_from_stored_counts(test_session, monkeypatch):
    dataset, _, plan = await _activated_plan(test_session, count=1)
    member = await _first_member(test_session, plan.plan_id)
    parts: list[int] = []
    calls, reconcile = _count_reconciles(monkeypatch, parts)
    blocked = DeliveryOutcomeRequest(
        version=1,
        work_item_id=plan.parts[0].work_item_id,
        member_key=member.member_key,
        outcome="blocked",
        reason="source_error",
    )
    response = await record_outcome(
        test_session,
        plan.plan_id,
        blocked,
        provider="taifex",
        allowed_datasets=[dataset.dataset_key],
    )
    replay = await record_outcome(
        test_session,
        plan.plan_id,
        blocked,
        provider="taifex",
        allowed_datasets=[dataset.dataset_key],
    )
    assert calls == [] and parts == [len(plan.parts[0].member_keys)]
    stored = await _assert_matches_reconcile(test_session, plan.plan_id, reconcile)
    for result in (response, replay):
        assert (result.expected, result.blocked, result.missing, result.mapping_gap) == (
            stored.expected_count,
            1,
            stored.missing_count,
            0,
        )
        assert result.gaps == []
    await _part_counts_match(test_session, plan.plan_id)


@pytest.mark.asyncio
async def test_mapping_gap_outcome_keeps_counts_and_mapping_gap_total(test_session, monkeypatch):
    """A mapping-gap member is unavailable before and after its outcome."""
    dataset, _, plan = await _activated_plan(test_session, count=1)
    member = await _first_member(test_session, plan.plan_id)
    member.mapping_status = "gap"
    await refresh_plan_summary(test_session, plan.plan_id)
    before = await summary(test_session, plan.plan_id)
    counts = (before.unavailable_count, before.blocked_count, before.missing_count)
    calls, reconcile = _count_reconciles(monkeypatch)
    gap = DeliveryOutcomeRequest(
        version=1,
        work_item_id=plan.parts[0].work_item_id,
        member_key=member.member_key,
        outcome="blocked",
        reason="mapping_gap",
    )
    response = await record_outcome(
        test_session, plan.plan_id, gap, provider="taifex", allowed_datasets=[dataset.dataset_key]
    )
    stored = await _assert_matches_reconcile(test_session, plan.plan_id, reconcile)
    assert calls == []
    assert (stored.unavailable_count, stored.blocked_count, stored.missing_count) == counts
    assert counts == (1, 0, 1)
    full = await reconcile(test_session, plan, gap_limit=0)
    assert response.mapping_gap == full.mapping_gap == response.unavailable == 1
    assert response.is_late == full.is_late


@pytest.mark.asyncio
async def test_alert_check_classifies_only_the_run_part(test_session, monkeypatch):
    from app.services.delivery_plan_summary import plan_complete_with_part

    dataset, _, response = await _activated_plan(test_session, count=1)
    plan = await test_session.get(DailyDeliveryPlan, response.plan_id)
    member = await _first_member(test_session, plan.plan_id)
    parts: list[int] = []
    calls, _ = _count_reconciles(monkeypatch, parts)
    part_id = response.parts[0].part_id
    assert not await plan_complete_with_part(test_session, plan, part_id)
    run = await IngestionService(test_session).create_ingestion_run(
        dataset.dataset_key,
        source="taifex",
        delivery_part_id=part_id,
        schema_id="futures_eod",
        schema_version=1,
        batch_data_date=DAY,
    )
    others = list(
        await test_session.scalars(
            select(DailyDeliveryMember).where(
                DailyDeliveryMember.plan_id == plan.plan_id,
                DailyDeliveryMember.member_id != member.member_id,
            )
        )
    )
    for other in others:
        other.outcome = "no_data"
    await refresh_plan_summary(test_session, plan.plan_id)
    calls.clear()
    normalizer = FuturesEODContractNormalizer(
        test_session, {**dataset.config, "_defer_summary_refresh": True}
    )
    # The pending write completes the plan before the summary itself is refreshed.
    await normalizer.process({"data": [_quote(session=member.session)]}, run.run_id, commit=False)
    assert await plan_complete_with_part(test_session, plan, part_id)
    assert (await summary(test_session, plan.plan_id)).data_count == 0
    assert calls == [] and set(parts) == {len(response.parts[0].member_keys)}


@pytest.mark.asyncio
async def test_drift_audit_corrects_only_unchanged_stale_counts(test_session, caplog):
    from app.services.delivery_plan_summary import correct_summary_drift, stored_counts
    from app.services.full_market import reconcile_plan

    _, _, plan = await _activated_plan(test_session, count=1)
    await test_session.execute(
        text(
            "UPDATE daily_delivery_plan_summary SET missing_count = missing_count - 1, "
            "blocked_count = blocked_count + 1 WHERE plan_id = :plan_id"
        ),
        {"plan_id": plan.plan_id},
    )
    before = await stored_counts(test_session, plan.plan_id)
    full = await reconcile_plan(test_session, plan, gap_limit=0)
    # A summary written after the snapshot is not comparable with it.
    await test_session.execute(
        text("UPDATE daily_delivery_plan_summary SET updated_at = now() WHERE plan_id = :plan_id"),
        {"plan_id": plan.plan_id},
    )
    assert not await correct_summary_drift(test_session, plan.plan_id, before, full)
    before = await stored_counts(test_session, plan.plan_id)
    with caplog.at_level("WARNING", logger="app.services.delivery_plan_summary"):
        assert await correct_summary_drift(test_session, plan.plan_id, before, full)
    assert "Plan summary drift corrected" in caplog.text
    stored = await summary(test_session, plan.plan_id)
    assert (stored.missing_count, stored.blocked_count) == (full.missing, full.blocked)
    await _part_counts_match(test_session, plan.plan_id)
    before = await stored_counts(test_session, plan.plan_id)
    assert not await correct_summary_drift(test_session, plan.plan_id, before, full)


@pytest.mark.asyncio
async def test_part_classification_matches_full_cohort_across_parts(test_session):
    from app.services.full_market import classify_plan
    from app.services.normalize.contracts import MarketEODContractNormalizer

    dataset, body, plan = await _activated_plan(test_session, "us_equity_eod", count=51)
    assert len(plan.parts) == 2
    part = plan.parts[1]
    symbol = part.member_keys[0]
    run = await IngestionService(test_session).create_ingestion_run(
        dataset.dataset_key,
        source=body.provider,
        delivery_part_id=part.part_id,
        schema_id="market_eod",
        schema_version=1,
        batch_data_date=DAY,
    )
    normalizer = MarketEODContractNormalizer(
        test_session, {**dataset.config, "_ingest_source": body.provider}
    )
    row = {
        "symbol": symbol,
        "source_symbol": symbol,
        "trade_date": DAY.isoformat(),
        "currency": "USD",
        "open": "100",
        "high": "110",
        "low": "90",
        "close": "105",
        "volume": 5,
    }
    await normalizer.process({"data": [row]}, run.run_id)
    stored_plan = await test_session.get(DailyDeliveryPlan, plan.plan_id)
    full = {
        item.member.member_key: (item.state, item.reason)
        for item in await classify_plan(test_session, stored_plan)
    }
    assert full[symbol] == ("data", None)
    for frozen in plan.parts:
        members = list(
            await test_session.scalars(
                select(DailyDeliveryMember).where(DailyDeliveryMember.part_id == frozen.part_id)
            )
        )
        scoped = await classify_plan(test_session, stored_plan, members)
        assert {item.member.member_key: (item.state, item.reason) for item in scoped} == {
            key: full[key] for key in frozen.member_keys
        }
    stored = await summary(test_session, plan.plan_id)
    assert stored.data_count == 1
    await _part_counts_match(test_session, plan.plan_id)


@pytest.mark.asyncio
async def test_outcome_waits_behind_a_part_refresh_without_deadlock(test_session, test_engine):
    dataset, _, plan = await _activated_plan(test_session, count=1)
    member = await _first_member(test_session, plan.plan_id)
    body = DeliveryOutcomeRequest(
        version=1,
        work_item_id=plan.parts[0].work_item_id,
        member_key=member.member_key,
        outcome="blocked",
        reason="source_error",
    )
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    async def outcome():
        async with factory() as source:
            return await record_outcome(
                source,
                plan.plan_id,
                body,
                provider="taifex",
                allowed_datasets=[dataset.dataset_key],
            )

    async with factory() as worker:
        # A worker's part refresh takes the plan lock first...
        await worker.execute(
            select(DailyDeliveryPlan)
            .where(DailyDeliveryPlan.plan_id == plan.plan_id)
            .with_for_update()
        )
        task = asyncio.create_task(outcome())
        try:
            # ...while the outcome locks its member and queues for the plan lock...
            for _ in range(100):
                waiting = await worker.scalar(
                    text(
                        "SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a USING (pid) "
                        "WHERE NOT l.granted AND a.datname = current_database()"
                    )
                )
                if waiting:
                    break
                await asyncio.sleep(0.05)
            assert waiting
            # ...then writes the part counts, which the outcome must not hold.
            await worker.execute(text("SET LOCAL lock_timeout = '5s'"))
            await worker.execute(
                text(
                    "UPDATE daily_delivery_part SET data_count = data_count WHERE part_id = :part"
                ),
                {"part": plan.parts[0].part_id},
            )
            await worker.commit()
            summary = await asyncio.wait_for(task, 10)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    assert summary.blocked == 1
