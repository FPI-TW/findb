"""Audit stored US equity daily bars against the effective splits (#606).

Lists bars a later split may have adjusted without a verified replacement
(``split_unverified``) and jumps no split explains (``price_jump``). Dry-run unless
--apply, which records them as open ``market_data_eod_flag`` rows and resolves the
open flags in range that no longer hold. Bars are never changed.
"""

import argparse
import asyncio
import json
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.base import engine
from app.services.split_audit import audit_us_equity_splits
from app.utils import utc_now


async def run(args: argparse.Namespace) -> dict:
    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            return await audit_us_equity_splits(
                db,
                start=args.start,
                end=args.end or utc_now().date(),
                symbols=args.symbol or None,
                apply=args.apply,
            )
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, default=date(2026, 5, 13))
    parser.add_argument("--end", type=date.fromisoformat, default=None)
    parser.add_argument("--symbol", action="append", help="limit to these symbols (repeatable)")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(args)), ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
