"""US equity split checks: FMP's unadjusted values, the jump check, flags, audit and Serve.

Owner decision 2026-12-28 (#606): every bar is stored at its trade-date price as FMP
or Twelve Data delivered it, and a stored FMP bar fetched before the later split is kept;
what does not add up is noted, never blocked."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import select

from app.models.canonical import (
    CorporateAction,
    EODSplitRestoration,
    Instrument,
    MarketDataEOD,
    MarketDataEODFlag,
)
from app.models.registry import (
    DatasetRegistry,
    DeliveryMemberEvidence,
    DQIssue,
    HistoricalBackfillItem,
    HistoricalBackfillRequest,
)
from app.schemas.ingress import MarketEODRowV2
from app.services.ingestion import IngestionService
from app.services.normalize.contracts import (
    MarketEODContractNormalizer,
    MarketEODV2ContractNormalizer,
)
from app.services.split_audit import audit_us_equity_splits
from app.services.split_checks import (
    PRICE_JUMP_WITHOUT_SPLIT,
    SPLIT_UNADJUSTED_MISMATCH,
    SPLIT_UNVERIFIED,
    EffectiveSplit,
    candidates,
    explained,
    merge_splits,
)
from app.utils import uuid7

FMP = "us_equity_fmp_eod"
TWELVE = "us_equity_eod"
# Mon 06-01 .. Fri 06-05, Mon 06-08: a 2-for-1 split listed on Saturday 06-06
# takes effect on 06-08.
MON, TUE, WED, THU, FRI, NEXT_MON = (date(2026, 6, day) for day in (1, 2, 3, 4, 5, 8))
SPLIT_LISTED = date(2026, 6, 6)
LATER = datetime(2026, 6, 20, 15, tzinfo=timezone.utc)


def at_close(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 22, tzinfo=timezone.utc)


@pytest.fixture
async def datasets(test_session) -> dict[str, dict]:
    from scripts.seed_data import DATASETS

    configs = {}
    for values in DATASETS:
        if values["dataset_key"] in (FMP, TWELVE):
            test_session.add(DatasetRegistry(**values))
            configs[values["dataset_key"]] = values["config"]
    await test_session.commit()
    return configs


async def instrument(test_session, symbol: str = "AAA") -> UUID:
    row = Instrument(
        instrument_id=uuid7(), asset_class="equity", market="US", symbol=symbol, status="active"
    )
    test_session.add(row)
    await test_session.commit()
    return row.instrument_id


async def stored(
    test_session,
    instrument_id: UUID,
    day: date,
    close: str,
    *,
    fetched: datetime | None = None,
    source: str = "twelve_data",
    volume: int = 1000,
) -> None:
    price = Decimal(close)
    test_session.add(
        MarketDataEOD(
            instrument_id=instrument_id,
            trade_date=day,
            open=price,
            high=price,
            low=price,
            close=price,
            volume=volume,
            source=source,
            source_priority=1 if source == "fmp" else 1000,
            source_fetched_at=fetched or at_close(day),
            asof_ts=fetched or at_close(day),
        )
    )
    await test_session.commit()


async def split(test_session, instrument_id: UUID, ex_date: date, ratio: str, **extra) -> UUID:
    action = CorporateAction(
        instrument_id=instrument_id,
        action_type="split",
        ex_date=ex_date,
        ratio=Decimal(ratio),
        source="fmp",
        asof_ts=at_close(ex_date),
        **extra,
    )
    test_session.add(action)
    await test_session.commit()
    return action.action_id


def bar(
    day: date, close: str, *, volume: int = 1000, symbol: str = "AAA", raw: dict | None = None
) -> dict:
    return {
        "symbol": symbol,
        "source_symbol": symbol,
        "trade_date": day.isoformat(),
        "currency": "USD",
        "open": close,
        "high": close,
        "low": close,
        "close": close,
        "volume": volume,
        **{f"unadjusted_{key}": value for key, value in (raw or {}).items()},
    }


def unadjusted(close: str, volume: int | None = None) -> dict:
    values = {"open": close, "high": close, "low": close, "close": close}
    if volume is not None:
        values["volume"] = volume
    return values


async def ingest(
    test_session,
    configs: dict[str, dict],
    row: dict,
    *,
    dataset: str = FMP,
    fetched: datetime,
    mode: str = "incremental",
    created_by: str | None = None,
):
    source = "fmp" if dataset == FMP else "twelve_data"
    metadata = None
    day = date.fromisoformat(row["trade_date"])
    if created_by is not None:
        request = HistoricalBackfillRequest(
            request_key=f"test:{uuid7()}",
            provider=source,
            dataset_key=dataset,
            market="US",
            start_date=day,
            end_date=day,
            status="running",
            created_by=created_by,
        )
        test_session.add(request)
        await test_session.flush()
        item = HistoricalBackfillItem(request_id=request.request_id, trade_date=day)
        test_session.add(item)
        await test_session.flush()
        metadata = {"delivery": {"work_item_id": f"historical:{item.item_id}"}}
    run = await IngestionService(test_session).create_ingestion_run(
        dataset,
        source=source,
        raw_records=1,
        metadata=metadata,
        schema_id="market_eod",
        schema_version=2 if dataset == FMP else 1,
        batch_data_date=day,
        delivery_mode=mode,
        coverage_start_date=day if mode == "backfill" else None,
        coverage_end_date=day if mode == "backfill" else None,
    )
    await test_session.commit()
    normalizer_class = (
        MarketEODV2ContractNormalizer if dataset == FMP else MarketEODContractNormalizer
    )
    normalizer = normalizer_class(
        test_session,
        {**configs[dataset], "_ingest_source": source, "_ingest_fetched_at": fetched},
    )
    result = await normalizer.process({"batch": {}, "data": [row]}, run.run_id)
    return run.run_id, result


async def issues(test_session, run_id: UUID) -> dict[str, str]:
    return {
        issue.issue_type: issue.severity
        for issue in await test_session.scalars(select(DQIssue).where(DQIssue.run_id == run_id))
    }


async def close_of(test_session, instrument_id: UUID, day: date) -> Decimal | None:
    row = await test_session.get(MarketDataEOD, (instrument_id, day), populate_existing=True)
    return row.close if row is not None else None


# --- pure rules ---------------------------------------------------------------------


def test_effective_splits_take_the_next_trading_day_and_merge_repeated_listings():
    open_days = [MON, TUE, WED, THU, FRI, NEXT_MON, date(2026, 6, 9), date(2026, 6, 10)]
    first, second, third = uuid7(), uuid7(), uuid7()
    splits = merge_splits(
        [
            (first, SPLIT_LISTED, Decimal(2)),  # Saturday: effective Monday
            (second, date(2026, 6, 9), Decimal(2)),  # listed again one session later
            (third, date(2026, 6, 10), Decimal("0.5")),  # another ratio stays apart
            (uuid7(), WED, Decimal(1)),  # one for one is no split
        ],
        open_days,
    )
    assert splits == [
        EffectiveSplit((NEXT_MON, date(2026, 6, 9)), Decimal(2), (first, second)),
        EffectiveSplit((date(2026, 6, 10),), Decimal("0.5"), (third,)),
    ]
    # A repeated listing leaves the day in between ambiguous: both ratios are candidates.
    assert sorted(c.ratio for c in candidates(splits[:1], NEXT_MON, date(2026, 6, 20))) == [1, 2]
    assert [c.ratio for c in candidates(splits[:1], FRI, date(2026, 6, 20))] == [2]
    assert explained(splits, FRI, NEXT_MON)
    assert not explained(splits, MON, FRI)


def test_unadjusted_values_need_their_close():
    MarketEODRowV2.model_validate(bar(FRI, "50", raw=unadjusted("100", 1000)))
    with pytest.raises(ValueError, match="unadjusted_close"):
        MarketEODRowV2.model_validate(bar(FRI, "50", raw={"open": "100"}))


# --- restoration ----------------------------------------------------------------------


async def test_a_bar_with_no_later_split_is_written_as_delivered(test_session, datasets):
    aaa = await instrument(test_session)
    await stored(test_session, aaa, THU, "100")
    run_id, result = await ingest(test_session, datasets, bar(FRI, "101"), fetched=at_close(FRI))
    assert result.success_records == 1 and await issues(test_session, run_id) == {}
    assert await close_of(test_session, aaa, FRI) == Decimal(101)
    assert (await test_session.scalars(select(EODSplitRestoration))).all() == []


async def test_unadjusted_values_contradicting_a_bar_with_no_later_split_are_written_and_noted(
    test_session, datasets
):
    aaa = await instrument(test_session)
    await stored(test_session, aaa, THU, "50")
    run_id, result = await ingest(
        test_session,
        datasets,
        bar(FRI, "101", raw=unadjusted("50.5")),
        fetched=at_close(FRI),
        mode="backfill",
        created_by="operator",
    )
    assert result.success_records == 1
    assert await issues(test_session, run_id) == {SPLIT_UNADJUSTED_MISMATCH: "warning"}
    assert await close_of(test_session, aaa, FRI) == Decimal("50.5")
    restoration = (await test_session.scalars(select(EODSplitRestoration))).one()
    assert restoration.anchor == {"kind": "endpoint", "agrees": False}
    assert restoration.ratio == Decimal("0.5") and restoration.action_ids == []


async def test_a_bar_adjusted_for_a_later_split_takes_fmps_unadjusted_values(
    test_session, datasets
):
    aaa = await instrument(test_session)
    action_id = await split(test_session, aaa, SPLIT_LISTED, "2")
    # FMP's later file halves the price but keeps the volume; the endpoint doubles it.
    # No stored bar is needed: the endpoint's values are written as delivered.
    run_id, result = await ingest(
        test_session,
        datasets,
        bar(FRI, "50", volume=1000, raw=unadjusted("100.5", 2000)),
        fetched=LATER,
        mode="backfill",
        created_by="operator",
    )
    assert result.success_records == 1 and await issues(test_session, run_id) == {}
    row = await test_session.get(MarketDataEOD, (aaa, FRI), populate_existing=True)
    assert (row.close, row.volume, row.source) == (Decimal("100.5"), 2000, "fmp")
    restoration = (await test_session.scalars(select(EODSplitRestoration))).one()
    assert restoration.run_id == run_id and restoration.ratio == 2
    assert restoration.action_ids == [str(action_id)]
    assert restoration.anchor == {"kind": "endpoint", "agrees": True}
    assert restoration.volume_basis == "unadjusted"
    assert restoration.adjusted["close"] == "50"


async def test_the_endpoints_prices_without_its_volume_keep_the_files_volume(
    test_session, datasets
):
    aaa = await instrument(test_session)
    await split(test_session, aaa, SPLIT_LISTED, "2")
    run_id, result = await ingest(
        test_session,
        datasets,
        bar(FRI, "50", volume=1000, raw=unadjusted("100")),
        fetched=LATER,
        mode="backfill",
        created_by="operator",
    )
    assert result.success_records == 1
    row = await test_session.get(MarketDataEOD, (aaa, FRI), populate_existing=True)
    assert (row.close, row.volume) == (Decimal(100), 1000)
    restoration = (await test_session.scalars(select(EODSplitRestoration))).one()
    assert restoration.volume_basis == "bulk"


@pytest.mark.parametrize(
    ("row", "issue_type", "written"),
    [
        # The endpoint did not send the date's bar: the file's (maybe adjusted) value.
        (bar(FRI, "50"), SPLIT_UNVERIFIED, "50"),
        # The endpoint applied the split twice (WFF 2026-12, a split listed twice).
        (bar(FRI, "50", raw=unadjusted("200", 1000)), SPLIT_UNADJUSTED_MISMATCH, "200"),
        # The file was not adjusted yet and the endpoint repeats it (JZ 2026-12).
        (bar(FRI, "100", raw=unadjusted("100", 1000)), SPLIT_UNADJUSTED_MISMATCH, "100"),
    ],
)
async def test_what_does_not_add_up_is_written_as_fmp_sent_it_and_noted(
    test_session, datasets, row, issue_type, written
):
    aaa = await instrument(test_session)
    await split(test_session, aaa, SPLIT_LISTED, "2")
    # Stored after the split (possibly adjusted), so it does not hold the write.
    await stored(test_session, aaa, FRI, "50", fetched=LATER)
    run_id, result = await ingest(
        test_session, datasets, row, fetched=LATER, mode="backfill", created_by="operator"
    )
    assert (result.success_records, result.failed_records) == (1, 0)
    assert await issues(test_session, run_id) == {issue_type: "warning"}
    assert await close_of(test_session, aaa, FRI) == Decimal(written)


@pytest.mark.parametrize(
    ("raw", "noted"),
    [
        (unadjusted("100.5", 2000), False),
        # FMP's value is the true one times the ratio (TDTH 2026-12-21, a split listed
        # twice): the kept bar stays and the difference is noted.
        (unadjusted("50", 500), True),
        # The endpoint sent nothing: the adjusted file is not compared.
        (None, False),
    ],
)
async def test_a_bar_stored_before_the_later_split_is_kept(test_session, datasets, raw, noted):
    aaa = await instrument(test_session)
    await split(test_session, aaa, SPLIT_LISTED, "2")
    await stored(test_session, aaa, FRI, "100", volume=1000, source="fmp")
    run_id, result = await ingest(
        test_session,
        datasets,
        bar(FRI, "50", volume=1000, raw=raw),
        fetched=LATER,
        mode="backfill",
        created_by="operator",
    )
    assert (result.success_records, result.failed_records) == (1, 0)
    assert await issues(test_session, run_id) == (
        {SPLIT_UNADJUSTED_MISMATCH: "warning"} if noted else {}
    )
    row = await test_session.get(MarketDataEOD, (aaa, FRI), populate_existing=True)
    assert (row.close, row.volume, row.source) == (Decimal(100), 1000, "fmp")
    assert (await test_session.scalars(select(EODSplitRestoration))).all() == []
    # The run delivered the member: Source settles it as data (production 12-21 was
    # refused 409 while kept members had no evidence).
    assert await evidence(test_session, run_id) == ["AAA"]


async def evidence(test_session, run_id) -> list[str]:
    return list(
        await test_session.scalars(
            select(DeliveryMemberEvidence.member_key).where(DeliveryMemberEvidence.run_id == run_id)
        )
    )


async def test_a_twelve_data_bar_stored_before_the_later_split_is_replaced(test_session, datasets):
    """Twelve Data's first fetch is often preliminary (volume about a tenth): FMP replaces it."""
    aaa = await instrument(test_session)
    await split(test_session, aaa, SPLIT_LISTED, "2")
    await stored(test_session, aaa, FRI, "100", volume=100)
    run_id, result = await ingest(
        test_session,
        datasets,
        bar(FRI, "50", volume=1000, raw=unadjusted("100.5", 2000)),
        fetched=LATER,
        mode="backfill",
        created_by="operator",
    )
    assert result.success_records == 1 and await issues(test_session, run_id) == {}
    row = await test_session.get(MarketDataEOD, (aaa, FRI), populate_existing=True)
    assert (row.close, row.volume, row.source) == (Decimal("100.5"), 2000, "fmp")
    assert await evidence(test_session, run_id) == ["AAA"]


