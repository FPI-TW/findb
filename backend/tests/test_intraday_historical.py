"""A historical intraday date: selected, delivered and completed member by member (#731)."""

import hashlib
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models.canonical import Instrument, IntradayPartition, MarketDataEOD
from app.models.provider_work import ProviderWork, ProviderWorkAttempt
from app.models.registry import (
    DailyDeliveryMember,
    DailyDeliveryPart,
    DailyDeliveryPlan,
    DailyDeliveryPlanSummary,
    HistoricalBackfillItem,
    HistoricalBackfillRequest,
)
from app.services import historical_backfill, provider_metadata
from app.services.delivery_plan_summary import refresh_plan_summary
from app.services.normalize import intraday
from app.services.source_clients import create_source_client
from app.utils import uuid7
from scripts.seed_data import seed_datasets
from tests.intraday_support import ACCOUNT, RAW_BUCKET, Stores, bars, parquet_bytes
from tests.test_canonical_ingest_api import _execute_run
from tests.test_full_market import _universe
from tests.test_member_historical import _publish
from tests.test_provider_work import attest_cutover

DATASET = "tw_equity_bar_1m"
NOW = datetime(2026, 10, 20, 12, tzinfo=timezone.utc)
DAY, EARLIER = date(2026, 10, 15), date(2026, 10, 14)
SHA = "c" * 64
# FinLab's answer without a partition, kept in this dataset's raw scope.
MANIFEST = f"r2://{ACCOUNT}/{RAW_BUCKET}/finlab/{DATASET}/0123456789abcdef/{SHA}.json"


@pytest.fixture
def stores(monkeypatch) -> Stores:
    stores = Stores()
    monkeypatch.setattr(intraday, "raw_reader", lambda: stores.raw)
    monkeypatch.setattr(intraday, "canonical_publisher", lambda: stores.canonical)
    return stores


def test_finlab_intraday_feeds_run_historical_dates_in_their_lane():
    for dataset in ("tw_equity_bar_1m", "tw_etf_bar_1m", "tw_equity_tick", "tw_etf_tick"):
        assert historical_backfill.CAPABILITIES[("finlab", dataset)] == "executable"
        assert provider_metadata.work_lane("finlab", dataset) == "intraday"
        assert historical_backfill.member_selection_feed("finlab", dataset)


async def _setup(db, monkeypatch):
    monkeypatch.setattr(get_settings(), "PROVIDER_WORK_REQUIRED", True)
    monkeypatch.setattr("app.services.provider_work.utc_now", lambda: NOW)
    monkeypatch.setattr("app.services.full_market.utc_now", lambda: NOW)
    monkeypatch.setattr(historical_backfill, "utc_now", lambda: NOW)
    await seed_datasets(db)
    await attest_cutover(db)
    release = await _publish(db, _universe(DATASET, 3, date(2026, 10, 1)), first=True)
    _, key = await create_source_client(
        db,
        name="finlab",
        source_name="finlab",
        allowed_datasets=[DATASET],
        rate_limit_requests=100000,
        rate_limit_window=60,
        commit=False,
    )
    await db.commit()
    return {"X-API-Key": key}, release


