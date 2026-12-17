"""A write classifies its plan once, at the cost of its part, not of its plan or date (#725, #932)."""

import pytest
from sqlalchemy import select

from app.models.registry import (
    DailyDeliveryMember,
    HistoricalBackfillItem,
    HistoricalBackfillRequest,
    MissingDeliveryAlert,
)
from app.services import full_market
from app.services.delivery_monitor import settle_run_summaries
from app.services.delivery_plan_summary import refresh_plan_summary
from app.services.ingestion import IngestionService
from app.services.normalize.contracts import FuturesEODContractNormalizer
from app.utils import utc_now
from tests.test_delivery_plan_summary import _count_reconciles, summary
from tests.test_full_market import DAY, _activated_plan, _dataset, _quote


async def _alert_status(db, alert_id):
    return await db.scalar(
        select(MissingDeliveryAlert.status)
        .where(MissingDeliveryAlert.alert_id == alert_id)
        .execution_options(populate_existing=True)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [True, False], ids=["worker", "inline"])
async def test_completing_write_classifies_its_part_once_and_resolves_the_alert(
    test_session, monkeypatch, deferred
):
    dataset, _, plan = await _activated_plan(test_session, count=1)
    part = plan.parts[0]
    members = list(
        await test_session.scalars(
            select(DailyDeliveryMember)
            .where(DailyDeliveryMember.plan_id == plan.plan_id)
            .order_by(DailyDeliveryMember.member_key)
        )
    )
    member, *others = members
    for other in others:
        other.outcome = "no_data"
    await refresh_plan_summary(test_session, plan.plan_id)
    now = utc_now()
    alert = MissingDeliveryAlert(
        dataset_key=dataset.dataset_key,
        source="taifex",
        schema_id="futures_eod",
        schema_version=1,
        expected_data_date=DAY,
        status="open",
        first_detected_at=now,
        last_detected_at=now,
    )
    test_session.add(alert)
    run = await IngestionService(test_session).create_ingestion_run(
        dataset.dataset_key,
        source="taifex",
        delivery_part_id=part.part_id,
        schema_id="futures_eod",
        schema_version=1,
        batch_data_date=DAY,
    )
    parts: list[int] = []
    calls, _ = _count_reconciles(monkeypatch, parts)
    config = {**dataset.config, "_defer_summary_refresh": True} if deferred else dataset.config
    normalizer = FuturesEODContractNormalizer(test_session, config)
    await normalizer.process({"data": [_quote(session=member.session)]}, run.run_id, commit=False)
    if deferred:
        # The worker settles the summary and the alert after its final fields.
        assert parts == []
        assert await _alert_status(test_session, alert.alert_id) == "open"
        await settle_run_summaries(test_session, run)
    assert parts == [len(part.member_keys)] and calls == []
    assert await _alert_status(test_session, alert.alert_id) == "resolved"
    stored = await summary(test_session, plan.plan_id)
    assert stored.data_count + stored.no_data_count == stored.expected_count


@pytest.mark.asyncio
async def test_settle_keeps_the_alert_open_while_other_members_are_missing(
    test_session, monkeypatch
):
    dataset, _, plan = await _activated_plan(test_session, count=1)
    member = await test_session.scalar(
        select(DailyDeliveryMember)
        .where(DailyDeliveryMember.plan_id == plan.plan_id)
        .order_by(DailyDeliveryMember.member_key)
    )
    now = utc_now()
    alert = MissingDeliveryAlert(
        dataset_key=dataset.dataset_key,
        source="taifex",
        schema_id="futures_eod",
        schema_version=1,
        expected_data_date=DAY,
        status="open",
        first_detected_at=now,
        last_detected_at=now,
    )
    test_session.add(alert)
    run = await IngestionService(test_session).create_ingestion_run(
        dataset.dataset_key,
        source="taifex",
        delivery_part_id=plan.parts[0].part_id,
        schema_id="futures_eod",
        schema_version=1,
        batch_data_date=DAY,
    )
    normalizer = FuturesEODContractNormalizer(test_session, dataset.config)
    await normalizer.process({"data": [_quote(session=member.session)]}, run.run_id, commit=False)
    stored = await summary(test_session, plan.plan_id)
    assert stored.data_count == 1 < stored.expected_count
    assert await _alert_status(test_session, alert.alert_id) == "open"


