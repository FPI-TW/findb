"""Canonical visibility, retired feed routes and safe registry reseeding."""

import hashlib
import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest
from sqlalchemy import select, text

from app.models.registry import DatasetRegistry, IngestionRun, SchedulerControl
from app.schemas.ingress import MarketMinuteIngressRequest
from app.services.full_market import get_plan
from app.services.normalize.contracts import (
    FuturesEODContractNormalizer,
    MarketMinuteContractNormalizer,
)
from scripts.seed_data import seed_datasets
from tests.market_minute_fixture import market_minute_request
from tests.test_canonical_ingest_api import _execute_run
from tests.test_full_market import (
    DAY,
    _activated_plan,
    _dataset,
    _ingress,
    _quote,
    _source_headers,
)
from tests.test_minute_normalize import _minute_request


def _member_minute_request(plan, symbol, *, sequence_count=1):
    identity = hashlib.sha256(
        json.dumps({"plan": str(plan.plan_id), "member": symbol}, sort_keys=True).encode()
    ).hexdigest()
    request = market_minute_request(
        symbol,
        dataset_key="tw_equity_minute",
        target_date=DAY,
        fetched_at=datetime.combine(DAY, datetime.min.time(), timezone.utc) + timedelta(hours=10),
        snapshot_id=identity,
        daily_update_id=str(plan.plan_id),
        universe_id=str(plan.release_id),
        sequence_count=sequence_count,
    )
    request["delivery"] = _ingress(plan, [])["delivery"]
    return request


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_member_snapshot_completeness_is_independent_within_one_plan_part(
    owned_client, test_session, test_engine, partial
):
    _, _, plan = await _activated_plan(test_session, "tw_equity_minute", count=2)
    assert len(plan.parts) == 1
    headers = await _source_headers(test_session, "shioaji", ["tw_equity_minute"])
    # Process a partial member first, then a complete member. A later complete
    # snapshot must never promote all symbols that happen to share its part.
    for symbol in ("0002", "0001"):
        request = _member_minute_request(
            plan, symbol, sequence_count=2 if partial and symbol == "0002" else 1
        )
        validated = MarketMinuteIngressRequest.model_validate(request)
        assert validated.payload.data[0].volume == 2000
        assert validated.payload.batch.daily_update_id == str(plan.plan_id)
        response = await owned_client.post("/api/v1/source/ingest", headers=headers, json=request)
        assert response.status_code == 202, response.text
        run_id = UUID(response.json()["run_id"])
        await _execute_run(test_session, test_engine, run_id)
    final = await get_plan(
        test_session, plan.plan_id, provider="shioaji", allowed_datasets=["tw_equity_minute"]
    )
    assert final.summary.expected == 2
    assert await test_session.scalar(text("SELECT count(*) FROM market_data_minute")) == 2
    assert final.summary.data == (1 if partial else 2)
    assert final.summary.missing == (1 if partial else 0)
    assert final.status == ("incomplete" if partial else "complete")


@pytest.mark.asyncio
async def test_futures_serve_cursor_filters_and_product_coverage(client, test_session):
    dataset, _, plan = await _activated_plan(test_session)
    run = IngestionRun(
        dataset_key=dataset.dataset_key, source="taifex", delivery_part_id=plan.parts[0].part_id
    )
    test_session.add(run)
    await test_session.flush()
    normalizer = FuturesEODContractNormalizer(
        test_session, {**dataset.config, "_ingest_source": "taifex"}
    )
    await normalizer.process(
        {"data": [_quote(), _quote(session="after_hours"), _quote("202609")]}, run.run_id
    )
    response = await client.get("/api/v1/serve/futures/eod?product_code=TX&page_size=1")
    assert response.status_code == 200, response.text
    seen = [response.json()["data"][0]]
    cursor = response.json()["pagination"]["next_cursor"]
    while cursor:
        response = await client.get(
            "/api/v1/serve/futures/eod",
            params={"product_code": "TX", "page_size": 1, "cursor": cursor},
        )
        assert response.status_code == 200
        seen.extend(response.json()["data"])
        cursor = response.json()["pagination"]["next_cursor"]
    assert len(seen) == 3 and len({(row["contract_code"], row["session"]) for row in seen}) == 3
    ascending = []
    params: dict[str, str | int] = {"product_code": "tx", "page_size": 1, "order": "asc"}
    while True:
        response = await client.get("/api/v1/serve/futures/eod", params=params)
        assert response.status_code == 200, response.text
        assert response.json()["units"]["volume"] == "contract"
        ascending.extend(response.json()["data"])
        if not (cursor := response.json()["pagination"]["next_cursor"]):
            break
        params["cursor"] = cursor
    assert ascending == list(reversed(seen))
    flipped = await client.get(
        "/api/v1/serve/futures/eod",
        params={"product_code": "TX", "page_size": 1, "order": "asc", "cursor": params["cursor"]},
    )
    assert flipped.status_code == 200
    reversed_order = await client.get(
        "/api/v1/serve/futures/eod",
        params={"product_code": "TX", "page_size": 1, "cursor": params["cursor"]},
    )
    assert reversed_order.status_code == 422
    first = await client.get("/api/v1/serve/futures/eod?page_size=1")
    wrong = await client.get(
        "/api/v1/serve/futures/eod",
        params={"session": "regular", "cursor": first.json()["pagination"]["next_cursor"]},
    )
    assert wrong.status_code == 422
    coverage = (await client.get("/api/v1/serve/instruments")).json()["data"][0]["coverage"]
    assert coverage["futures"]["latest_close"] is None


