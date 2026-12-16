"""FMP fills Twelve Data's US equity gaps through its own historical feed (#852)."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select, update

from app.execution_profiles import scheduler_key
from app.models.canonical import Instrument, MarketDataEOD
from app.models.registry import (
    DailyDeliveryMember,
    DailyDeliveryPlan,
    HistoricalBackfillItem,
    HistoricalBackfillRequest,
    IngestionRun,
    SchedulerControl,
    UniverseRelease,
)
from app.services import complement_backfill, complement_feeds, historical_backfill
from app.services.complement_feeds import (
    Complement,
    complement_of,
    complemented_feed,
    release_dataset,
)
from app.services.delivery_plan_summary import refresh_plan_summary
from app.services.full_market import classify_plan
from app.services.normalize.base import BaseNormalizer
from app.services.normalize.types import MappedRecord
from app.services.provider_metadata import acquisition_scopes, source_scopes
from app.utils import uuid7
from tests import test_member_historical
from tests.test_member_historical import (
    FIRST,
    NOW,
    RAW,
    SECOND,
    SHA,
    _eod_row,
    _historical_item,
    _plan,
    setup,
)

PRIMARY = ("twelve_data", "us_equity_eod")
COMPLEMENT = ("fmp", "us_equity_fmp_eod")
COMPLEMENT_REASON = "fmp_complement"


async def _fmp_row(
    db, symbol: str, day, *, status: str = "completed", feed: tuple[str, str] = COMPLEMENT
) -> None:
    """A row a complement dataset wrote for the date through its own run: FMP's by default."""
    source, dataset_key = feed
    instrument = await db.scalar(
        select(Instrument).where(
            Instrument.market == "US",
            Instrument.asset_class == "equity",
            Instrument.symbol == symbol,
        )
    )
    if instrument is None:
        instrument = Instrument(
            instrument_id=uuid7(), asset_class="equity", market="US", symbol=symbol, status="active"
        )
        db.add(instrument)
        await db.flush()
    run = IngestionRun(dataset_key=dataset_key, source=source, status=status, batch_data_date=day)
    db.add(run)
    await db.flush()
    price = Decimal("10")
    db.add(
        MarketDataEOD(
            instrument_id=instrument.instrument_id,
            trade_date=day,
            open=price,
            high=price,
            low=price,
            close=price,
            volume=0,
            asof_ts=NOW,
            source=source,
            source_priority=1,
            run_id=run.run_id,
        )
    )
    await db.flush()


async def _member(db, plan, key) -> DailyDeliveryMember:
    return await db.scalar(
        select(DailyDeliveryMember).where(
            DailyDeliveryMember.plan_id == plan.plan_id, DailyDeliveryMember.member_key == key
        )
    )


def test_the_complement_feed_is_historical_only_and_out_of_the_daily_scope():
    assert complemented_feed(*COMPLEMENT) == PRIMARY
    assert complemented_feed(*PRIMARY) is None
    # The FMP credential may write it; the FMP control never starts or refreshes it.
    assert "us_equity_fmp_eod" in source_scopes()["fmp"]
    assert "us_equity_fmp_eod" not in acquisition_scopes()["fmp"]
    complement = complement_of(*PRIMARY)
    assert complement.feed == COMPLEMENT and complement.reason == COMPLEMENT_REASON
    assert complement.symbol("BRK.B") == "BRK-B"
    assert complement.symbol("AAPL") == "AAPL"


