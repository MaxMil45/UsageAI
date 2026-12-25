"""Hidden checks for slug-separators."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _checklib import raises, run


def basic(ws):
    from slug import slugify
    assert slugify("Hello World") == "hello-world"

def runs(ws):
    from slug import slugify
    assert slugify("a  --  b_c") == "a-b-c"

def edges(ws):
    from slug import slugify
    assert slugify("  Release 2.0! ") == "release-2-0"
    assert slugify("!!!") == ""


run(basic, runs, edges)
