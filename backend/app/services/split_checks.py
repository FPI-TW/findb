"""Split checks for US equity daily bars (#606).

FinDB stores every US equity bar at its trade-date price; splits, dividends and other
events are kept apart in ``corporate_action`` and served by ``/corporate-actions``.
A provider re-serving a past date adjusts it for every split since, so (Owner
decision 2026-12-28, which replaced the anchored verification):

- **Unadjusted values** (FMP): when FMP's split-unadjusted values of the date come
  with the bar (``non-split-adjusted``, sent for listings with a split after the
  date), they are written as delivered. If no effective split ratio makes them agree
  with the bar, ``SPLIT_UNADJUSTED_MISMATCH`` notes it. When a split follows the date
  and they did not come, the file's values are written and ``SPLIT_UNVERIFIED``
  notes that they may be adjusted.
- **Jump** (every source): a close past ``JUMP_THRESHOLD`` times the previous
  trusted close with no effective split between them is ``PRICE_JUMP_WITHOUT_SPLIT``.

Every finding is a warning: a value as FMP or Twelve Data delivered it is written.
The audit (``split_audit``) turns what still holds into ``market_data_eod_flag`` rows.

Effective splits are FMP's events as stored in ``corporate_action``, read through
three rules: an ex-date that is not a trading day takes the next one; the same
ratio listed within ``DUPLICATE_SESSIONS`` trading days is one event (whose day is
then one of the listed ones); a withdrawn event takes no part.
"""

from __future__ import annotations

import bisect
import itertools
import math
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Iterable
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.canonical import (
    CorporateAction,
    EODSplitRestoration,
    MarketDataEOD,
    MarketDataEODFlag,
)
from app.services.dq.validators import DQIssueRecord
from app.services.effective_calendar import effective_days
from app.utils import utc_now, uuid7

if TYPE_CHECKING:
    # Annotations only: the normalize package imports this module (#606).
    from app.services.normalize.types import MappedRecord

SPLIT_UNVERIFIED = "SPLIT_UNVERIFIED"
SPLIT_UNADJUSTED_MISMATCH = "SPLIT_UNADJUSTED_MISMATCH"
PRICE_JUMP_WITHOUT_SPLIT = "PRICE_JUMP_WITHOUT_SPLIT"

# Owner, 2026-12-23: 1.8 still catches a 2-for-1 split on a day the price also moved
# a tenth; trade-time FMP files showed 5-8 unexplained moves a day past it.
JUMP_THRESHOLD = 1.8
# The unadjusted value against the adjusted one times R.
AGREEMENT = 0.01
DUPLICATE_SESSIONS = 3
# Beyond this many ambiguous events a bar is not verifiable.
MAX_AMBIGUOUS = 4
# Calendar days read around the bar for the ex-dates and their trading days.
MARGIN_DAYS = 12

NEW_YORK = ZoneInfo("America/New_York")
PRICE_FIELDS = ("open", "high", "low", "close")


@dataclass(frozen=True)
class SplitCheck:
    """Which checks a dataset's bars take."""

    restore: bool


# ``us_equity_eod`` (Twelve Data) is re-served unadjusted (``adjust=none``), so only
# the jump check applies to it.
SPLIT_CHECKED_DATASETS: dict[str, SplitCheck] = {
    "us_equity_fmp_eod": SplitCheck(restore=True),
    "us_equity_eod": SplitCheck(restore=False),
}


@dataclass(frozen=True)
class EffectiveSplit:
    """One split: the trading day(s) it may have taken effect and its ratio."""

    dates: tuple[date, ...]
    ratio: Decimal
    action_ids: tuple[UUID, ...]

    def within(self, low: date, high: date) -> tuple[bool, bool]:
        """(any, all) of its dates in ``(low, high]``."""
        inside = [low < day <= high for day in self.dates]
        return any(inside), all(inside)


@dataclass(frozen=True)
class Candidate:
    ratio: Decimal
    action_ids: tuple[UUID, ...]


