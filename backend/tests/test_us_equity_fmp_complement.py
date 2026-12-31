"""The two US equity feeds fill each other's gaps (#852, #932).

Twelve Data planned the dates before the switch and FMP fills them; FMP plans the
dates since and Twelve Data fills them. Most tests use a Twelve Data plan.
"""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import select, update

from app.execution_profiles import scheduler_key
from app.models.canonical import Instrument, MarketDataEOD
from app.models.provider_work import ProviderWorkAttempt
from app.models.registry import (
    DailyDeliveryMember,
    DailyDeliveryPlan,
    HistoricalBackfillItem,
    HistoricalBackfillRequest,
    IngestionRun,
    SchedulerControl,
    SchedulerDataset,
    UniverseMember,
    UniverseMemberListing,
    UniverseRelease,
)
from app.services import complement_backfill, historical_backfill
from app.services.complement_feeds import (
    complement_of,
    complemented_feed,
    release_datasets,
)
from app.services.delivery_plan_summary import refresh_plan_summary
from app.services.full_market import classify_plan
from app.services.normalize.base import BaseNormalizer
from app.services.normalize.types import MappedRecord
from app.services.provider_metadata import acquisition_scopes, source_scopes
from app.utils import uuid7
from tests import test_member_historical
from tests.test_full_market import _calendar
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


