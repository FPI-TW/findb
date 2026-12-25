"""Listings that look like they only changed their symbol, for the Owner to judge (#919).

A provider's list of announced changes records most ticker changes by itself
(``symbol_change_list``), but not all. An official listing directory names each
security, and a listing that only changes its symbol keeps its name: between two
published releases the old symbol leaves and the new one joins on the same
exchange, as the same class, under the same name. Such a pair is kept here as a
candidate. Nothing is recorded until the Owner confirms it, and a dismissed pair
is not offered again.

A company that changes its name with its symbol (a SPAC completing its merger)
is not found this way; the provider's list remains the main source.
"""

import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.canonical import Instrument, SymbolChange, SymbolChangeCandidate
from app.models.registry import (
    DatasetRegistry,
    UniverseMember,
    UniverseMemberName,
    UniverseRelease,
)
from app.services.symbol_changes import (
    SymbolChangeConflictError,
    SymbolChangeError,
    SymbolChangeNotFoundError,
    create_symbol_change,
)
from app.utils import utc_now

logger = logging.getLogger(__name__)

# Listings change symbols; futures and indices are not compared.
LISTING_CLASSES = ("equity", "etf")
CANDIDATE_STATUSES = ("open", "confirmed", "dismissed")
# Words of a security name that say what kind of security it is. A name without
# the directory's " - " separator is split at the first of them.
_KIND = re.compile(
    r"\b(common stock|common shares|ordinary shares|class [a-z]\b|american depositary|"
    r"depositary|units?\b|warrants?\b|rights?\b|preferred|subordinated|notes?\b|etns?\b|"
    r"shares\b)"
)
# Legal-form words, which a directory spells inconsistently ("Inc." or "Inc").
_LEGAL_FORMS = frozenset(
    {
        "inc",
        "incorporated",
        "corp",
        "corporation",
        "co",
        "company",
        "ltd",
        "limited",
        "plc",
        "llc",
        "lp",
        "sa",
        "nv",
        "ag",
        "the",
    }
)


def name_identity(name: str) -> tuple[str, str] | None:
    """The issuer and the kind of security a directory name gives, normalized.

    ``KRAKacquisition Corp - Unit`` and ``KRAKacquisition Corp - Warrants`` share
    an issuer but are different securities, so both parts must match.
    """
    text = " ".join(name.lower().split())
    issuer, separator, kind = text.partition(" - ")
    if not separator:
        match = _KIND.search(text)
        issuer, kind = (text[: match.start()], text[match.start() :]) if match else (text, "")
    issuer = " ".join(
        word for word in re.sub(r"[^a-z0-9]+", " ", issuer).split() if word not in _LEGAL_FORMS
    )
    kind = " ".join(re.sub(r"[^a-z0-9]+", " ", kind).split())
    return (issuer, kind) if issuer else None


@dataclass(frozen=True)
class _Listed:
    symbol: str
    exchange: str
    asset_class: str
    name: str | None


async def _members(db: AsyncSession, release_id: UUID) -> dict[str, _Listed]:
    rows = await db.execute(
        select(
            UniverseMember.symbol,
            UniverseMember.exchange,
            UniverseMember.asset_class,
            UniverseMemberName.name,
        )
        .outerjoin(UniverseMemberName, UniverseMemberName.member_id == UniverseMember.member_id)
        .where(UniverseMember.release_id == release_id)
    )
    return {row.symbol: _Listed(*row) for row in rows}


def matched_pairs(
    previous: dict[str, _Listed], current: dict[str, _Listed]
) -> list[tuple[_Listed, _Listed]]:
    """Each symbol that left paired with the one that joined under its exchange, class and name.

    A name that more than one leaving or joining symbol shares pairs nothing.
    """
    sides: dict[tuple, tuple[list[_Listed], list[_Listed]]] = defaultdict(lambda: ([], []))
    for index, (members, symbols) in enumerate(
        ((previous, set(previous) - set(current)), (current, set(current) - set(previous)))
    ):
        for symbol in symbols:
            listed = members[symbol]
            identity = name_identity(listed.name) if listed.name else None
            if identity is not None and listed.asset_class in LISTING_CLASSES:
                sides[(listed.exchange.upper(), listed.asset_class, *identity)][index].append(
                    listed
                )
    return sorted(
        ((left[0], joined[0]) for left, joined in sides.values() if len(left) == len(joined) == 1),
        key=lambda pair: pair[0].symbol,
    )