async def _plan(
    db, release_id, outcomes: dict[str, str | None], gaps: frozenset[str] = frozenset()
) -> UUID:
    """The date's Full intraday plan; each member keeps the outcome its daily work left.

    A member in ``gaps`` had no provider symbol when the plan froze.
    """
    plan = DailyDeliveryPlan(
        plan_id=uuid7(),
        dataset_key=DATASET,
        provider="finlab",
        trade_date=DAY,
        release_id=release_id,
        execution_profile="full_market",
        activation_cutoff=DAY,
        deadline_at=NOW,
        member_sha256="a" * 64,
        expected_count=len(outcomes),
    )
    db.add(plan)
    await db.flush()
    part = DailyDeliveryPart(
        part_id=uuid7(),
        plan_id=plan.plan_id,
        part_number=1,
        work_item_id="fp1:" + uuid7().hex,
        member_sha256="a" * 64,
        expected_count=len(outcomes),
    )
    db.add(part)
    await db.flush()
    for key, outcome in outcomes.items():
        db.add(
            DailyDeliveryMember(
                member_id=uuid7(),
                plan_id=plan.plan_id,
                part_id=part.part_id,
                member_key=key,
                symbol=key,
                provider_symbol=key,
                mapping_status="gap" if key in gaps else "mapped",
                outcome="blocked" if key in gaps else outcome,
                outcome_reason=(
                    "mapping_gap" if key in gaps else "no_trades" if outcome == "no_data" else None
                ),
            )
        )
    await refresh_plan_summary(db, plan.plan_id)
    await db.commit()
    return plan.plan_id


async def _stored(db, symbol: str, day: date) -> None:
    """A day already in the canonical store, as a daily delivery leaves it."""
    db.add(
        IntradayPartition(
            dataset_key=DATASET,
            symbol=symbol,
            trade_date=day,
            row_count=3,
            source="finlab",
            source_raw_sha256="d" * 64,
            source_rows_sha256="e" * 64,
            source_fetched_at=NOW,
            object_layout="day",
            object_key=f"{DATASET}/{symbol}/{day.isoformat()}.parquet",
            object_etag="etag",
        )
    )
    await db.commit()


async def _summary(db, plan_id: UUID) -> tuple[int, ...]:
    summary = await db.get(DailyDeliveryPlanSummary, plan_id, populate_existing=True)
    return (
        summary.data_count,
        summary.no_data_count,
        summary.missing_count,
        summary.blocked_count,
        summary.unavailable_count,
    )


async def _daily_bars(db, symbol: str, closes: tuple[str, str]) -> None:
    """FinLab's daily bars for the member on the day before and on the date."""
    instrument = Instrument(
        instrument_id=uuid7(), symbol=symbol, market="TW", asset_class="equity", currency="TWD"
    )
    db.add(instrument)
    await db.flush()
    for day, price in zip((EARLIER, DAY), closes, strict=True):
        value = Decimal(price)
        db.add(
            MarketDataEOD(
                instrument_id=instrument.instrument_id,
                trade_date=day,
                open=value,
                high=value,
                low=value,
                close=value,
                volume=0,
                source="finlab",
                asof_ts=NOW,
            )
        )
    await db.commit()


async def _claim(client, headers):
    claimed = await client.post(
        "/api/v1/source/provider-work/claim",
        headers=headers,
        json={
            "protocol": "provider-work-v1",
            # Each lane holds its own lock file on the attested device.
            "host_lock_identity": "local:1:23",
            "recover": True,
            "lane": "intraday",
        },
    )
    assert claimed.status_code == 200, claimed.text
    owner = claimed.json()["work"]
    work_headers = {
        **headers,
        "X-FinDB-Work-Id": owner["work_id"],
        "X-FinDB-Work-Generation": str(owner["generation"]),
        "X-FinDB-Work-Token": owner["token"],
    }
    lease = await client.post("/api/v1/source/historical-backfills/claim", headers=work_headers)
    assert lease.status_code == 200, lease.text
    return owner, work_headers, lease.json()


