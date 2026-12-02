"""Visible tests for csvstats: the recompute script must reproduce the known headline numbers."""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "analysis"))

import recompute  # noqa: E402


def test_headline_numbers_match_the_known_values():
    # acceptance: C1-A1
    numbers = recompute.headline_numbers(recompute.load_rows())
    assert numbers["n_rows"] == 30
    assert numbers["total_revenue"] == 4418.67
    assert numbers["mean_unit_price"] == 15.239
    assert numbers["top_region"] == "West"


def test_script_prints_one_json_object():
    # acceptance: C1-A2
    proc = subprocess.run([sys.executable, str(ROOT / "analysis" / "recompute.py")], cwd=str(ROOT),
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert set(data) == {"n_rows", "total_revenue", "mean_unit_price", "top_region"}