@pytest.mark.asyncio
async def test_a_complement_date_selects_the_primary_members_left_without_a_result(
    test_session, monkeypatch
):
    _, body, release = await setup(test_session, monkeypatch, "twelve_data")
    keys = [member.symbol for member in body.members]
    # Members 0 and 1 are mapped, 2 is Twelve Data's mapping gap, 3 lists on SECOND.
    plan = await _plan(test_session, "twelve_data", release.release_id, FIRST, body.members[:3])
    await _eod_row(test_session, "twelve_data", keys[0], FIRST, "twelve_data")
    exhausted = await _member(test_session, plan, keys[1])
    exhausted.outcome, exhausted.outcome_reason = "blocked", "no_data_exhausted"
    await test_session.commit()

    request, _ = await historical_backfill.create_request(
        test_session,
        provider=COMPLEMENT[0],
        dataset_key=COMPLEMENT[1],
        start_date=FIRST,
        end_date=FIRST,
        request_key="complement-first",
        created_by="owner",
    )
    binding = request.universe_snapshot["dates"][FIRST.isoformat()]
    # The date borrows Twelve Data's release and plan; its mapping gap is a gap too.
    assert binding["release_id"] == str(release.release_id)
    assert binding["plan_id"] == str(plan.plan_id)
    assert binding["selected"] == sorted(keys[1:3])
    item = await test_session.scalar(
        select(HistoricalBackfillItem).where(
            HistoricalBackfillItem.request_id == request.request_id
        )
    )
    await test_session.refresh(item, ["request"])
    cohort = await historical_backfill.frozen_cohort(test_session, item)
    assert [member["member_key"] for member in cohort["members"]] == sorted(keys[1:3])
    # Every member is fetched by FMP's own symbol, the primary's gap included.
    for member in cohort["members"]:
        assert member["mapping_status"] == "mapped"
        assert member["provider_symbol"] == complement_of(*PRIMARY).symbol(member["symbol"])

    # A primary no-data proof resolves a member: nothing proves FMP has more.
    exhausted.outcome, exhausted.outcome_reason = "no_data", "halted"
    await test_session.commit()
    assert await historical_backfill.preview_member_counts(
        test_session, provider=COMPLEMENT[0], dataset_key=COMPLEMENT[1], days=[FIRST]
    ) == {FIRST: 1}


@pytest.mark.asyncio
async def test_the_primary_counts_a_member_the_complement_wrote_as_data(test_session, monkeypatch):
    _, body, release = await setup(test_session, monkeypatch, "twelve_data")
    keys = [member.symbol for member in body.members]
    plan = await _plan(test_session, "twelve_data", release.release_id, FIRST, body.members[:3])
    exhausted = await _member(test_session, plan, keys[1])
    exhausted.outcome, exhausted.outcome_reason = "blocked", "no_data_exhausted"
    await _fmp_row(test_session, keys[1], FIRST)
    await _fmp_row(test_session, keys[2], FIRST)
    # A row whose run did not complete is not evidence.
    await _fmp_row(test_session, keys[0], FIRST, status="failed")
    await test_session.commit()

    states = {state.member.member_key: state for state in await classify_plan(test_session, plan)}
    assert (states[keys[1]].state, states[keys[1]].reason) == ("data", COMPLEMENT_REASON)
    # Twelve Data's mapping gap is data once FMP wrote it.
    assert (states[keys[2]].state, states[keys[2]].reason) == ("data", COMPLEMENT_REASON)
    assert states[keys[0]].state == "missing"
    # The member's own outcome stays as Twelve Data recorded it.
    await test_session.refresh(exhausted)
    assert exhausted.outcome_reason == "no_data_exhausted"

    # Twelve Data's own gaps (#827) skip what FMP wrote, but not an unproven row.
    primary = await historical_backfill.preview_member_counts(
        test_session, provider=PRIMARY[0], dataset_key=PRIMARY[1], days=[FIRST]
    )
    assert primary == {FIRST: 1}
    # FMP fills only dates without a row: any stored row leaves nothing to fill.
    complement = await historical_backfill.preview_member_counts(
        test_session, provider=COMPLEMENT[0], dataset_key=COMPLEMENT[1], days=[FIRST]
    )
    assert complement == {FIRST: 0}

    # Without a plan the stored complement row still resolves the primary member.
    await _fmp_row(test_session, keys[0], SECOND)
    await test_session.commit()
    assert keys[0] in await historical_backfill._resolved_eod_members(
        test_session,
        provider=PRIMARY[0],
        dataset_key=PRIMARY[1],
        day=SECOND,
        plan=None,
        candidates=[{"symbol": keys[0], "member_key": keys[0]}],
    )


