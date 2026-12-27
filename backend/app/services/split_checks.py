"""Split checks for US equity daily bars (#606).

A provider re-serving a past date adjusts it for every split since, so a bar
fetched after a split cannot be stored as it comes. Before a US equity bar is
written:

- **Restoration** (FMP, every delivery): the cumulative ratio R of the effective
  splits after the bar's date up to the fetch decides. R = 1 writes the bar as it
  comes. Otherwise the provider's split-unadjusted values must agree with the bar
  times R and with an anchor (the same day stored before the split, or the
  previous trading day's trusted close); they are written, or the bar is not
  (``SPLIT_UNVERIFIED``).
- **Jump** (every source): a close past ``JUMP_THRESHOLD`` times the previous
  trusted close with no effective split between them is ``PRICE_JUMP_WITHOUT_SPLIT``:
  a warning for daily and automatic work, an error for an operator's backfill
  unless the stored bar of the day already agrees.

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
from app.models.registry import HistoricalBackfillItem, HistoricalBackfillRequest, IngestionRun
from app.services.dq.validators import DQIssueRecord
from app.services.effective_calendar import effective_days
from app.utils import utc_now, uuid7

if TYPE_CHECKING:
    # Annotations only: the normalize package imports this module (#606).
    from app.services.normalize.types import MappedRecord

SPLIT_UNVERIFIED = "SPLIT_UNVERIFIED"
SPLIT_VOLUME_UNVERIFIED = "SPLIT_VOLUME_UNVERIFIED"
SPLIT_UNADJUSTED_MISMATCH = "SPLIT_UNADJUSTED_MISMATCH"
PRICE_JUMP_WITHOUT_SPLIT = "PRICE_JUMP_WITHOUT_SPLIT"

# Owner, 2026-12-23: 1.8 still catches a 2-for-1 split on a day the price also moved
# a tenth; trade-time FMP files showed 5-8 unexplained moves a day past it.
JUMP_THRESHOLD = 1.8
# The unadjusted value against the adjusted one times R.
AGREEMENT = 0.01
# A same-day anchor stored before the split.
SAME_DAY_TOLERANCE = 0.05
# The stored bar of the day that lets an operator's backfill write a jump anyway.
STORED_AGREEMENT = 0.02
# How far a restored volume may be from its anchor's, and the share of the gap between
# the two readings it must be within: a same-day bar is the same session; the previous
# day's volume moves much more than its price, so it may be further off but must sit
# clearly nearer one reading (ZNB 2026-12-17 fell 3.16x with a 1-for-8 split, leaving
# the anchor between the two).
VOLUME_SAME_DAY = 1.5
VOLUME_PREVIOUS_DAY = 3.0
VOLUME_SHARE_SAME_DAY = 1 / 2
VOLUME_SHARE_PREVIOUS_DAY = 1 / 4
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
    """The bar to write, or why not, and what to record with it."""

    record: MappedRecord
    issues: list[DQIssueRecord] = field(default_factory=list)
    restoration: dict | None = None
    jumped: bool = False
    # The written values are on the trade date's own basis: no later effective
    # split up to the fetch, or restored from the unadjusted values.
    settled: bool = False

    @property
    def blocked(self) -> bool:
        return any(issue.severity == "error" for issue in self.issues)


def volume_unverified(restoration: dict) -> bool:
    """A restoration whose volume is the endpoint's, written unverified (no anchor)."""
    return bool((restoration.get("anchor") or {}).get("volume_unverified"))


def volume_flag_evidence(
    restoration: dict, written: int | None, run_id: UUID | None, source: str | None
) -> dict:
    """The ``split_unverified`` flag of a bar whose prices were restored without an anchor
    and whose volume is the endpoint's, unverified: the prices are on the trade date's
    basis, the volume may not be. The flag keeps its reason so a rolled-back Serve still
    reads it."""
    adjusted = restoration.get("adjusted") or {}
    return {
        "volume_unverified": True,
        "ratio": _text(restoration.get("ratio")),
        "file_volume": adjusted.get("volume"),
        "written_volume": written,
        "source": source,
        "run_id": _text(run_id),
    }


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


