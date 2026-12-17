"""Ticker changes read from a provider's published list (#932).

An Owner records a change with the evidence it rests on (#919). A listing feed's
provider also publishes the changes exchanges announce, and the daily universe
refresh submits that list here, so the common case needs no one to notice it. A
listed row becomes a record only when nothing about it is in doubt; every other row
is left for the Owner, whose own records and retirements always stand.
"""

from collections import Counter
from collections.abc import Sequence
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AdminPrincipal
from app.models.canonical import Instrument, SymbolChange
from app.models.registry import UniverseMember, UniverseRelease
from app.schemas.full_market import (
    ListedSymbolChange,
    SymbolChangeListRequest,
    SymbolChangeListResponse,
)
from app.services.admin_audit import record_admin_audit
from app.services.provider_metadata import catalog_feed
from app.services.serve_selectors import normalize_symbol
from app.services.symbol_changes import (
    SymbolChangeError,
    create_symbol_change,
    refresh_affected_plans,
)

# Who a record made from a list was created by.
LIST_ACTOR = "system:symbol-change-list"
# A listing feed's members are equities and funds; a change keeps its class.
LISTING_CLASSES = ("equity", "etf")
# Records one submission may add. Each reclassifies the plans that froze the old
# symbol, and a list is submitted again with the next refresh.
MAX_NEW_RECORDS = 20

ListedChange = tuple[str, str, date]


def unambiguous(rows: Sequence[ListedChange]) -> tuple[list[ListedChange], int]:
    """The rows that read as one listing taking one new symbol, and how many do not.

    A list also carries mergers (two symbols into one), a symbol split between two
    successors, symbols exchanged or rotated on one day, and a change taken back
    later. None of these is one series continuing under a new symbol, so every row
    that touches one is left out.
    """
    rows = sorted(set(rows), key=lambda row: (row[2], row[0], row[1]))
    pairs = {(old, new) for old, new, _ in rows}
    olds = Counter(old for old, _, _ in rows)
    news = Counter(new for _, new, _ in rows)
    vacated: dict[str, date] = {}
    for old, _, day in rows:
        vacated[old] = min(day, vacated.get(old, day))
    kept = [
        (old, new, day)
        for old, new, day in rows
        if old != new
        and (new, old) not in pairs
        and olds[old] == 1
        and news[new] == 1
        # A symbol given up on or before the day it is taken is not a chain forward.
        and not (new in vacated and vacated[new] <= day)
    ]
    return kept, len(rows) - len(kept)


