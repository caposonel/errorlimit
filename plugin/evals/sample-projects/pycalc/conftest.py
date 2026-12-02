# Make `import pycalc` work however pytest is invoked (from this directory or a parent).
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
