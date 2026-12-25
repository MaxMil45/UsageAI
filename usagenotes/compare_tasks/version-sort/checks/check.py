"""Hidden checks for version-sort."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _checklib import raises, run


def numeric(ws):
    from versions import sort_versions
    assert sort_versions(["1.10.0", "1.9.0", "10.0.0", "2.0.0"]) == ["1.9.0", "1.10.0", "2.0.0", "10.0.0"]

def words(ws):
    from versions import sort_versions
    assert sort_versions(["1.0.0", "1.0.0-rc", "1.0.0-alpha"]) == ["1.0.0-alpha", "1.0.0-rc", "1.0.0"]

def mixed(ws):
    from versions import sort_versions
    assert sort_versions(["1.0.1-beta", "1.0.0", "1.0.1"]) == ["1.0.0", "1.0.1-beta", "1.0.1"]


run(numeric, words, mixed)
