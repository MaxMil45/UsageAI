"""Hidden checks for merge-intervals."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _checklib import raises, run


def norm(x):
    return [tuple(i) for i in x]

def overlap(ws):
    from intervals import merge
    assert norm(merge([(5, 8), (1, 3), (2, 4)])) == [(1, 4), (5, 8)]

def touching(ws):
    from intervals import merge
    assert norm(merge([(1, 2), (2, 3)])) == [(1, 3)]

def nested_and_empty(ws):
    from intervals import merge
    assert norm(merge([(1, 10), (2, 3), (4, 5)])) == [(1, 10)]
    assert norm(merge([])) == []

def input_kept(ws):
    from intervals import merge
    data = [(3, 4), (1, 2)]
    merge(data)
    assert data == [(3, 4), (1, 2)]


run(overlap, touching, nested_and_empty, input_kept)
