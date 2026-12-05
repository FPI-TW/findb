"""A month backfill of an intraday feed: one item per month, one delivery per symbol-month (#731)."""

import hashlib
import json
from datetime import date
from uuid import UUID

import pytest
from sqlalchemy import select

from app.models.canonical import IntradayPartition
from app.models.provider_work import ProviderWork, ProviderWorkAttempt
from app.models.registry import (
    DailyDeliveryPlan,
    DatasetRegistry,
    HistoricalBackfillItem,
    HistoricalBackfillRequest,
)
from app.services import historical_backfill
from app.services.normalize import intraday
from app.services.provider_work import acquisition_open
from app.utils import uuid7
from tests.intraday_support import ACCOUNT, RAW_BUCKET, Stores, bars, parquet_bytes
from tests.test_canonical_ingest_api import _execute_run
from tests.test_intraday_historical import (
    DATASET,
    MANIFEST,
    NOW,
    SHA,
    _claim,
    _delivery,
    _setup,
    _stored,
)

SEPTEMBER = (date(2026, 9, 1), date(2026, 9, 30))


@pytest.fixture
def stores(monkeypatch) -> Stores:
    stores = Stores()
    monkeypatch.setattr(intraday, "raw_reader", lambda: stores.raw)
    monkeypatch.setattr(intraday, "canonical_publisher", lambda: stores.canonical)
    return stores


MONTH_KEY = f"intraday/v1/{DATASET}/symbol=0001/year=2026/month=09/part.parquet"


async def _accept_months(db) -> None:
    """The dataset takes month deliveries, as the catalog will declare (#731)."""
    dataset = await db.get(DatasetRegistry, DATASET)
    dataset.config = {**dataset.config, "accepted_schema_versions": [1, 2]}
    await db.commit()


async def _daily_plan(db, release_id, day: date) -> None:
    db.add(
        DailyDeliveryPlan(
            plan_id=uuid7(),
            dataset_key=DATASET,
            provider="finlab",
            trade_date=day,
            release_id=release_id,
            execution_profile="full_market",
            activation_cutoff=day,
            deadline_at=NOW,
            member_sha256="a" * 64,
            expected_count=3,
        )
    )
    await db.commit()


async def _month_request(db, request_key: str, start: date, end: date, **options):
    request, _ = await historical_backfill.create_request(
        db,
        provider="finlab",
        dataset_key=DATASET,
        start_date=start,
        end_date=end,
        request_key=request_key,
        created_by="owner",
        granularity="month",
        **options,
    )
    await db.commit()
    return request


def _weekdays(start: date, end: date) -> list[str]:
    days = [date.fromordinal(value) for value in range(start.toordinal(), end.toordinal() + 1)]
    return [day.isoformat() for day in days if day.weekday() < 5]


def _month_delivery(item: dict, member: dict, store: Stores, days: list[date]) -> dict:
    described = []
    for day in days:
        rows = parquet_bytes(bars(symbol=member["symbol"], day=day))
        digest = hashlib.sha256(rows).hexdigest()
        key = f"finlab/{DATASET}/0123456789abcdef/{digest}.rows.parquet"
        store.r2.objects[(RAW_BUCKET, key)] = rows
        described.append(
            {
                "trade_date": day.isoformat(),
                "row_count": 3,
                "rows_ref": f"r2://{ACCOUNT}/{RAW_BUCKET}/{key}",
                "rows_sha256": digest,
                "rows_bytes": len(rows),
                "source_raw_ref": f"r2://{ACCOUNT}/{RAW_BUCKET}/finlab/original/{digest}.parquet",
                "source_raw_sha256": "d" * 64,
            }
        )
    first, last = SEPTEMBER
    key = f"historical:{item['item_id']}:{member['member_key']}"
    return {
        "dataset_key": DATASET,
        "schema_id": "intraday_partition",
        "schema_version": 2,
        "source": "finlab",
        "request_key": key,
        "idempotency_key": key,
        "fetched_at": NOW.isoformat(),
        "delivery": {
            "slot_id": "taiwan_market_window",
            "scheduled_for": NOW.isoformat(),
            "target_data_date": item["trade_date"],
            "work_item_id": "historical:" + item["item_id"],
        },
        "payload": {
            "batch": {
                "data_date": last.isoformat(),
                "delivery_mode": "backfill",
                "coverage_start_date": first.isoformat(),
                "coverage_end_date": last.isoformat(),
                "declared_record_count": 1,
                "source_raw_ref": MANIFEST,
                "source_raw_sha256": SHA,
            },
            "data": [
                {
                    "symbol": member["symbol"],
                    "source_symbol": member["provider_symbol"],
                    "record_kind": "bar_1m",
                    "days": described,
                    "rows_format": "parquet",
                    "price_adjustment": "none",
                    "volume_unit": "lot",
                }
            ],
        },
    }


