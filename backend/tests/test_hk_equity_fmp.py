"""#1012: no provisional HK bar reaches Serve, even when Fetcher checks are bypassed."""

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models.canonical import MarketDataEOD, MarketDataEODFlag
from app.models.registry import DatasetRegistry, DeliveryMemberEvidence
from app.services.ingestion import IngestionService
from app.services.normalize.contracts import MarketEODV2ContractNormalizer
from app.services.official_halts import HK_FMP, hk_statuses
from app.services.serve import _open_bar_flags
from scripts.seed_data import DATASETS
from tests.test_eod_field_correction import QUOTED, provider_row
from tests.test_exchange_daily_quote import DAY, FETCHED, deliver, quote, seed_dataset, stub_stores


@pytest.fixture
async def hk(test_session, monkeypatch):
    await seed_dataset(test_session)
    test_session.add(DatasetRegistry(**next(x for x in DATASETS if x["dataset_key"] == HK_FMP)))
    await test_session.commit()
    return stub_stores(monkeypatch)


async def write(db, day=DAY, *, historical=False, **changes):
    mode = "backfill" if historical else "incremental"
    run = await IngestionService(db).create_ingestion_run(
        HK_FMP,
        source="fmp",
        raw_records=1,
        schema_id="market_eod",
        schema_version=2,
        batch_data_date=day,
        delivery_mode=mode,
    )
    await db.commit()
    config = next(x["config"] for x in DATASETS if x["dataset_key"] == HK_FMP)
    normalizer = MarketEODV2ContractNormalizer(
        db, {**config, "_ingest_source": "fmp", "_ingest_fetched_at": FETCHED}
    )
    row = provider_row(source_symbol="0700.HK", trade_date=day.isoformat(), **changes)
    return await normalizer.process(
        {
            "batch": {
                "data_date": day.isoformat(),
                "delivery_mode": mode,
                "declared_record_count": 1,
            },
            "data": [row],
        },
        run.run_id,
    )


async def test_missing_official_quote_blocks_daily_and_recent_history(test_session, hk):
    for historical in (False, True):
        result = await write(test_session, historical=historical)
        assert "HKEX_PENDING" in {i.issue_type for i in result.dq_issues}
    assert await test_session.scalar(select(MarketDataEOD)) is None
    assert await test_session.scalar(select(DeliveryMemberEvidence)) is None


async def test_status_and_overlay_are_member_scoped(test_session, hk):
    await deliver(
        test_session, hk, [quote(), quote("00005", volume=0, turnover=0, trading_status="no_trade")]
    )
    assert await hk_statuses(test_session, DAY, {"00700", "00005", "09999"}, historical=False) == {
        "00700": "traded",
        "00005": "no_trade",
        "09999": "pending",
    }
    assert await test_session.scalar(select(MarketDataEOD)) is None
    for _ in range(2):
        result = await write(test_session, volume=0)
        assert result.success_records == 1, result.dq_issues
    row = (await test_session.scalars(select(MarketDataEOD))).one()
    assert row.source == "fmp" and row.open == Decimal("350")
    assert {k: getattr(row, k) for k in QUOTED} == QUOTED
    assert row.field_sources == dict.fromkeys(QUOTED, "hkex")
    assert await test_session.scalar(
        select(DeliveryMemberEvidence).where(DeliveryMemberEvidence.run_id == row.run_id)
    )


@pytest.mark.parametrize(
    "values,issue",
    [
        ({"open": "3500"}, "HK_OPEN_SCALE"),
        ({"currency": "USD"}, "HK_IDENTITY_MISMATCH"),
        ({}, "HKEX_NOT_TRADING"),
    ],
)
async def test_rejects_untrustworthy_bar(test_session, hk, values, issue):
    official = quote() if values else quote(trading_status="no_trade", volume=0, turnover=0)
    await deliver(test_session, hk, [official])
    result = await write(test_session, **values)
    assert issue in {i.issue_type for i in result.dq_issues}
    assert await test_session.scalar(select(MarketDataEOD)) is None