@pytest.mark.asyncio
async def test_futures_contract_list_shows_quoted_dates_and_filters_by_day(client, test_session):
    dataset, _, plan = await _activated_plan(test_session)
    run = IngestionRun(
        dataset_key=dataset.dataset_key, source="taifex", delivery_part_id=plan.parts[0].part_id
    )
    test_session.add(run)
    await test_session.flush()
    normalizer = FuturesEODContractNormalizer(
        test_session, {**dataset.config, "_ingest_source": "taifex"}
    )
    earlier = DAY - timedelta(days=1)
    await normalizer.process(
        {
            "data": [
                _quote(trade_date=earlier),
                _quote(),
                _quote("202609"),
                _quote("202607W4", trade_date=earlier),
            ]
        },
        run.run_id,
    )

    response = await client.get("/api/v1/serve/futures/contracts", params={"product_code": "tx"})
    assert response.status_code == 200, response.text
    rows = response.json()["data"]
    assert [
        (
            row["contract_code"],
            row["contract_type"],
            row["first_trade_date"],
            row["last_trade_date"],
        )
        for row in rows
    ] == [
        ("TX:202608", "monthly", earlier.isoformat(), DAY.isoformat()),
        ("TX:202609", "monthly", DAY.isoformat(), DAY.isoformat()),
        ("TX:202607W4", "weekly", earlier.isoformat(), earlier.isoformat()),
    ]
    # FinDB records no expiry date, so the response carries none.
    assert all("expiry_date" not in row for row in rows)

    on_day = await client.get(
        "/api/v1/serve/futures/contracts", params={"active_on": DAY.isoformat()}
    )
    assert [row["contract_code"] for row in on_day.json()["data"]] == ["TX:202608", "TX:202609"]

    paged: list[str] = []
    params: dict[str, str | int] = {"page_size": 1}
    while True:
        page = await client.get("/api/v1/serve/futures/contracts", params=params)
        paged.extend(row["contract_code"] for row in page.json()["data"])
        if not (cursor := page.json()["pagination"]["next_cursor"]):
            break
        params["cursor"] = cursor
    assert paged == [row["contract_code"] for row in rows]
    mismatched = await client.get(
        "/api/v1/serve/futures/contracts",
        params={"product_code": "MTX", "cursor": params["cursor"]},
    )
    assert mismatched.status_code == 422
    unsupported = await client.get("/api/v1/serve/futures/contracts?product_code=XX")
    assert unsupported.json()["detail"]["code"] == "INVALID_PRODUCT"


