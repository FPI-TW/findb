"""A second provider's feed that fills a primary feed's gaps for the same market (#852).

Twelve Data leaves some US listings without a daily row: symbols its catalogue cannot
map, listings it serves no new bar for after every retry, and members still failing
at the deadline. FMP's whole-market end-of-day file has most of them. Its own dataset
``us_equity_fmp_eod`` fetches, per date, only the members the Twelve Data date has no
result for, and writes them to the same ``market_data_eod`` rows. Both datasets
declare one source precedence, in which FMP ranks first: a Twelve Data row never
replaces an FMP one, and the complement leaves Twelve Data's rows alone only because
it is asked for no member that has a row.

The complement feed has no universe of its own. A date borrows the primary feed's
release for that date, mapping gaps included, since FMP lists symbols Twelve Data
cannot. The primary feed then counts a member the complement wrote as data, as
FactSet cites HKEX's halt records (``official_halts``); every other rule of either
feed stays its own.

Which feed is the primary is a table entry, not a rule: each pair names its
complement, the complement provider's spelling of a symbol, the reason a member it
wrote records, and how long before the primary's deadline it runs (#932).
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.canonical import Instrument, MarketDataEOD
from app.models.registry import IngestionRun
from app.services.provider_metadata import catalog_feed


@dataclass(frozen=True)
class Complement:
    """The feed that fills a primary feed's gaps, and how."""

    provider: str
    dataset_key: str
    # The state reason a primary member counted by this feed's row records.
    reason: str
    # This provider's symbol of a canonical one.
    symbol: Callable[[str], str]
    # How long before the primary plan's deadline a date is queued; see
    # ``complement_backfill``.
    lead: timedelta

    @property
    def feed(self) -> tuple[str, str]:
        return self.provider, self.dataset_key


def _hyphenated(symbol: str) -> str:
    """FMP writes class shares with a hyphen: BRK.B is BRK-B."""
    return symbol.replace(".", "-")


# A primary feed and the feed that fills its gaps.
COMPLEMENT_FEEDS: dict[tuple[str, str], Complement] = {
    ("twelve_data", "us_equity_eod"): Complement(
        provider="fmp",
        dataset_key="us_equity_fmp_eod",
        reason="fmp_complement",
        symbol=_hyphenated,
        # After Twelve Data's last no-data round, 30 minutes before the deadline.
        lead=timedelta(minutes=15),
    ),
}
_COMPLETED_RUNS = ("completed", "completed_with_errors")


def complement_of(provider: str, dataset_key: str) -> Complement | None:
    """The feed that fills this primary feed's gaps, if any."""
    return COMPLEMENT_FEEDS.get((provider, dataset_key))


def complemented_feed(provider: str, dataset_key: str) -> tuple[str, str] | None:
    """The primary feed this complement feed borrows members from and fills."""
    return next(
        (
            primary
            for primary, complement in COMPLEMENT_FEEDS.items()
            if complement.feed == (provider, dataset_key)
        ),
        None,
    )


def release_dataset(dataset_key: str) -> str:
    """The dataset whose releases list this dataset's members: a complement borrows its primary's."""
    return next(
        (
            primary[1]
            for primary, complement in COMPLEMENT_FEEDS.items()
            if complement.dataset_key == dataset_key
        ),
        dataset_key,
    )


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
    rows = await db.scalars(
        select(Instrument.symbol)
        .join(MarketDataEOD, MarketDataEOD.instrument_id == Instrument.instrument_id)
        .join(IngestionRun, IngestionRun.run_id == MarketDataEOD.run_id)
        .where(
            MarketDataEOD.trade_date == trade_date,
            MarketDataEOD.source == complement.provider,
            IngestionRun.dataset_key == complement.dataset_key,
            IngestionRun.status.in_(_COMPLETED_RUNS),
            Instrument.market == feed.market,
            Instrument.asset_class == feed.asset_class,
            Instrument.symbol.in_(sorted(keys)),
        )
    )
    return set(rows) & keys