@dataclass
class SplitOutcome:
    """The bar to write and what to record with it."""

    record: MappedRecord
    issues: list[DQIssueRecord] = field(default_factory=list)
    restoration: dict | None = None
    jumped: bool = False
    # The written values are on the trade date's own basis: no later effective
    # split up to the fetch, or FMP's unadjusted values.
    settled: bool = False
    # The stored FMP bar of the day was fetched before the later split, so it is the
    # trade-time value: kept, nothing written.
    kept: bool = False

    @property
    def blocked(self) -> bool:
        return any(issue.severity == "error" for issue in self.issues)


def _day(value: date | datetime) -> date:
    return value.date() if isinstance(value, datetime) else value


def fetched_day(value: datetime | None) -> date:
    moment = value or utc_now()
    return moment.astimezone(NEW_YORK).date()


def _log_gap(a: Decimal | int | float, b: Decimal | int | float) -> float:
    return abs(math.log(float(a) / float(b)))


def _agrees(adjusted: Decimal | None, unadjusted: Decimal | None, ratio: Decimal) -> bool:
    """The unadjusted value is the adjusted one times the ratio, within AGREEMENT."""
    if adjusted is None:
        return True
    if unadjusted is None:
        return False
    if adjusted == 0:
        return unadjusted == 0
    return abs(unadjusted / (adjusted * ratio) - 1) <= AGREEMENT


def _text(value) -> str | None:
    return None if value is None else str(value)


def merge_splits(
    actions: Iterable[tuple[UUID, date | None, Decimal | None]], open_days: list[date]
) -> list[EffectiveSplit]:
    """Effective splits from stored events (id, ex_date, ratio), by the module's rules."""

    def session(day: date) -> date | None:
        index = bisect.bisect_left(open_days, day)
        return open_days[index] if index < len(open_days) else None

    events = sorted(
        (
            (session(ex_date), ratio, action_id)
            for action_id, ex_date, ratio in actions
            if ex_date is not None and ratio is not None and ratio > 0 and ratio != 1
        ),
        key=lambda item: (item[1], item[0] or date.max),
    )
    merged: list[EffectiveSplit] = []
    for effective, ratio, action_id in events:
        if effective is None:
            continue
        last = merged[-1] if merged else None
        if last is not None and last.ratio == ratio:
            gap = bisect.bisect_left(open_days, effective) - bisect.bisect_left(
                open_days, last.dates[-1]
            )
            if gap <= DUPLICATE_SESSIONS:
                dates = tuple(sorted({*last.dates, effective}))
                merged[-1] = EffectiveSplit(dates, ratio, (*last.action_ids, action_id))
                continue
        merged.append(EffectiveSplit((effective,), ratio, (action_id,)))
    return sorted(merged, key=lambda split: split.dates[0])


def candidates(splits: list[EffectiveSplit], low: date, high: date) -> list[Candidate] | None:
    """Every cumulative ratio of the splits in ``(low, high]``; None when too ambiguous."""
    certain: list[EffectiveSplit] = []
    ambiguous: list[EffectiveSplit] = []
    for split in splits:
        some, every = split.within(low, high)
        if every:
            certain.append(split)
        elif some:
            ambiguous.append(split)
    if len(ambiguous) > MAX_AMBIGUOUS:
        return None
    base = Decimal(1)
    ids: tuple[UUID, ...] = ()
    for split in certain:
        base *= split.ratio
        ids += split.action_ids
    found: dict[Decimal, Candidate] = {}
    for chosen in itertools.product((False, True), repeat=len(ambiguous)):
        ratio, chosen_ids = base, ids
        for take, split in zip(chosen, ambiguous):
            if take:
                ratio *= split.ratio
                chosen_ids += split.action_ids
        found.setdefault(ratio, Candidate(ratio, chosen_ids))
    return list(found.values())


def explained(splits: list[EffectiveSplit], low: date, high: date) -> bool:
    """Whether an effective split may have taken effect in ``(low, high]``."""
    return any(split.within(low, high)[0] for split in splits)