async def record_release_candidates(db: AsyncSession, release: UniverseRelease) -> int:
    """Keep the pairs a newly published release suggests; returns how many are new.

    The release is compared with the published release before it. A failure here
    is logged and leaves the publication as it is: candidates are only advice.
    """
    try:
        async with db.begin_nested():
            return await _record(db, release)
    except SQLAlchemyError:
        logger.exception("symbol change candidates not recorded for release %s", release.release_id)
        return 0


async def _record(db: AsyncSession, release: UniverseRelease) -> int:
    dataset = await db.get(DatasetRegistry, release.dataset_key)
    if dataset is None or dataset.asset_class not in LISTING_CLASSES:
        return 0
    previous = await db.scalar(
        select(UniverseRelease)
        .where(
            UniverseRelease.dataset_key == release.dataset_key,
            UniverseRelease.provider == release.provider,
            UniverseRelease.status == "published",
            UniverseRelease.release_id != release.release_id,
            UniverseRelease.effective_date <= release.effective_date,
        )
        .order_by(UniverseRelease.effective_date.desc(), UniverseRelease.published_at.desc())
        .limit(1)
    )
    if previous is None:
        return 0
    pairs = matched_pairs(
        await _members(db, previous.release_id), await _members(db, release.release_id)
    )
    if not pairs:
        return 0
    # A pair a live record already links, either way round, has nothing to decide.
    before, after = aliased(Instrument), aliased(Instrument)
    linked = await db.execute(
        select(before.symbol, after.symbol)
        .join(SymbolChange, SymbolChange.predecessor_id == before.instrument_id)
        .join(after, after.instrument_id == SymbolChange.successor_id)
        .where(
            SymbolChange.retired_at.is_(None),
            before.market == dataset.market,
            or_(
                before.symbol.in_([left.symbol for left, _ in pairs]),
                after.symbol.in_([joined.symbol for _, joined in pairs]),
            ),
        )
    )
    olds, news = set(), set()
    for old, new in linked:
        olds.add(old)
        news.add(new)
    now = utc_now()
    rows = [
        {
            "market": dataset.market,
            "asset_class": left.asset_class,
            "exchange": joined.exchange,
            "old_symbol": left.symbol,
            "new_symbol": joined.symbol,
            "old_name": left.name,
            "new_name": joined.name,
            "effective_date": release.effective_date,
            "provider": release.provider,
            "dataset_key": release.dataset_key,
            "previous_release_id": previous.release_id,
            "release_id": release.release_id,
            "detected_at": now,
            "status": "open",
        }
        for left, joined in pairs
        if left.symbol not in olds and joined.symbol not in news
    ]
    if not rows:
        return 0
    inserted = await db.execute(
        insert(SymbolChangeCandidate)
        .values(rows)
        .on_conflict_do_nothing(constraint="uq_symbol_change_candidate")
        .returning(SymbolChangeCandidate.candidate_id)
    )
    return len(inserted.all())


@dataclass(frozen=True)
class CandidateView:
    candidate: SymbolChangeCandidate
    old_instrument_id: UUID | None
    new_instrument_id: UUID | None
    recorded_change_id: UUID | None


async def list_candidates(
    db: AsyncSession, *, status: str = "open", include_recorded: bool = False, limit: int = 200
) -> list[CandidateView]:
    """Candidates of one status, newest first, in three statements whatever their number.

    An open candidate whose pair a live record already links is left out unless
    ``include_recorded``: the provider's list or the Owner recorded it meanwhile.
    """
    if status not in CANDIDATE_STATUSES:
        raise ValueError(f"status must be one of {', '.join(CANDIDATE_STATUSES)}")
    candidates = list(
        (
            await db.scalars(
                select(SymbolChangeCandidate)
                .where(SymbolChangeCandidate.status == status)
                .order_by(
                    SymbolChangeCandidate.effective_date.desc(),
                    SymbolChangeCandidate.old_symbol,
                )
                .limit(limit)
            )
        ).all()
    )
    views = await _views(db, candidates)
    if status == "open" and not include_recorded:
        views = [view for view in views if view.recorded_change_id is None]
    return views