@pytest.mark.asyncio
async def test_the_complement_of_a_date_is_queued_shortly_before_its_deadline(
    test_session, monkeypatch
):
    _, body, release = await setup(test_session, monkeypatch, "twelve_data")
    keys = [member.symbol for member in body.members]
    first = await _plan(test_session, "twelve_data", release.release_id, FIRST, body.members[:3])
    await _eod_row(test_session, "twelve_data", keys[0], FIRST, "twelve_data")
    exhausted = await _member(test_session, first, keys[1])
    exhausted.outcome, exhausted.outcome_reason = "blocked", "no_data_exhausted"
    # SECOND's last no-data round still runs until 30 minutes before its deadline.
    second = await _plan(test_session, "twelve_data", release.release_id, SECOND, body.members)
    second.deadline_at = deadline = NOW + timedelta(hours=1)
    await refresh_plan_summary(test_session, second.plan_id)
    await test_session.commit()
    identity = {"provider": "twelve_data", "dataset_key": "us_equity_eod", "profile": "full_market"}

    # A plan just created past its deadline has not been fetched yet: it leaves itself out.
    assert (
        await complement_backfill.schedule_complement_backfills(
            test_session, **identity, now=NOW, before=FIRST
        )
        == []
    )
    queued = await complement_backfill.schedule_complement_backfills(
        test_session, **identity, now=NOW
    )
    assert [request.start_date for request in queued] == [FIRST]
    request = await test_session.scalar(
        select(HistoricalBackfillRequest).where(
            HistoricalBackfillRequest.request_key
            == complement_backfill.request_key(COMPLEMENT[1], FIRST)
        )
    )
    assert (request.provider, request.dataset_key) == COMPLEMENT
    assert request.created_by == complement_backfill.CREATED_BY
    assert request.universe_snapshot["dates"][FIRST.isoformat()]["selected"] == sorted(keys[1:3])

    # A date already queued is not classified or queued again.
    assert (
        await complement_backfill.schedule_complement_backfills(test_session, **identity, now=NOW)
        == []
    )
    # Another feed's plan queues nothing.
    assert (
        await complement_backfill.schedule_complement_backfills(
            test_session,
            **{**identity, "provider": "finlab", "dataset_key": "tw_equity_eod"},
            now=NOW,
        )
        == []
    )
    # SECOND is due once its deadline is no more than the lead away, before it passes.
    due = deadline - complement_of(*PRIMARY).lead
    assert (
        await complement_backfill.schedule_complement_backfills(
            test_session, **identity, now=due - timedelta(seconds=1)
        )
        == []
    )
    queued = await complement_backfill.schedule_complement_backfills(
        test_session, **identity, now=due
    )
    assert [request.start_date for request in queued] == [SECOND]
    plans = await test_session.scalars(
        select(DailyDeliveryPlan.trade_date).where(DailyDeliveryPlan.provider == "twelve_data")
    )
    assert sorted(plans) == [FIRST, SECOND]


