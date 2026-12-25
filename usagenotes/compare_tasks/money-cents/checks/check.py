"""Hidden checks for money-cents."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _checklib import raises, run


def totals(ws):
    from cart import total_cents
    assert total_cents([(10, 3), (1175, 1)]) == 1205 and total_cents([]) == 0

def formats(ws):
    from money import format_money
    assert format_money(1205) == "$12.05" and format_money(0) == "$0.00" and format_money(123456) == "$1234.56"

def negative(ws):
    from money import format_money
    assert format_money(-50) == "-$0.50" and format_money(-1205) == "-$12.05"

def receipt_line(ws):
    from cart import receipt
    assert receipt([(10, 3)]) == "Total: $0.30"


run(totals, formats, negative, receipt_line)
