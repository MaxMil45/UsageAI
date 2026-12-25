"""Hidden checks for page-count."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _checklib import raises, run


def first_page(ws):
    from pages import paginate
    assert paginate([1, 2, 3], 1, 2) == {"items": [1, 2], "total_pages": 2}

def exact_fit(ws):
    from pages import paginate
    assert paginate([1, 2, 3, 4], 2, 2) == {"items": [3, 4], "total_pages": 2}

def empty_and_past(ws):
    from pages import paginate
    assert paginate([], 1, 5) == {"items": [], "total_pages": 0}
    assert paginate([1], 3, 5)["items"] == []

def invalid(ws):
    from pages import paginate
    raises(ValueError, paginate, [1], 0, 1)
    raises(ValueError, paginate, [1], 1, 0)


run(first_page, exact_fit, empty_and_past, invalid)