@pytest.mark.asyncio
async def test_minute_available_before_closed_group_but_plan_remains_missing(test_session):
    dataset, _, plan = await _activated_plan(test_session, "tw_equity_minute", count=1)
    await test_session.execute(
        text(
            "CREATE TABLE market_data_minute_fm PARTITION OF market_data_minute FOR VALUES FROM ('2026-07-01') TO ('2026-08-01')"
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
    for sequence in (1, 2):
        run = IngestionRun(
            dataset_key="tw_equity_minute",
            source="shioaji",
            delivery_part_id=plan.parts[0].part_id,
            schema_id="market_minute",
            schema_version=1,
            batch_data_date=DAY,
            delivery_mode="sequenced_snapshot",
            snapshot_id="one-part-snapshot",
            daily_update_id="one-update",
            sequence=sequence,
            sequence_count=2,
        )
        test_session.add(run)
        await test_session.flush()
        result = await normalizer.process(payload, run.run_id)
        assert result.success_records == 1
        assert await test_session.scalar(text("SELECT count(*) FROM market_data_minute")) == 1
        summary = (
            await get_plan(
                test_session,
                plan.plan_id,
                provider="shioaji",
                allowed_datasets=["tw_equity_minute"],
            )
        ).summary
        assert summary.data == (1 if sequence == 2 else 0)
        assert summary.missing == (0 if sequence == 2 else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["activate", "deactivate"])
async def test_retired_feed_activation_routes_return_gone(client, admin_headers, action):
    response = await client.post(
        f"/api/v1/admin/feeds/hk_equity_eod/{action}", headers=admin_headers
    )
    assert response.status_code == 410
    assert response.json()["detail"]["code"] == "feed_activation_retired"


@pytest.mark.asyncio
async def test_reseed_preserves_approved_feed_and_running_scheduler(test_session):
    dataset, _, _ = await _activated_plan(test_session, "tw_etf_eod", count=1)
    previous = deepcopy(dataset.config["full_market"])
    await seed_datasets(test_session)
    control = await test_session.get(SchedulerControl, "full_market_finlab_v1")
    assert control.desired_state == "running"
    control.desired_state = "running"
    await test_session.commit()
    await seed_datasets(test_session)
    assert dataset.is_active and dataset.config["full_market"] == previous
    assert control.desired_state == "running"


@pytest.mark.asyncio
async def test_audited_emergency_stop_retains_plan_and_restores_bounded_feed(test_session):
    from app.models.registry import AdminAuditEvent, DailyDeliveryPlan, UniverseRelease
    from app.services.scheduler_control import emergency_stop_controls

    staged, _, plan = await _activated_plan(test_session, "tw_etf_eod", count=1)
    await seed_datasets(test_session)
    control = await test_session.get(SchedulerControl, "full_market_finlab_v1")
    await emergency_stop_controls(
        test_session, actor="test-emergency", reason="lifecycle test", apply=True
    )
    assert control.desired_state == "stopped" and staged.is_active
    assert await test_session.get(DailyDeliveryPlan, plan.plan_id) is not None
    assert await test_session.get(UniverseRelease, plan.release_id) is not None
    assert (await test_session.get(DatasetRegistry, "us_equity_eod")).is_active
    assert await test_session.scalar(
        select(AdminAuditEvent).where(
            AdminAuditEvent.resource_id == control.scheduler_key, AdminAuditEvent.action == "stop"
        )
    )


@pytest.mark.asyncio
async def test_monitor_only_emits_post_activation_real_exchange_gaps(test_session):
    from app.models.registry import MissingDeliveryAlert
    from app.services.delivery_monitor import _scan_full_market_feed

    dataset, body, plan = await _activated_plan(
        test_session, count=1, open_dates=[DAY - timedelta(days=1), DAY]
    )
    created, resolved = await _scan_full_market_feed(
        test_session,
        dataset=dataset,
        source=body.provider,
        schema_id="futures_eod",
        schema_version=1,
        evaluated_at=plan.deadline_at + timedelta(minutes=1),
    )
    assert (created, resolved) == (1, 0)
    alerts = (await test_session.scalars(select(MissingDeliveryAlert))).all()
    assert [alert.expected_data_date for alert in alerts] == [DAY]
    assert alerts[0].details["expected"] == 2 and alerts[0].details["missing"] == 2


@pytest.mark.asyncio
async def test_monitor_closes_retired_feed_gaps(test_session):
    from app.models.registry import MissingDeliveryAlert
    from app.services.delivery_monitor import _scan_full_market_feed
    from app.utils import utc_now, uuid7

    # Twelve Data HK still has registry scope and a running provider control, but
    # the execution manifest assigns HK to FactSet.
    dataset = await _dataset(test_session, "hk_equity_eod")
    await seed_datasets(test_session)
    control = await test_session.get(SchedulerControl, "full_market_twelve_data_v1")
    control.desired_state = "running"
    evaluated_at = utc_now()
    stale = MissingDeliveryAlert(
        alert_id=uuid7(),
        dataset_key="hk_equity_eod",
        source="twelve_data",
        schema_id="market_eod",
        schema_version=1,
        execution_profile="full_market",
        expected_data_date=DAY,
        status="open",
        first_detected_at=evaluated_at,
        last_detected_at=evaluated_at,
        details={"code": "FULL_MARKET_INCOMPLETE", "plan_id": None},
    )
    test_session.add(stale)
    await test_session.flush()

    async def scan():
        return await _scan_full_market_feed(
            test_session,
            dataset=dataset,
            source="twelve_data",
            schema_id="market_eod",
            schema_version=1,
            evaluated_at=evaluated_at,
        )

    assert await scan() == (0, 1)
    # Later scans neither reopen nor recreate retired-feed gaps.
    assert await scan() == (0, 0)
    await test_session.refresh(stale)
    assert stale.status == "resolved" and stale.resolved_at == evaluated_at
    assert stale.details == {
        "code": "FULL_MARKET_INCOMPLETE",
        "plan_id": None,
        "resolution": {"code": "FEED_RETIRED", "execution_profile": "full_market"},
    }
    assert (await test_session.scalars(select(MissingDeliveryAlert))).all() == [stale]


@pytest.mark.asyncio
async def test_monitor_keeps_twelve_data_us_gaps_in_execution_manifest(test_session):
    from app.models.registry import MissingDeliveryAlert
    from app.services.delivery_monitor import _scan_full_market_feed

    dataset, body, plan = await _activated_plan(test_session, "us_equity_eod", count=1)
    await seed_datasets(test_session)
    control = await test_session.get(SchedulerControl, "full_market_twelve_data_v1")
    assert body.provider == "twelve_data" and control.desired_state == "running"
    created, resolved = await _scan_full_market_feed(
        test_session,
        dataset=dataset,
        source="twelve_data",
        schema_id="market_eod",
        schema_version=1,
        evaluated_at=plan.deadline_at + timedelta(minutes=1),
    )
    assert (created, resolved) == (1, 0)
    alert = await test_session.scalar(select(MissingDeliveryAlert))
    assert alert.status == "open" and alert.details["plan_id"] == str(plan.plan_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "dataset_key,provider",
    [("tw_etf_eod", "finlab"), ("tw_futures_eod", "taifex")],
)
async def test_bounded_reconcile_rotates_keys_without_stranding_frozen_delivery(
    owned_client, test_session, dataset_key, provider
):
    import hashlib

    from app.models.registry import SourceClient
    from app.services.scheduler_control import emergency_stop_controls
    from scripts.reconcile_fetcher_credentials import (
        FULL_MARKET_SOURCE_SPECS,
        reconcile_fetcher_credentials_in_session,
    )

    dataset, _, plan = await _activated_plan(test_session, dataset_key, count=1)
    keys = {spec.env_name: "first-" + spec.source_name for spec in FULL_MARKET_SOURCE_SPECS}
    hashes = {name: hashlib.sha256(key.encode()).hexdigest() for name, key in keys.items()}
    await reconcile_fetcher_credentials_in_session(test_session, hashes, runtime_profile="unified")
    keys = {name: "rotated-" + key for name, key in keys.items()}
    hashes = {name: hashlib.sha256(key.encode()).hexdigest() for name, key in keys.items()}
    await emergency_stop_controls(
        test_session, actor="bounded-deployment", reason="key rotation", apply=True
    )
    await reconcile_fetcher_credentials_in_session(test_session, hashes, runtime_profile="unified")
    credential = await test_session.scalar(
        select(SourceClient).where(
            SourceClient.name == "fetcher-" + provider.replace("_", "-"),
            SourceClient.revoked_at.is_(None),
        )
    )
    assert dataset_key in credential.allowed_datasets
    source_env = next(
        spec.env_name for spec in FULL_MARKET_SOURCE_SPECS if spec.source_name == provider
    )
    headers = {"X-API-Key": keys[source_env]}
    request = _ingress(plan, [_quote()])
    if provider != "taifex":
        request.update(schema_id="market_eod", source=provider)
        request["payload"]["data"] = [
            {
                "symbol": "0001",
                "currency": "TWD",
                "trade_date": str(plan.trade_date),
                "open": "100",
                "high": "110",
                "low": "90",
                "close": "105",
                "volume": 5,
            }
        ]
    response = await owned_client.post("/api/v1/source/ingest", headers=headers, json=request)
    assert response.status_code == 202, response.text
    run = await test_session.get(IngestionRun, UUID(response.json()["run_id"]))
    assert run.delivery_part_id == plan.parts[0].part_id and dataset.is_active
    ordinary = deepcopy(request)
    ordinary.pop("delivery")
    ordinary["idempotency_key"] = "ordinary-full-only"
    assert (
        await owned_client.post("/api/v1/source/ingest", headers=headers, json=ordinary)
    ).status_code == 409