async def test_a_bar_stored_on_the_split_day_is_replaced(test_session, datasets):
    """ZBAO 2026-12-21, fetched 12-22 when its 12-22 split was already in FMP's file."""
    aaa = await instrument(test_session)
    await split(test_session, aaa, SPLIT_LISTED, "2")  # effective NEXT_MON
    await stored(test_session, aaa, FRI, "50", fetched=at_close(NEXT_MON) - timedelta(hours=12))
    run_id, result = await ingest(
        test_session,
        datasets,
        bar(FRI, "50", raw=unadjusted("100", 1000)),
        fetched=LATER,
        mode="backfill",
        created_by="operator",
    )
    assert result.success_records == 1 and await issues(test_session, run_id) == {}
    assert await close_of(test_session, aaa, FRI) == Decimal(100)


async def test_a_bar_written_from_the_file_after_a_split_is_flagged_by_the_audit(
    test_session, datasets
):
    aaa = await instrument(test_session)
    await split(test_session, aaa, SPLIT_LISTED, "2")
    await ingest(
        test_session, datasets, bar(FRI, "50"), fetched=LATER, mode="backfill", created_by="x"
    )
    applied = await audit_us_equity_splits(test_session, start=MON, end=FRI, apply=True)
    assert applied["findings"] == {"split_unverified": 1}
    # FMP's unadjusted values arriving later settle it.
    await ingest(
        test_session,
        datasets,
        bar(FRI, "50", raw=unadjusted("100", 1000)),
        fetched=LATER + timedelta(days=1),
        mode="backfill",
        created_by="x",
    )
    assert await _open_flags(test_session) == {}
    assert await close_of(test_session, aaa, FRI) == Decimal(100)


