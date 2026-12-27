"""US equity split checks: restoration, the jump check, flags, audit and Serve (#606)."""

from __future__ import annotations

import math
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
    SPLIT_VOLUME_UNVERIFIED,
    VOLUME_PREVIOUS_DAY,
    VOLUME_SAME_DAY,
    VOLUME_SHARE_PREVIOUS_DAY,
    VOLUME_SHARE_SAME_DAY,
    Candidate,
    EffectiveSplit,
    candidates,
    decide_volume,
    explained,
    merge_splits,
    tolerance,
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


SAME_DAY = math.log(VOLUME_SAME_DAY), VOLUME_SHARE_SAME_DAY
PREVIOUS_DAY = math.log(VOLUME_PREVIOUS_DAY), VOLUME_SHARE_PREVIOUS_DAY


@pytest.mark.parametrize(
    ("bulk", "raw", "reference", "rule", "decided"),
    [
        (1000, 1000, None, SAME_DAY, (1000, "agree")),
        # The file kept the volume and the endpoint divided it by a 1-for-50 ratio (AZI).
        (1000, 50000, 1010, SAME_DAY, (1000, "bulk")),
        # The file divided it by a 1-for-10 ratio and the endpoint kept it (BGL): the
        # same relation between the two, so only the anchor tells them apart.
        (100, 1000, 980, SAME_DAY, (1000, "unadjusted")),
        (1000, 50000, None, SAME_DAY, None),
        # A same-day anchor near neither (a preliminary volume).
        (1000, 2000, 300, SAME_DAY, None),
        # The previous day's volume may be further off, but must sit clearly nearer one.
        (1000, 50000, 2500, PREVIOUS_DAY, (1000, "bulk")),
        (1000, 2000, 5000, PREVIOUS_DAY, None),
        # ZNB 2026-12-17 (1-for-8): the volume fell 3.16x from the anchor's day, which
        # sat between the file's 4.67M and the endpoint's 37.4M; the endpoint is wrong.
        (4672044, 37376352, 14763562, PREVIOUS_DAY, None),
        # The same day's anchor that near the endpoint would decide it.
        (4672044, 37376352, 30000000, SAME_DAY, (37376352, "unadjusted")),
        # Previous-day cases of the 2026-12-08..17 staging backfill that stay decided
        # (AZI, COOT 2026-12-17).
        (34231, 1711550, 3249900, PREVIOUS_DAY, (1711550, "unadjusted")),
        (1155632, 92450560, 107911600, PREVIOUS_DAY, (92450560, "unadjusted")),
        (None, 1000, 1000, SAME_DAY, None),
        (None, None, 1000, SAME_DAY, (None, "none")),
    ],
)
def test_the_volume_of_a_restored_bar(bulk, raw, reference, rule, decided):
    assert decide_volume(bulk, raw, reference, *rule) == decided


def test_a_candidate_must_be_nearer_the_anchor_than_any_other_reading():
    one, small, reverse = (Candidate(Decimal(r), ()) for r in ("1", "1.25", "0.02"))
    # Half the distance to the other candidate, and to the bar itself (ratio 1).
    assert tolerance(math.log(1.8), one, [one, small]) == pytest.approx(math.log(1.25) / 2)
    assert tolerance(math.log(1.8), small, [small]) == pytest.approx(math.log(1.25) / 2)
    assert tolerance(math.log(1.8), reverse, [reverse]) == pytest.approx(math.log(1.8))
    assert tolerance(math.log(1.05), one, [one]) == pytest.approx(math.log(1.05))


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


async def test_unadjusted_values_contradicting_a_bar_with_no_later_split_only_warn(
    test_session, datasets
):
    aaa = await instrument(test_session)
    await stored(test_session, aaa, THU, "100")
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
    assert await close_of(test_session, aaa, FRI) == Decimal(101)