async def test_history_flag_is_idempotent_and_clears_only_after_official_data(test_session, hk):
    day = date(2026, 9, 28)
    assert (await write(test_session, day)).failed_records == 1
    for volume in (None, 0):
        assert (await write(test_session, day, historical=True, volume=volume)).failed_records == 1
    for _ in range(2):
        assert (await write(test_session, day, historical=True)).success_records == 1
    row = (await test_session.scalars(select(MarketDataEOD))).one()
    key = (row.instrument_id, day)
    assert await _open_bar_flags(test_session, [key]) == {key: ["hkex_unverified"]}
    await deliver(test_session, hk, [quote(trade_date=day.isoformat())], day=day)
    assert await _open_bar_flags(test_session, [key]) == {}
    assert (await test_session.scalars(select(MarketDataEODFlag))).one().resolved_at
    result = await write(
        test_session, date(2026, 9, 25), historical=True, open="34", high="35", low="33", close="34"
    )
    assert "HK_HISTORY_PRICE_JUMP" in {i.issue_type for i in result.dq_issues}


async def test_partial_archive_does_not_authorize_early_history(test_session, hk):
    day = date(2026, 9, 28)
    await deliver(test_session, hk, [quote("00005", trade_date=day.isoformat())], day=day)
    assert await hk_statuses(test_session, day, {"00700"}, historical=True) == {"00700": "pending"}
    assert (await write(test_session, day, historical=True)).failed_records == 1


async def test_factset_manual_selection_only_fetches_gaps(test_session, hk):
    from app.services.complement_feeds import complement_written
    from app.services.historical_backfill import _select_members

    await deliver(test_session, hk, [quote()])
    assert (await write(test_session)).success_records == 1
    args = dict(provider="factset", dataset_key="hk_equity_eod")
    if not await test_session.get(DatasetRegistry, args["dataset_key"]):
        test_session.add(
            DatasetRegistry(**next(x for x in DATASETS if x["dataset_key"] == args["dataset_key"]))
        )
        await test_session.commit()
    keys = ["00700", "00005"]
    assert await complement_written(test_session, **args, trade_date=DAY, keys=set(keys)) == {
        "00700"
    }
    candidates = [{"member_key": key, "symbol": key} for key in keys]
    for symbols in (None, keys):
        assert await _select_members(
            test_session, **args, day=DAY, candidates=candidates, symbols=symbols
        ) == ["00005"]


async def test_rmb_unavailable_requires_traded_cny_and_scoped_absence(test_session, hk):
    from app.schemas.eod_completion import EODCompletionEvidence
    from app.services.eod_completion import unavailable_members
    from app.services.official_halts import rmb_counter_gaps

    db = test_session
    await deliver(
        db,
        hk,
        [
            quote("80020", currency="CNY"),
            quote("80388", currency="CNY"),
            quote("80883", currency="CNY"),
            quote("80941", currency="CNY", trading_status="no_trade", volume=0, turnover=0),
            quote("80992"),
            quote("02986"),
        ],
    )
    digest = "a" * 64
    raw = {"ref": f"r2://{'b' * 32}/fmp/{HK_FMP}/{digest}.json", "sha256": digest}
    evidence = EODCompletionEvidence.model_validate(
        {
            "version": 2,
            "schema_id": "market_eod",
            "schema_version": 2,
            "trade_date": DAY,
            "members": [
                {"member_key": key, "outcome": "missing", "reason": "no_source_row", "raw": raw}
                for key in ("80020", "80941", "80992", "02986", "82388")
            ]
            + [
                {"member_key": "80388", "outcome": "missing"},
                {
                    "member_key": "80883",
                    "outcome": "invalid",
                    "reason": "row_structure_invalid",
                    "raw": raw,
                },
            ],
        }
    )
    assert await unavailable_members(
        db, provider="fmp", dataset_key=HK_FMP, evidence=evidence, current_release=True
    ) == {"80020": "rmb_counter_missing"}
    assert not await rmb_counter_gaps(
        db, provider="factset", dataset_key="hk_equity_eod", trade_date=DAY, absent={"80020"}
    )


def test_comparison_distinguishes_quiet_missing_and_scale_errors():
    from scripts.compare_hk_equity import metric

    first, second, third = [(DAY.isoformat(), code) for code in (1, 2, 3)]
    official = {
        first: {"shares": 0},
        second: {"shares": 1},
        third: {"shares": 1, "high": 10, "low": 8},
    }
    assert metric(
        {first: {"volume": 4}, third: {"open": 100, "volume": 0}}, official, {third: 10}
    ) == {
        "traded": 2,
        "covered": 1,
        "zero_volume": 1,
        "missing": 1,
        "false_volume": 1,
        "open_scale": 1,
        "open_pairs": 1,
        "open_diff_gt_005": 1,
    }


