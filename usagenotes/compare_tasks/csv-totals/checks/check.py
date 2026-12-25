"""Hidden checks for csv-totals."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _checklib import raises, run


def simple(ws):
    from totals import totals
    assert totals("category,note,cents\nfood,a,5\nfood,b,7") == {"food": 12}

def quoted_commas(ws):
    from totals import totals
    assert totals('category,note,cents\nfood,"a, b",5\ngas,"say ""hi"", ok",-2\n') == {"food": 5, "gas": -2}

def blanks(ws):
    from totals import totals
    assert totals("category,note,cents\n\nx,n,1\n\n") == {"x": 1}
    assert totals("category,note,cents\n") == {}


run(simple, quoted_commas, blanks)