@pytest.mark.parametrize(("adjusted", "restored"), [("50", True), ("100", False)])
async def test_a_split_on_the_fetch_day_may_not_be_applied_yet(
    test_session, datasets, adjusted, restored
):
    aaa = await instrument(test_session)
    await split(test_session, aaa, SPLIT_LISTED, "2")  # effective NEXT_MON
    run_id, result = await ingest(
        test_session,
        datasets,
        bar(FRI, adjusted, raw=unadjusted("100", 1000)),
        fetched=at_close(NEXT_MON),
        mode="backfill",
        created_by="operator",
    )
    assert result.success_records == 1 and await issues(test_session, run_id) == {}
    assert await close_of(test_session, aaa, FRI) == Decimal(100)
    # The endpoint repeating a bar not yet adjusted restores nothing.
    restorations = (await test_session.scalars(select(EODSplitRestoration))).all()
    assert [r.ratio for r in restorations] == ([2] if restored else [])


async def _open_flags(test_session) -> dict[tuple[date, str], dict]:
    return {
        (flag.trade_date, flag.reason): flag.evidence
        for flag in await test_session.scalars(
            select(MarketDataEODFlag).where(MarketDataEODFlag.resolved_at.is_(None))
        )
    }


async def test_twelve_data_bars_take_no_restoration(test_session, datasets):
    aaa = await instrument(test_session)
    await split(test_session, aaa, SPLIT_LISTED, "2")
    await stored(test_session, aaa, THU, "100", source="fmp")
    run_id, result = await ingest(
        test_session, datasets, bar(FRI, "100"), dataset=TWELVE, fetched=LATER
    )
    assert result.success_records == 1
    assert await issues(test_session, run_id) == {}
    assert (await test_session.scalars(select(EODSplitRestoration))).all() == []


