"""Owner-confirmed ticker changes (#919).

A company that changes its ticker becomes a second instrument: FinDB keys an
instrument by market and symbol, so nothing links the old series to the new
one.  A record links them from the first trade date under the new symbol, with
the evidence the Owner relied on (a filing, an exchange notice).  Both
instruments stay as they are; nothing here moves or merges rows.

Among live records an instrument has at most one successor and one predecessor,
and effective dates rise along a chain, so following successors never returns
to where it started and a symbol resolves to one series on any date.  A record that turns out wrong is retired,
never deleted.
"""

from datetime import date
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from app.models.canonical import Instrument, SymbolChange
from app.services.serve_selectors import normalize_symbol
from app.utils import utc_now
from app.vocabulary import normalize_market


class SymbolChangeError(ValueError):
    """A record that cannot stand as asked."""


class SymbolChangeNotFoundError(SymbolChangeError):
    """An instrument or record the request names does not exist."""


class SymbolChangeConflictError(SymbolChangeError):
    """The request contradicts a live record."""


def _live():
    return SymbolChange.retired_at.is_(None)


async def _instrument(db: AsyncSession, asset_class: str, market: str, symbol: str) -> Instrument:
    row = await db.scalar(
        select(Instrument).where(
            Instrument.asset_class == asset_class,
            Instrument.market == market,
            Instrument.symbol == symbol,
        )
    )
    if row is None:
        raise SymbolChangeNotFoundError(f"{market}:{symbol} ({asset_class}) is not an instrument")
    return row


async def _live_from(db: AsyncSession, instrument_id: UUID) -> SymbolChange | None:
    return await db.scalar(
        select(SymbolChange).where(SymbolChange.predecessor_id == instrument_id, _live())
    )


async def _live_to(db: AsyncSession, instrument_id: UUID) -> SymbolChange | None:
    return await db.scalar(
        select(SymbolChange).where(SymbolChange.successor_id == instrument_id, _live())
    )


async def create_symbol_change(
    db: AsyncSession,
    *,
    market: str,
    asset_class: str,
    old_symbol: str,
    new_symbol: str,
    effective_date: date,
    evidence: str,
    actor: str,
) -> SymbolChange:
    """Record that ``old_symbol`` trades as ``new_symbol`` from ``effective_date``.

    The caller commits.  Both symbols must already be instruments of the market.
    """
    market = normalize_market(market)
    old_symbol = normalize_symbol(market, old_symbol)
    new_symbol = normalize_symbol(market, new_symbol)
    evidence = evidence.strip()
    if old_symbol == new_symbol:
        raise SymbolChangeError("old_symbol and new_symbol must differ")
    if not evidence:
        raise SymbolChangeError("evidence must name what the change rests on")
    old = await _instrument(db, asset_class, market, old_symbol)
    new = await _instrument(db, asset_class, market, new_symbol)

    if (existing := await _live_from(db, old.instrument_id)) is not None:
        raise SymbolChangeConflictError(
            f"{market}:{old_symbol} already changed on {existing.effective_date}; "
            "retire that record first"
        )
    if (existing := await _live_to(db, new.instrument_id)) is not None:
        raise SymbolChangeConflictError(
            f"{market}:{new_symbol} already has a predecessor from {existing.effective_date}; "
            "retire that record first"
        )
    # A chain runs forward in time: X to old before this change, new to Y after
    # it.  Dates rise along every chain, so no chain can return to its start.
    if (earlier := await _live_to(db, old.instrument_id)) is not None:
        if effective_date <= earlier.effective_date:
            raise SymbolChangeError(
                f"{market}:{old_symbol} only took that symbol on {earlier.effective_date}"
            )
    if (later := await _live_from(db, new.instrument_id)) is not None:
        if effective_date >= later.effective_date:
            raise SymbolChangeError(
                f"{market}:{new_symbol} already changed again on {later.effective_date}"
            )
    row = SymbolChange(
        predecessor_id=old.instrument_id,
        successor_id=new.instrument_id,
        effective_date=effective_date,
        evidence=evidence,
        created_by=actor,
        created_at=utc_now(),
    )
    db.add(row)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise SymbolChangeConflictError("a concurrent record names the same instrument") from exc
    row.predecessor = old
    row.successor = new
    return row


async def retire_symbol_change(
    db: AsyncSession, change_id: UUID, *, reason: str, actor: str
) -> SymbolChange:
    """Retire a live record; the caller commits."""
    reason = reason.strip()
    if not reason:
        raise SymbolChangeError("reason must say why the record no longer holds")
    row = await db.scalar(
        select(SymbolChange)
        .where(SymbolChange.change_id == change_id)
        .options(selectinload(SymbolChange.predecessor), selectinload(SymbolChange.successor))
        .with_for_update()
    )
    if row is None:
        raise SymbolChangeNotFoundError(f"symbol change {change_id} does not exist")
    if row.retired_at is not None:
        raise SymbolChangeConflictError(f"symbol change {change_id} is already retired")
    row.retired_at = utc_now()
    row.retired_by = actor
    row.retired_reason = reason
    await db.flush()
    return row


async def list_symbol_changes(
    db: AsyncSession,
    *,
    market: str | None = None,
    symbol: str | None = None,
    include_retired: bool = False,
) -> list[SymbolChange]:
    """Records, newest effective date first; ``symbol`` matches either side."""
    old = aliased(Instrument)
    new = aliased(Instrument)
    query = (
        select(SymbolChange)
        .join(old, old.instrument_id == SymbolChange.predecessor_id)
        .join(new, new.instrument_id == SymbolChange.successor_id)
        .options(selectinload(SymbolChange.predecessor), selectinload(SymbolChange.successor))
        .order_by(SymbolChange.effective_date.desc(), SymbolChange.created_at.desc())
    )
    if market is not None:
        market = normalize_market(market)
        query = query.where(old.market == market)
    if symbol is not None:
        value = normalize_symbol(market or "", symbol)
        query = query.where(or_(old.symbol == value, new.symbol == value))
    if not include_retired:
        query = query.where(_live())
    return list((await db.scalars(query)).all())