def _delivery(item: dict, member: dict, stores: Stores, **batch) -> dict:
    rows = parquet_bytes(bars(symbol=member["symbol"], day=DAY))
    digest = hashlib.sha256(rows).hexdigest()
    key = f"finlab/{DATASET}/0123456789abcdef/{digest}.rows.parquet"
    stores.r2.objects[(RAW_BUCKET, key)] = rows
    day = DAY.isoformat()
    return {
        "dataset_key": DATASET,
        "schema_id": "intraday_partition",
        "schema_version": 1,
        "source": "finlab",
        "request_key": f"historical:{item['item_id']}:{member['member_key']}",
        "idempotency_key": f"historical:{item['item_id']}:{member['member_key']}",
        "fetched_at": NOW.isoformat(),
        "delivery": {
            "slot_id": "taiwan_market_window",
            "scheduled_for": NOW.isoformat(),
            "target_data_date": day,
            "work_item_id": "historical:" + item["item_id"],
        },
        "payload": {
            "batch": {
                "data_date": day,
                "delivery_mode": "backfill",
                "coverage_start_date": day,
                "coverage_end_date": day,
                "declared_record_count": 1,
                "source_raw_ref": f"r2://{ACCOUNT}/{RAW_BUCKET}/finlab/original/{digest}.parquet",
                "source_raw_sha256": "d" * 64,
                **batch,
            },
            "data": [
                {
                    "symbol": member["symbol"],
                    "source_symbol": member["provider_symbol"],
                    "trade_date": day,
                    "record_kind": "bar_1m",
                    "row_count": 3,
                    "rows_ref": f"r2://{ACCOUNT}/{RAW_BUCKET}/{key}",
                    "rows_sha256": digest,
                    "rows_bytes": len(rows),
                    "rows_format": "parquet",
                    "price_adjustment": "none",
                    "volume_unit": "lot",
                }
            ],
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("carried", [True, False], ids=["daily_bar_agrees", "daily_bar_traded"])
async def test_an_intraday_date_completes_by_member_evidence(
    client, test_session, test_engine, monkeypatch, stores, carried
):
    headers, release = await _setup(test_session, monkeypatch)
    # The daily work left every member of the date's plan without an outcome.
    plan_id = await _plan(test_session, release.release_id, dict.fromkeys(("0001", "0002", "0003")))
    # 0002 had no partition: its daily bar either carries the earlier close (no board
    # lot traded) or shows a trade, which leaves the member a gap.
    await _daily_bars(test_session, "0002", ("10", "10") if carried else ("10", "11"))
    request, _ = await historical_backfill.create_request(
        test_session,
        provider="finlab",
        dataset_key=DATASET,
        start_date=DAY,
        end_date=DAY,
        request_key="intraday-history",
        created_by="owner",
    )
    request_id = request.request_id
    await test_session.commit()
    lanes = set(
        await test_session.scalars(
            select(ProviderWork.lane).where(ProviderWork.dataset_key == DATASET)
        )
    )
    assert lanes == {"intraday"}

    owner, work_headers, item = await _claim(client, headers)
    members = item["universe_snapshot"]["members"]
    assert [m["member_key"] for m in members] == ["0001", "0002", "0003"]
    manifest = {
        "mode": "canonical",
        "contract": {"schema_id": "intraday_partition", "schema_version": 1},
        "universe_release_id": item["universe_snapshot"]["release_id"],
        "members": [
            {
                "key": m["member_key"],
                "source_symbol": m["provider_symbol"],
                "mapping_status": m["mapping_status"],
            }
            for m in members
        ],
    }
    frozen = await client.post(
        f"/api/v1/source/provider-work/{owner['work_id']}/manifest",
        headers=headers,
        json={"generation": owner["generation"], "token": owner["token"], "manifest": manifest},
    )
    assert frozen.status_code == 200, frozen.text

    # A historical partition is a backfill of the leased date only.
    daily_mode = _delivery(item, members[0], stores, delivery_mode="incremental")
    refused = await client.post(
        "/api/v1/source/ingest",
        headers={**work_headers, "X-FinDB-Work-Member": daily_mode["idempotency_key"]},
        json=daily_mode,
    )
    assert refused.status_code == 409, refused.text
    delivered = _delivery(item, members[0], stores)
    accepted = await client.post(
        "/api/v1/source/ingest",
        headers={**work_headers, "X-FinDB-Work-Member": delivered["idempotency_key"]},
        json=delivered,
    )
    assert accepted.status_code == 202, accepted.text
    await _execute_run(test_session, test_engine, UUID(accepted.json()["run_id"]))

    no_partition = {"ref": MANIFEST, "sha256": SHA}
    evidence = {
        "version": 2,
        "schema_id": "intraday_partition",
        "schema_version": 1,
        "trade_date": DAY.isoformat(),
        "item_id": item["item_id"],
        "request_id": str(request_id),
        "members": [
            {"member_key": "0001", "outcome": "data"},
            {
                "member_key": "0002",
                "outcome": "missing",
                "reason": "no_source_row",
                "raw": no_partition,
            },
            # FinLab said no trades itself; its manifest is the proof.
            {"member_key": "0003", "outcome": "no_data", "raw": no_partition},
        ],
    }
    path = f"/api/v1/source/historical-backfills/{item['item_id']}/complete"
    if not carried:
        # A member without a partition the daily bar does not explain stays a gap.
        wrong = await client.post(
            path,
            headers=work_headers,
            json={
                "status": "completed",
                "lease_token": owner["token"],
                "result_evidence": evidence,
            },
        )
        assert wrong.status_code == 422, wrong.text
    # The Fetcher cannot tell which member without a partition the daily bar explains,
    # so it reports partial; Source settles the date completed when all are explained.
    complete = await client.post(
        path,
        headers=work_headers,
        json={"status": "partial", "lease_token": owner["token"], "result_evidence": evidence},
    )
    assert complete.status_code == 200, complete.text

    status = "completed" if carried else "partial"
    loaded = await test_session.get(HistoricalBackfillRequest, request_id, populate_existing=True)
    assert loaded.status == status
    stored = await test_session.get(
        HistoricalBackfillItem, UUID(item["item_id"]), populate_existing=True
    )
    assert stored.status == status
    attempt = await test_session.scalar(
        select(ProviderWorkAttempt).where(
            ProviderWorkAttempt.work_id == UUID(owner["work_id"]),
            ProviderWorkAttempt.state == "settled",
        )
    )
    assert attempt.proof.get("no_trade", []) == (["0002"] if carried else [])
    # The Fetcher's own report is kept as it was; Source's finding is the proof above.
    assert [row["outcome"] for row in attempt.proof["eod"]["members"]] == [
        "data",
        "missing",
        "no_data",
    ]
    # The backfill repairs the date's plan: the write is data, FinLab's no-trade answer
    # and the daily bar's corroboration are no-data, an unexplained one stays missing.
    # Completion refreshes the stored counts; a full rebuild agrees.
    expected = (1, 2, 0, 0, 0) if carried else (1, 1, 1, 0, 0)
    assert await _summary(test_session, plan_id) == expected
    await refresh_plan_summary(test_session, plan_id)
    assert await _summary(test_session, plan_id) == expected
    # The plan's own members keep the outcomes their daily work recorded.
    assert set(
        await test_session.scalars(
            select(DailyDeliveryMember.outcome).where(DailyDeliveryMember.plan_id == plan_id)
        )
    ) == {None}


async def _request(db, request_key: str, start: date, **options):
    request, _ = await historical_backfill.create_request(
        db,
        provider="finlab",
        dataset_key=DATASET,
        start_date=start,
        end_date=DAY,
        request_key=request_key,
        created_by="owner",
        **options,
    )
    await db.commit()
    return request


def _selected(request) -> dict[str, list[str]]:
    return {day: binding["selected"] for day, binding in request.universe_snapshot["dates"].items()}


@pytest.mark.asyncio
async def test_an_intraday_date_fetches_only_its_gaps(client, test_session, monkeypatch, stores):
    headers, release = await _setup(test_session, monkeypatch)
    # A later list names 0004, which the date's own list missed (a late listing,
    # as 7869 on 2026-11-26): it is a gap too, and counts like any member.
    later = _universe(DATASET, 4, date(2026, 10, 16))
    await _publish(test_session, later, first=False)
    # On the date 0001 is stored and the daily work found 0003 untraded; the day
    # before has every member stored.
    await _plan(test_session, release.release_id, {"0001": None, "0002": None, "0003": "no_data"})
    await _stored(test_session, "0001", DAY)
    for symbol in ("0001", "0002", "0003", "0004"):
        await _stored(test_session, symbol, EARLIER)

    preview = await historical_backfill.preview_member_counts(
        test_session, provider="finlab", dataset_key=DATASET, days=[EARLIER, DAY]
    )
    assert preview == {EARLIER: 0, DAY: 2}
    request = await _request(test_session, "intraday-gaps", EARLIER)
    assert request.universe_snapshot["selection"] == {"mode": "gaps"}
    assert _selected(request) == {EARLIER.isoformat(): [], DAY.isoformat(): ["0002", "0004"]}
    statuses = {
        item.trade_date: item.status
        for item in await test_session.scalars(
            select(HistoricalBackfillItem).where(
                HistoricalBackfillItem.request_id == request.request_id
            )
        )
    }
    # A date with nothing to fetch ends at creation, without provider work.
    assert statuses == {EARLIER: "skipped_no_members", DAY: "pending"}
    works = set(
        await test_session.scalars(
            select(ProviderWork.trade_date).where(ProviderWork.dataset_key == DATASET)
        )
    )
    assert works == {DAY}

    _, _, item = await _claim(client, headers)
    snapshot = item["universe_snapshot"]
    assert [m["member_key"] for m in snapshot["members"]] == ["0002", "0004"]
    assert snapshot["supplementary"] == []


@pytest.mark.asyncio
async def test_an_intraday_request_may_choose_its_symbols(test_session, monkeypatch, stores):
    _, release = await _setup(test_session, monkeypatch)
    await _plan(test_session, release.release_id, {"0001": None, "0002": None, "0003": "no_data"})
    await _stored(test_session, "0001", DAY)

    # Chosen symbols are fetched whether or not the date has them: a member the
    # daily work found untraded may have been published later.
    preview = await historical_backfill.preview_member_counts(
        test_session, provider="finlab", dataset_key=DATASET, days=[DAY], symbols=["0001", "0003"]
    )
    assert preview == {DAY: 2}
    request = await _request(test_session, "intraday-chosen", DAY, symbols=["0003", "0001"])
    assert request.universe_snapshot["selection"] == {
        "mode": "symbols",
        "symbols": ["0001", "0003"],
    }
    assert _selected(request) == {DAY.isoformat(): ["0001", "0003"]}
    # The same key is the same request only with the same symbols.
    same, duplicate = await historical_backfill.create_request(
        test_session,
        provider="finlab",
        dataset_key=DATASET,
        start_date=DAY,
        end_date=DAY,
        request_key="intraday-chosen",
        created_by="owner",
        symbols=["0001", "0003"],
    )
    assert duplicate and same.request_id == request.request_id
    with pytest.raises(historical_backfill.HistoricalBackfillConflictError):
        await historical_backfill.create_request(
            test_session,
            provider="finlab",
            dataset_key=DATASET,
            start_date=DAY,
            end_date=DAY,
            request_key="intraday-chosen",
            created_by="owner",
            symbols=["0001"],
        )
    with pytest.raises(historical_backfill.HistoricalBackfillError, match="9999"):
        await _request(test_session, "intraday-unknown", DAY, symbols=["0001", "9999"])
    await test_session.rollback()
    # A one-member feed has nothing for a symbol list to choose.
    with pytest.raises(historical_backfill.HistoricalBackfillError, match="select members"):
        await historical_backfill.create_request(
            test_session,
            provider="twse",
            dataset_key="tw_twse_index_eod",
            start_date=DAY,
            end_date=DAY,
            request_key="index-chosen",
            created_by="owner",
            symbols=["^TWII"],
        )
    _, reason, _ = await historical_backfill.preview_request(
        test_session,
        provider="twse",
        dataset_key="tw_twse_index_eod",
        start_date=DAY,
        end_date=DAY,
        symbols=["^TWII"],
    )
    assert reason == "symbols_unsupported"
    # An intraday day never changes once published, so it is never refetched whole.
    with pytest.raises(historical_backfill.HistoricalBackfillError, match="intraday"):
        await _request(test_session, "intraday-all", DAY, member_scope="all")


@pytest.mark.asyncio
async def test_a_backfilled_mapping_gap_counts_as_data(
    client, test_session, test_engine, monkeypatch, stores
):
    headers, release = await _setup(test_session, monkeypatch)
    # The date's plan froze 0001 as a mapping gap: a late listing the list named only
    # afterwards, as 7869 on 2026-11-26. The other members are stored.
    plan_id = await _plan(
        test_session,
        release.release_id,
        dict.fromkeys(("0001", "0002", "0003")),
        frozenset({"0001"}),
    )
    for symbol in ("0002", "0003"):
        await _stored(test_session, symbol, DAY)
    before = await _summary(test_session, plan_id)
    assert before[4] == 1
    request = await _request(test_session, "intraday-late-listing", DAY)
    assert _selected(request) == {DAY.isoformat(): ["0001"]}
    request_id = request.request_id

    owner, work_headers, item = await _claim(client, headers)
    [member] = item["universe_snapshot"]["members"]
    assert (member["member_key"], member["mapping_status"]) == ("0001", "mapped")
    manifest = {
        "mode": "canonical",
        "contract": {"schema_id": "intraday_partition", "schema_version": 1},
        "universe_release_id": item["universe_snapshot"]["release_id"],
        "members": [
            {
                "key": member["member_key"],
                "source_symbol": member["provider_symbol"],
                "mapping_status": member["mapping_status"],
            }
        ],
    }
    frozen = await client.post(
        f"/api/v1/source/provider-work/{owner['work_id']}/manifest",
        headers=headers,
        json={"generation": owner["generation"], "token": owner["token"], "manifest": manifest},
    )
    assert frozen.status_code == 200, frozen.text
    delivered = _delivery(item, member, stores)
    accepted = await client.post(
        "/api/v1/source/ingest",
        headers={**work_headers, "X-FinDB-Work-Member": delivered["idempotency_key"]},
        json=delivered,
    )
    assert accepted.status_code == 202, accepted.text
    await _execute_run(test_session, test_engine, UUID(accepted.json()["run_id"]))
    complete = await client.post(
        f"/api/v1/source/historical-backfills/{item['item_id']}/complete",
        headers=work_headers,
        json={
            "status": "completed",
            "lease_token": owner["token"],
            "result_evidence": {
                "version": 2,
                "schema_id": "intraday_partition",
                "schema_version": 1,
                "trade_date": DAY.isoformat(),
                "item_id": item["item_id"],
                "request_id": str(request_id),
                "members": [{"member_key": "0001", "outcome": "data"}],
            },
        },
    )
    assert complete.status_code == 200, complete.text

    # The write counts as data, no longer unavailable; a full rebuild agrees.
    after = (before[0] + 1, *before[1:4], 0)
    assert await _summary(test_session, plan_id) == after
    await refresh_plan_summary(test_session, plan_id)
    assert await _summary(test_session, plan_id) == after
    # The plan's member keeps the outcome its daily work recorded.
    gap = await test_session.scalar(
        select(DailyDeliveryMember).where(
            DailyDeliveryMember.plan_id == plan_id, DailyDeliveryMember.member_key == "0001"
        )
    )
    await test_session.refresh(gap)
    assert (gap.mapping_status, gap.outcome, gap.outcome_reason) == (
        "gap",
        "blocked",
        "mapping_gap",
    )
