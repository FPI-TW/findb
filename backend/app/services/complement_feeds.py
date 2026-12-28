"""Two providers' feeds of one market that fill each other's gaps (#852, #932).

No provider has a daily row for every US listing. FMP's whole-market end-of-day file
(``us_equity_fmp_eod``) lacks about a dozen small listings a day, and Twelve Data
(``us_equity_eod``) lacks the symbols its catalogue cannot map and the listings it
serves no new bar for. Both write the same ``market_data_eod`` rows under one source
precedence, in which FMP ranks first: a Twelve Data row never replaces an FMP one.

The primary of a date is the feed that planned it: the daily plan, its list and its
completeness are that feed's. The other feed is the date's complement. It fetches
only the members the date still has no row and no proof for, from the primary's
release for that date (mapping gaps included, under its own spelling of each symbol),
and the primary's plan counts a member it wrote as data, as FactSet cites HKEX's halt
records (``official_halts``). Twelve Data planned the dates up to the switch (#932)
and FMP the dates since, so the pair is listed in both directions: a plan of either
era keeps counting the rows its complement wrote. Only a feed the catalog acquires
daily has new plans, so only its complement is scheduled (``complement_backfill``).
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
    # Legacy reverse direction only. Twelve Data runs at a fixed Taipei time.
    lead: timedelta | None

    @property
    def feed(self) -> tuple[str, str]:
        return self.provider, self.dataset_key


def _hyphenated(symbol: str) -> str:
    """FMP writes class shares with a hyphen: BRK.B is BRK-B."""
    return symbol.replace(".", "-")


def _unchanged(symbol: str) -> str:
    """Twelve Data writes a US symbol as the exchanges list it: BRK.B."""
    return symbol


# A feed that plans dates and the feed that fills the gaps of those dates.
COMPLEMENT_FEEDS: dict[tuple[str, str], Complement] = {
    ("twelve_data", "us_equity_eod"): Complement(
        provider="fmp",
        dataset_key="us_equity_fmp_eod",
        reason="fmp_complement",
        symbol=_hyphenated,
        # After Twelve Data's last no-data round, 30 minutes before the deadline.
        lead=timedelta(minutes=15),
    ),
    ("fmp", "us_equity_fmp_eod"): Complement(
        provider="twelve_data",
        dataset_key="us_equity_eod",
        reason="twelve_data_complement",
        symbol=_unchanged,
        lead=None,
    ),
}
# HK uses each provider's own current release, never symbol translation
# (FactSet requires a frozen listing id). Only actual writes repair the other plan.
HK_REPAIRS = {
    ("fmp", "hk_equity_fmp_eod"): ("factset", "hk_equity_eod"),
    ("factset", "hk_equity_eod"): ("fmp", "hk_equity_fmp_eod"),
}

_COMPLETED_RUNS = ("completed", "completed_with_errors")


def complement_of(provider: str, dataset_key: str) -> Complement | None:
    """The feed that fills this primary feed's gaps, if any."""
    return COMPLEMENT_FEEDS.get((provider, dataset_key))


def complemented_feed(provider: str, dataset_key: str) -> tuple[str, str] | None:
    """The feed whose dates this feed fills, and may borrow a release from."""
    if (provider, dataset_key) in HK_REPAIRS:
        return HK_REPAIRS[provider, dataset_key]
    return next(
        (
            primary
            for primary, complement in COMPLEMENT_FEEDS.items()
            if complement.feed == (provider, dataset_key)
        ),
        None,
    )


def release_datasets(dataset_key: str) -> list[str]:
    """The datasets whose releases list this dataset's members: its own, and those it fills."""
    return [
        dataset_key,
        *(
            primary[1]
            for primary, complement in COMPLEMENT_FEEDS.items()
            if complement.dataset_key == dataset_key
        ),
    ]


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
    repair = complement.feed if complement else HK_REPAIRS.get((provider, dataset_key))
    if repair is None or feed is None or not keys:
        return set()
    rows = await db.scalars(
        select(Instrument.symbol)
        .join(MarketDataEOD, MarketDataEOD.instrument_id == Instrument.instrument_id)
        .join(IngestionRun, IngestionRun.run_id == MarketDataEOD.run_id)
        .where(
            MarketDataEOD.trade_date == trade_date,
            MarketDataEOD.source == repair[0],
            IngestionRun.dataset_key == repair[1],
            IngestionRun.status.in_(_COMPLETED_RUNS),
            Instrument.market == feed.market,
            Instrument.asset_class == feed.asset_class,
            Instrument.symbol.in_(sorted(keys)),
        )
    )
    return set(rows) & keys
