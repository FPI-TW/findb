"""Full FMP refetches can replace a legacy HK bar only after HKEX verification."""

from decimal import Decimal

import pytest
from sqlalchemy import select

from app.api.v1.source import get_run_status
from app.execution_profiles import scheduler_key
from app.models.canonical import MarketDataEOD
from app.models.provider_work import ProviderWork, ProviderWorkReceipt
from app.models.registry import DeliveryMemberEvidence, IngestionRun, SchedulerDataset
from app.schemas.admin import PatchEODRequest
from app.schemas.eod_completion import EODCompletionEvidence
from app.services.admin import patch_eod_record
from app.services.eod_completion import validate_eod_completion
from app.services.historical_backfill import create_request
from app.services.official_halts import HK_FMP
from tests import test_eod_field_correction as legacy
from tests.test_full_market import DAY, _activated_plan, _dataset
from tests.test_hk_t3 import ingest, setup


async def _legacy(db, monkeypatch):
    await _dataset(db, "hk_equity_eod")
    monkeypatch.setattr(legacy, "DAY", DAY)
    return await legacy.write_provider(db, legacy.provider_row(symbol="00001"))


async def _work(db, scope):
    request, existing = await create_request(
        db,
        provider="fmp",
        dataset_key=HK_FMP,
        start_date=DAY,
        end_date=DAY,
        request_key=f"test-hk-overwrite-{scope}",
        created_by="owner",
        member_scope=scope,
        symbols=["00001"] if scope == "symbols" else None,
        today=DAY,
    )
    assert not existing
    return (
        await db.scalars(
            select(ProviderWork).where(
                ProviderWork.stable_key == f"historical:{request.items[0].item_id}"
            )
        )
    ).one()


@pytest.mark.parametrize("scope", ["all", "symbols", "gaps", "manual", "invalid"])
async def test_hk_historical_overwrite_and_source_confirmation(test_session, monkeypatch, scope):
    db = test_session
    await setup(db, monkeypatch, count=1)
    work = await _work(db, scope if scope in ("symbols", "gaps") else "all")
    work_id = work.work_id
    work.manifest = {
        "mode": "canonical",
        "contract": {"schema_id": "market_eod", "schema_version": 2},
        "members": [{"key": "00001", "source_symbol": "0001.HK", "mapping_status": "mapped"}],
    }
    # The old price can also arrive after the gaps request was frozen.
    previous = await _legacy(db, monkeypatch)
    prior = (await db.scalars(select(MarketDataEOD))).one()
    if scope == "manual":
        await patch_eod_record(
            db,
            prior.instrument_id,
            DAY,
            PatchEODRequest(close=Decimal("343.90"), correction_reason="verified close"),
            "admin-key",
        )
    result = await ingest(db, work_id, open="3450" if scope == "invalid" else "345")
    db.expire_all()
    row = (await db.scalars(select(MarketDataEOD))).one()
    run_id = await db.scalar(
        select(ProviderWorkReceipt.run_id).where(ProviderWorkReceipt.work_id == work_id)
    )
    status = await get_run_status(run_id, db=db)
    written = await db.scalar(
        select(DeliveryMemberEvidence.member_key).where(DeliveryMemberEvidence.run_id == run_id)
    )
    if scope != "invalid":
        # Fetcher reports a skipped write as missing. A prior provider's
        # confirmed row can cover the date, but never prove this run wrote it.
        evidence = EODCompletionEvidence.model_validate(
            {
                "version": 2,
                "schema_id": "market_eod",
                "schema_version": 2,
                "trade_date": DAY,
                "members": [
                    {"member_key": "00001", "outcome": "data" if scope == "all" else "missing"}
                ],
            }
        )
        proof = await validate_eod_completion(
            db,
            await db.get(ProviderWork, work_id),
            [await db.get(IngestionRun, run_id)],
            evidence,
            outcome="completed",
        )
        assert proof["data"] == (["00001"] if scope == "all" else [])
        assert not proof["gaps"] and not proof["no_data"]
    if scope == "all":
        assert (result.success_records, result.precedence_rejected_records) == (1, 0)
        assert not status.precedence_rejected and written == "00001"
        assert (row.source, row.run_id, row.open) == ("fmp", run_id, 345)
        assert {field: getattr(row, field) for field in legacy.QUOTED} == legacy.QUOTED
        assert row.field_sources == dict.fromkeys(legacy.QUOTED, "hkex")
    else:
        assert (row.source, row.run_id, row.open) == ("factset", previous, 350)
        assert written is None
        if scope == "invalid":
            assert result.failed_records == 1 and not status.precedence_rejected
            assert "HK_OPEN_SCALE" in status.dq_error_types
        else:
            assert (
                status.status,
                status.total_records,
                status.success_records,
                status.failed_records,
            ) == ("completed", 1, 0, 0)
            assert status.precedence_rejected and result.precedence_rejected_records == 1
            if scope == "manual":
                assert row.close == Decimal("343.90")


async def test_pre_coverage_unverified_refetch_cannot_replace_legacy(test_session, monkeypatch):
    db = test_session
    await _activated_plan(db, HK_FMP, count=1)
    db.add(SchedulerDataset(scheduler_key=scheduler_key("fmp"), dataset_key=HK_FMP))
    await db.commit()
    work = await _work(db, "all")
    work_id = work.work_id
    previous = await _legacy(db, monkeypatch)
    result = await ingest(db, work_id, volume=41094469)
    assert result.precedence_rejected_records == 1
    assert await db.scalar(select(MarketDataEOD.run_id)) == previous