# --- jumps ----------------------------------------------------------------------------


async def test_a_daily_jump_without_a_split_warns_and_is_written(test_session, datasets):
    aaa = await instrument(test_session)
    await stored(test_session, aaa, THU, "10")
    run_id, result = await ingest(test_session, datasets, bar(FRI, "20"), fetched=at_close(FRI))
    assert result.success_records == 1
    assert await issues(test_session, run_id) == {PRICE_JUMP_WITHOUT_SPLIT: "warning"}
    assert await close_of(test_session, aaa, FRI) == Decimal(20)


async def test_a_jump_under_the_threshold_or_on_a_split_day_is_fine(test_session, datasets):
    aaa = await instrument(test_session)
    bbb = await instrument(test_session, "BBB")
    await stored(test_session, aaa, THU, "10")
    await stored(test_session, bbb, FRI, "100")
    await split(test_session, bbb, SPLIT_LISTED, "2")
    run_id, _ = await ingest(test_session, datasets, bar(FRI, "17.9"), fetched=at_close(FRI))
    assert await issues(test_session, run_id) == {}
    run_id, _ = await ingest(
        test_session, datasets, bar(NEXT_MON, "50", symbol="BBB"), fetched=at_close(NEXT_MON)
    )
    assert await issues(test_session, run_id) == {}