@pytest.mark.asyncio
async def test_a_month_request_binds_one_item_per_finished_month(test_session, monkeypatch):
    _, release = await _setup(test_session, monkeypatch)
    # 09-30 already has its daily plan: the day belongs to daily delivery.
    await _daily_plan(test_session, release.release_id, SEPTEMBER[1])

    request = await _month_request(test_session, "intraday-months", date(2026, 8, 1), SEPTEMBER[1])

    assert historical_backfill.month_request(request) and request.granularity == "month"
    # The cohort is the list current at creation, whatever release a date had.
    assert request.universe_snapshot["cohort"] == historical_backfill.CURRENT_RELEASE_SNAPSHOT
    assert [m["member_key"] for m in request.universe_snapshot["members"]] == [
        "0001",
        "0002",
        "0003",
    ]
    items = sorted(request.items, key=lambda item: item.trade_date)
    # Each item is dated by its month's first day to fetch.
    assert [(item.trade_date, item.status) for item in items] == [
        (date(2026, 8, 3), "pending"),
        (date(2026, 9, 1), "pending"),
    ]
    august, september = (item.calendar_snapshot["month"] for item in items)
    assert (august["start"], august["end"]) == ("2026-08-01", "2026-08-31")
    assert august["days"] == _weekdays(date(2026, 8, 1), date(2026, 8, 31))
    assert september["days"] == _weekdays(date(2026, 9, 1), date(2026, 9, 29))
    works = list(
        await test_session.scalars(
            select(ProviderWork)
            .where(ProviderWork.dataset_key == DATASET)
            .order_by(ProviderWork.trade_date)
        )
    )
    assert [(work.lane, work.scope["granularity"]) for work in works] == [
        ("intraday", "month"),
        ("intraday", "month"),
    ]


@pytest.mark.asyncio
async def test_a_month_request_ignores_the_lookback_window(test_session, monkeypatch):
    await _setup(test_session, monkeypatch)
    # 2023-01 is far beyond staging's 31 days and production's 366.
    request = await _month_request(
        test_session, "intraday-2023", date(2023, 1, 1), date(2023, 1, 31)
    )
    (item,) = request.items
    assert item.trade_date == date(2023, 1, 2)
    await historical_backfill.expire_requests(
        test_session, provider="finlab", now=NOW, lane="intraday"
    )
    await test_session.commit()
    loaded = await test_session.get(HistoricalBackfillItem, item.item_id, populate_existing=True)
    assert loaded.status == "pending"
    work = await test_session.scalar(
        select(ProviderWork).where(ProviderWork.stable_key == f"historical:{item.item_id}")
    )
    assert await acquisition_open(test_session, work)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start", "end", "message"),
    [
        (date(2026, 9, 2), SEPTEMBER[1], "whole calendar months"),
        (SEPTEMBER[0], date(2026, 9, 29), "whole calendar months"),
        # October has not ended on 2026-10-20.
        (SEPTEMBER[0], date(2026, 10, 31), "finished months only"),
        (date(2021, 1, 1), SEPTEMBER[1], "at most 60 months"),
    ],
)
async def test_a_month_request_spans_finished_whole_months(
    test_session, monkeypatch, start, end, message
):
    await _setup(test_session, monkeypatch)
    with pytest.raises(historical_backfill.HistoricalBackfillError, match=message):
        await _month_request(test_session, "intraday-bad-months", start, end)


@pytest.mark.asyncio
async def test_only_an_intraday_feed_takes_month_backfills(test_session, monkeypatch):
    await _setup(test_session, monkeypatch)
    with pytest.raises(historical_backfill.HistoricalBackfillError, match="intraday feeds only"):
        await historical_backfill.create_request(
            test_session,
            provider="finlab",
            dataset_key="tw_equity_eod",
            start_date=SEPTEMBER[0],
            end_date=SEPTEMBER[1],
            request_key="eod-months",
            created_by="owner",
            granularity="month",
        )


@pytest.mark.asyncio
async def test_a_month_request_may_choose_its_symbols(test_session, monkeypatch):
    await _setup(test_session, monkeypatch)
    with pytest.raises(historical_backfill.HistoricalBackfillError, match="9999"):
        await _month_request(test_session, "months-unknown", *SEPTEMBER, symbols=["0001", "9999"])

    request = await _month_request(test_session, "months-chosen", *SEPTEMBER, symbols=["0002"])
    assert [m["member_key"] for m in request.universe_snapshot["members"]] == ["0002"]
    # The same key and scope again is the same request; another scope conflicts.
    again = await _month_request(test_session, "months-chosen", *SEPTEMBER, symbols=["0002"])
    assert again.request_id == request.request_id
    with pytest.raises(historical_backfill.HistoricalBackfillConflictError):
        await _month_request(test_session, "months-chosen", *SEPTEMBER, symbols=["0003"])