async def test_a_bar_adjusted_for_a_later_split_is_restored_against_the_same_day(
    test_session, datasets
):
    aaa = await instrument(test_session)
    action_id = await split(test_session, aaa, SPLIT_LISTED, "2")
    # Stored on the trade date, before the split: the anchor.
    await stored(test_session, aaa, FRI, "100", volume=1000)
    # FMP's later file halves the price but keeps the volume; the endpoint doubles it.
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
    assert (row.close, row.volume, row.source) == (Decimal("100.5"), 1000, "fmp")
    restoration = (await test_session.scalars(select(EODSplitRestoration))).one()
    assert restoration.run_id == run_id and restoration.ratio == 2
    assert restoration.action_ids == [str(action_id)]
    assert restoration.anchor["kind"] == "same_day"
    assert restoration.volume_basis == "bulk"
    assert restoration.adjusted["close"] == "50"


async def test_a_restored_bar_anchors_the_next_day(test_session, datasets):
    aaa = await instrument(test_session)
    await split(test_session, aaa, SPLIT_LISTED, "2")
    await stored(test_session, aaa, WED, "100")
    for day, adjusted, raw in ((THU, "51", "102"), (FRI, "52", "104")):
        # No stored bar of the day: the previous trading day, written restored, anchors.
        run_id, result = await ingest(
            test_session,
            datasets,
            bar(day, adjusted, raw=unadjusted(raw, 1000)),
            fetched=LATER,
            mode="backfill",
            created_by="operator",
        )
        assert result.success_records == 1, await issues(test_session, run_id)
        assert await close_of(test_session, aaa, day) == Decimal(raw)
    anchors = [r.anchor["kind"] for r in await test_session.scalars(select(EODSplitRestoration))]
    assert anchors == ["previous_day", "previous_day"]


@pytest.mark.parametrize(
    ("row", "message"),
    [
        (bar(FRI, "50"), "no unadjusted values"),
        # The endpoint applied the split twice.
        (bar(FRI, "50", raw=unadjusted("200", 1000)), "agree with neither"),
        # The adjusted bar was not adjusted after all, and the endpoint agrees with it.
        (bar(FRI, "100", raw=unadjusted("100", 1000)), "agree with neither"),
    ],
)
async def test_an_unverifiable_bar_is_not_written(test_session, datasets, row, message):
    aaa = await instrument(test_session)
    await split(test_session, aaa, SPLIT_LISTED, "2")
    await stored(test_session, aaa, FRI, "100")
    run_id, result = await ingest(
        test_session, datasets, row, fetched=LATER, mode="backfill", created_by="system:x"
    )
    assert (result.success_records, result.failed_records) == (0, 1)
    issue = (await test_session.scalars(select(DQIssue).where(DQIssue.run_id == run_id))).one()
    assert (issue.issue_type, issue.severity) == (SPLIT_UNVERIFIED, "error")
    assert message in issue.description
    assert issue.raw_data["symbol"] == "AAA"
    # The stored bar stays.
    assert await close_of(test_session, aaa, FRI) == Decimal(100)
    # The Fetcher reads the error type from the run's status to settle the member.
    from app.api.v1.source import get_run_status

    status = await get_run_status(run_id, _api_key="test", db=test_session)
    assert status.dq_error_types == [SPLIT_UNVERIFIED]


@pytest.mark.parametrize(("adjusted", "ratio"), [("50", 2), ("100", 1)])
async def test_a_split_on_the_fetch_day_may_not_be_applied_yet(
    test_session, datasets, adjusted, ratio
):
    aaa = await instrument(test_session)
    await split(test_session, aaa, SPLIT_LISTED, "2")  # effective NEXT_MON
    await stored(test_session, aaa, FRI, "100")
    run_id, result = await ingest(
        test_session,
        datasets,
        bar(FRI, adjusted, raw=unadjusted("100", 1000)),
        fetched=at_close(NEXT_MON),
        mode="backfill",
        created_by="operator",
    )
    assert result.success_records == 1, await issues(test_session, run_id)
    assert await close_of(test_session, aaa, FRI) == Decimal(100)
    restoration = (await test_session.scalars(select(EODSplitRestoration))).one()
    assert restoration.ratio == ratio


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        # The endpoint repeats the file's adjusted values: they agree only at ratio 1.
        (unadjusted("50", 1000), "do not single out one split ratio"),
        # The endpoint applied the split twice.
        (unadjusted("200", 1000), "do not single out one split ratio"),
    ],
)
async def test_a_bar_with_no_trusted_anchor_needs_both_readings_to_agree(
    test_session, datasets, raw, message
):
    aaa = await instrument(test_session)
    await split(test_session, aaa, SPLIT_LISTED, "2")
    # The previous day was itself stored after the split, so it may be adjusted.
    await stored(test_session, aaa, THU, "50", fetched=LATER)
    run_id, result = await ingest(
        test_session,
        datasets,
        bar(FRI, "50", raw=raw),
        fetched=LATER,
        mode="backfill",
        created_by="operator",
    )
    assert result.failed_records == 1
    issue = (await test_session.scalars(select(DQIssue).where(DQIssue.run_id == run_id))).one()
    assert (issue.issue_type, issue.severity) == (SPLIT_UNVERIFIED, "error")
    assert message in issue.description


