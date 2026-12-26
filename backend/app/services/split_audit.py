"""Audit stored US equity daily bars against the effective splits (#606).

Run after each segment of a US equity re-backfill (and whenever events changed).
Every bar from ``start`` is read in date order per instrument:

- ``split_unverified``: an effective split took effect after the bar's date and no
  later than when its values were fetched, and no verified restoration wrote it.
  Such a bar may be adjusted for that split (FMP's later files, or Twelve Data's
  re-served values under #926). A bar restored without an anchor whose volume is the
  endpoint's, unverified, keeps this flag with ``volume_unverified`` in its evidence:
  its prices are verified (and anchor the jump check), its volume is not.
- ``price_jump``: the close is ``JUMP_THRESHOLD`` times or more away from the
  previous trusted bar with no effective split between them.

With ``apply`` the findings become open ``market_data_eod_flag`` rows (evidence
refreshed on rerun) and open flags in range that no longer hold are resolved; a
dry run changes nothing. Bars are kept either way.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.canonical import (
    CorporateAction,
    EODSplitRestoration,
    Instrument,
    MarketDataEOD,
    MarketDataEODFlag,
)
from app.services.effective_calendar import effective_days
from app.services.split_checks import (
    JUMP_THRESHOLD,
    MARGIN_DAYS,
    EffectiveSplit,
    explained,
    fetched_day,
    merge_splits,
    volume_flag_evidence,
    volume_unverified,
)
from app.utils import utc_now

BATCH = 300
SAMPLE = 50


@dataclass(frozen=True)
class Finding:
    instrument_id: UUID
    symbol: str
    trade_date: date
    reason: str
    evidence: dict


def _split_evidence(splits: list[EffectiveSplit], low: date, high: date) -> list[dict]:
    return [
        {
            "dates": [day.isoformat() for day in split.dates],
            "ratio": str(split.ratio),
            "action_ids": [str(action_id) for action_id in split.action_ids],
        }
        for split in splits
        if split.within(low, high)[0]
    ]


def audit_instrument(
    instrument_id: UUID,
    symbol: str,
    bars: list,
    restored: dict[tuple[date, UUID], dict],
    splits: list[EffectiveSplit],
) -> list[Finding]:
    """``restored``: each verified restoration (date, run) and its row's values."""
    """Findings for one instrument's bars, given in date order."""
    findings: list[Finding] = []
    # The latest trusted bar: an untrusted one between only measures its adjustment.
    last = None
    for bar in bars:
        if bar.close is None or bar.close <= 0:
            continue
        fetched = fetched_day(bar.source_fetched_at or bar.updated_at)
        restoration = restored.get((bar.trade_date, bar.run_id))
        trusted = restoration is not None or not explained(splits, bar.trade_date, fetched)
        if restoration is not None and volume_unverified(restoration):
            findings.append(
                Finding(
                    instrument_id,
                    symbol,
                    bar.trade_date,
                    "split_unverified",
                    {
                        "close": str(bar.close),
                        "fetched": fetched.isoformat(),
                        **volume_flag_evidence(restoration, bar.volume, bar.run_id, bar.source),
                    },
                )
            )
        if not trusted:
            findings.append(
                Finding(
                    instrument_id,
                    symbol,
                    bar.trade_date,
                    "split_unverified",
                    {
                        "close": str(bar.close),
                        "source": bar.source,
                        "fetched": fetched.isoformat(),
                        "run_id": str(bar.run_id) if bar.run_id else None,
                        "splits": _split_evidence(splits, bar.trade_date, fetched),
                    },
                )
            )
            continue
        if (
            last is not None
            and abs(math.log(float(bar.close) / float(last.close))) >= math.log(JUMP_THRESHOLD)
            and not explained(splits, last.trade_date, bar.trade_date)
        ):
            findings.append(
                Finding(
                    instrument_id,
                    symbol,
                    bar.trade_date,
                    "price_jump",
                    {
                        "close": str(bar.close),
                        "source": bar.source,
                        "previous_trade_date": last.trade_date.isoformat(),
                        "previous_close": str(last.close),
                        "multiple": round(float(bar.close / last.close), 6),
                        "threshold": JUMP_THRESHOLD,
                    },
                )
            )
        last = bar
    return findings


