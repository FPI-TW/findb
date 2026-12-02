"""A historical intraday date: delivered, normalized and completed member by member (#731).

FinLab's intraday feeds keep ``historical: unsupported`` until the Fetcher can run them;
these tests open the capability in a patched catalog to drive Source end to end.
"""

import hashlib
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models.canonical import Instrument, MarketDataEOD
from app.models.provider_work import ProviderWork, ProviderWorkAttempt
from app.models.registry import HistoricalBackfillItem, HistoricalBackfillRequest
from app.provider_catalog import ProviderCatalog
from app.services import historical_backfill, provider_metadata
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


def _historical_intraday(monkeypatch) -> None:
    """Open FinLab's 1-minute bars to historical work, in the feed's own lane."""
    data = provider_metadata.provider_catalog().model_dump(mode="json")
    for feed in data["feeds"]:
        if feed["dataset_key"] == DATASET:
            feed["capabilities"]["historical"] = "executable"
            feed["historical_cohort"] = "dated_release"
            feed["historical_requests_per_date"] = "per_member"
    catalog = ProviderCatalog.model_validate(data)
    monkeypatch.setattr(provider_metadata, "provider_catalog", lambda: catalog)
    monkeypatch.setitem(historical_backfill.CAPABILITIES, ("finlab", DATASET), "executable")


async def _setup(db, monkeypatch):
    _historical_intraday(monkeypatch)
    monkeypatch.setattr(get_settings(), "PROVIDER_WORK_REQUIRED", True)
    monkeypatch.setattr("app.services.provider_work.utc_now", lambda: NOW)
    monkeypatch.setattr("app.services.full_market.utc_now", lambda: NOW)
    monkeypatch.setattr(historical_backfill, "utc_now", lambda: NOW)
    await seed_datasets(db)
    await attest_cutover(db)
    await _publish(db, _universe(DATASET, 3, date(2026, 10, 1)), first=True)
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
    return {"X-API-Key": key}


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
    headers = await _setup(test_session, monkeypatch)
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