@pytest.fixture(autouse=True)
async def published_us_calendar(test_session):
    """FMP's US equity feed requires a published calendar, for backfills too (#932)."""
    await _calendar(test_session, "US", {FIRST, SECOND})
    await test_session.commit()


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
    # The pair is listed both ways: each feed fills the dates the other planned.
    assert complemented_feed(*COMPLEMENT) == PRIMARY
    assert complemented_feed(*PRIMARY) == COMPLEMENT
    assert release_datasets(COMPLEMENT[1]) == [COMPLEMENT[1], PRIMARY[1]]
    reverse = complement_of(*COMPLEMENT)
    assert reverse.feed == PRIMARY and reverse.reason == "twelve_data_complement"
    assert reverse.symbol("BRK.B") == "BRK.B"
    # FMP's control acquires US equities daily since #932. Twelve Data's credential may
    # still write its dataset; no control starts or refreshes it.
    assert "us_equity_fmp_eod" in source_scopes()["fmp"]
    assert "us_equity_fmp_eod" in acquisition_scopes()["fmp"]
    assert source_scopes()["twelve_data"] == ["us_equity_eod"]
    assert "twelve_data" not in acquisition_scopes()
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
    """The round follows the feed the catalog acquires daily: FMP's, filled by Twelve Data."""
    _, body, release = await setup(test_session, monkeypatch, "twelve_data")
    monkeypatch.setitem(test_member_historical.SCOPES, "fmp", COMPLEMENT[1])
    listed = await _fmp_release(test_session, release)
    # Both feeds planned a date and left a member without a row.
    await _plan(test_session, "twelve_data", release.release_id, FIRST, body.members[:3])
    await _plan(test_session, "fmp", listed.release_id, SECOND, body.members)
    controls = {}
    for provider in ("twelve_data", "fmp"):
        control = await test_session.get(SchedulerControl, scheduler_key(provider))
        if control is None:
            control = SchedulerControl(
                scheduler_key=scheduler_key(provider),
                provider=provider,
                slot_id="us_market_window",
                timezone="America/New_York",
            )
            test_session.add(control)
        control.desired_state = "stopped"
        controls[provider] = control
    await test_session.commit()

    assert await complement_backfill.schedule_due_complement_backfills(test_session, now=NOW) == []
    # Twelve Data's control starts nothing: the catalog acquires none of its feeds daily,
    # so its earlier dates are filled on request only.
    controls["twelve_data"].desired_state = "running"
    await test_session.commit()
    assert await complement_backfill.schedule_due_complement_backfills(test_session, now=NOW) == []
    controls["fmp"].desired_state = "running"
    await test_session.commit()
    queued = await complement_backfill.schedule_due_complement_backfills(test_session, now=NOW)
    assert [(request.provider, request.dataset_key, request.start_date) for request in queued] == [
        (*PRIMARY, SECOND)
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
@pytest.mark.parametrize(("filled", "outcome"), [(2, "completed"), (1, "partial")])
async def test_a_date_whose_gaps_the_complement_already_wrote_settles_on_its_report(
    client, test_session, monkeypatch, filled, outcome
):
    """The Fetcher reports partial; a 409 here restarts the same date forever."""
    headers, body, _ = await setup(test_session, monkeypatch, "twelve_data")
    request, _ = await historical_backfill.create_request(
        test_session,
        provider=PRIMARY[0],
        dataset_key=PRIMARY[1],
        start_date=FIRST,
        end_date=FIRST,
        request_key=f"already-complemented-{filled}",
        created_by="owner",
        member_scope="all",
    )
    request_id = request.request_id
    keys = [member.symbol for member in body.members[:2]]
    for key in keys[:filled]:
        await _fmp_row(test_session, key, FIRST)
    await test_session.commit()
    owner, work_headers, item = await test_member_historical._claim(client, headers)
    snapshot = item["universe_snapshot"]
    assert [member["member_key"] for member in snapshot["members"]] == keys
    frozen = await client.post(
        f"/api/v1/source/provider-work/{owner['work_id']}/manifest",
        headers=headers,
        json={
            "generation": owner["generation"],
            "token": owner["token"],
            "manifest": {
                "mode": "canonical",
                "contract": {"schema_id": "market_eod", "schema_version": 1},
                "universe_release_id": snapshot["release_id"],
                "members": [
                    {
                        "key": member["member_key"],
                        "source_symbol": member["provider_symbol"],
                        "mapping_status": member["mapping_status"],
                    }
                    for member in snapshot["members"]
                ],
            },
        },
    )
    assert frozen.status_code == 200, frozen.text
    report = {
        "status": "partial",
        "lease_token": owner["token"],
        "result_evidence": {
            "version": 2,
            "schema_id": "market_eod",
            "schema_version": 1,
            "trade_date": FIRST.isoformat(),
            "item_id": item["item_id"],
            "request_id": str(request_id),
            "members": [
                {"member_key": key, "outcome": "missing", "reason": "no_source_row"} for key in keys
            ],
        },
    }
    path = f"/api/v1/source/historical-backfills/{item['item_id']}/complete"
    for _ in range(2):  # The second is the Fetcher's retry of a lost answer.
        response = await client.post(path, headers=work_headers, json=report)
        assert response.status_code == 200, response.text

    stored = await test_session.get(HistoricalBackfillRequest, request_id, populate_existing=True)
    assert stored.status == outcome
    attempt = await test_session.scalar(
        select(ProviderWorkAttempt).where(ProviderWorkAttempt.work_id == UUID(owner["work_id"]))
    )
    assert (attempt.state, attempt.outcome) == ("settled", outcome)
    assert attempt.proof["complemented"] == keys[:filled]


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


async def _fmp_owned(db, release) -> None:
    """Hand the published release to FMP's dataset, as when FMP builds the list itself."""
    await db.execute(
        update(UniverseRelease)
        .where(UniverseRelease.release_id == release.release_id)
        .values(provider=COMPLEMENT[0], dataset_key=COMPLEMENT[1])
    )
    await db.commit()


@pytest.mark.asyncio
async def test_twelve_data_fills_the_dates_fmp_planned(test_session, monkeypatch):
    _, body, release = await setup(test_session, monkeypatch, "twelve_data")
    monkeypatch.setitem(test_member_historical.SCOPES, "fmp", COMPLEMENT[1])
    complement = complement_of(*COMPLEMENT)
    await _fmp_owned(test_session, release)
    keys = [member.symbol for member in body.members]

    # FMP owns the plan; its file held member 0 and lacked 1 and 2.
    plan = await _plan(test_session, "fmp", release.release_id, FIRST, body.members[:3])
    plan.deadline_at = datetime(2026, 10, 16, 3, 30, tzinfo=timezone.utc)
    await _fmp_row(test_session, keys[0], FIRST)
    await test_session.commit()
    identity = {"provider": "fmp", "dataset_key": COMPLEMENT[1], "profile": "full_market"}

    # 18:00 Taipei on the next calendar day, independent of FMP's deadline.
    due = datetime(2026, 10, 16, 10, tzinfo=timezone.utc)
    early = due - timedelta(seconds=1)
    assert (
        await complement_backfill.schedule_complement_backfills(test_session, **identity, now=early)
        == []
    )
    [request] = await complement_backfill.schedule_complement_backfills(
        test_session, **identity, now=due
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


async def _fmp_release(db, release) -> UniverseRelease:
    """FMP's own published copy of a release, as once it builds the list itself."""

    def values(row) -> dict:
        return {column.key: getattr(row, column.key) for column in row.__table__.columns}

    release = await db.get(UniverseRelease, release.release_id)
    copy = UniverseRelease(
        **{
            **values(release),
            "release_id": uuid7(),
            "provider": COMPLEMENT[0],
            "dataset_key": COMPLEMENT[1],
        }
    )
    db.add(copy)
    await db.flush()
    members = await db.scalars(
        select(UniverseMember).where(UniverseMember.release_id == release.release_id)
    )
    for member in list(members):
        listing = await db.get(UniverseMemberListing, member.member_id)
        twin = UniverseMember(
            **{
                **values(member),
                "member_id": uuid7(),
                "release_id": copy.release_id,
                # FMP maps every listing and spells a class share its own way.
                "provider_symbol": member.symbol.lower(),
                "mapping_status": "mapped",
            }
        )
        db.add(twin)
        await db.flush()
        if listing is not None:
            db.add(UniverseMemberListing(member_id=twin.member_id, listed_date=listing.listed_date))
    await db.commit()
    return copy


async def _request(db, feed, day, key, **scope) -> tuple[dict, dict]:
    """A request's binding for the date, and the cohort its claim would verify."""
    request, _ = await historical_backfill.create_request(
        db,
        provider=feed[0],
        dataset_key=feed[1],
        start_date=day,
        end_date=day,
        request_key=key,
        created_by="owner",
        **scope,
    )
    item = await db.scalar(
        select(HistoricalBackfillItem).where(
            HistoricalBackfillItem.request_id == request.request_id
        )
    )
    await db.refresh(item, ["request"])
    cohort = await historical_backfill.frozen_cohort(db, item)
    return request.universe_snapshot["dates"][day.isoformat()], cohort


@pytest.mark.asyncio
async def test_each_date_borrows_from_the_feed_that_planned_it(test_session, monkeypatch):
    """Both eras at once: Twelve Data planned FIRST, FMP planned SECOND (#932)."""
    _, body, release = await setup(test_session, monkeypatch, "twelve_data")
    monkeypatch.setitem(test_member_historical.SCOPES, "fmp", COMPLEMENT[1])
    keys = [member.symbol for member in body.members]
    listed = await _fmp_release(test_session, release)
    old = await _plan(test_session, "twelve_data", release.release_id, FIRST, body.members[:3])
    new = await _plan(test_session, "fmp", listed.release_id, SECOND, body.members)
    await _eod_row(test_session, "twelve_data", keys[0], FIRST, "twelve_data")
    await _fmp_row(test_session, keys[0], SECOND)
    await test_session.commit()

    # Before the switch: FMP fills Twelve Data's date from Twelve Data's release.
    binding, cohort = await _request(
        test_session, COMPLEMENT, FIRST, "fmp-old", member_scope="gaps"
    )
    assert (binding["release_id"], binding["plan_id"]) == (
        str(release.release_id),
        str(old.plan_id),
    )
    assert binding["selected"] == sorted(keys[1:3])
    assert {m["provider_symbol"] for m in cohort["members"]} == set(keys[1:3])

    # Since the switch: Twelve Data fills FMP's date from FMP's release, although it
    # still has releases of its own, and is asked only for what has no row.
    binding, cohort = await _request(test_session, PRIMARY, SECOND, "td-new", member_scope="gaps")
    assert (binding["release_id"], binding["plan_id"]) == (str(listed.release_id), str(new.plan_id))
    assert binding["selected"] == sorted(keys[1:])
    assert {m["symbol"]: m["provider_symbol"] for m in cohort["members"]} == {
        key: key for key in keys[1:]
    }

    # A date a feed planned itself is its own, list and symbols alike.
    binding, cohort = await _request(
        test_session, COMPLEMENT, SECOND, "fmp-new", member_scope="all"
    )
    assert (binding["release_id"], binding["plan_id"]) == (str(listed.release_id), str(new.plan_id))
    assert {m["provider_symbol"] for m in cohort["members"]} == {key.lower() for key in keys}
    binding, cohort = await _request(test_session, PRIMARY, FIRST, "td-old", member_scope="all")
    assert (binding["release_id"], binding["plan_id"]) == (
        str(release.release_id),
        str(old.plan_id),
    )
    assert [m["member_key"] for m in cohort["members"]] == sorted(keys[:2])

    # Each plan counts what the other feed wrote for its date, under that pair's reason.
    await _fmp_row(test_session, keys[1], FIRST)
    await _fmp_row(test_session, keys[1], SECOND, feed=PRIMARY)
    await test_session.commit()
    reasons = {
        plan.trade_date: {
            state.member.member_key: (state.state, state.reason)
            for state in await classify_plan(test_session, plan)
        }[keys[1]]
        for plan in (old, new)
    }
    assert reasons == {
        FIRST: ("data", "fmp_complement"),
        SECOND: ("data", "twelve_data_complement"),
    }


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


async def test_seed_keeps_twelve_datas_control_so_its_gap_backfills_stay_authorized(test_session):
    """No feed of Twelve Data is daily, yet its backfills are authorized by its control."""
    from scripts.seed_data import seed_datasets

    await seed_datasets(test_session)
    key = scheduler_key("twelve_data")
    control = await test_session.get(SchedulerControl, key)
    # A new database gets the clock the deploy's schedule inspection expects of the row.
    assert (control.desired_state, control.timezone, control.scheduled_local_time) == (
        "stopped",
        "America/New_York",
        time(17),
    )
    bound = await test_session.scalars(
        select(SchedulerDataset.dataset_key).where(SchedulerDataset.scheduler_key == key)
    )
    assert list(bound) == [PRIMARY[1]]
    assert await historical_backfill._provider_scope_active(test_session, *PRIMARY)
    # FMP's control now carries the daily US equity feed.
    carried = await test_session.scalars(
        select(SchedulerDataset.dataset_key).where(
            SchedulerDataset.scheduler_key == scheduler_key("fmp")
        )
    )
    assert COMPLEMENT[1] in set(carried)

    # A row that exists is the operator's: seeding again changes nothing of it.
    control.desired_state, control.revision = "running", 7
    await test_session.commit()
    await seed_datasets(test_session)
    await test_session.refresh(control)
    assert (control.desired_state, control.revision) == ("running", 7)


def test_a_provider_without_a_daily_feed_has_no_readiness_scope():
    """Twelve Data's stored readiness no longer validates; its daily consumer sends none."""
    from pydantic import ValidationError

    from tests.full_market_fixtures import declaration

    assert declaration("fmp", uuid7(), [COMPLEMENT[1]]).datasets == [COMPLEMENT[1]]
    with pytest.raises(ValidationError, match="Readiness scope is invalid"):
        declaration("twelve_data", uuid7(), [PRIMARY[1]])


@pytest.mark.parametrize("day", [date(2026, 7, 10), date(2026, 12, 31)])
def test_fill_uses_next_calendar_day_at_1800_taipei(day):
    due = datetime.combine(day + timedelta(days=1), time(10), timezone.utc)
    assert complement_backfill.complement_at(day) == due
    assert complement_backfill._due_through(due - timedelta(seconds=1)) < day
    assert complement_backfill._due_through(due) == day


@pytest.mark.asyncio
async def test_fmp_waits_for_twelve_data_settlement_before_alerting(
    test_session, monkeypatch, client, admin_headers
):
    from app.models.registry import DatasetRegistry, FullMarketDatasetState
    from app.services.completeness_matrix import completeness_matrix
    from app.services.delivery_monitor import _scan_full_market_feed
    from app.services.market_freshness import _ConfiguredFeed, _profile_feed_freshness

    db = test_session
    _, body, release = await setup(db, monkeypatch, "twelve_data")
    provider, key = COMPLEMENT
    monkeypatch.setitem(test_member_historical.SCOPES, provider, key)
    listed = await _fmp_release(db, release)
    plan = await _plan(db, provider, listed.release_id, FIRST, body.members[:2])
    deadline = datetime(2026, 10, 16, 3, 30, tzinfo=timezone.utc)
    plan.deadline_at = deadline
    dataset = await db.get(DatasetRegistry, key)
    control = await db.get(SchedulerControl, scheduler_key(provider))
    control.desired_state = "running"
    db.add(FullMarketDatasetState(dataset_key=key, first_start_date=FIRST))
    await db.commit()

    async def check(now, waiting):
        created, _ = await _scan_full_market_feed(
            db,
            dataset=dataset,
            source=provider,
            schema_id="market_eod",
            schema_version=2,
            evaluated_at=now,
        )
        assert created == int(not waiting)
        row = await _profile_feed_freshness(
            db,
            _ConfiguredFeed(dataset, provider, "market_eod", 2, None, ()),
            "full_market",
            now,
            FIRST.isoformat(),
        )
        matrix = await completeness_matrix(
            db, date_from=FIRST, date_to=FIRST, dataset_key=key, now=now
        )
        cell = matrix.rows[0].cells[0]
        assert cell.state == row.status == ("pending_complement" if waiting else "late")
        assert cell.open_alert == row.overdue == (not waiting)
        assert (
            cell.complement_at
            == row.complement_at
            == (complement_backfill.complement_at(FIRST) if waiting else None)
        )

    await check(deadline, True)
    monkeypatch.setattr("app.api.v1.admin.utc_now", lambda: deadline + timedelta(minutes=1))
    base = "/api/v1/admin/delivery-plans"
    detail = (await client.get(f"{base}/{plan.plan_id}/summary", headers=admin_headers)).json()
    assert not detail["is_late"] and detail["complement_at"]
    for summary_only in ("true", "false"):
        response = await client.get(
            base, params={"summary_only": summary_only}, headers=admin_headers
        )
        [listed] = response.json()["data"]
        assert not listed["summary"]["is_late"]
        assert listed["complement_at"] == detail["complement_at"]
    due = complement_backfill.complement_at(FIRST)
    [request] = await complement_backfill.schedule_due_complement_backfills(db, now=due)
    assert not await complement_backfill.schedule_due_complement_backfills(db, now=due)
    for status in ("queued", "running", "partial", "failed", "cancelled", "completed"):
        request.status = status
        await db.commit()
        await check(due, status in ("queued", "running"))

    for member in body.members[:2]:
        await _fmp_row(db, member.symbol, FIRST, feed=PRIMARY)
    await refresh_plan_summary(db, plan.plan_id)
    await db.commit()
    assert await _scan_full_market_feed(
        db,
        dataset=dataset,
        source=provider,
        schema_id="market_eod",
        schema_version=2,
        evaluated_at=due,
    ) == (0, 1)
    matrix = await completeness_matrix(db, date_from=FIRST, date_to=FIRST, dataset_key=key, now=due)
    cell = matrix.rows[0].cells[0]
    assert cell.state == "complete" and not cell.open_alert and cell.complement_at is None


@pytest.mark.asyncio
async def test_lookup_reads_the_two_feeds_without_probing_daily_rows(test_session, monkeypatch):
    from app.services.serve import list_datasets
    from tests.query_budget import assert_within_budget, count_statements

    _, body, release = await setup(test_session, monkeypatch, "twelve_data")
    one, two = [member.symbol for member in body.members[:2]]
    await _fmp_row(test_session, one, SECOND, feed=PRIMARY)
    with count_statements(test_session) as small:
        initial = {item.dataset_key: item for item in (await list_datasets(test_session)).data}
    assert initial[COMPLEMENT[1]].availability == "configured_empty"
    # No FMP release of its own. Only rows inside the shared list are eligible.
    await _fmp_row(test_session, one, FIRST)
    await _fmp_row(test_session, two, SECOND)
    await _fmp_row(test_session, "UNLISTED", SECOND)
    with count_statements(test_session) as large:
        current = {
            item.dataset_key: item.coverage for item in (await list_datasets(test_session)).data
        }
    assert current[PRIMARY[1]].instrument_count == 1
    assert current[PRIMARY[1]].coverage_start_date == SECOND
    assert current[COMPLEMENT[1]].instrument_count == 2
    assert current[COMPLEMENT[1]].coverage_start_date == FIRST
    assert current[COMPLEMENT[1]].coverage_end_date == SECOND
    assert_within_budget(small, large, ceiling=24)
    # The same symbols now occur in both feeds' releases. Only the writing
    # dataset owns coverage and repeated membership must not multiply its count.
    await _fmp_release(test_session, release)
    with count_statements(test_session) as overlap:
        repeated = {
            item.dataset_key: item.coverage for item in (await list_datasets(test_session)).data
        }
    assert repeated == current
    assert_within_budget(large, overlap, ceiling=24)
    probes = [q.lower() for q in overlap if "join lateral" in q.lower()]
    assert len(probes) == 2
    for probe in probes:
        assert "universe_member.symbol = instruments.symbol" in probe
        assert "universe_member.release_id in (select universe_release.release_id" in probe
        assert "is true" in probe and "limit" in probe
    sql = " ".join(large).lower()
    assert "lookup_coverage" in sql
    for table in ("market_data_eod", "ingestion_run", "intraday_partition"):
        assert table not in sql
