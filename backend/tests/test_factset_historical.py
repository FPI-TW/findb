"""Request-time current cohort and partial dates through authenticated Source."""

from copy import deepcopy
from datetime import date, datetime, timezone
from uuid import UUID

import pytest

from app.config import get_settings
from app.models.registry import DatasetRegistry, HistoricalBackfillRequest
from app.schemas.full_market import UniversePublishRequest
from app.services import historical_backfill
from app.services.full_market import publish_universe, submit_universe
from app.services.source_clients import create_source_client
from scripts.seed_data import seed_datasets
from tests.test_canonical_ingest_api import _execute_run
from tests.test_full_market import _universe
from tests.test_provider_work import attest_cutover

NOW = datetime(2026, 10, 20, 12, tzinfo=timezone.utc)


async def setup(db, monkeypatch, members=None):
    monkeypatch.setattr(get_settings(), "PROVIDER_WORK_REQUIRED", True)
    monkeypatch.setattr("app.services.provider_work.utc_now", lambda: NOW)
    monkeypatch.setattr("app.services.full_market.utc_now", lambda: NOW)
    monkeypatch.setattr(historical_backfill, "utc_now", lambda: NOW)
    await seed_datasets(db)
    await attest_cutover(db)
    body = _universe("hk_equity_eod", 2, date(2026, 10, 20))
    body.provider = "factset"
    for index, member in enumerate(body.members):
        member.provider_symbol = ("AAAAAA-L", "BBBBBB-L")[index]
        member.exchange = "XHKG"
        member.classification = "hk_main_ordinary"
    if members is not None:
        member_type = type(body.members[0])
        body.members = [member_type(**member) for member in members]
    release = await submit_universe(db, body, allowed_datasets=["hk_equity_eod"])
    await publish_universe(
        db,
        release.release_id,
        UniversePublishRequest(
            evidence_note="Verified official first baseline.", first_baseline_approved=True
        ),
        actor="test-owner",
    )
    _, key = await create_source_client(
        db,
        name="FactSet",
        source_name="factset",
        allowed_datasets=["hk_equity_eod"],
        rate_limit_requests=100000,
        rate_limit_window=60,
        commit=False,
    )
    await db.commit()
    return {"X-API-Key": key}, body


