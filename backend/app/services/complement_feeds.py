"""A second provider's feed that fills a primary feed's gaps for the same market (#852).

Twelve Data leaves some US listings without a daily row: symbols its catalogue cannot
map, listings it serves no new bar for after every retry, and members still failing
at the deadline. FMP's whole-market end-of-day file has most of them. Its own dataset
``us_equity_fmp_eod`` fetches, per date, only the members the Twelve Data date has no
result for, and writes them to the same ``market_data_eod`` rows below Twelve Data in
source precedence: a later Twelve Data row replaces an FMP one, never the reverse.

The complement feed has no universe of its own. A date borrows the primary feed's
release for that date, mapping gaps included, since FMP lists symbols Twelve Data
cannot. The primary feed then counts a member the complement wrote as data, as
FactSet cites HKEX's halt records (``official_halts``); every other rule of either
feed stays its own.
"""

from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.canonical import Instrument, MarketDataEOD
from app.models.registry import IngestionRun
from app.services.provider_metadata import catalog_feed

# A primary feed and the feed that fills its gaps.
COMPLEMENT_FEEDS: dict[tuple[str, str], tuple[str, str]] = {
    ("twelve_data", "us_equity_eod"): ("fmp", "us_equity_fmp_eod"),
}
# The state reason a primary member counted by the complement's row records.
COMPLEMENT_REASON = "fmp_complement"
_COMPLETED_RUNS = ("completed", "completed_with_errors")


def complement_of(provider: str, dataset_key: str) -> tuple[str, str] | None:
    """The feed that fills this primary feed's gaps, if any."""
    return COMPLEMENT_FEEDS.get((provider, dataset_key))


def complemented_feed(provider: str, dataset_key: str) -> tuple[str, str] | None:
    """The primary feed this complement feed borrows members from and fills."""
    return next(
        (
            primary
            for primary, complement in COMPLEMENT_FEEDS.items()
            if complement == (provider, dataset_key)
        ),
        None,
    )


def release_dataset(dataset_key: str) -> str:
    """The dataset whose releases list this dataset's members: a complement borrows its primary's."""
    return next(
        (
            primary[1]
            for primary, complement in COMPLEMENT_FEEDS.items()
            if complement[1] == dataset_key
        ),
        dataset_key,
    )


def complement_symbol(symbol: str) -> str:
    """The complement provider's symbol of a canonical one: FMP writes class shares with a hyphen."""
    return symbol.replace(".", "-")


async def complement_written(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    trade_date: date,
    keys: set[str],
) -> set[str]:
    """The given primary members whose row for the date the complement feed wrote.

    A member key is its canonical symbol. The row must still be the complement's: a
    primary row that replaced it already counts as the primary's own.
    """
    complement = complement_of(provider, dataset_key)
    feed = catalog_feed(provider, dataset_key)
    if complement is None or feed is None or not keys:
        return set()
    complement_provider, complement_dataset = complement
    rows = await db.scalars(
        select(Instrument.symbol)
        .join(MarketDataEOD, MarketDataEOD.instrument_id == Instrument.instrument_id)
        .join(IngestionRun, IngestionRun.run_id == MarketDataEOD.run_id)
        .where(
            MarketDataEOD.trade_date == trade_date,
            MarketDataEOD.source == complement_provider,
            IngestionRun.dataset_key == complement_dataset,
            IngestionRun.status.in_(_COMPLETED_RUNS),
            Instrument.market == feed.market,
            Instrument.asset_class == feed.asset_class,
            Instrument.symbol.in_(sorted(keys)),
        )
    )
    return set(rows) & keys