async def apply_listed_changes(
    db: AsyncSession,
    *,
    provider: str,
    dataset_key: str,
    market: str,
    changes: Sequence[ListedChange],
    evidence: str,
    observed_at: datetime,
) -> dict:
    """Record the listed changes that are certain; the caller commits.

    Returns the created records and, by reason, how many rows were left out:

    - ``ambiguous``: not one listing taking one new symbol (see ``unambiguous``);
    - ``not_effective``: dated after the day the list was observed;
    - ``not_instrument``: a symbol FinDB holds no listing for yet. The new symbol
      has none until its first row is written, so a later submission records it;
    - ``still_listed``: the old symbol is in the feed's current universe, so the
      listing kept it or another one took it over;
    - ``conflict``: a live record already gives one of the symbols another
      predecessor or successor, or a record of this change was retired;
    - ``deferred``: over ``MAX_NEW_RECORDS`` for one submission.
    """
    skipped: Counter[str] = Counter()
    rows, ambiguous = unambiguous(
        [
            (normalize_symbol(market, old), normalize_symbol(market, new), day)
            for old, new, day in changes
        ]
    )
    skipped["ambiguous"] = ambiguous
    symbols = sorted({symbol for old, new, _ in rows for symbol in (old, new)})
    instruments: dict[str, Instrument] = {}
    doubled: set[str] = set()
    if symbols:
        for instrument in await db.scalars(
            select(Instrument).where(
                Instrument.market == market,
                Instrument.asset_class.in_(LISTING_CLASSES),
                Instrument.symbol.in_(symbols),
            )
        ):
            if instrument.symbol in instruments:
                doubled.add(instrument.symbol)
            instruments[instrument.symbol] = instrument
    release_id = await db.scalar(
        select(UniverseRelease.release_id)
        .where(
            UniverseRelease.dataset_key == dataset_key,
            UniverseRelease.provider == provider,
            UniverseRelease.status == "published",
        )
        .order_by(UniverseRelease.effective_date.desc(), UniverseRelease.published_at.desc())
        .limit(1)
    )
    listed = (
        set(
            await db.scalars(
                select(UniverseMember.symbol).where(
                    UniverseMember.release_id == release_id,
                    UniverseMember.symbol.in_(sorted({old for old, _, _ in rows})),
                )
            )
        )
        if release_id is not None and rows
        else set()
    )
    ids = sorted(instrument.instrument_id for instrument in instruments.values())
    known = (
        (
            await db.scalars(
                select(SymbolChange).where(
                    SymbolChange.predecessor_id.in_(ids) | SymbolChange.successor_id.in_(ids)
                )
            )
        ).all()
        if ids
        else []
    )
    live_from = {row.predecessor_id: row for row in known if row.retired_at is None}
    live_to = {row.successor_id: row for row in known if row.retired_at is None}
    retired = {(row.predecessor_id, row.successor_id) for row in known if row.retired_at}
    created: list[SymbolChange] = []
    recorded = 0
    for old, new, day in rows:
        if day > observed_at.date():
            skipped["not_effective"] += 1
            continue
        before, after = instruments.get(old), instruments.get(new)
        if (
            before is None
            or after is None
            or {old, new} & doubled
            or before.asset_class != after.asset_class
        ):
            skipped["not_instrument"] += 1
            continue
        current = live_from.get(before.instrument_id)
        if current is not None and current.successor_id == after.instrument_id:
            # Already recorded, by an earlier submission or by the Owner with the
            # date the Owner's evidence gives.
            recorded += 1
            continue
        if (
            current is not None
            or after.instrument_id in live_to
            or (before.instrument_id, after.instrument_id) in retired
        ):
            skipped["conflict"] += 1
            continue
        if old in listed:
            skipped["still_listed"] += 1
            continue
        if len(created) >= MAX_NEW_RECORDS:
            skipped["deferred"] += 1
            continue
        try:
            async with db.begin_nested():
                row = await create_symbol_change(
                    db,
                    market=market,
                    asset_class=before.asset_class,
                    old_symbol=old,
                    new_symbol=new,
                    effective_date=day,
                    evidence=evidence,
                    actor=LIST_ACTOR,
                )
        except (SymbolChangeError, ValueError):
            # Dates that do not rise along a chain, say: the Owner decides.
            skipped["conflict"] += 1
            continue
        live_from[before.instrument_id] = live_to[after.instrument_id] = row
        created.append(row)
    for row in created:
        refreshed = await refresh_affected_plans(db, row)
        # Audited like the Owner's own record, as the provider's system action.
        await record_admin_audit(
            db,
            AdminPrincipal("system", provider, provider, "operator"),
            action="create",
            resource_type="symbol_change",
            resource_id=str(row.change_id),
            details={
                "market": market,
                "old_symbol": row.predecessor.symbol,
                "new_symbol": row.successor.symbol,
                "effective_date": row.effective_date.isoformat(),
                "evidence": evidence,
                "created_by": LIST_ACTOR,
                "refreshed_plans": refreshed,
            },
            commit=False,
        )
    return {
        "created": [
            {
                "old_symbol": row.predecessor.symbol,
                "new_symbol": row.successor.symbol,
                "effective_date": row.effective_date,
            }
            for row in created
        ],
        "recorded": recorded,
        "skipped": {reason: count for reason, count in sorted(skipped.items()) if count},
    }


async def submit_symbol_changes(
    db: AsyncSession, body: SymbolChangeListRequest, *, allowed_datasets: list[str] | None
) -> SymbolChangeListResponse:
    """Apply the list a listing feed's provider observed; the caller commits."""
    from app.services.full_market import LISTING_SCHEMAS, FullMarketError, _scope

    await _scope(
        db, dataset_key=body.dataset_key, provider=body.provider, allowed_datasets=allowed_datasets
    )
    feed = catalog_feed(body.provider, body.dataset_key)
    if feed is None or feed.contract.schema_id not in LISTING_SCHEMAS:
        raise FullMarketError("Symbol changes belong to a listing feed", 409)
    result = await apply_listed_changes(
        db,
        provider=body.provider,
        dataset_key=body.dataset_key,
        market=feed.market,
        changes=[(row.old_symbol, row.new_symbol, row.effective_date) for row in body.changes],
        evidence=(
            f"{body.provider} symbol change list {body.evidence.url} "
            f"(sha256 {body.evidence.sha256}), observed {body.observed_at.isoformat()}"
        ),
        observed_at=body.observed_at,
    )
    return SymbolChangeListResponse(
        created=[ListedSymbolChange(**row) for row in result["created"]],
        recorded=result["recorded"],
        skipped=result["skipped"],
    )