async def audit_us_equity_splits(
    db: AsyncSession,
    *,
    start: date,
    end: date,
    symbols: list[str] | None = None,
    apply: bool = False,
) -> dict:
    today = utc_now().date()
    open_days = sorted(
        date.fromisoformat(day["trade_date"])
        for day in await effective_days(
            db,
            "US",
            start - timedelta(days=3 * MARGIN_DAYS),
            today + timedelta(days=3 * MARGIN_DAYS),
        )
        if day["is_open"]
    )
    query = select(Instrument.instrument_id, Instrument.symbol).where(
        Instrument.market == "US", Instrument.asset_class == "equity"
    )
    if symbols:
        query = query.where(Instrument.symbol.in_([symbol.upper() for symbol in symbols]))
    instruments = list((await db.execute(query.order_by(Instrument.symbol))).tuples())

    findings: list[Finding] = []
    bars_read = 0
    for offset in range(0, len(instruments), BATCH):
        chunk = dict(instruments[offset : offset + BATCH])
        ids = list(chunk)
        bars: dict[UUID, list] = {}
        for row in await db.scalars(
            select(MarketDataEOD)
            .where(
                MarketDataEOD.instrument_id.in_(ids),
                MarketDataEOD.trade_date.between(start, end),
            )
            .order_by(MarketDataEOD.instrument_id, MarketDataEOD.trade_date)
        ):
            bars.setdefault(row.instrument_id, []).append(row)
        if not bars:
            continue
        restored: dict[UUID, dict] = {}
        for instrument_id, trade_date, run_id, ratio, anchor, adjusted in (
            await db.execute(
                select(
                    EODSplitRestoration.instrument_id,
                    EODSplitRestoration.trade_date,
                    EODSplitRestoration.run_id,
                    EODSplitRestoration.ratio,
                    EODSplitRestoration.anchor,
                    EODSplitRestoration.adjusted,
                ).where(
                    EODSplitRestoration.instrument_id.in_(list(bars)),
                    EODSplitRestoration.trade_date.between(start, end),
                )
            )
        ).tuples():
            restored.setdefault(instrument_id, {})[(trade_date, run_id)] = {
                "ratio": ratio,
                "anchor": anchor,
                "adjusted": adjusted,
            }
        actions: dict[UUID, list] = {}
        for instrument_id, action_id, ex_date, ratio in (
            await db.execute(
                select(
                    CorporateAction.instrument_id,
                    CorporateAction.action_id,
                    CorporateAction.ex_date,
                    CorporateAction.ratio,
                ).where(
                    CorporateAction.instrument_id.in_(list(bars)),
                    CorporateAction.action_type == "split",
                    CorporateAction.withdrawn_at.is_(None),
                    CorporateAction.ex_date > start - timedelta(days=MARGIN_DAYS),
                )
            )
        ).tuples():
            actions.setdefault(instrument_id, []).append((action_id, ex_date, ratio))
        for instrument_id, rows in bars.items():
            bars_read += len(rows)
            splits = merge_splits(actions.get(instrument_id, []), open_days)
            findings.extend(
                audit_instrument(
                    instrument_id,
                    chunk[instrument_id],
                    rows,
                    restored.get(instrument_id, {}),
                    splits,
                )
            )
        db.expunge_all()

    resolved = 0
    if apply:
        now = utc_now()
        for finding in findings:
            statement = insert(MarketDataEODFlag).values(
                instrument_id=finding.instrument_id,
                trade_date=finding.trade_date,
                reason=finding.reason,
                evidence=finding.evidence,
                created_at=now,
                updated_at=now,
            )
            await db.execute(
                statement.on_conflict_do_update(
                    index_elements=["instrument_id", "trade_date", "reason"],
                    index_where=MarketDataEODFlag.resolved_at.is_(None),
                    set_={"evidence": statement.excluded.evidence, "updated_at": now},
                )
            )
        found = {(f.instrument_id, f.trade_date, f.reason) for f in findings}
        scope = [instrument_id for instrument_id, _ in instruments]
        open_flags = list(
            (
                await db.execute(
                    select(
                        MarketDataEODFlag.flag_id,
                        MarketDataEODFlag.instrument_id,
                        MarketDataEODFlag.trade_date,
                        MarketDataEODFlag.reason,
                    ).where(
                        MarketDataEODFlag.resolved_at.is_(None),
                        MarketDataEODFlag.trade_date.between(start, end),
                        MarketDataEODFlag.instrument_id.in_(scope),
                    )
                )
            ).tuples()
        )
        stale = [flag_id for flag_id, *key in open_flags if tuple(key) not in found]
        for offset in range(0, len(stale), 1000):
            await db.execute(
                update(MarketDataEODFlag)
                .where(MarketDataEODFlag.flag_id.in_(stale[offset : offset + 1000]))
                .values(resolved_at=now, updated_at=now)
            )
        resolved = len(stale)
        await db.commit()

    by_reason = Counter(finding.reason for finding in findings)
    by_source = Counter((finding.reason, finding.evidence.get("source")) for finding in findings)
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "apply": apply,
        "instruments": len(instruments),
        "bars": bars_read,
        "findings": dict(sorted(by_reason.items())),
        "by_source": {
            f"{reason}:{source}": n for (reason, source), n in sorted(by_source.items(), key=str)
        },
        "instruments_flagged": len({finding.instrument_id for finding in findings}),
        "resolved": resolved,
        "sample": [
            {
                "symbol": finding.symbol,
                "trade_date": finding.trade_date.isoformat(),
                "reason": finding.reason,
                **finding.evidence,
            }
            for finding in findings[:SAMPLE]
        ],
    }