async def _open_flags(test_session) -> dict[tuple[date, str], dict]:
    return {
        (flag.trade_date, flag.reason): flag.evidence
        for flag in await test_session.scalars(
            select(MarketDataEODFlag).where(MarketDataEODFlag.resolved_at.is_(None))
        )
    }


async def test_with_no_anchor_both_readings_restore_the_prices(test_session, datasets):
    """Production 2026-12-26: 05-12 is not stored and the stored bars before each split
    were fetched after it, so no bar anchors them (#606)."""
    aaa = await instrument(test_session)
    action_id = await split(test_session, aaa, SPLIT_LISTED, "2")
    await stored(test_session, aaa, THU, "50", fetched=LATER)
    run_id, result = await ingest(
        test_session,
        datasets,
        bar(FRI, "50", volume=1000, raw=unadjusted("100.5", 1000)),
        fetched=LATER,
        mode="backfill",
        created_by="operator",
    )
    assert result.success_records == 1 and await issues(test_session, run_id) == {}
    row = await test_session.get(MarketDataEOD, (aaa, FRI), populate_existing=True)
    assert (row.close, row.volume, row.source) == (Decimal("100.5"), 1000, "fmp")
    restoration = (await test_session.scalars(select(EODSplitRestoration))).one()
    assert (restoration.ratio, restoration.action_ids) == (2, [str(action_id)])
    assert restoration.anchor == {"kind": "none"} and restoration.volume_basis == "agree"
    assert await _open_flags(test_session) == {}


async def test_with_no_anchor_a_stored_day_on_the_trade_basis_decides_the_volume(
    test_session, datasets
):
    aaa = await instrument(test_session)
    await split(test_session, aaa, SPLIT_LISTED, "2")
    # Fetched after the split, so not an anchor, but its prices are on the trade basis:
    # an independent reading of the volume.
    await stored(test_session, aaa, FRI, "99", fetched=LATER, volume=1010)
    run_id, result = await ingest(
        test_session,
        datasets,
        bar(FRI, "50", volume=1000, raw=unadjusted("100", 2000)),
        fetched=LATER,
        mode="backfill",
        created_by="operator",
    )
    assert result.success_records == 1 and await issues(test_session, run_id) == {}
    row = await test_session.get(MarketDataEOD, (aaa, FRI), populate_existing=True)
    assert (row.close, row.volume) == (Decimal(100), 1000)
    restoration = (await test_session.scalars(select(EODSplitRestoration))).one()
    assert restoration.volume_basis == "bulk"
    assert restoration.anchor["kind"] == "none"
    assert restoration.anchor["volume_reference"]["kind"] == "same_day_untrusted"


