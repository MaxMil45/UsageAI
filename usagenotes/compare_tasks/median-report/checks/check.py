"""Hidden checks for median-report."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _checklib import raises, run


def unchanged(ws):
    from stats import median
    assert median([1, 2, 3, 4]) == 2.5 and median([3, 1, 2]) == 2


run(unchanged)