def test_temporary_counters_are_diagnostic_only_and_date_bounded():
    from scripts.compare_hk_equity import metric

    day = "2026-12-29"
    quote = {"currency": "HKD", "shares": 20, "low": 1, "high": 2, "close": 2}
    bar = {"volume": 20, "open": 1, "low": 1, "high": 2, "close": 2}
    quotes = {
        (day, 2931): quote,
        (day, 2901): quote,
        (day, 2994): quote,
        (day, 2986): quote,  # rights
        (day, 80020): {**quote, "currency": "CNY"},
        (day, 80388): {**quote, "currency": "CNY"},
        ("2026-12-30", 2931): quote,  # parallel
        ("2026-12-14", 2931): quote,
    }
    rows = {(day, 348): bar, (day, 1549): {**bar, "volume": 0}, (day, 80388): bar}
    assert metric(rows, quotes, {}) == {
        "traded": 8,
        "missing": 6,
        "rmb_counter_missing": 1,
        "covered": 1,
        "exact": 1,
        "original_match": 1,
        "original_mismatch": 1,
        "original_missing": 1,
    }


async def test_official_status_requires_fence_scope_and_frozen_members(
    test_session, hk, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from app.api.v1 import provider_work as route
    from app.utils import uuid7

    work = SimpleNamespace(dataset_key=HK_FMP, kind="daily", trade_date=DAY, manifest=None)
    body = route.FenceRequest(token=uuid7(), generation=1)
    work_id = uuid7()
    fence = AsyncMock(return_value=(work, None, None))
    monkeypatch.setattr(route.service, "fence", fence)
    datasets = []
    monkeypatch.setattr(route, "scope", lambda db: ("fmp", datasets))
    with pytest.raises(HTTPException) as denied:
        await route.official_status(work_id, body, test_session)
    assert denied.value.status_code == 403
    datasets.append(HK_FMP)
    with pytest.raises(HTTPException) as unfrozen:
        await route.official_status(work_id, body, test_session)
    assert unfrozen.value.status_code == 409
    work.manifest = {"members": [{"key": "00700"}]}
    assert await route.official_status(work_id, body, test_session) == {
        "statuses": {"00700": "pending"}
    }
    fence.assert_awaited_with(
        test_session, provider="fmp", work_id=work_id, generation=1, token=body.token
    )


def test_factset_is_repair_only():
    from app.services import historical_backfill
    from app.services.provider_metadata import acquisition_feed

    assert acquisition_feed("factset", "hk_equity_eod") is None
    assert acquisition_feed("fmp", HK_FMP)
    with pytest.raises(historical_backfill.HistoricalBackfillScopeError):
        historical_backfill.resolve_member_scope("factset", "hk_equity_eod", None, "all")


async def test_hk_migration_managed_source_scope_and_roundtrip():
    from sqlalchemy import text

    from scripts.preflight_catalog_schedule import migration_module
    from tests.migration_database import get_active_migration_database_factory, run_alembic
    from tests.test_fmp_corporate_action_feed_migration import _client, _scopes

    module = migration_module()
    assert module.revision == "d5a1f7c38902"
    config = next(x["config"] for x in DATASETS if x["dataset_key"] == HK_FMP)
    assert module.CONFIG == config
    async with get_active_migration_database_factory().clone("741a8915182d", "hk_fmp") as (
        url,
        engine,
    ):
        await run_alembic(url, module.down_revision)
        async with engine.begin() as db:
            await _client(db, "managed", module.PREVIOUS_SCOPE)
            await _client(db, "narrow", ["hk_index_eod"])
        await run_alembic(url, module.revision)
        scopes = await _scopes(engine)
        assert scopes["managed"] == module.STAGED_SCOPE and scopes["narrow"] == ["hk_index_eod"]
        async with engine.connect() as db:
            assert (
                await db.scalar(
                    text("SELECT config FROM dataset_registry WHERE dataset_key=:key"),
                    {"key": HK_FMP},
                )
                == config
            )
        await run_alembic(url, module.down_revision, command="downgrade")
        assert (await _scopes(engine))["managed"] == module.PREVIOUS_SCOPE