async def test_with_no_anchor_an_undecided_volume_is_the_endpoints_and_marked(
    test_session, datasets
):
    aaa = await instrument(test_session)
    await split(test_session, aaa, SPLIT_LISTED, "2")
    # Stored after the split and adjusted: neither an anchor nor a volume reference.
    await stored(test_session, aaa, FRI, "50", fetched=LATER, volume=1000)
    applied = await audit_us_equity_splits(test_session, start=MON, end=FRI, apply=True)
    assert applied["findings"] == {"split_unverified": 1}
    run_id, result = await ingest(
        test_session,
        datasets,
        bar(FRI, "50", volume=1000, raw=unadjusted("100", 2000)),
        fetched=LATER,
        mode="backfill",
        created_by="operator",
    )
    assert result.success_records == 1
    assert await issues(test_session, run_id) == {SPLIT_VOLUME_UNVERIFIED: "warning"}
    row = await test_session.get(MarketDataEOD, (aaa, FRI), populate_existing=True)
    assert (row.close, row.volume) == (Decimal(100), 2000)
    restoration = (await test_session.scalars(select(EODSplitRestoration))).one()
    assert restoration.volume_basis == "unadjusted"
    assert restoration.anchor == {"kind": "none", "volume_unverified": True}
    # The prices are verified, the volume is not: the flag stays, with the readings.
    flags = await _open_flags(test_session)
    assert list(flags) == [(FRI, "split_unverified")]
    evidence = flags[(FRI, "split_unverified")]
    assert evidence["volume_unverified"] is True
    assert (evidence["file_volume"], evidence["written_volume"]) == (1000, 2000)
    # The audit keeps it open, and a later write it verifies clears it.
    rerun = await audit_us_equity_splits(test_session, start=MON, end=FRI, apply=True)
    assert rerun["findings"] == {"split_unverified": 1} and rerun["resolved"] == 0
    assert (await _open_flags(test_session))[(FRI, "split_unverified")]["volume_unverified"]
    await stored(test_session, aaa, THU, "100")
    run_id, result = await ingest(
        test_session,
        datasets,
        bar(FRI, "50", volume=1000, raw=unadjusted("100", 1000)),
        fetched=LATER,
        mode="backfill",
        created_by="operator",
    )
    assert result.success_records == 1, await issues(test_session, run_id)
    assert await _open_flags(test_session) == {}
    final = await audit_us_equity_splits(test_session, start=MON, end=FRI, apply=True)
    assert final["findings"] == {}


async def test_an_unverified_volume_does_not_verify_the_next_days(test_session, datasets):
    aaa = await instrument(test_session)
    await split(test_session, aaa, SPLIT_LISTED, "2")
    for day, adjusted, raw, volumes in (
        # Nothing stored: no anchor, and the readings' volumes differ.
        (THU, "50", "100", (1000, 2000)),
        # Thursday's restored prices anchor Friday; its volume can only pass the mark on.
        (FRI, "51", "102", (900, 1800)),
    ):
        run_id, result = await ingest(
            test_session,
            datasets,
            bar(day, adjusted, volume=volumes[0], raw=unadjusted(raw, volumes[1])),
            fetched=LATER,
            mode="backfill",
            created_by="operator",
        )
        assert result.success_records == 1
        assert await issues(test_session, run_id) == {SPLIT_VOLUME_UNVERIFIED: "warning"}
    anchors = [
        (r.trade_date, r.anchor["kind"], r.anchor["volume_unverified"])
        for r in await test_session.scalars(
            select(EODSplitRestoration).order_by(EODSplitRestoration.trade_date)
        )
    ]
    assert anchors == [(THU, "none", True), (FRI, "previous_day", True)]
    assert await close_of(test_session, aaa, FRI) == Decimal(102)
    assert set(await _open_flags(test_session)) == {
        (THU, "split_unverified"),
        (FRI, "split_unverified"),
    }


async def test_an_undecidable_volume_against_the_same_day_is_the_endpoints_and_marked(
    test_session, datasets
):
    aaa = await instrument(test_session)
    await split(test_session, aaa, SPLIT_LISTED, "2")
    await stored(test_session, aaa, FRI, "100", volume=1000)
    run_id, result = await ingest(
        test_session,
        datasets,
        # The stored day's volume is near neither value.
        bar(FRI, "50", volume=5000, raw=unadjusted("100", 10000)),
        fetched=LATER,
        mode="backfill",
        created_by="operator",
    )
    assert result.success_records == 1
    assert await issues(test_session, run_id) == {SPLIT_VOLUME_UNVERIFIED: "warning"}
    row = await test_session.get(MarketDataEOD, (aaa, FRI), populate_existing=True)
    assert (row.close, row.volume) == (Decimal(100), 10000)
    restoration = (await test_session.scalars(select(EODSplitRestoration))).one()
    assert (restoration.anchor["kind"], restoration.anchor["volume_unverified"]) == (
        "same_day",
        True,
    )
    assert restoration.volume_basis == "unadjusted"
    assert list(await _open_flags(test_session)) == [(FRI, "split_unverified")]