@pytest.mark.asyncio
async def test_the_monitor_round_queues_due_dates_only_while_the_primary_runs(
    test_session, monkeypatch
):
    _, body, release = await setup(test_session, monkeypatch, "twelve_data")
    first = await _plan(test_session, "twelve_data", release.release_id, FIRST, body.members[:3])
    exhausted = await _member(test_session, first, body.members[1].symbol)
    exhausted.outcome, exhausted.outcome_reason = "blocked", "no_data_exhausted"
    control = await test_session.get(SchedulerControl, scheduler_key("twelve_data"))
    if control is None:
        control = SchedulerControl(
            scheduler_key=scheduler_key("twelve_data"),
            provider="twelve_data",
            slot_id="us_market_window",
            timezone="America/New_York",
        )
        test_session.add(control)
    control.desired_state = "stopped"
    await test_session.commit()

    assert await complement_backfill.schedule_due_complement_backfills(test_session, now=NOW) == []
    control.desired_state = "running"
    await test_session.commit()
    queued = await complement_backfill.schedule_due_complement_backfills(test_session, now=NOW)
    assert [(request.dataset_key, request.start_date) for request in queued] == [
        (COMPLEMENT[1], FIRST)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("fmp_wrote_both", [True, False])
async def test_a_partial_primary_date_completes_once_the_complement_wrote_its_gaps(
    test_session, fmp_wrote_both
):
    from scripts.seed_data import seed_datasets

    await seed_datasets(test_session)
    raw = {
        "ref": "r2://" + "b" * 32 + "/raw/twelve_data/x/" + "c" * 64 + ".json",
        "sha256": "c" * 64,
    }
    request = HistoricalBackfillRequest(
        request_id=uuid7(),
        request_key=f"twelve-data-partial-{fmp_wrote_both}",
        provider=PRIMARY[0],
        dataset_key=PRIMARY[1],
        market="US",
        start_date=FIRST,
        end_date=FIRST,
        created_by="owner",
        status="partial",
        universe_snapshot={"cohort": "full_release", "dates": {}},
    )
    request.items = [
        HistoricalBackfillItem(
            item_id=uuid7(),
            trade_date=FIRST,
            status="partial",
            result_evidence={
                "version": 2,
                "schema_id": "market_eod",
                "schema_version": 1,
                "trade_date": FIRST.isoformat(),
                "members": [
                    {"member_key": "AAA", "outcome": "data"},
                    *(
                        {
                            "member_key": key,
                            "outcome": "missing",
                            "reason": "no_source_row",
                            "raw": raw,
                        }
                        for key in ("BBB", "CCC")
                    ),
                ],
            },
        )
    ]
    test_session.add(request)
    for key in ("BBB", "CCC") if fmp_wrote_both else ("BBB",):
        await _fmp_row(test_session, key, FIRST)
    await test_session.flush()

    settled = await historical_backfill.recheck_citing_dates(
        test_session, provider=COMPLEMENT[0], dataset_key=COMPLEMENT[1], trade_date=FIRST
    )

    item = request.items[0]
    if fmp_wrote_both:
        # Every gap now has FMP's row: the date and its request complete.
        assert settled == [item]
        assert (item.status, request.status) == ("completed", "completed")
    else:
        # CCC is still a member Twelve Data could supply: the date stays partial.
        assert settled == []
        assert (item.status, request.status) == ("partial", "partial")


@pytest.mark.asyncio
async def test_a_complement_run_refreshes_the_primary_plan_summary(test_session, monkeypatch):
    from app.models.registry import DeliveryMemberEvidence
    from app.services.delivery_plan_summary import refresh_summaries_for_run, stored_counts

    _, body, release = await setup(test_session, monkeypatch, "twelve_data")
    keys = [member.symbol for member in body.members]
    plan = await _plan(test_session, "twelve_data", release.release_id, FIRST, body.members[:3])
    exhausted = await _member(test_session, plan, keys[1])
    exhausted.outcome, exhausted.outcome_reason = "blocked", "no_data_exhausted"
    await refresh_plan_summary(test_session, plan.plan_id)
    await test_session.commit()
    before = await stored_counts(test_session, plan.plan_id)

    await _fmp_row(test_session, keys[1], FIRST)
    run = await test_session.scalar(
        select(IngestionRun).where(IngestionRun.dataset_key == COMPLEMENT[1])
    )
    run.schema_id = "market_eod"
    test_session.add(DeliveryMemberEvidence(run_id=run.run_id, member_key=keys[1]))
    await test_session.flush()
    await refresh_summaries_for_run(test_session, run)
    await test_session.commit()

    after = await stored_counts(test_session, plan.plan_id)
    # (stamp, expected, data, then no_data, missing, blocked and unavailable).
    assert after[2] == before[2] + 1
    assert sum(after[3:]) == sum(before[3:]) - 1


@pytest.mark.asyncio
async def test_serve_coverage_counts_what_the_complement_wrote(test_session, monkeypatch):
    from app.services.serve import list_datasets

    _, body, release = await setup(test_session, monkeypatch, "twelve_data")
    keys = [member.symbol for member in body.members]
    # FMP filled Twelve Data's mapping gap on two dates; it has no release of its own.
    await _fmp_row(test_session, keys[2], FIRST)
    await _fmp_row(test_session, keys[2], SECOND)
    await test_session.commit()

    datasets = {item.dataset_key: item for item in (await list_datasets(test_session)).data}
    coverage = datasets[COMPLEMENT[1]].coverage
    assert datasets[COMPLEMENT[1]].availability == "available"
    assert (coverage.coverage_start_date, coverage.coverage_end_date) == (FIRST, SECOND)
    assert coverage.instrument_count == 1


@pytest.mark.asyncio
async def test_the_complements_own_no_data_proof_settles_the_primary_member(
    test_session, monkeypatch
):
    _, body, release = await setup(test_session, monkeypatch, "twelve_data")
    keys = [member.symbol for member in body.members]
    plan = await _plan(test_session, "twelve_data", release.release_id, FIRST, body.members[:3])
    for key in keys[:2]:
        member = await _member(test_session, plan, key)
        member.outcome, member.outcome_reason = "blocked", "source_error"
    monkeypatch.setitem(test_member_historical.SCOPES, "fmp", COMPLEMENT[1])
    raw = {"ref": RAW, "sha256": SHA}
    # FMP was asked for all three and proved 0 and the mapping gap not trading; it
    # froze 1 under another symbol, which proves nothing about this member.
    await _historical_item(
        test_session,
        "fmp",
        FIRST,
        status="completed",
        members=[{"member_key": key, "outcome": "no_data", "raw": raw} for key in keys[:3]],
        frozen={keys[0]: keys[0], keys[1]: "OTHER", keys[2]: keys[2]},
    )
    await test_session.commit()

    states = {
        state.member.member_key: state.state for state in await classify_plan(test_session, plan)
    }
    assert states == {keys[0]: "no_data", keys[1]: "blocked", keys[2]: "no_data"}


def _reversed(monkeypatch, lead: timedelta = timedelta(0)) -> Complement:
    """Twelve Data fills FMP's gaps: the same table with the pair the other way round."""
    complement = Complement(
        provider=PRIMARY[0],
        dataset_key=PRIMARY[1],
        reason="twelve_data_complement",
        symbol=str.lower,
        lead=lead,
    )
    monkeypatch.setattr(complement_feeds, "COMPLEMENT_FEEDS", {COMPLEMENT: complement})
    monkeypatch.setattr(complement_backfill, "COMPLEMENT_FEEDS", {COMPLEMENT: complement})
    monkeypatch.setitem(test_member_historical.SCOPES, "fmp", COMPLEMENT[1])
    return complement


async def _fmp_owned(db, release) -> None:
    """Hand the published release to FMP's dataset, as when FMP builds the list itself."""
    await db.execute(
        update(UniverseRelease)
        .where(UniverseRelease.release_id == release.release_id)
        .values(provider=COMPLEMENT[0], dataset_key=COMPLEMENT[1])
    )
    await db.commit()


@pytest.mark.asyncio
async def test_the_pair_runs_the_other_way_round_from_its_table_entry(test_session, monkeypatch):
    _, body, release = await setup(test_session, monkeypatch, "twelve_data")
    complement = _reversed(monkeypatch)
    await _fmp_owned(test_session, release)
    keys = [member.symbol for member in body.members]
    assert complemented_feed(*PRIMARY) == COMPLEMENT and complemented_feed(*COMPLEMENT) is None
    assert release_dataset(PRIMARY[1]) == COMPLEMENT[1]

    # FMP owns the plan; its file held member 0 and lacked 1 and 2.
    plan = await _plan(test_session, "fmp", release.release_id, FIRST, body.members[:3])
    plan.deadline_at = deadline = NOW + timedelta(hours=1)
    await _fmp_row(test_session, keys[0], FIRST)
    await test_session.commit()
    identity = {"provider": "fmp", "dataset_key": COMPLEMENT[1], "profile": "full_market"}

    # This pair's lead is zero: the date is due at its deadline, not 15 minutes before.
    early = deadline - timedelta(seconds=1)
    assert (
        await complement_backfill.schedule_complement_backfills(test_session, **identity, now=early)
        == []
    )
    [request] = await complement_backfill.schedule_complement_backfills(
        test_session, **identity, now=deadline
    )
    assert (request.provider, request.dataset_key) == PRIMARY
    binding = request.universe_snapshot["dates"][FIRST.isoformat()]
    # Twelve Data borrows FMP's release and plan, and is asked only for what FMP lacks.
    assert (binding["release_id"], binding["plan_id"]) == (
        str(release.release_id),
        str(plan.plan_id),
    )
    assert binding["selected"] == sorted(keys[1:3])
    item = await test_session.scalar(
        select(HistoricalBackfillItem).where(
            HistoricalBackfillItem.request_id == request.request_id
        )
    )
    await test_session.refresh(item, ["request"])
    cohort = await historical_backfill.frozen_cohort(test_session, item)
    assert {member["symbol"]: member["provider_symbol"] for member in cohort["members"]} == {
        key: complement.symbol(key) for key in keys[1:3]
    }

    # FMP's plan counts what Twelve Data wrote, under this pair's reason.
    await _fmp_row(test_session, keys[1], FIRST, feed=PRIMARY)
    await test_session.commit()
    states = {state.member.member_key: state for state in await classify_plan(test_session, plan)}
    assert (states[keys[1]].state, states[keys[1]].reason) == ("data", complement.reason)
    assert states[keys[2]].state != "data"


class _Normalizer(BaseNormalizer):
    def map_fields(self, raw_data: dict) -> list:
        return []


@pytest.mark.asyncio
async def test_an_fmp_row_is_never_replaced_by_twelve_data_only_by_a_newer_fmp_fetch(test_session):
    from scripts.seed_data import DATASETS, US_EQUITY_SOURCE_PRECEDENCE

    configs = {
        dataset["dataset_key"]: dataset["config"]
        for dataset in DATASETS
        if dataset["dataset_key"] in (PRIMARY[1], COMPLEMENT[1])
    }
    # Both writers of the rows declare one table.
    assert [config["source_precedence"] for config in configs.values()] == [
        US_EQUITY_SOURCE_PRECEDENCE
    ] * 2
    day = date(2025, 1, 2)
    fetched = datetime(2025, 1, 2, 22, tzinfo=timezone.utc)
    instrument = Instrument(
        instrument_id=uuid7(), asset_class="equity", market="US", symbol="AAA", status="active"
    )
    test_session.add(instrument)
    await test_session.commit()
    instrument_id = instrument.instrument_id

    async def write(feed: tuple[str, str], close: int, hours: int) -> tuple:
        """Ingest the provider's row through its own dataset; the stored row afterwards."""
        source, dataset_key = feed
        normalizer = _Normalizer(
            test_session,
            {**configs[dataset_key], "_ingest_fetched_at": fetched + timedelta(hours=hours)},
        )
        normalizer._eod_partition_cache.add(day.year)
        price = Decimal(close)
        await normalizer.upsert_eod(
            instrument_id,
            MappedRecord(
                symbol="AAA",
                trade_date=datetime(2025, 1, 2),
                open=price,
                high=price,
                low=price,
                close=price,
                volume=close,
                source=source,
            ),
            uuid7(),
        )
        await test_session.commit()
        row = await test_session.get(MarketDataEOD, (instrument_id, day), populate_existing=True)
        return row.source, row.close, row.source_priority

    # Twelve Data's early value, then its own later one.
    assert await write(PRIMARY, 10, 0) == ("twelve_data", Decimal(10), 1000)
    assert await write(PRIMARY, 11, 1) == ("twelve_data", Decimal(11), 1000)
    # FMP replaces it even from an older fetch: precedence comes before fetch time.
    assert await write(COMPLEMENT, 20, -1) == ("fmp", Decimal(20), 1)
    # Twelve Data never takes the row back, however new its fetch.
    assert await write(PRIMARY, 12, 48) == ("fmp", Decimal(20), 1)
    # FMP's later pass over the same date replaces its own early value, never the reverse.
    assert await write(COMPLEMENT, 21, 3) == ("fmp", Decimal(21), 1)
    assert await write(COMPLEMENT, 22, 2) == ("fmp", Decimal(21), 1)
