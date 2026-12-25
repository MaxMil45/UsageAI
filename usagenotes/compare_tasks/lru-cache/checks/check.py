"""Hidden checks for lru-cache."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _checklib import raises, run


def evicts_oldest(ws):
    from lru import LRUCache
    c = LRUCache(2); c.put("a", 1); c.put("b", 2); c.put("c", 3)
    assert c.get("a") is None and c.get("b") == 2 and c.get("c") == 3

def get_refreshes(ws):
    from lru import LRUCache
    c = LRUCache(2); c.put("a", 1); c.put("b", 2); c.get("a"); c.put("c", 3)
    assert c.get("a") == 1 and c.get("b") is None

def put_refreshes(ws):
    from lru import LRUCache
    c = LRUCache(2); c.put("a", 1); c.put("b", 2); c.put("a", 9); c.put("c", 3)
    assert c.get("a") == 9 and c.get("b") is None

def bad_capacity(ws):
    from lru import LRUCache
    raises(ValueError, LRUCache, 0)


run(evicts_oldest, get_refreshes, put_refreshes, bad_capacity)
