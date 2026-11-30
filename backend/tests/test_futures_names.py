"""Futures product instruments take FinDB's display name; a name is filled, never replaced."""

import pytest
from sqlalchemy import select

from app.models.canonical import Instrument
from app.services.futures_names import FUTURES_PRODUCT_NAMES, futures_product_name
from app.services.ingestion import IngestionService
from app.services.normalize.contracts import FuturesEODContractNormalizer
from app.services.serve import FUTURES_PRODUCTS
from app.utils import utc_now, uuid7
from tests.test_full_market import DAY, _dataset, _quote


async def _write(db, dataset, *rows) -> None:
    run = await IngestionService(db).create_ingestion_run(
        dataset.dataset_key,
        source="taifex",
        schema_id="futures_eod",
        schema_version=1,
        batch_data_date=DAY,
    )
    await FuturesEODContractNormalizer(db, dataset.config).process(
        {"data": list(rows)}, run.run_id, commit=False
    )


def test_every_served_product_is_named() -> None:
    assert set(FUTURES_PRODUCT_NAMES) == FUTURES_PRODUCTS
    assert futures_product_name(" tx ") == "臺股期貨"
    assert futures_product_name("XX") is None


@pytest.mark.asyncio
async def test_a_new_product_instrument_is_named(test_session) -> None:
    dataset = await _dataset(test_session)
    await _write(test_session, dataset, _quote())
    instrument = await test_session.scalar(
        select(Instrument).where(Instrument.symbol == "TX", Instrument.asset_class == "future")
    )
    assert instrument is not None and instrument.name == "臺股期貨"


@pytest.mark.asyncio
@pytest.mark.parametrize(("existing", "expected"), [(None, "臺股期貨"), ("台指期", "台指期")])
async def test_an_existing_product_name_is_only_filled(test_session, existing, expected) -> None:
    dataset = await _dataset(test_session)
    instrument = Instrument(
        instrument_id=uuid7(),
        market="TW",
        asset_class="future",
        symbol="TX",
        name=existing,
        currency="TWD",
        status="active",
        created_at=utc_now(),
        updated_at=utc_now(),
    )
    test_session.add(instrument)
    await test_session.commit()
    await _write(test_session, dataset, _quote())
    await test_session.refresh(instrument)
    assert instrument.name == expected