@pytest.mark.asyncio
async def test_create_plan_classifies_the_new_plan_once(test_session, monkeypatch):
    calls, _ = _count_reconciles(monkeypatch)
    _, _, plan = await _activated_plan(test_session, count=1)
    assert calls == [plan.plan_id]
    stored = await summary(test_session, plan.plan_id)
    assert (plan.summary.expected, plan.summary.missing) == (
        stored.expected_count,
        stored.missing_count,
    )
    assert plan.status == "incomplete"
    assert sorted(key for part in plan.parts for key in part.member_keys) == sorted(
        await test_session.scalars(
            select(DailyDeliveryMember.member_key).where(
                DailyDeliveryMember.plan_id == plan.plan_id
            )
        )
    )


@pytest.mark.asyncio
async def test_historical_lookups_run_only_for_a_backfilled_date(test_session, monkeypatch):
    dataset, body, plan_response = await _activated_plan(test_session, "tw_equity_eod", count=1)
    plan = await test_session.get(full_market.DailyDeliveryPlan, plan_response.plan_id)
    lookups: list[str] = []
    repairs, no_data = full_market._historical_repairs, full_market._historical_no_data

    async def counted_repairs(*args, **kwargs):
        lookups.append("repairs")
        return await repairs(*args, **kwargs)

    async def counted_no_data(*args, **kwargs):
        lookups.append("no_data")
        return await no_data(*args, **kwargs)

    monkeypatch.setattr(full_market, "_historical_repairs", counted_repairs)
    monkeypatch.setattr(full_market, "_historical_no_data", counted_no_data)
    before = await full_market.classify_plan(test_session, plan)
    assert lookups == []

    # Another feed's backfill of the date leaves this plan's lookups skipped.
    await _dataset(test_session, "tw_etf_eod")
    other = HistoricalBackfillRequest(
        request_key="other-feed",
        provider=body.provider,
        dataset_key="tw_etf_eod",
        market="TW",
        start_date=DAY,
        end_date=DAY,
        created_by="owner",
    )
    request = HistoricalBackfillRequest(
        request_key="this-feed",
        provider=body.provider,
        dataset_key=dataset.dataset_key,
        market="TW",
        start_date=DAY,
        end_date=DAY,
        created_by="owner",
    )
    test_session.add_all([other, request])
    await test_session.flush()
    test_session.add(HistoricalBackfillItem(request_id=other.request_id, trade_date=DAY))
    await test_session.flush()
    await full_market.classify_plan(test_session, plan)
    assert lookups == []

    test_session.add(HistoricalBackfillItem(request_id=request.request_id, trade_date=DAY))
    await test_session.flush()
    after = await full_market.classify_plan(test_session, plan)
    assert lookups == ["repairs", "no_data"]
    assert [state.state for state in after] == [state.state for state in before]


async def _write(db, feed, provider, symbol, *, part_id=None):
    """One member's row written by a run of the given part, or of none (a backfill)."""
    from app.services.normalize.contracts import MarketEODContractNormalizer

    dataset_key, config, currency = feed
    run = await IngestionService(db).create_ingestion_run(
        dataset_key,
        source=provider,
        delivery_part_id=part_id,
        schema_id="market_eod",
        schema_version=1,
        batch_data_date=DAY,
    )
    row = {
        "symbol": symbol,
        "source_symbol": symbol,
        "trade_date": DAY.isoformat(),
        "currency": currency,
        "open": "100",
        "high": "110",
        "low": "90",
        "close": "105",
        "volume": 5,
    }
    normalizer = MarketEODContractNormalizer(db, {**config, "_ingest_source": provider})
    await normalizer.process({"data": [row]}, run.run_id)
    return run


async def _part_members(db, part_id):
    return list(
        await db.scalars(
            select(DailyDeliveryMember)
            .where(DailyDeliveryMember.part_id == part_id)
            .order_by(DailyDeliveryMember.member_key)
        )
    )


def _feed(dataset):
    """What a write needs of the dataset, read before a commit expires it."""
    currency = "USD" if dataset.market == "US" else "TWD"
    return dataset.dataset_key, dict(dataset.config), currency