@dataclass(frozen=True)
class _Bar:
    trade_date: date
    open: Decimal | None
    high: Decimal | None
    low: Decimal | None
    close: Decimal | None
    volume: int | None
    run_id: UUID | None
    source: str | None
    fetched: date
    restored: bool

    def anchor(self, kind: str) -> dict:
        return {
            "kind": kind,
            "trade_date": self.trade_date.isoformat(),
            "close": _text(self.close),
            "volume": self.volume,
            "run_id": _text(self.run_id),
            "source": self.source,
        }


class SplitChecker:
    """Checks one dataset's bars within one run."""

    def __init__(self, db: AsyncSession, check: SplitCheck, *, fetched_at: datetime | None):
        self.db = db
        self.check = check
        self.fetched = fetched_day(fetched_at)

    async def _bars(self, instrument_id: UUID, day: date) -> tuple[_Bar | None, _Bar | None]:
        """The stored bar of the day and the latest one before it."""
        same = await self.db.scalar(
            select(MarketDataEOD).where(
                MarketDataEOD.instrument_id == instrument_id,
                MarketDataEOD.trade_date == day,
            )
        )
        previous = await self.db.scalar(
            select(MarketDataEOD)
            .where(
                MarketDataEOD.instrument_id == instrument_id,
                MarketDataEOD.trade_date < day,
            )
            .order_by(MarketDataEOD.trade_date.desc())
            .limit(1)
        )

        async def bar(row: MarketDataEOD | None) -> _Bar | None:
            if row is None:
                return None
            restored = await self.db.scalar(
                select(EODSplitRestoration.restoration_id).where(
                    EODSplitRestoration.instrument_id == instrument_id,
                    EODSplitRestoration.trade_date == row.trade_date,
                    EODSplitRestoration.run_id == row.run_id,
                )
            )
            return _Bar(
                trade_date=row.trade_date,
                open=row.open,
                high=row.high,
                low=row.low,
                close=row.close,
                volume=row.volume,
                run_id=row.run_id,
                source=row.source,
                fetched=fetched_day(row.source_fetched_at or row.updated_at),
                restored=restored is not None,
            )

        return await bar(same), await bar(previous)

    async def _splits(self, instrument_id: UUID, low: date, high: date) -> list[EffectiveSplit]:
        actions = list(
            (
                await self.db.execute(
                    select(
                        CorporateAction.action_id, CorporateAction.ex_date, CorporateAction.ratio
                    ).where(
                        CorporateAction.instrument_id == instrument_id,
                        CorporateAction.action_type == "split",
                        CorporateAction.withdrawn_at.is_(None),
                        CorporateAction.ex_date > low - timedelta(days=MARGIN_DAYS),
                        CorporateAction.ex_date <= high + timedelta(days=MARGIN_DAYS),
                    )
                )
            ).tuples()
        )
        if not actions:
            return []
        start = low - timedelta(days=3 * MARGIN_DAYS)
        end = high + timedelta(days=3 * MARGIN_DAYS)
        open_days = sorted(
            date.fromisoformat(day["trade_date"])
            for day in await effective_days(self.db, "US", start, end)
            if day["is_open"]
        )
        return merge_splits(actions, open_days)

    def _candidates(self, splits: list[EffectiveSplit], day: date) -> list[Candidate] | None:
        """The cumulative ratios the delivered bar may carry.

        A split taking effect on the fetch day itself may not be in FMP's values yet
        (BOLD, KAPA, ZBAO fetched 2026-12-21, the day of their splits): both readings
        are candidates, the applied one first.
        """
        found = candidates(splits, day, self.fetched)
        if found is None or not any(self.fetched in split.dates for split in splits):
            return found
        before = candidates(splits, day, self.fetched - timedelta(days=1))
        if before is None:
            return None
        merged = {candidate.ratio: candidate for candidate in found}
        for candidate in before:
            merged.setdefault(candidate.ratio, candidate)
        return list(merged.values())

    @staticmethod
    def _trusted(bar: _Bar | None, splits: list[EffectiveSplit]) -> bool:
        """Stored before any later split could adjust it, or written unadjusted."""
        if bar is None or bar.close is None or bar.close <= 0:
            return False
        return bar.restored or not explained(splits, bar.trade_date, bar.fetched)

    async def check_bar(self, instrument_id: UUID, record: MappedRecord) -> SplitOutcome:
        outcome = SplitOutcome(record=record)
        if record.close is None or record.close <= 0:
            return outcome
        day = _day(record.trade_date)
        same, previous = await self._bars(instrument_id, day)
        low = min(day, previous.trade_date if previous else day)
        high = max(self.fetched, day, previous.fetched if previous else day)
        splits = await self._splits(instrument_id, low, high)
        if self.check.restore:
            self._restore(outcome, splits, same)
            if outcome.kept:
                return outcome
        else:
            outcome.settled = not explained(splits, day, self.fetched)
        self._jump(outcome, splits, previous)
        return outcome

    def _issue(self, outcome: SplitOutcome, issue_type: str, detail: dict):
        record = outcome.record
        outcome.issues.append(
            DQIssueRecord(
                issue_type=issue_type,
                severity="warning",
                description=detail["message"],
                trade_date=record.trade_date if isinstance(record.trade_date, datetime) else None,
                raw_data={**(record.raw_data or {}), "split_check": detail},
            )
        )

    def _restore(
        self, outcome: SplitOutcome, splits: list[EffectiveSplit], same: _Bar | None
    ) -> None:
        """Write FMP's unadjusted values when they came; note what does not add up.

        A split after the date keeps a stored FMP bar of the day fetched before that
        split: it is the trade-time value, and FMP's readings of a recent split are often wrong
        (staging 2026-12-28, 12-21 refetched: 8 of 11 such listings got the true value
        times the ratio, a split listed twice or not yet in the file). Owner decision
        2026-12-28. Twelve Data's stored bars are often its preliminary first fetch
        (volume about a tenth), so FMP's value replaces them (Owner, same day).
        """
        record = outcome.record
        day = _day(record.trade_date)
        found = self._candidates(splits, day)
        follows = found is None or any(candidate.ratio != 1 for candidate in found)
        unadjusted = record.unadjusted or {}
        delivered = (
            unadjusted.get("close") is not None
            and unadjusted["close"] > 0
            and all(
                getattr(record, name) is None or unadjusted.get(name) is not None
                for name in PRICE_FIELDS
            )
        )
        if (
            follows
            and same is not None
            and same.source == "fmp"
            and same.close is not None
            and same.close > 0
            and not explained(splits, same.trade_date, same.fetched)
        ):
            outcome.kept = outcome.settled = True
            # The file is expected to differ (adjusted); only FMP's unadjusted value is
            # compared with the kept one.
            if delivered and not _agrees(same.close, unadjusted["close"], Decimal(1)):
                self._issue(
                    outcome,
                    SPLIT_UNADJUSTED_MISMATCH,
                    {
                        "message": (
                            "The stored bar was fetched before the later split and is kept; "
                            "FMP's value of the date differs from it"
                        ),
                        "kept": same.anchor("same_day"),
                        "fetched": self.fetched.isoformat(),
                        "unadjusted": {k: _text(v) for k, v in unadjusted.items()},
                    },
                )
            return
        if not delivered:
            outcome.settled = not follows
            if follows:
                self._issue(
                    outcome,
                    SPLIT_UNVERIFIED,
                    {
                        "message": (
                            "An effective split follows the date and FMP's unadjusted values "
                            "did not come: the file's values are written and may be adjusted"
                        ),
                        "ratios": [str(c.ratio) for c in found or ()],
                        "fetched": self.fetched.isoformat(),
                    },
                )
            return
        outcome.settled = True
        agreeing = [
            candidate
            for candidate in (found or [])
            if all(
                _agrees(getattr(record, name), unadjusted[name], candidate.ratio)
                for name in PRICE_FIELDS
            )
        ]
        accepted = agreeing[0] if agreeing else None
        if accepted is None:
            self._issue(
                outcome,
                SPLIT_UNADJUSTED_MISMATCH,
                {
                    "message": (
                        "FMP's unadjusted values agree with the bar times no effective split "
                        "ratio after the date; they are written as delivered"
                    ),
                    "ratios": [str(c.ratio) for c in found or ()],
                    "fetched": self.fetched.isoformat(),
                    "unadjusted": {k: _text(v) for k, v in unadjusted.items()},
                },
            )
        elif accepted.ratio == 1:
            # The endpoint repeats the bar: nothing to restore.
            return
        raw_volume = unadjusted.get("volume")
        outcome.record = replace(
            record,
            open=unadjusted.get("open") if record.open is not None else None,
            high=unadjusted.get("high") if record.high is not None else None,
            low=unadjusted.get("low") if record.low is not None else None,
            close=unadjusted["close"],
            volume=raw_volume if raw_volume is not None else record.volume,
        )
        outcome.restoration = {
            "ratio": (
                accepted.ratio
                if accepted is not None
                else Decimal(unadjusted["close"]) / Decimal(str(record.close))
            ),
            "action_ids": [
                str(action_id) for action_id in (accepted.action_ids if accepted else ())
            ],
            "anchor": {"kind": "endpoint", "agrees": accepted is not None},
            "volume_basis": "unadjusted" if raw_volume is not None else "bulk",
            "adjusted": {
                **{name: _text(getattr(record, name)) for name in PRICE_FIELDS},
                "volume": record.volume,
            },
        }

    def _jump(
        self, outcome: SplitOutcome, splits: list[EffectiveSplit], previous: _Bar | None
    ) -> None:
        record = outcome.record
        day = _day(record.trade_date)
        if record.close is None or record.close <= 0 or previous is None:
            return
        if not self._trusted(previous, splits):
            # An untrusted previous bar would only measure its own adjustment.
            return
        assert previous.close is not None
        if _log_gap(record.close, previous.close) < math.log(JUMP_THRESHOLD):
            return
        if explained(splits, previous.trade_date, day):
            return
        outcome.jumped = True
        self._issue(
            outcome,
            PRICE_JUMP_WITHOUT_SPLIT,
            {
                "message": (
                    f"Close {record.close} is {float(record.close / previous.close):.4g} times "
                    f"the previous close {previous.close} ({previous.trade_date}) with no "
                    "effective split between them"
                ),
                "previous": previous.anchor("previous_day"),
                "threshold": JUMP_THRESHOLD,
            },
        )

    async def record_write(
        self,
        instrument_id: UUID,
        outcome: SplitOutcome,
        run_id: UUID,
    ) -> None:
        """After an applied write: keep the restoration and resolve what it settles."""
        day = _day(outcome.record.trade_date)
        if outcome.restoration is not None:
            statement = insert(EODSplitRestoration).values(
                restoration_id=uuid7(),
                instrument_id=instrument_id,
                trade_date=day,
                run_id=run_id,
                created_at=utc_now(),
                **outcome.restoration,
            )
            # A run normalized again restores the same bar the same way.
            await self.db.execute(
                statement.on_conflict_do_update(
                    constraint="uq_eod_split_restoration_run",
                    set_={
                        key: statement.excluded[key]
                        for key in ("ratio", "action_ids", "anchor", "volume_basis", "adjusted")
                    },
                )
            )
        reasons = (["split_unverified"] if outcome.settled else []) + (
            [] if outcome.jumped else ["price_jump"]
        )
        if not reasons:
            return
        now = utc_now()
        await self.db.execute(
            update(MarketDataEODFlag)
            .where(
                MarketDataEODFlag.instrument_id == instrument_id,
                MarketDataEODFlag.trade_date == day,
                MarketDataEODFlag.reason.in_(reasons),
                MarketDataEODFlag.resolved_at.is_(None),
            )
            .values(resolved_at=now, resolved_run_id=run_id, updated_at=now)
        )