@pytest.mark.asyncio
async def test_request_cohort_stays_frozen_and_partial_day_continues(
    client, test_session, test_engine, monkeypatch
):
    headers, universe = await setup(test_session, monkeypatch)
    request, _ = await historical_backfill.create_request(
        test_session,
        provider="factset",
        dataset_key="hk_equity_eod",
        start_date=date(2026, 10, 15),
        end_date=date(2026, 10, 16),
        request_key="factset-current-cohort",
        created_by="owner",
        # The whole frozen cohort: this test follows every member through each date.
        member_scope="all",
    )
    request_id = request.request_id
    frozen = deepcopy(request.universe_snapshot)
    # Historical actual writes must refresh both existing daily-profile summaries.
    from app.models.registry import DailyDeliveryMember, DailyDeliveryPart, DailyDeliveryPlan
    from app.services.delivery_plan_summary import refresh_plan_summary
    from app.utils import uuid7

    summaries = []
    plan = DailyDeliveryPlan(
        plan_id=uuid7(),
        dataset_key="hk_equity_eod",
        provider="factset",
        trade_date=date(2026, 10, 16),
        release_id=UUID(frozen["release_id"]),
        execution_profile="full_market",
        activation_cutoff=date(2026, 10, 15),
        deadline_at=NOW,
        member_sha256="a" * 64,
        expected_count=2,
    )
    test_session.add(plan)
    await test_session.flush()
    part = DailyDeliveryPart(
        part_id=uuid7(),
        plan_id=plan.plan_id,
        part_number=1,
        work_item_id="fp1:" + uuid7().hex,
        member_sha256="a" * 64,
        expected_count=2,
    )
    test_session.add(part)
    await test_session.flush()
    for member in frozen["members"]:
        test_session.add(
            DailyDeliveryMember(
                member_id=uuid7(),
                plan_id=plan.plan_id,
                part_id=part.part_id,
                member_key=member["member_key"],
                symbol=member["symbol"],
                provider_symbol=member["provider_symbol"],
                mapping_status="mapped",
            )
        )
    await refresh_plan_summary(test_session, plan.plan_id)
    summaries.append(plan.plan_id)
    await test_session.commit()
    # Daily refresh removes one member. The existing historical request retains both.
    universe.members = universe.members[:1]
    newer = await submit_universe(test_session, universe, allowed_datasets=["hk_equity_eod"])
    await publish_universe(
        test_session,
        newer.release_id,
        UniversePublishRequest(
            evidence_note="Verified changed current list.",
            threshold_exception_approved=True,
        ),
        actor="test-owner",
    )
    await test_session.commit()
    for day in ("2026-10-15", "2026-10-16"):
        claimed = await client.post(
            "/api/v1/source/provider-work/claim",
            headers=headers,
            json={
                "protocol": "provider-work-v1",
                "host_lock_identity": "local:1:22",
                "recover": True,
            },
        )
        assert claimed.status_code == 200, claimed.text
        owner = claimed.json()["work"]
        assert owner["trade_date"] == day
        work_headers = {
            **headers,
            "X-FinDB-Work-Id": owner["work_id"],
            "X-FinDB-Work-Generation": str(owner["generation"]),
            "X-FinDB-Work-Token": owner["token"],
        }
        lease = await client.post("/api/v1/source/historical-backfills/claim", headers=work_headers)
        assert lease.status_code == 200, lease.text
        item = lease.json()
        assert item["universe_snapshot"] == frozen
        manifest = {
            "mode": "canonical",
            "contract": {"schema_id": "market_eod", "schema_version": 2},
            "universe_release_id": frozen["release_id"],
            "members": [
                {
                    "key": m["member_key"],
                    "source_symbol": m["provider_symbol"],
                    "mapping_status": m["mapping_status"],
                }
                for m in frozen["members"]
            ],
        }
        result = await client.post(
            f"/api/v1/source/provider-work/{owner['work_id']}/manifest",
            headers=headers,
            json={"generation": owner["generation"], "token": owner["token"], "manifest": manifest},
        )
        assert result.status_code == 200, result.text
        rows = [
            {
                "symbol": m["symbol"],
                "source_symbol": m["provider_symbol"],
                "currency": "HKD",
                "trade_date": day,
                "open": "10",
                "high": "11" if i == 0 else "1",
                "low": "9",
                "close": "10",
                "volume": 100,
            }
            for i, m in enumerate(frozen["members"])
        ]
        body = {
            "dataset_key": "hk_equity_eod",
            "source": "factset",
            "schema_id": "market_eod",
            "schema_version": 2,
            "request_key": "history:" + item["item_id"],
            "idempotency_key": "history:" + item["item_id"],
            "fetched_at": NOW.isoformat(),
            "delivery": {
                "slot_id": "asia_pacific_markets_window",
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
                    "declared_record_count": 2,
                },
                "data": rows,
            },
        }
        accepted = await client.post(
            "/api/v1/source/ingest",
            headers={**work_headers, "X-FinDB-Work-Member": body["idempotency_key"]},
            json=body,
        )
        assert accepted.status_code == 202, accepted.text
        await _execute_run(test_session, test_engine, UUID(accepted.json()["run_id"]))
        evidence = {
            "version": 2,
            "schema_id": "market_eod",
            "schema_version": 2,
            "trade_date": day,
            "item_id": item["item_id"],
            "request_id": str(request_id),
            "members": [
                {"member_key": rows[0]["symbol"], "outcome": "data"},
                {"member_key": rows[1]["symbol"], "outcome": "invalid"},
            ],
        }
        complete = await client.post(
            f"/api/v1/source/historical-backfills/{item['item_id']}/complete",
            headers=work_headers,
            json={"status": "partial", "lease_token": owner["token"], "result_evidence": evidence},
        )
        assert complete.status_code == 200, complete.text
        replay = await client.post(
            f"/api/v1/source/historical-backfills/{item['item_id']}/complete",
            headers=work_headers,
            json={"status": "partial", "lease_token": owner["token"], "result_evidence": evidence},
        )
        assert replay.status_code == 200 and replay.json() == complete.json(), replay.text
        changed = deepcopy(evidence)
        changed["members"][1]["outcome"] = "no_data"
        rejected = await client.post(
            f"/api/v1/source/historical-backfills/{item['item_id']}/complete",
            headers=work_headers,
            json={"status": "partial", "lease_token": owner["token"], "result_evidence": changed},
        )
        assert rejected.status_code == 409
    from app.models.registry import DailyDeliveryPlanSummary

    for plan_id in summaries:
        stored = await test_session.get(DailyDeliveryPlanSummary, plan_id)
        assert (stored.data_count, stored.missing_count) == (1, 1)
    await test_session.refresh(request)
    assert request.status == "partial" and request.universe_snapshot == frozen
    loaded = await test_session.get(HistoricalBackfillRequest, request_id)
    assert loaded.completed_at is not None
    from app.models.registry import DailyDeliveryMember, DailyDeliveryPlan
    from app.services.full_market import _historical_repairs
    from tests.test_provider_work_prepared_reads import statements

    plan = DailyDeliveryPlan(
        dataset_key="hk_equity_eod", provider="factset", trade_date=date(2026, 10, 16)
    )
    daily_members = [
        DailyDeliveryMember(
            member_key=m["member_key"],
            provider_symbol=m["provider_symbol"],
            mapping_status="mapped",
        )
        for m in frozen["members"]
    ]

    async def repaired(members=daily_members):
        """One part's lookup and the whole plan's find the same writes."""
        whole = await _historical_repairs(test_session, plan, members)
        assert await _historical_repairs(test_session, plan, members, scoped=True) == whole
        return whole

    assert await repaired() == {"00001"}
    # A part of unwritten members never reads the date's runs: their rows are wide and
    # every run of a backfill asks this (#932).
    with statements(test_session) as seen:
        unwritten = daily_members[1:]
        assert await _historical_repairs(test_session, plan, unwritten, scoped=True) == set()
    assert len(seen) == 1 and "ingestion_run" not in seen[0]
    daily_members[0].provider_symbol = "CCCCCC-L"
    assert await repaired() == set()
    # A member the plan froze as a mapping gap has no symbol to hold the work to:
    # the mapped symbol the historical work froze counts, whatever the plan kept.
    daily_members[0].mapping_status = "gap"
    assert await repaired() == {"00001"}
    daily_members[0].provider_symbol = "AAAAAA-L"
    daily_members[0].mapping_status = "mapped"
    plan.trade_date = date(2026, 10, 17)
    assert await repaired() == set()