@pytest.mark.asyncio
# 0003 already has 09-01: it may say FinLab holds nothing more (no_data), that its
# month is the stored days (data, #731), or that it could not be fetched (missing).
@pytest.mark.parametrize("last_member", ["no_data", "data", "missing"])
async def test_a_month_item_completes_by_its_month_deliveries(
    client,
    test_session,
    test_engine,
    monkeypatch,
    stores,
    last_member,
):
    headers, release = await _setup(test_session, monkeypatch)
    await _accept_months(test_session)
    await _daily_plan(test_session, release.release_id, SEPTEMBER[1])
    # 0003 already has 09-01 from an earlier delivery.
    await _stored(test_session, "0003", SEPTEMBER[0])
    request = await _month_request(test_session, "intraday-september", *SEPTEMBER)
    request_id = request.request_id

    owner, work_headers, item = await _claim(client, headers)
    snapshot = item["universe_snapshot"]
    assert item["trade_date"] == "2026-09-01"
    assert snapshot["month"]["days"] == _weekdays(date(2026, 9, 1), date(2026, 9, 29))
    # A hint of what to skip, read at claim.
    assert snapshot["month"]["stored"] == {"0003": ["2026-09-01"]}
    members = snapshot["members"]
    manifest = {
        "mode": "canonical",
        "contract": {"schema_id": "intraday_partition", "schema_version": 2},
        "universe_release_id": snapshot["release_id"],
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

    async def ingest(body: dict):
        return await client.post(
            "/api/v1/source/ingest",
            headers={**work_headers, "X-FinDB-Work-Member": body["idempotency_key"]},
            json=body,
        )

    # A single date's delivery is not a month's.
    day_delivery = _delivery(item, members[0], stores)
    assert (await ingest(day_delivery)).status_code in {409, 422}
    # 09-30 has a daily plan, so it is not one of the month's days.
    planned = _month_delivery(item, members[0], stores, [date(2026, 9, 2), SEPTEMBER[1]])
    assert (await ingest(planned)).status_code == 409
    delivered = _month_delivery(item, members[0], stores, [date(2026, 9, 2), date(2026, 9, 3)])
    # The Fetcher binds the month's bytes before it delivers them: dated by the month's
    # end, the delivery still belongs to the work dated by the month's first day.
    assert delivered["payload"]["batch"]["data_date"] != item["trade_date"]
    body = json.dumps(delivered, separators=(",", ":"))
    for stage in ("intent", "confirm"):
        prepared = await client.post(
            f"/api/v1/source/provider-work/{owner['work_id']}/prepare",
            headers=headers,
            json={
                "generation": owner["generation"],
                "token": owner["token"],
                "body": body,
                "stage": stage,
                "job_key": "historical-member:0001",
            },
        )
        assert prepared.status_code == 200, prepared.text
    accepted = await client.post(
        "/api/v1/source/ingest",
        headers={
            **work_headers,
            "X-FinDB-Work-Member": delivered["idempotency_key"],
            "Content-Type": "application/json",
        },
        content=body,
    )
    assert accepted.status_code == 202, accepted.text
    await _execute_run(test_session, test_engine, UUID(accepted.json()["run_id"]))
    rows = list(
        await test_session.scalars(
            select(IntradayPartition)
            .where(IntradayPartition.symbol == "0001")
            .order_by(IntradayPartition.trade_date)
        )
    )
    assert [(row.trade_date, row.object_layout, row.object_key) for row in rows] == [
        (date(2026, 9, 2), "month", MONTH_KEY),
        (date(2026, 9, 3), "month", MONTH_KEY),
    ]

    no_partition = {"ref": MANIFEST, "sha256": SHA}
    evidence = {
        "version": 2,
        "schema_id": "intraday_partition",
        "schema_version": 2,
        "trade_date": item["trade_date"],
        "item_id": item["item_id"],
        "request_id": str(request_id),
        "members": [
            {"member_key": "0001", "outcome": "data"},
            # FinLab's manifest listed no partition for the month.
            {"member_key": "0002", "outcome": "no_data", "raw": no_partition},
            {"member_key": "0003", "outcome": last_member}
            | ({"raw": no_partition} if last_member == "no_data" else {}),
        ],
    }
    status = "partial" if last_member == "missing" else "completed"
    complete = await client.post(
        f"/api/v1/source/historical-backfills/{item['item_id']}/complete",
        headers=work_headers,
        json={"status": status, "lease_token": owner["token"], "result_evidence": evidence},
    )
    assert complete.status_code == 200, complete.text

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
    # No daily bar is asked for a month (the Owner's choice for history).
    assert attempt.proof.get("no_trade", []) == []


@pytest.mark.asyncio
async def test_serve_reads_a_dataset_that_also_accepts_months(test_session, monkeypatch):
    from app.services.serve import active_intraday_datasets

    await _setup(test_session, monkeypatch)
    await _accept_months(test_session)

    scopes = await active_intraday_datasets(test_session)
    assert DATASET in {scope.dataset_key for scope in scopes}


@pytest.mark.asyncio
async def test_a_month_member_without_stored_or_written_days_is_not_data(
    client, test_session, monkeypatch, stores
):
    headers, _ = await _setup(test_session, monkeypatch)
    await _accept_months(test_session)
    request = await _month_request(test_session, "intraday-unproven", *SEPTEMBER)
    owner, work_headers, item = await _claim(client, headers)
    snapshot = item["universe_snapshot"]
    manifest = {
        "mode": "canonical",
        "contract": {"schema_id": "intraday_partition", "schema_version": 2},
        "universe_release_id": snapshot["release_id"],
        "members": [
            {
                "key": m["member_key"],
                "source_symbol": m["provider_symbol"],
                "mapping_status": m["mapping_status"],
            }
            for m in snapshot["members"]
        ],
    }
    frozen = await client.post(
        f"/api/v1/source/provider-work/{owner['work_id']}/manifest",
        headers=headers,
        json={"generation": owner["generation"], "token": owner["token"], "manifest": manifest},
    )
    assert frozen.status_code == 200, frozen.text
    evidence = {
        "version": 2,
        "schema_id": "intraday_partition",
        "schema_version": 2,
        "trade_date": item["trade_date"],
        "item_id": item["item_id"],
        "request_id": str(request.request_id),
        "members": [{"member_key": key, "outcome": "data"} for key in ("0001", "0002", "0003")],
    }
    complete = await client.post(
        f"/api/v1/source/historical-backfills/{item['item_id']}/complete",
        headers=work_headers,
        json={"status": "completed", "lease_token": owner["token"], "result_evidence": evidence},
    )
    # Nothing was stored or written for these months: their data claim is refused.
    assert complete.status_code == 409, complete.text
    assert complete.json()["detail"] == "EOD v2 completion evidence is invalid"


@pytest.mark.asyncio
async def test_a_month_preview_counts_each_months_days_and_members(test_session, monkeypatch):
    _, release = await _setup(test_session, monkeypatch)
    await _daily_plan(test_session, release.release_id, SEPTEMBER[1])

    market, reason, months = await historical_backfill.preview_month_request(
        test_session,
        provider="finlab",
        dataset_key=DATASET,
        start_date=date(2026, 8, 1),
        end_date=SEPTEMBER[1],
    )

    assert (market, reason) == ("TW", None)
    # September's 30th has a daily plan; it is left to daily delivery.
    assert months == [(date(2026, 8, 1), 21, 3), (date(2026, 9, 1), 21, 3)]
    _, _, chosen = await historical_backfill.preview_month_request(
        test_session,
        provider="finlab",
        dataset_key=DATASET,
        start_date=SEPTEMBER[0],
        end_date=SEPTEMBER[1],
        symbols=["0002"],
    )
    assert chosen == [(date(2026, 9, 1), 21, 1)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dataset", "start", "end", "symbols", "reason"),
    [
        ("tw_equity_eod", SEPTEMBER[0], SEPTEMBER[1], None, "month_unsupported"),
        (DATASET, date(2026, 9, 2), SEPTEMBER[1], None, "month_range_invalid"),
        (DATASET, SEPTEMBER[0], date(2026, 10, 31), None, "month_not_finished"),
        (DATASET, date(2021, 1, 1), SEPTEMBER[1], None, "month_span_exceeds_60"),
        (DATASET, SEPTEMBER[1], SEPTEMBER[0], None, "date_order_invalid"),
        (DATASET, SEPTEMBER[0], SEPTEMBER[1], ["9999"], "symbols_not_listed"),
    ],
)
async def test_a_month_preview_names_why_a_scope_is_refused(
    test_session, monkeypatch, dataset, start, end, symbols, reason
):
    await _setup(test_session, monkeypatch)

    _, refused, months = await historical_backfill.preview_month_request(
        test_session,
        provider="finlab",
        dataset_key=dataset,
        start_date=start,
        end_date=end,
        symbols=symbols,
    )

    assert (refused, months) == (reason, [])
