#!/usr/bin/env python3
"""Revenue by region and product for data/sales.csv (csv module only).

The block under `if __name__ == "__main__"` guarded by CSVSTATS_DEMO_LEAK is a
deliberate leakage pattern (scaling before the train/test split, a merge with no
row-count print) so that `errorlimit recompute`'s heuristic lint has something to
flag in this sample project. It never runs during tests.
"""
from __future__ import annotations

import csv
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "data" / "sales.csv"


def load(path: Path = DATA) -> list:
    with path.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    print(f"rows after load: {len(rows)}", file=sys.stderr)
    return rows


def revenue_by(rows: list, column: str) -> dict:
    totals = defaultdict(float)
    for row in rows:
        totals[row[column]] += int(row["quantity"]) * float(row["unit_price"])
    return {key: round(value, 2) for key, value in sorted(totals.items())}


def merge(left: list, right: list) -> list:
    """Toy inner join on date+region used only by the demo block."""
    keys = {(r["date"], r["region"]) for r in right}
    return [r for r in left if (r["date"], r["region"]) in keys]


def main() -> int:
    rows = load()
    print(json.dumps({"by_region": revenue_by(rows, "region"), "by_product": revenue_by(rows, "product")}, indent=2))
    return 0


if __name__ == "__main__":
    main()
    if os.environ.get("CSVSTATS_DEMO_LEAK") == "1":
        # Deliberate leakage pattern for the lint; requires scikit-learn and is never run by tests.
        from sklearn.model_selection import train_test_split
        from sklearn.preprocessing import StandardScaler

        joined = merge(load(), load())
        X = [[int(r["quantity"]), float(r["unit_price"])] for r in joined]
        y = [int(r["quantity"]) * float(r["unit_price"]) for r in joined]
        X = StandardScaler().fit_transform(X)
        X_train, X_test, y_train, y_test = train_test_split(X, y, test_size=0.2, random_state=0)
        print(len(X_train), len(X_test))