async def get_candidate(db: AsyncSession, candidate_id: UUID) -> CandidateView:
    row = await db.scalar(
        select(SymbolChangeCandidate)
        .where(SymbolChangeCandidate.candidate_id == candidate_id)
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise SymbolChangeNotFoundError("symbol change candidate not found")
    (view,) = await _views(db, [row])
    return view


async def _views(db: AsyncSession, candidates: list[SymbolChangeCandidate]) -> list[CandidateView]:
    """Each candidate with its instruments and any live record linking them."""
    if not candidates:
        return []
    symbols = sorted({s for row in candidates for s in (row.old_symbol, row.new_symbol)})
    instruments = {
        (row.market, row.asset_class, row.symbol): row.instrument_id
        for row in await db.scalars(
            select(Instrument).where(
                Instrument.market.in_(sorted({row.market for row in candidates})),
                Instrument.symbol.in_(symbols),
            )
        )
    }
    ids = sorted(set(instruments.values()))
    # Issued even with no instrument, so the statement count never depends on the rows.
    links = {
        (row.predecessor_id, row.successor_id): row.change_id
        for row in await db.scalars(
            select(SymbolChange).where(
                SymbolChange.retired_at.is_(None), SymbolChange.predecessor_id.in_(ids)
            )
        )
    }
    views = []
    for row in candidates:
        old = instruments.get((row.market, row.asset_class, row.old_symbol))
        new = instruments.get((row.market, row.asset_class, row.new_symbol))
        views.append(CandidateView(row, old, new, links.get((old, new)) if old and new else None))
    return views


async def _open_candidate(db: AsyncSession, candidate_id: UUID) -> SymbolChangeCandidate:
    row = await db.scalar(
        select(SymbolChangeCandidate)
        .where(SymbolChangeCandidate.candidate_id == candidate_id)
        .with_for_update()
    )
    if row is None:
        raise SymbolChangeNotFoundError("symbol change candidate not found")
    if row.status != "open":
        raise SymbolChangeConflictError(f"candidate is already {row.status}")
    return row


async def confirm_candidate(
    db: AsyncSession, candidate_id: UUID, *, evidence: str, actor: str
) -> tuple[SymbolChangeCandidate, SymbolChange]:
    """Record the candidate's change with the Owner's evidence; the caller commits.

    Both symbols must already be instruments: a new symbol becomes one with its
    first stored row, so a candidate can wait until then.
    """
    row = await _open_candidate(db, candidate_id)
    change = await create_symbol_change(
        db,
        market=row.market,
        asset_class=row.asset_class,
        old_symbol=row.old_symbol,
        new_symbol=row.new_symbol,
        effective_date=row.effective_date,
        evidence=evidence,
        actor=actor,
    )
    row.status = "confirmed"
    row.change_id = change.change_id
    row.decided_by = actor
    row.decided_at = utc_now()
    await db.flush()
    return row, change


async def dismiss_candidate(
    db: AsyncSession, candidate_id: UUID, *, reason: str, actor: str
) -> SymbolChangeCandidate:
    """Set the candidate aside for good; the caller commits."""
    reason = reason.strip()
    if not reason:
        raise SymbolChangeError("reason must say why the pair is not one listing")
    row = await _open_candidate(db, candidate_id)
    row.status = "dismissed"
    row.decision_note = reason
    row.decided_by = actor
    row.decided_at = utc_now()
    await db.flush()
    return row


def suggested_evidence(row: SymbolChangeCandidate) -> str:
    """What the candidate rests on, for the Owner to complete with a notice or filing."""
    return (
        f"{row.provider} {row.dataset_key} universe {row.effective_date.isoformat()}: "
        f"{row.old_symbol} ({row.old_name}) left and {row.new_symbol} ({row.new_name}) "
        f"joined {row.exchange}"
    )
