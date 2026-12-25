"""A corporate action date backfills its calendar tables as members (#606)."""

import hashlib
import json
from datetime import date, datetime, timezone
from uuid import UUID

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models.canonical import CorporateActionPublication
from app.models.registry import (
    DailyDeliveryMember,
    DailyDeliveryPart,
    DailyDeliveryPlan,
    DailyDeliveryPlanSummary,
    HistoricalBackfillItem,
    HistoricalBackfillRequest,
)
from app.schemas.full_market import UniverseSubmitRequest
from app.schemas.ingress import CORPORATE_ACTION_COLUMNS
from app.services import historical_backfill
from app.services.delivery_plan_summary import refresh_plan_summary
from app.services.normalize import intraday
from app.services.source_clients import create_source_client
from app.utils import utc_now, uuid7
from scripts.seed_data import seed_datasets
from tests.intraday_support import ACCOUNT, RAW_BUCKET, Stores
from tests.test_canonical_ingest_api import _execute_run
from tests.test_full_market import EVIDENCE, _calendar
from tests.test_member_historical import _publish
from tests.test_provider_work import attest_cutover

DATASET = "us_corporate_action"
SCHEMA = "corporate_action_calendar"
DAY = date(2026, 12, 22)
WINDOW = (date(2026, 12, 16), DAY)
NOW = datetime(2026, 12, 23, 4, tzinfo=timezone.utc)
SHA = "d" * 64
TABLES = ("dividends", "splits")


@pytest.fixture
def stores(monkeypatch) -> Stores:
    stores = Stores()
    monkeypatch.setattr(intraday, "raw_reader", lambda: stores.raw)
    return stores


async def _setup(db, monkeypatch):
    monkeypatch.setattr(get_settings(), "PROVIDER_WORK_REQUIRED", True)
    monkeypatch.setattr("app.services.provider_work.utc_now", lambda: NOW)
    monkeypatch.setattr("app.services.full_market.utc_now", lambda: NOW)
    monkeypatch.setattr(historical_backfill, "utc_now", lambda: NOW)
    await seed_datasets(db)
    await attest_cutover(db)
    await _calendar(db, "US", {DAY})
    # The Fetcher's two fixed members: FMP's split and dividend calendar tables.
    body = UniverseSubmitRequest(
        version=1,
        dataset_key=DATASET,
        provider="fmp",
        effective_date=date(2026, 12, 1),
        observed_at=utc_now(),
        source_timezone="America/New_York",
        evidence=[EVIDENCE],
        members=[
            {
                "symbol": table,
                "provider_symbol": table,
                "exchange": "FMP",
                "currency": "USD",
                "asset_class": "equity",
            }
            for table in TABLES
        ],
    )
    release = await _publish(db, body, first=True)
    _, key = await create_source_client(
        db,
        name="fmp",
        source_name="fmp",
        allowed_datasets=[DATASET],
        rate_limit_requests=100000,
        rate_limit_window=60,
        commit=False,
    )
    await db.commit()
    return {"X-API-Key": key}, release


async def _plan(db, release_id) -> UUID:
    """The date's daily plan, its tables still missing (staging 12-22: dividends failed)."""
    plan = DailyDeliveryPlan(
        plan_id=uuid7(),
        dataset_key=DATASET,
        provider="fmp",
        trade_date=DAY,
        release_id=release_id,
        execution_profile="full_market",
        activation_cutoff=DAY,
        deadline_at=NOW,
        member_sha256="a" * 64,
        expected_count=len(TABLES),
    )
    db.add(plan)
    await db.flush()
    part = DailyDeliveryPart(
        part_id=uuid7(),
        plan_id=plan.plan_id,
        part_number=1,
        work_item_id="fp1:" + uuid7().hex,
        member_sha256="a" * 64,
        expected_count=len(TABLES),
    )
    db.add(part)
    await db.flush()
    for table in TABLES:
        db.add(
            DailyDeliveryMember(
                member_id=uuid7(),
                plan_id=plan.plan_id,
                part_id=part.part_id,
                member_key=table,
                symbol=table,
                provider_symbol=table,
                mapping_status="mapped",
            )
        )
    await refresh_plan_summary(db, plan.plan_id)
    await db.commit()
    return plan.plan_id


