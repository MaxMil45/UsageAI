"""Hidden checks for duration-text."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _checklib import raises, run


def all_parts(ws):
    from human import human
    assert human(3723) == "1h 2m 3s"

def skips_zero(ws):
    from human import human
    assert human(3605) == "1h 5s" and human(120) == "2m" and human(90000) == "25h"

def zero_and_negative(ws):
    from human import human
    assert human(0) == "0s"
    raises(ValueError, human, -1)


run(all_parts, skips_zero, zero_and_negative)
