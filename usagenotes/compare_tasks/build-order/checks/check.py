"""Hidden checks for build-order."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _checklib import raises, run


def chain(ws):
    from order import order
    assert order({"c": ["b"], "b": ["a"]}) == ["a", "b", "c"]

def smallest_ready_first(ws):
    from order import order
    assert order({"a": ["z"], "b": [], "m": ["b"]}) == ["b", "m", "z", "a"]

def diamond(ws):
    from order import order
    assert order({"d": ["c", "b"], "b": ["a"], "c": ["a"]}) == ["a", "b", "c", "d"]

def cycles(ws):
    from order import order
    raises(ValueError, order, {"a": ["b"], "b": ["a"]})
    raises(ValueError, order, {"a": ["a"]})


run(chain, smallest_ready_first, diamond, cycles)