async def _claim(client, headers):
    claimed = await client.post(
        "/api/v1/source/provider-work/claim",
        headers=headers,
        json={"protocol": "provider-work-v1", "host_lock_identity": "local:1:22", "recover": True},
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


def _delivery(item: dict, table: str, stores: Stores, *, rejected: bool = False) -> dict:
    """The Fetcher's historical table: the days since the previous week, as daily does."""
    columns = [column.name for column in CORPORATE_ACTION_COLUMNS[table]]
    rows = (
        # A negative amount is a rule the whole table breaks.
        [["KO", "2026-12-18", "-0.51" if rejected else "0.51", None, None, None, "Quarterly"]]
        if table == "dividends"
        else []
    )
    body = json.dumps({"columns": columns, "rows": rows}, separators=(",", ":")).encode()
    digest = hashlib.sha256(body).hexdigest()
    key = f"fmp/{DATASET}/0123456789abcdef/{digest}.rows.json"
    stores.r2.objects[(RAW_BUCKET, key)] = body
    day = DAY.isoformat()
    return {
        "dataset_key": DATASET,
        "schema_id": SCHEMA,
        "schema_version": 1,
        "source": "fmp",
        "request_key": f"historical:{item['item_id']}:{table}",
        "idempotency_key": f"historical:{item['item_id']}:{table}",
        "fetched_at": NOW.isoformat(),
        "delivery": {
            "slot_id": "western_markets_window",
            "scheduled_for": NOW.isoformat(),
            "target_data_date": day,
            "work_item_id": "historical:" + item["item_id"],
        },
        "payload": {
            "batch": {
                # The member runner delivers each table as a backfill of the date.
                "data_date": day,
                "delivery_mode": "backfill",
                "coverage_start_date": day,
                "coverage_end_date": day,
                "declared_record_count": 1,
                "source_raw_ref": f"r2://{ACCOUNT}/{RAW_BUCKET}/fmp/{DATASET}/x/{SHA}.json",
                "source_raw_sha256": SHA,
            },
            "data": [
                {
                    "symbol": table,
                    "trade_date": day,
                    "window_start": WINDOW[0].isoformat(),
                    "window_end": WINDOW[1].isoformat(),
                    "row_count": len(rows),
                    "rows_ref": f"r2://{ACCOUNT}/{RAW_BUCKET}/{key}",
                    "rows_sha256": digest,
                    "rows_bytes": len(body),
                    "rows_format": "json",
                }
            ],
        },
    }


async def _summary(db, plan_id: UUID) -> tuple[int, ...]:
    summary = await db.get(DailyDeliveryPlanSummary, plan_id, populate_existing=True)
    return (
        summary.data_count,
        summary.no_data_count,
        summary.missing_count,
        summary.blocked_count,
        summary.unavailable_count,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("rejected", [False, True])
async def test_a_backfilled_date_freezes_both_tables_and_repairs_the_daily_plan(
    client, test_session, test_engine, monkeypatch, stores, rejected
):
    """A rejected table settles its date partial with that member invalid (#606).

    Production 2026-12-25: a rejected dividends table had no completion Source would
    accept, so the date was never settled and the Fetcher restarted on it.
    """
    headers, release = await _setup(test_session, monkeypatch)
    plan_id = await _plan(test_session, release.release_id)
    assert await _summary(test_session, plan_id) == (0, 0, 2, 0, 0)
    request, _ = await historical_backfill.create_request(
        test_session,
        provider="fmp",
        dataset_key=DATASET,
        start_date=DAY,
        end_date=DAY,
        request_key="calendar-history",
        created_by="owner",
    )
    request_id = request.request_id
    await test_session.commit()

    owner, work_headers, item = await _claim(client, headers)
    members = item["universe_snapshot"]["members"]
    assert [m["member_key"] for m in members] == list(TABLES)
    # The Fetcher's member runner freezes the feed's contract with the request's cohort.
    manifest = {
        "mode": "canonical",
        "contract": {"schema_id": SCHEMA, "schema_version": 1},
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

    for table in TABLES:
        delivered = _delivery(item, table, stores, rejected=rejected)
        accepted = await client.post(
            "/api/v1/source/ingest",
            headers={**work_headers, "X-FinDB-Work-Member": delivered["idempotency_key"]},
            json=delivered,
        )
        assert accepted.status_code == 202, accepted.text
        await _execute_run(test_session, test_engine, UUID(accepted.json()["run_id"]))

    evidence = {
        "version": 2,
        "schema_id": SCHEMA,
        "schema_version": 1,
        "trade_date": DAY.isoformat(),
        "item_id": item["item_id"],
        "request_id": str(request_id),
        "members": [
            # The Fetcher's reason when the run's error has no member-level mapping.
            {"member_key": table, "outcome": "invalid", "reason": "row_structure_invalid"}
            if rejected and table == "dividends"
            else {"member_key": table, "outcome": "data"}
            for table in TABLES
        ],
    }
    status = "partial" if rejected else "completed"
    path = f"/api/v1/source/historical-backfills/{item['item_id']}/complete"
    complete = await client.post(
        path,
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
    if rejected:
        assert {
            row.table_name
            for row in await test_session.scalars(
                select(CorporateActionPublication).where(
                    CorporateActionPublication.trade_date == DAY
                )
            )
        } == {"splits"}
        return
    # An empty split window is still the table's stored fetch of the date.
    publications = {
        row.table_name: row.row_count
        for row in await test_session.scalars(
            select(CorporateActionPublication).where(CorporateActionPublication.trade_date == DAY)
        )
    }
    assert publications == {"dividends": 1, "splits": 0}
    # The backfill repairs the date's plan: each table it stored is data.
    # Completion refreshes the stored counts; a full rebuild agrees.
    assert await _summary(test_session, plan_id) == (2, 0, 0, 0, 0)
    await refresh_plan_summary(test_session, plan_id)
    assert await _summary(test_session, plan_id) == (2, 0, 0, 0, 0)


def _publication(table: str) -> CorporateActionPublication:
    return CorporateActionPublication(
        publication_id=uuid7(),
        table_name=table,
        trade_date=DAY,
        window_start=WINDOW[0],
        window_end=WINDOW[1],
        dataset_key=DATASET,
        source="fmp",
        source_fetched_at=NOW,
        source_raw_sha256=SHA,
        rows_sha256=SHA,
        row_count=0,
    )


@pytest.mark.asyncio
async def test_a_date_backfills_only_the_tables_it_has_not_stored(test_session, monkeypatch):
    """A gaps backfill skips a table whose fetch of the date is stored (#606)."""
    await _setup(test_session, monkeypatch)
    test_session.add(_publication("splits"))
    await test_session.commit()

    assert await historical_backfill.preview_member_counts(
        test_session, provider="fmp", dataset_key=DATASET, days=[DAY]
    ) == {DAY: 1}
    request, _ = await historical_backfill.create_request(
        test_session,
        provider="fmp",
        dataset_key=DATASET,
        start_date=DAY,
        end_date=DAY,
        request_key="calendar-gaps",
        created_by="owner",
        member_scope="gaps",
    )
    snapshot = request.universe_snapshot
    assert snapshot["selection"] == {"mode": "gaps"}
    assert snapshot["dates"][DAY.isoformat()]["selected"] == ["dividends"]
    # A full refetch still takes both tables, to pick up the provider's revisions.
    full, _ = await historical_backfill.create_request(
        test_session,
        provider="fmp",
        dataset_key=DATASET,
        start_date=DAY,
        end_date=DAY,
        request_key="calendar-all",
        created_by="owner",
        member_scope="all",
    )
    assert "selection" not in full.universe_snapshot
    await test_session.commit()

    test_session.add(_publication("dividends"))
    await test_session.commit()
    assert await historical_backfill.preview_member_counts(
        test_session, provider="fmp", dataset_key=DATASET, days=[DAY]
    ) == {DAY: 0}


def test_a_calendar_table_is_not_a_symbol_to_choose():
    assert historical_backfill.member_selection_feed("fmp", DATASET)
    assert not historical_backfill.symbol_selection_feed("fmp", DATASET)
    with pytest.raises(historical_backfill.HistoricalBackfillScopeError):
        historical_backfill.resolve_member_scope("fmp", DATASET, ["dividends"], "symbols")