async def test_a_previous_day_that_cannot_decide_the_volume_leaves_it_to_the_stored_day(
    test_session, datasets
):
    """Production 2026-12-27: a day's volume often differs from the day before's by more
    than the previous-day rule allows (35 bars on 10-05, #606)."""
    aaa = await instrument(test_session)
    await split(test_session, aaa, SPLIT_LISTED, "2")
    # Thursday is a trusted anchor, but its volume is midway between the two readings.
    await stored(test_session, aaa, THU, "100", volume=1414)
    # Friday was stored after the split, on the trade basis: it decides the volume.
    await stored(test_session, aaa, FRI, "99", fetched=LATER, volume=2010)
    run_id, result = await ingest(
        test_session,
        datasets,
        bar(FRI, "50", volume=1000, raw=unadjusted("100", 2000)),
        fetched=LATER,
        mode="backfill",
        created_by="operator",
    )
    assert result.success_records == 1 and await issues(test_session, run_id) == {}
    row = await test_session.get(MarketDataEOD, (aaa, FRI), populate_existing=True)
    assert (row.close, row.volume) == (Decimal(100), 2000)
    restoration = (await test_session.scalars(select(EODSplitRestoration))).one()
    assert restoration.anchor["kind"] == "previous_day"
    assert restoration.anchor["volume_reference"]["kind"] == "same_day_untrusted"
    assert "volume_unverified" not in restoration.anchor
    assert restoration.volume_basis == "unadjusted"
    assert await _open_flags(test_session) == {}


async def test_a_previous_day_that_cannot_decide_the_volume_alone_marks_it(test_session, datasets):
    aaa = await instrument(test_session)
    await split(test_session, aaa, SPLIT_LISTED, "2")
    await stored(test_session, aaa, THU, "100", volume=1414)
    run_id, result = await ingest(
        test_session,
        datasets,
        bar(FRI, "50", volume=1000, raw=unadjusted("100", 2000)),
        fetched=LATER,
        mode="backfill",
        created_by="operator",
    )
    assert result.success_records == 1
    assert await issues(test_session, run_id) == {SPLIT_VOLUME_UNVERIFIED: "warning"}
    assert await close_of(test_session, aaa, FRI) == Decimal(100)
    restoration = (await test_session.scalars(select(EODSplitRestoration))).one()
    assert restoration.anchor["kind"] == "previous_day"
    assert restoration.anchor["volume_unverified"] is True
    assert (
        restoration.volume_basis,
        (await test_session.get(MarketDataEOD, (aaa, FRI))).volume,
    ) == (
        "unadjusted",
        2000,
    )
    assert list(await _open_flags(test_session)) == [(FRI, "split_unverified")]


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


async def test_an_operators_backfill_blocks_a_jump_unless_the_stored_day_agrees(
    test_session, datasets
):
    aaa = await instrument(test_session)
    bbb = await instrument(test_session, "BBB")
    for instrument_id in (aaa, bbb):
        await stored(test_session, instrument_id, THU, "10")
    await stored(test_session, bbb, FRI, "20.2")
    run_id, result = await ingest(
        test_session,
        datasets,
        bar(FRI, "20"),
        fetched=LATER,
        mode="backfill",
        created_by="operator",
    )
    assert result.failed_records == 1
    assert await issues(test_session, run_id) == {PRICE_JUMP_WITHOUT_SPLIT: "error"}
    assert await close_of(test_session, aaa, FRI) is None
    # Another source already saw the same jump that day.
    run_id, result = await ingest(
        test_session,
        datasets,
        bar(FRI, "20", symbol="BBB"),
        fetched=LATER,
        mode="backfill",
        created_by="operator",
    )
    assert result.success_records == 1
    assert await issues(test_session, run_id) == {PRICE_JUMP_WITHOUT_SPLIT: "warning"}


async def test_automatic_historical_work_keeps_the_daily_rule(test_session, datasets):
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