def _close(a: int, b: Decimal | int) -> bool:
    return abs(Decimal(a) - Decimal(b)) <= max(
        Decimal(1), Decimal(str(AGREEMENT)) * abs(Decimal(b))
    )


def decide_volume(
    bulk: int | None, raw: int | None, reference: int | None, base: float, share: float
) -> tuple[int | None, str] | None:
    """The trade-time volume of a restored bar, and where it came from; None if undecidable.

    Either value may be the trade-time one, and the other then differs from it by the
    split ratio in the same direction: FMP's file keeps the volume while the endpoint
    divides it by the ratio once more (AZI, DCX), or the file is adjusted and the
    endpoint right (BGL). The values alone cannot tell the two apart (trade-time files
    of 2026-10-27..12-18: 98 and 225 cases), so unless they agree the anchor's volume
    decides: the one value within ``base`` (log) of it and within ``share`` of the gap
    between the two.
    """
    if bulk is None and raw is None:
        return None, "none"
    if bulk is None or raw is None:
        return None
    if _close(bulk, raw):
        return bulk, "agree"
    if not reference:
        return None
    tolerance = min(base, _log_gap(bulk + 1, raw + 1) * share)
    for value, basis in ((bulk, "bulk"), (raw, "unadjusted")):
        if _log_gap(value + 1, reference + 1) < tolerance:
            return value, basis
    return None


def _endpoint_volume(bulk: int | None, raw: int | None) -> tuple[int | None, str]:
    """The volume written unverified: the endpoint's, or the file's if only it came."""
    return (raw, "unadjusted") if raw is not None else (bulk, "bulk")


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


def tolerance(base: float, candidate: Candidate, found: list[Candidate]) -> float:
    """How near the anchor a candidate's value must be: within ``base`` and less than half
    the (log) distance to every other reading of the delivered values, the adjusted bar
    itself (ratio 1) included."""
    others = {Decimal(1), *(other.ratio for other in found)} - {candidate.ratio}
    return min([base, *(abs(math.log(float(candidate.ratio / other))) / 2 for other in others)])


def explained(splits: list[EffectiveSplit], low: date, high: date) -> bool:
    """Whether an effective split may have taken effect in ``(low, high]``."""
    return any(split.within(low, high)[0] for split in splits)