def test_twelve_data_credentials_cannot_reach_hk():
    """Twelve Data HK stays retired through its catalog scope, not a dataset gate."""
    from app.services.source_clients import SourceProviderScopeError, normalize_provider_scope

    with pytest.raises(SourceProviderScopeError):
        normalize_provider_scope("twelve_data", ["hk_equity_eod"])


@pytest.mark.asyncio
async def test_factset_acquires_without_a_provider_cutover_decision(test_session, monkeypatch):
    await setup(test_session, monkeypatch)
    dataset = await test_session.get(DatasetRegistry, "hk_equity_eod")
    assert "hk_provider_cutover" not in dataset.config
    assert dataset.config["allowed_sources"] == ["factset"]
    request, _ = await historical_backfill.create_request(
        test_session,
        provider="factset",
        dataset_key="hk_equity_eod",
        start_date=date(2026, 10, 19),
        end_date=date(2026, 10, 19),
        request_key="factset-without-cutover",
        created_by="owner",
    )
    assert request.universe_snapshot is not None


@pytest.mark.asyncio
async def test_preview_marks_the_closed_days_creation_skips(test_session, monkeypatch):
    await setup(test_session, monkeypatch)
    # 2026-10-17/18 is a weekend: preview and creation apply the same calendar switch.
    start, end = date(2026, 10, 16), date(2026, 10, 19)
    _, reason, days = await historical_backfill.preview_request(
        test_session,
        provider="factset",
        dataset_key="hk_equity_eod",
        start_date=start,
        end_date=end,
    )
    assert reason is None
    request, _ = await historical_backfill.create_request(
        test_session,
        provider="factset",
        dataset_key="hk_equity_eod",
        start_date=start,
        end_date=end,
        request_key="factset-preview-closed",
        created_by="owner",
    )
    skipped = {item.trade_date for item in request.items if item.status == "skipped_calendar"}
    assert skipped == {date(2026, 10, 17), date(2026, 10, 18)}
    assert {day for day, valid, why in days if not valid and why == "market_closed"} == skipped
    assert all(valid for day, valid, _ in days if day not in skipped)
    # Every date of a current-release request freezes the same members.
    counts = await historical_backfill.preview_member_counts(
        test_session,
        provider="factset",
        dataset_key="hk_equity_eod",
        days=[day for day, valid, _ in days if valid],
    )
    assert set(counts.values()) == {len(request.universe_snapshot["members"])}
    assert set(counts) == {day for day, valid, _ in days if valid}


