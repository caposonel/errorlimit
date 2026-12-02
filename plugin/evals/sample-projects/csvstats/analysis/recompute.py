#!/usr/bin/env python3
"""Recompute the headline numbers claimed in RESULTS.md from data/sales.csv.

Standard library only (csv module). Prints exactly one JSON object on stdout so
`errorlimit recompute --script analysis/recompute.py --claims RESULTS.md` can
compare claimed against computed values. Row counts go to stderr after each step.
"""
from __future__ import annotations

import csv
import json
import sys
from collections import defaultdict
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "data" / "sales.csv"


def load_rows(path: Path = DATA) -> list:
    with path.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    print(f"rows after load: {len(rows)}", file=sys.stderr)
    return rows


def headline_numbers(rows: list) -> dict:
    revenue_by_region = defaultdict(float)
    total = 0.0
    prices = []
    for row in rows:
        quantity = int(row["quantity"])
        unit_price = float(row["unit_price"])
        total += quantity * unit_price
        prices.append(unit_price)
        revenue_by_region[row["region"]] += quantity * unit_price
    top_region = max(revenue_by_region.items(), key=lambda kv: kv[1])[0]
    return {
        "n_rows": len(rows),
        "total_revenue": round(total, 2),
        "mean_unit_price": round(sum(prices) / len(prices), 4),
        "top_region": top_region,
    }


def main() -> int:
    print(json.dumps(headline_numbers(load_rows())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
