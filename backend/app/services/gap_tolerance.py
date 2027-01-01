"""How many members a daily plan may leave unfilled without an overdue alert.

FMP's whole-market US equity file lacks a few listings every day that the Twelve Data
fill cannot supply either, mostly when-issued symbols and listings that stopped
trading: from 2026-12-22 to 2026-12-31, one to four of about 5,850 members. The Owner
accepted up to 1% of the plan on 2027-01-01, and 2.5% for FMP's HK equities that day
(their first dates missed 1.3% to 2.1%). An HK date is judged once its T+3 retry window
no longer defers it.

A plan within that share past its deadline is no longer late: the monitor raises no
missing-delivery alert and the feed is not overdue for the freshness alarm. Each
unfilled member keeps its stored missing or blocked outcome and reason, and the plan
stays incomplete, so the gaps remain listed in the plan summary and on the Dashboard.
"""

from __future__ import annotations

from fractions import Fraction

# (provider, dataset_key) -> largest share of the plan's expected members that may
# stay missing or blocked.
GAP_TOLERANCE: dict[tuple[str, str], Fraction] = {
    ("fmp", "us_equity_fmp_eod"): Fraction(1, 100),
    ("fmp", "hk_equity_fmp_eod"): Fraction(25, 1000),
}


def within_gap_tolerance(provider: str, dataset_key: str, *, expected: int, gaps: int) -> bool:
    """Whether ``gaps`` unfilled members (missing plus blocked) stay within the share."""
    share = GAP_TOLERANCE.get((provider, dataset_key))
    return share is not None and 0 < gaps <= expected * share
