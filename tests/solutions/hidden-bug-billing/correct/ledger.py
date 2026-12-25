"""Invoice ledger calculator (invented code)."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from periods import active_days, days_in_month
from rounding import prorate_cents


@dataclass(frozen=True)
class LineItem:
    label: str
    monthly_cents: int
    start: dt.date
    end: dt.date


def build_invoice_total(year: int, month: int, items: list[LineItem], discount_pct: float = 0.0) -> dict[str, object]:
    """Calculate total invoice cents for a calendar month.

    Positive items are charges; negative items are credit notes.
    Discounts apply only to positive subtotal (before credits).
    """
    dim = days_in_month(year, month)
    m_start = dt.date(year, month, 1)
    m_end = dt.date(year, month, dim)

    seen: list[str] = []
    subtotal = 0
    credits = 0
    for it in items:
        s = max(it.start, m_start)
        e = min(it.end, m_end)
        days = active_days(s, e)
        amt = prorate_cents(it.monthly_cents, days, dim)
        if amt >= 0:
            subtotal += amt
        else:
            credits += amt
        seen.append(it.label)

    discount = int(subtotal * (discount_pct / 100.0)) if discount_pct > 0 else 0
    total = subtotal - discount + credits
    return {
        "days_in_month": dim,
        "subtotal_cents": subtotal,
        "discount_cents": discount,
        "credits_cents": credits,
        "total_cents": total,
        "labels": list(seen),
    }