def _states(states):
    return {item.member.member_key: (item.state, item.reason) for item in states}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dataset_key", "parts_read"),
    # FinLab delivers rows of symbols outside its list, so any part's run may name a member.
    [("us_equity_eod", 1), ("tw_equity_eod", 2)],
)
async def test_a_part_reads_the_evidence_of_its_own_runs_only(
    test_session, twelve_data_daily, dataset_key, parts_read
):
    """A backfill that overwrote a member's row leaves it written, found without the plan's runs.

    Each run of a 5,860-member backfill classified its part by reading the evidence of
    every part's runs: the whole evidence table, once per run.
    """
    from tests.test_provider_work_prepared_reads import statements

    dataset, body, response = await _activated_plan(test_session, dataset_key, count=51)
    plan = await test_session.get(full_market.DailyDeliveryPlan, response.plan_id)
    first, second = response.parts
    symbol, feed = second.member_keys[0], _feed(dataset)
    await _write(test_session, feed, body.provider, symbol, part_id=second.part_id)
    # The backfill's run now owns the canonical row; only the evidence still names the part.
    await _write(test_session, feed, body.provider, symbol)
    await test_session.refresh(plan)
    full = _states(await full_market.classify_plan(test_session, plan))
    assert full[symbol] == ("data", None)

    for part in (first, second):
        members = await _part_members(test_session, part.part_id)
        with statements(test_session) as seen:
            scoped = _states(await full_market.classify_plan(test_session, plan, members))
        assert scoped == {key: full[key] for key in part.member_keys}
        evidence = [
            text
            for text in seen
            if "FROM delivery_member_evidence JOIN ingestion_run" in text
            and "delivery_part_id IN" in text
        ]
        assert len(evidence) == 1
        bound = evidence[0].split("delivery_part_id IN (")[1].split(")")[0]
        assert bound.count("$") == parts_read


@pytest.mark.asyncio
async def test_a_member_already_proven_written_asks_no_historical_lookup(
    test_session, twelve_data_daily, monkeypatch
):
    """The historical lookups scan the date's backfill runs; a written member needs none."""
    dataset, body, response = await _activated_plan(test_session, "us_equity_eod", count=51)
    plan = await test_session.get(full_market.DailyDeliveryPlan, response.plan_id)
    first, second = response.parts
    symbol, feed = second.member_keys[0], _feed(dataset)
    request = HistoricalBackfillRequest(
        request_key="this-feed",
        provider=body.provider,
        dataset_key=dataset.dataset_key,
        market="US",
        start_date=DAY,
        end_date=DAY,
        created_by="owner",
    )
    test_session.add(request)
    await test_session.flush()
    test_session.add(HistoricalBackfillItem(request_id=request.request_id, trade_date=DAY))
    await test_session.flush()
    asked: list[tuple[str, list[str]]] = []
    repairs, no_data = full_market._historical_repairs, full_market._historical_no_data

    async def counted_repairs(db, plan, members, **kwargs):
        asked.append(("repairs", [member.member_key for member in members]))
        return await repairs(db, plan, members, **kwargs)

    async def counted_no_data(db, plan, members):
        asked.append(("no_data", [member.member_key for member in members]))
        return await no_data(db, plan, members)

    monkeypatch.setattr(full_market, "_historical_repairs", counted_repairs)
    monkeypatch.setattr(full_market, "_historical_no_data", counted_no_data)
    written = await _part_members(test_session, second.part_id)
    before = _states(await full_market.classify_plan(test_session, plan, written))
    assert asked == [("repairs", [symbol]), ("no_data", [symbol])]

    await _write(test_session, feed, body.provider, symbol, part_id=second.part_id)
    await test_session.refresh(plan)
    asked.clear()
    after = _states(await full_market.classify_plan(test_session, plan, written))
    assert asked == [] and before[symbol][0] == "missing" and after[symbol] == ("data", None)

    # The whole plan asks only about the members still unproven.
    whole = _states(await full_market.classify_plan(test_session, plan))
    assert asked == [("repairs", sorted(first.member_keys)), ("no_data", sorted(first.member_keys))]
    assert whole[symbol] == ("data", None)
