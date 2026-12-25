"""Hidden checks for small-calculator."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _checklib import raises, run


def precedence(ws):
    from calc import evaluate
    assert evaluate("2 + 3 * 4") == 14 and evaluate("10-2-3") == 5

def nesting_and_unary(ws):
    from calc import evaluate
    assert evaluate("-(2+3)*(4-1)") == -15 and evaluate("2*-3") == -6 and evaluate("((7))") == 7

def rejects(ws):
    from calc import evaluate
    for bad in ("", "2**3", "4/2", "abs(1)", "1.5", "(1+2", "1+", "__import__('os')"):
        raises(ValueError, evaluate, bad)


run(precedence, nesting_and_unary, rejects)
