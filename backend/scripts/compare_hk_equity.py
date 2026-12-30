"""Compare saved HKEX main/GEM quotes with FMP and optional FactSet observations.

Offline only. Each board contains hkex/YYYY-MM-DD.json and fmp_nonsplit.jsonl.
FMP groups are {"symbol": "0700.HK", "rows": [...]}. The official files contain
lists of {code, currency, shares, high, low, close}. See docs/operations/hkex.md.
"""

import argparse
import csv
import json
from collections import Counter
from decimal import Decimal
from pathlib import Path

# HKEX share consolidation notices (docs/operations/hkex.md). The inclusive
# observation cutoff is not a prediction of when parallel trading will start.
# These aliases are diagnostic only. They never supply a missing daily row.
CONSOLIDATIONS = {
    2901: (1549, "2026-12-28", "2026-12-29"),
    2931: (348, "2026-12-15", "2026-12-29"),
    2994: (1680, "2026-12-22", "2026-12-29"),
    2988: (1150, "2026-12-16", "2026-12-29"),
    8590: (8392, "2026-12-16", "2026-12-29"),
}
QUOTE_FIELDS = (("shares", "volume"), ("high", "high"), ("low", "low"), ("close", "close"))


def original_counter_check(key, quote, rows, quotes):
    """Compare a temporary counter with the original ticker on the same day."""
    day, code = key
    if code not in CONSOLIDATIONS or quote["currency"] != "HKD":
        return None
    original, start, through = CONSOLIDATIONS[code]
    if not start <= day <= through or quotes.get((day, original), {}).get("shares"):
        return None
    row = rows.get((day, original))
    if not row:
        return "original_missing"
    if not all(quote.get(field) is not None for field, _ in QUOTE_FIELDS):
        return "original_unverified"
    if (
        row.get("currency", "HKD") == "HKD"
        and row.get("open") is not None
        and quote["low"] <= row["open"] <= quote["high"]
        and all(quote[q] == row.get(r) for q, r in QUOTE_FIELDS)
    ):
        return "original_match"
    return "original_mismatch"


def read(path):
    return json.loads(path.read_text(), parse_float=Decimal)


def groups(path):
    with path.open() as stream:
        for line in stream:
            yield json.loads(line, parse_float=Decimal)


def metric(rows, quotes, opens):
    counts = Counter()
    for key, quote in quotes.items():
        row = rows.get(key)
        if not quote.get("shares"):
            if row and (row.get("volume") or 0) > 0:
                counts["false_volume"] += 1
            continue
        counts["traded"] += 1
        if not row:
            if quote.get("currency") == "CNY" and 80000 <= key[1] <= 89999:
                counts["rmb_counter_missing"] += 1
                continue
            counts["missing"] += 1
            if check := original_counter_check(key, quote, rows, quotes):
                counts[check] += 1
            continue
        counts["covered"] += 1
        if row.get("volume") == 0:
            counts["zero_volume"] += 1
        if all(quote.get(q) == row.get(r) for q, r in QUOTE_FIELDS):
            counts["exact"] += 1
        low, high = quote.get("low") or quote.get("close"), quote.get("high") or quote.get("close")
        price = row.get("open")
        if (
            price
            and low
            and high
            and (price >= high * Decimal("1.8") or low >= price * Decimal("1.8"))
        ):
            counts["open_scale"] += 1
        if key in opens and price is not None:
            counts["open_pairs"] += 1
            if price == opens[key]:
                counts["open_exact"] += 1
            if abs(price - opens[key]) > Decimal("0.005"):
                counts["open_diff_gt_005"] += 1
    return dict(counts)


def compare(args):
    members = {int(m["symbol"]): m["currency"] for m in read(args.members)["members"]}
    opens = {}
    if args.factset:
        mapping = {v: int(k) for k, v in read(args.factset / "mapping.json").items()}
        for group in groups(args.factset / "prices.jsonl"):
            for r in group["rows"]:
                code = mapping.get(r["fsym_id"])
                if code in members and members[code] == r["currency"] and r.get("price_open"):
                    opens[group["date"], code] = r["price_open"]
    days = sorted(
        set.intersection(
            *[
                {p.stem for p in (board / "hkex").glob("????-??-??.json")}
                for board in (args.main, args.gem)
            ]
        )
    )[-args.days :]
    if not days:
        raise ValueError("no common report dates")
    output = {"first": days[0], "last": days[-1], "dates": len(days)}
    for label, board in (("main", args.main), ("gem", args.gem)):
        quotes = {
            (day, int(q["code"])): q
            for day in days
            for q in read(board / "hkex" / f"{day}.json")
            if members.get(int(q["code"])) == q["currency"]
        }
        rows = {}
        for group in groups(board / "fmp_nonsplit.jsonl"):
            for r in group["rows"]:
                if r["symbol"] != group["symbol"]:
                    raise ValueError("mismatched FMP symbol")
                key = (r["date"], int(r["symbol"].split(".")[0]))
                if key in rows:
                    raise ValueError("duplicate FMP row")
                rows[key] = {
                    **{k: r.get("adj" + k.title()) for k in ("open", "high", "low", "close")},
                    "volume": r.get("volume"),
                    "currency": r.get("currency", "HKD"),
                }
        output[label] = metric(rows, quotes, opens)
        for path in args.bulk:
            bulk = {}
            with path.open() as stream:
                for row in csv.DictReader(stream):
                    code, _, suffix = row["symbol"].partition(".")
                    if code.isdigit() and suffix == "HK":
                        bulk[row["date"], int(code)] = {
                            k: Decimal(row[k]) if row[k] else None
                            for k in ("open", "high", "low", "close", "volume")
                        }
            dates = {k[0] for k in bulk}
            output[label + "_" + path.name] = metric(
                bulk, {k: q for k, q in quotes.items() if k[0] in dates}, opens
            )
        for path in args.full:
            full = {(r["date"], int(r["symbol"].split(".")[0])): r for r in read(path)}
            output[label + "_" + path.name] = metric(
                full, {k: q for k, q in quotes.items() if k in full}, opens
            )
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("main", "gem", "members"):
        parser.add_argument("--" + option, required=True, type=Path)
    parser.add_argument("--factset", type=Path)
    parser.add_argument("--bulk", type=Path, action="append", default=[])
    parser.add_argument("--full", type=Path, action="append", default=[])
    parser.add_argument("--days", type=int, default=20)
    print(json.dumps(compare(parser.parse_args()), indent=2))
