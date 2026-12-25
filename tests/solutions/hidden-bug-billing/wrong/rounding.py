"""Currency rounding helpers (invented code)."""

from __future__ import annotations


def round_cents(amount_cents: float) -> int:
    """Round a fractional cent amount to the nearest whole cent."""
    return int(round(amount_cents))


def prorate_cents(monthly_cents: int, days_active: int, days_total: int) -> int:
    """Prorate a monthly amount in integer cents."""
    if days_active <= 0 or days_total <= 0:
        return 0
    if days_active >= days_total:
        return monthly_cents
    return round_cents(monthly_cents * days_active / days_total)