async def test_an_operators_backfill_writes_a_jump_and_notes_it(test_session, datasets):
    aaa = await instrument(test_session)
    await stored(test_session, aaa, THU, "10")
    run_id, result = await ingest(
        test_session,
        datasets,
        bar(FRI, "20"),
        fetched=LATER,
        mode="backfill",
        created_by="operator",
    )
    assert result.success_records == 1
    assert await issues(test_session, run_id) == {PRICE_JUMP_WITHOUT_SPLIT: "warning"}
    assert await close_of(test_session, aaa, FRI) == Decimal(20)


async def test_automatic_historical_work_notes_a_jump_the_same_way(test_session, datasets):
    aaa = await instrument(test_session)
    await stored(test_session, aaa, THU, "10")
    run_id, result = await ingest(
        test_session,
        datasets,
        bar(FRI, "20"),
        dataset=TWELVE,
        fetched=at_close(FRI) + timedelta(hours=12),
        mode="backfill",
        created_by="system:complement-backfill",
    )
    assert result.success_records == 1
    assert await issues(test_session, run_id) == {PRICE_JUMP_WITHOUT_SPLIT: "warning"}


# --- flags, audit, Serve ----------------------------------------------------------------


async def test_audit_flags_unverified_bars_and_jumps_and_a_verified_write_clears_them(
    test_session, datasets
):
    from app.services.serve import list_eod

    aaa = await instrument(test_session)
    await split(test_session, aaa, SPLIT_LISTED, "2")
    await stored(test_session, aaa, WED, "100")
    # Stored after the split: possibly adjusted.
    await stored(test_session, aaa, THU, "50", fetched=LATER)
    # Trusted, and a jump from Wednesday's trusted close with no split between.
    await stored(test_session, aaa, FRI, "300")

    dry = await audit_us_equity_splits(test_session, start=MON, end=FRI)
    assert dry["findings"] == {"price_jump": 1, "split_unverified": 1}
    assert (await test_session.scalars(select(MarketDataEODFlag))).all() == []

    applied = await audit_us_equity_splits(test_session, start=MON, end=FRI, apply=True)
    assert applied["findings"] == dry["findings"]
    flags = {
        (flag.trade_date, flag.reason)
        for flag in await test_session.scalars(select(MarketDataEODFlag))
    }
    assert flags == {(THU, "split_unverified"), (FRI, "price_jump")}
    # Rerunning refreshes, not duplicates.
    await audit_us_equity_splits(test_session, start=MON, end=FRI, apply=True)
    assert len((await test_session.scalars(select(MarketDataEODFlag))).all()) == 2

    page = await list_eod(
        test_session,
        instruments_raw="US:AAA",
        market=None,
        start_date=MON,
        end_date=FRI,
        order="asc",
        cursor=None,
        page_size=10,
    )
    assert {row.trade_date: row.flags for row in page.data} == {
        WED: None,
        THU: ["split_unverified"],
        FRI: ["price_jump"],
    }

    # A verified restoration of Thursday clears its flag.
    run_id, result = await ingest(
        test_session,
        datasets,
        bar(THU, "50", raw=unadjusted("101", 1000)),
        fetched=LATER,
        mode="backfill",
        created_by="operator",
    )
    assert result.success_records == 1, await issues(test_session, run_id)
    open_flags = {
        (flag.trade_date, flag.reason)
        for flag in await test_session.scalars(
            select(MarketDataEODFlag).where(MarketDataEODFlag.resolved_at.is_(None))
        )
    }
    assert open_flags == {(FRI, "price_jump")}
    # Friday's close was corrected meanwhile; the audit resolves the jump it no longer sees.
    row = await test_session.get(MarketDataEOD, (aaa, FRI))
    row.close = Decimal("102")
    await test_session.commit()
    rerun = await audit_us_equity_splits(test_session, start=MON, end=FRI, apply=True)
    assert rerun["findings"] == {} and rerun["resolved"] == 1


