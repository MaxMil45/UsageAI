"""Hidden checks for safe-transfer."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _checklib import raises, run


def fails(kind, args):
    from bank import transfer
    acc = {"a": 10, "b": 0}
    raises(kind, transfer, acc, *args)
    assert acc == {"a": 10, "b": 0}, acc

def moves(ws):
    from bank import transfer
    acc = {"a": 10, "b": 0}
    transfer(acc, "a", "b", 10)
    assert acc == {"a": 0, "b": 10}

def unknown_target(ws):
    fails(KeyError, ("a", "zz", 1))

def unknown_source(ws):
    fails(KeyError, ("zz", "a", 1))

def bad_amounts(ws):
    for amount in (0, -1, 11):
        fails(ValueError, ("a", "b", amount))


run(moves, unknown_target, unknown_source, bad_amounts)