async def strict_backfill(db: AsyncSession, run: IngestionRun | None) -> bool:
    """Whether the run is an operator's backfill: jumps there block the write.

    Daily deliveries and the automatic historical work (the Twelve Data complement,
    the same-day overwrite, the previous-day refetch; all created by ``system:``)
    keep the daily rule.
    """
    if run is None or run.delivery_mode != "backfill":
        return False
    delivery = (run.metadata_ or {}).get("delivery") or {}
    work_item = str(delivery.get("work_item_id") or "")
    if not work_item.startswith("historical:"):
        return True
    try:
        item_id = UUID(work_item.removeprefix("historical:"))
    except ValueError:
        return True
    created_by = await db.scalar(
        select(HistoricalBackfillRequest.created_by)
        .join(
            HistoricalBackfillItem,
            HistoricalBackfillItem.request_id == HistoricalBackfillRequest.request_id,
        )
        .where(HistoricalBackfillItem.item_id == item_id)
    )
    return not str(created_by or "").startswith("system:")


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
    # Restored with the endpoint's volume unverified: its prices anchor, its volume
    # only carries the mark on.
    volume_unverified: bool = False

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

    def __init__(
        self,
        db: AsyncSession,
        check: SplitCheck,
        *,
        strict: bool,
        fetched_at: datetime | None,
    ):
        self.db = db
        self.check = check
        self.strict = strict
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
        rows = [row for row in (same, previous) if row is not None]
        restored: dict[tuple[date, UUID | None], bool] = {}
        if rows:
            restored = {
                (trade_date, run_id): volume_unverified({"anchor": anchor})
                for trade_date, run_id, anchor in (
                    await self.db.execute(
                        select(
                            EODSplitRestoration.trade_date,
                            EODSplitRestoration.run_id,
                            EODSplitRestoration.anchor,
                        ).where(
                            EODSplitRestoration.instrument_id == instrument_id,
                            EODSplitRestoration.trade_date.in_([row.trade_date for row in rows]),
                        )
                    )
                ).tuples()
            }

        def bar(row: MarketDataEOD | None) -> _Bar | None:
            if row is None:
                return None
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
                restored=(row.trade_date, row.run_id) in restored,
                volume_unverified=restored.get((row.trade_date, row.run_id), False),
            )

        return bar(same), bar(previous)

    async def _splits(
        self, instrument_id: UUID, low: date, high: date
    ) -> tuple[list[EffectiveSplit], list[date]]:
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
            return [], []
        start = low - timedelta(days=3 * MARGIN_DAYS)
        end = high + timedelta(days=3 * MARGIN_DAYS)
        open_days = sorted(
            date.fromisoformat(day["trade_date"])
            for day in await effective_days(self.db, "US", start, end)
            if day["is_open"]
        )
        return merge_splits(actions, open_days), open_days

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
        """Stored before any later split could adjust it, or written restored."""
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
        high = max(
            self.fetched,
            day,
            same.fetched if same else day,
            previous.fetched if previous else day,
        )
        splits, open_days = await self._splits(instrument_id, low, high)
        if self.check.restore:
            self._restore(outcome, splits, open_days, same, previous)
            if outcome.blocked:
                return outcome
        outcome.settled = outcome.restoration is not None or not explained(
            splits, day, self.fetched
        )
        self._jump(outcome, splits, same, previous)
        return outcome

    def _issue(self, outcome: SplitOutcome, issue_type: str, severity: str, detail: dict):
        record = outcome.record
        outcome.issues.append(
            DQIssueRecord(
                issue_type=issue_type,
                severity=severity,
                description=detail["message"],
                trade_date=record.trade_date if isinstance(record.trade_date, datetime) else None,
                raw_data={**(record.raw_data or {}), "split_check": detail},
            )
        )

    def _restore(
        self,
        outcome: SplitOutcome,
        splits: list[EffectiveSplit],
        open_days: list[date],
        same: _Bar | None,
        previous: _Bar | None,
    ) -> None:
        record = outcome.record
        day = _day(record.trade_date)
        found = self._candidates(splits, day)
        unadjusted = record.unadjusted
        if found is not None and all(c.ratio == 1 for c in found):
            if unadjusted and not all(
                unadjusted.get(name) is None
                or _agrees(getattr(record, name), unadjusted[name], Decimal(1))
                for name in PRICE_FIELDS
            ):
                self._issue(
                    outcome,
                    SPLIT_UNADJUSTED_MISMATCH,
                    "warning",
                    {
                        "message": (
                            "No effective split after the date, but the unadjusted values "
                            "differ from the bar; the bar is written as delivered"
                        ),
                        "unadjusted": {k: _text(v) for k, v in unadjusted.items()},
                    },
                )
            return

        def fail(message: str, **detail) -> None:
            self._issue(
                outcome,
                SPLIT_UNVERIFIED,
                "error",
                {
                    "message": message,
                    "ratios": [str(c.ratio) for c in found or ()],
                    "fetched": self.fetched.isoformat(),
                    **detail,
                },
            )

        if found is None:
            fail("Too many ambiguous splits after the date to verify the bar")
            return
        if not unadjusted or unadjusted.get("close") is None:
            fail("An effective split follows the date and no unadjusted values were delivered")
            return
        missing = [
            name
            for name in PRICE_FIELDS
            if getattr(record, name) is not None and unadjusted.get(name) is None
        ]
        if missing:
            fail("Unadjusted values are missing for delivered fields", fields=missing)
            return

        anchor: dict | None = None
        if self._trusted(same, splits):
            anchor_bar, kind, base = same, "same_day", math.log(1 + SAME_DAY_TOLERANCE)
            volume_rule = math.log(VOLUME_SAME_DAY), VOLUME_SHARE_SAME_DAY
            on_day = [Candidate(Decimal(1), ())]
        else:
            index = bisect.bisect_left(open_days, day)
            prior = open_days[index - 1] if index > 0 else None
            if (
                previous is None
                or previous.trade_date != prior
                or not self._trusted(previous, splits)
            ):
                self._restore_without_anchor(outcome, found, same, fail)
                return
            anchor_bar, kind, base = previous, "previous_day", math.log(JUMP_THRESHOLD)
            volume_rule = math.log(VOLUME_PREVIOUS_DAY), VOLUME_SHARE_PREVIOUS_DAY
            on_day = candidates(splits, previous.trade_date, day) or []
        assert anchor_bar is not None and anchor_bar.close is not None

        accepted: Candidate | None = None
        for candidate in found:
            agree = all(
                _agrees(getattr(record, name), unadjusted[name], candidate.ratio)
                for name in PRICE_FIELDS
            )
            if not agree:
                continue
            allowed = tolerance(base, candidate, found)
            if any(
                _log_gap(unadjusted["close"] * step.ratio, anchor_bar.close) <= allowed
                for step in on_day
            ):
                accepted = candidate
                break
        anchor = anchor_bar.anchor(kind)
        if accepted is None:
            fail(
                "The unadjusted values agree with neither the bar times the split ratio "
                "and the anchor",
                anchor=anchor,
                unadjusted={k: _text(v) for k, v in unadjusted.items()},
            )
            return

        bulk_volume, raw_volume = record.volume, unadjusted.get("volume")
        decided = decide_volume(bulk_volume, raw_volume, anchor_bar.volume, *volume_rule)
        fallback = None
        if anchor_bar.volume_unverified and decided is not None and decided[1] != "agree":
            # The anchor's own volume is unverified: what it picks is only a fallback.
            fallback, decided = decided, None
        if decided is None and kind == "previous_day":
            # Production 2026-12-27 (#606): a day's volume often differs from the day
            # before's by more than the previous-day rule allows (35 bars on 10-05). The
            # stored bar of the day decides it then, as when there is no anchor.
            decided = self._stored_day_volume(same, unadjusted, bulk_volume, raw_volume, anchor)
        if decided is None:
            # Owner decision 2026-12-27: written and marked, as when there is no anchor.
            decided = fallback or _endpoint_volume(bulk_volume, raw_volume)
            anchor["volume_unverified"] = True
            self._volume_issue(outcome, accepted, bulk_volume, raw_volume)
        volume, basis = decided
        self._write_restored(outcome, accepted, anchor, volume, basis)

    @staticmethod
    def _stored_day_volume(
        same: _Bar | None, unadjusted: dict, bulk: int | None, raw: int | None, anchor: dict
    ) -> tuple[int | None, str] | None:
        """Decide the volume by the stored bar of the day when it cannot anchor.

        Fetched after a split, it is no anchor, but if its close is within 5% of the
        endpoint's it is on the trade date's basis: an independent reading of the volume.
        """
        if (
            same is None
            or same.close is None
            or same.close <= 0
            or _log_gap(unadjusted["close"], same.close) > math.log(1 + SAME_DAY_TOLERANCE)
        ):
            return None
        anchor["volume_reference"] = same.anchor("same_day_untrusted")
        return decide_volume(
            bulk, raw, same.volume, math.log(VOLUME_SAME_DAY), VOLUME_SHARE_SAME_DAY
        )

    def _restore_without_anchor(self, outcome: SplitOutcome, found, same: _Bar | None, fail):
        """Restore a bar no trusted bar anchors, from FMP's two readings alone.

        Production 2026-12-26 (#606): the re-backfill's stored bars before a split were
        Twelve Data's, fetched after it, and 05-12 is not stored, so from 05-13 to each
        split no bar had an anchor (17,534 bars of 425 listings by 07-23). The file
        times the split ratio agreed with the endpoint in 98.6% of them, while 5,626 of
        the stored values were wrong (#926).

        The prices are written when exactly one candidate ratio other than 1 makes the
        two readings agree: the endpoint repeating the file's adjusted values agrees
        only with ratio 1, so it is not enough. The volume is the readings' own when
        they agree, else the one the stored bar of the day decides if its prices are on
        the trade date's basis (an independent reading although fetched after the
        split). Otherwise it is the endpoint's (98% right where a stored bar decided)
        and marked unverified: Owner decision 2026-12-26.
        """
        record = outcome.record
        unadjusted = record.unadjusted
        assert unadjusted is not None
        agreeing = [
            candidate
            for candidate in found
            if candidate.ratio != 1
            and all(
                _agrees(getattr(record, name), unadjusted[name], candidate.ratio)
                for name in PRICE_FIELDS
            )
        ]
        if len(agreeing) != 1:
            fail(
                "No trusted anchor (neither the stored day nor the previous trading day), "
                "and the unadjusted values do not single out one split ratio",
                unadjusted={k: _text(v) for k, v in unadjusted.items()},
            )
            return
        (accepted,) = agreeing
        anchor: dict = {"kind": "none"}
        bulk_volume, raw_volume = record.volume, unadjusted.get("volume")
        decided = decide_volume(
            bulk_volume, raw_volume, None, math.log(VOLUME_SAME_DAY), VOLUME_SHARE_SAME_DAY
        ) or self._stored_day_volume(same, unadjusted, bulk_volume, raw_volume, anchor)
        if decided is None:
            decided = _endpoint_volume(bulk_volume, raw_volume)
            anchor["volume_unverified"] = True
            self._volume_issue(outcome, accepted, bulk_volume, raw_volume)
        volume, basis = decided
        self._write_restored(outcome, accepted, anchor, volume, basis)

    def _volume_issue(
        self, outcome: SplitOutcome, accepted: Candidate, bulk: int | None, raw: int | None
    ) -> None:
        self._issue(
            outcome,
            SPLIT_VOLUME_UNVERIFIED,
            "warning",
            {
                "message": (
                    "The prices are restored but the volume cannot be verified: the endpoint's "
                    "is written and marked"
                ),
                "ratio": str(accepted.ratio),
                "volumes": {"bar": bulk, "unadjusted": raw},
            },
        )

    def _write_restored(
        self,
        outcome: SplitOutcome,
        accepted: Candidate,
        anchor: dict,
        volume: int | None,
        basis: str,
    ) -> None:
        record = outcome.record
        unadjusted = record.unadjusted
        assert unadjusted is not None
        outcome.record = replace(
            record,
            open=unadjusted.get("open") if record.open is not None else None,
            high=unadjusted.get("high") if record.high is not None else None,
            low=unadjusted.get("low") if record.low is not None else None,
            close=unadjusted["close"],
            volume=volume,
        )
        outcome.restoration = {
            "ratio": accepted.ratio,
            "action_ids": [str(action_id) for action_id in accepted.action_ids],
            "anchor": anchor,
            "volume_basis": basis,
            "adjusted": {
                **{name: _text(getattr(record, name)) for name in PRICE_FIELDS},
                "volume": record.volume,
            },
        }

    def _jump(
        self,
        outcome: SplitOutcome,
        splits: list[EffectiveSplit],
        same: _Bar | None,
        previous: _Bar | None,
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
        stored_agrees = (
            same is not None
            and same.close is not None
            and same.close > 0
            and abs(record.close / same.close - 1) <= STORED_AGREEMENT
        )
        severity = "error" if self.strict and not stored_agrees else "warning"
        self._issue(
            outcome,
            PRICE_JUMP_WITHOUT_SPLIT,
            severity,
            {
                "message": (
                    f"Close {record.close} is {float(record.close / previous.close):.4g} times "
                    f"the previous close {previous.close} ({previous.trade_date}) with no "
                    "effective split between them"
                ),
                "previous": previous.anchor("previous_day"),
                "threshold": JUMP_THRESHOLD,
                "stored_agrees": stored_agrees,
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
        unverified_volume = outcome.restoration is not None and volume_unverified(
            outcome.restoration
        )
        now = utc_now()
        if unverified_volume:
            # Marked at the write: the audit keeps it open while the restoration stands.
            assert outcome.restoration is not None
            flag = insert(MarketDataEODFlag).values(
                instrument_id=instrument_id,
                trade_date=day,
                reason="split_unverified",
                evidence=volume_flag_evidence(
                    outcome.restoration, outcome.record.volume, run_id, outcome.record.source
                ),
                created_at=now,
                updated_at=now,
            )
            await self.db.execute(
                flag.on_conflict_do_update(
                    index_elements=["instrument_id", "trade_date", "reason"],
                    index_where=MarketDataEODFlag.resolved_at.is_(None),
                    set_={"evidence": flag.excluded.evidence, "updated_at": now},
                )
            )
        reasons = (["split_unverified"] if outcome.settled and not unverified_volume else []) + (
            [] if outcome.jumped else ["price_jump"]
        )
        if not reasons:
            return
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
