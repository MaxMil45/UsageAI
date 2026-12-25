"""Billing period helpers (invented code)."""

from __future__ import annotations

import datetime as dt

# Cache of days per month number.
_DAYS_CACHE: dict[int, int] = {}


def days_in_month(year: int, month: int) -> int:
    """Return number of calendar days in the given year and month."""
    if (year, month) in _DAYS_CACHE:
        return _DAYS_CACHE[(year, month)]
    if month == 12:
        nxt = dt.date(year + 1, 1, 1)
    else:
        nxt = dt.date(year, month + 1, 1)
    days = (nxt - dt.date(year, month, 1)).days
    _DAYS_CACHE[(year, month)] = days
    return days


def active_days(start: dt.date, end: dt.date) -> int:
    """Return inclusive count of active days, or 0 if end < start."""
    if end < start:
        return 0
    return (end - start).days + 1
