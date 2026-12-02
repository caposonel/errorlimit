# csvstats (errorlimit sample project)

A small CSV analysis used by the recompute check and the planted-bug drills.

- `data/sales.csv`: 30 rows of date, region, product, quantity, unit_price.
- `analysis/recompute.py`: prints the four headline numbers as JSON (csv module only).
- `analysis/analysis.py`: revenue by region and product; its guarded demo block is a deliberate
  leakage pattern for the heuristic lint and never runs during tests.
- `RESULTS.md`: the written claims; one of them is deliberately wrong so that
  `errorlimit recompute --script analysis/recompute.py --claims RESULTS.md` has something to catch.