@pytest.mark.asyncio
async def test_a_current_cohort_date_fetches_only_its_gaps_by_default(test_session, monkeypatch):
    from decimal import Decimal

    from sqlalchemy import select

    from app.models.canonical import Instrument, MarketDataEOD
    from app.models.registry import HistoricalBackfillItem
    from app.utils import uuid7

    await setup(test_session, monkeypatch)
    dataset = await test_session.get(DatasetRegistry, "hk_equity_eod")
    first, second = date(2026, 10, 15), date(2026, 10, 16)
    # FactSet wrote 00001 on the first date; only another provider wrote 00002.
    for symbol, day, source in (("00001", first, "factset"), ("00002", first, "hkex")):
        instrument = await test_session.scalar(
            select(Instrument).where(
                Instrument.market == dataset.market,
                Instrument.asset_class == dataset.asset_class,
                Instrument.symbol == symbol,
            )
        )
        if instrument is None:
            instrument = Instrument(
                instrument_id=uuid7(),
                asset_class=dataset.asset_class,
                market=dataset.market,
                symbol=symbol,
                status="active",
            )
            test_session.add(instrument)
            await test_session.flush()
        test_session.add(
            MarketDataEOD(
                instrument_id=instrument.instrument_id,
                trade_date=day,
                open=Decimal("1"),
                high=Decimal("1"),
                low=Decimal("1"),
                close=Decimal("1"),
                volume=1,
                asof_ts=NOW,
                source=source,
            )
        )
    await test_session.commit()

    assert await historical_backfill.preview_member_counts(
        test_session,
        provider="factset",
        dataset_key="hk_equity_eod",
        days=[first, second],
        today=date(2026, 10, 20),
    ) == {first: 1, second: 2}
    request, _ = await historical_backfill.create_request(
        test_session,
        provider="factset",
        dataset_key="hk_equity_eod",
        start_date=first,
        end_date=second,
        request_key="factset-gaps",
        created_by="owner",
    )
    snapshot = request.universe_snapshot
    assert snapshot["selection"] == {"mode": "gaps"}
    assert snapshot["dates"][first.isoformat()] == {"selected": ["00002"]}
    assert snapshot["dates"][second.isoformat()] == {"selected": ["00001", "00002"]}
    item = await test_session.scalar(
        select(HistoricalBackfillItem).where(
            HistoricalBackfillItem.request_id == request.request_id,
            HistoricalBackfillItem.trade_date == first,
        )
    )
    await test_session.refresh(item, ["request"])
    cohort = await historical_backfill.frozen_cohort(test_session, item)
    # The Fetcher receives the date's gap only, and knows the list is narrowed.
    assert [member["member_key"] for member in cohort["members"]] == ["00002"]
    assert cohort["selection"] == "gaps" and "dates" not in cohort

    # A chosen code fetches whatever is stored; an unknown one is refused.
    chosen, _ = await historical_backfill.create_request(
        test_session,
        provider="factset",
        dataset_key="hk_equity_eod",
        start_date=first,
        end_date=first,
        request_key="factset-chosen",
        created_by="owner",
        symbols=["00001"],
    )
    assert chosen.universe_snapshot["dates"][first.isoformat()] == {"selected": ["00001"]}
    with pytest.raises(historical_backfill.HistoricalBackfillError, match="09999"):
        await historical_backfill.create_request(
            test_session,
            provider="factset",
            dataset_key="hk_equity_eod",
            start_date=first,
            end_date=first,
            request_key="factset-unknown",
            created_by="owner",
            symbols=["09999"],
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["summary", "stock"])
async def test_an_exchange_table_date_is_a_gap_until_its_publication(test_session, kind):
    from app.models.institutional_flow import InstitutionalFlowPublication
    from app.utils import uuid7

    await seed_datasets(test_session)
    day = date(2026, 10, 15)
    dataset_key = f"tw_twse_institutional_{kind}"
    members = [{"member_key": "TWSE", "symbol": "TWSE", "mapping_status": "mapped"}]

    async def selected() -> list[str]:
        return await historical_backfill._select_members(
            test_session,
            provider="twse",
            dataset_key=dataset_key,
            day=day,
            candidates=members,
            symbols=None,
        )

    assert await selected() == ["TWSE"]
    test_session.add(
        InstitutionalFlowPublication(
            publication_id=uuid7(),
            kind=kind,
            board="TWSE",
            trade_date=day,
            dataset_key=dataset_key,
            source="twse",
            source_symbol=None,
            source_fetched_at=NOW,
            source_raw_sha256="c" * 64,
            rows_sha256="d" * 64 if kind == "stock" else None,
            row_count=1,
            created_at=NOW,
            updated_at=NOW,
        )
    )
    await test_session.flush()
    # The day's table is stored: the date has nothing left to fetch.
    assert await selected() == []