async def test_a_dates_unwritten_members_are_counted_by_reason(test_session, datasets):
    """Operators see why a backfill date kept gaps (Dashboard's item table)."""
    from app.services.historical_backfill import list_request_items

    request = HistoricalBackfillRequest(
        request_key=f"test:{uuid7()}",
        provider="fmp",
        dataset_key=FMP,
        market="US",
        start_date=MON,
        end_date=TUE,
        status="running",
        created_by="operator",
    )
    test_session.add(request)
    await test_session.flush()
    members = [
        {"member_key": "AAA", "outcome": "data"},
        {"member_key": "BBB", "outcome": "invalid", "reason": "split_unverified"},
        {"member_key": "CCC", "outcome": "invalid", "reason": "split_unverified"},
        {"member_key": "DDD", "outcome": "invalid", "reason": "price_jump"},
        {"member_key": "EEE", "outcome": "no_data"},
    ]
    test_session.add_all(
        [
            HistoricalBackfillItem(
                request_id=request.request_id,
                trade_date=MON,
                status="partial",
                result_evidence={"version": 2, "members": members},
            ),
            HistoricalBackfillItem(request_id=request.request_id, trade_date=TUE),
        ]
    )
    await test_session.flush()
    listed = await list_request_items(test_session, request.request_id, page=1, page_size=10)
    assert listed is not None
    reasons = {row["trade_date"]: row["member_reasons"] for row in listed[0]}
    assert reasons == {
        MON: {"split_unverified": 2, "price_jump": 1, "no_data": 1},
        TUE: None,
    }


@pytest.mark.parametrize(
    "module",
    ["app.services.split_audit", "app.services.split_checks", "app.services.dq.validators"],
)
def test_the_split_modules_import_on_their_own(module):
    # The audit script imports split_audit first; a cycle through the normalize package
    # failed it on staging (2026-12-24). A fresh interpreter sees the real import order.
    import subprocess
    import sys
    from pathlib import Path

    from tests.script_env import script_env

    backend = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        cwd=backend,
        env={**script_env(), "PYTHONPATH": str(backend), "DEBUG": "true"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