@pytest.mark.asyncio
async def test_a_member_hkex_proved_not_trading_is_no_gap(test_session, monkeypatch):
    from app.models.registry import HistoricalBackfillItem
    from app.utils import uuid7

    await setup(test_session, monkeypatch)
    day = date(2026, 10, 15)
    sha = "a" * 64
    # An HKEX historical date recorded 00002 absent from both boards' reports; a
    # FactSet completion cites that report, so the date need not ask FactSet again.
    hkex = HistoricalBackfillRequest(
        request_id=uuid7(),
        request_key="hkex-official-history",
        provider="hkex",
        dataset_key="hk_equity_official_eod",
        market="HK",
        start_date=day,
        end_date=day,
        created_by="owner",
        status="completed",
    )
    hkex.items = [
        HistoricalBackfillItem(
            item_id=uuid7(),
            trade_date=day,
            status="completed",
            result_evidence={
                "version": 2,
                "schema_id": "exchange_daily_quote",
                "schema_version": 1,
                "trade_date": day.isoformat(),
                "members": [
                    {
                        "member_key": "00002",
                        "outcome": "no_data",
                        "raw": {
                            "ref": "r2://"
                            + "b" * 32
                            + f"/raw/hkex/hk_equity_official_eod/x/{sha}.htm.gz",
                            "sha256": sha,
                        },
                    }
                ],
            },
        )
    ]
    test_session.add(hkex)
    await test_session.commit()

    assert await historical_backfill.preview_member_counts(
        test_session,
        provider="factset",
        dataset_key="hk_equity_eod",
        days=[day],
        today=date(2026, 10, 20),
    ) == {day: 1}
    request, _ = await historical_backfill.create_request(
        test_session,
        provider="factset",
        dataset_key="hk_equity_eod",
        start_date=day,
        end_date=day,
        request_key="factset-cited",
        created_by="owner",
    )
    assert request.universe_snapshot["dates"][day.isoformat()] == {"selected": ["00001"]}
