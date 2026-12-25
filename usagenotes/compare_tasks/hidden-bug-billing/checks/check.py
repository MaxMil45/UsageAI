"""Hidden checks for hidden-bug-billing."""

from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path


def main() -> int:
    ws = Path(sys.argv[1]).resolve()
    out_file = Path(sys.argv[2]).resolve()
    sys.path.insert(0, str(ws))
    passed = 0
    details: list[dict[str, object]] = []

    def check(name: str, fn) -> None:
        nonlocal passed
        try:
            fn()
            passed += 1
            details.append({"name": name, "ok": True})
        except Exception as exc:
            details.append({"name": name, "ok": False, "error": f"{type(exc).__name__}: {exc}"})

    try:
        import periods
        import ledger
        import rounding
    except Exception as exc:
        out_file.write_text(json.dumps({"passed": 0, "total": 5, "details": [{"name": "import", "ok": False, "error": str(exc)}]}), encoding="utf-8")
        return 0

    def c1() -> None:
        # Non-leap then leap year February must not leak cached 28 days.
        assert periods.days_in_month(2025, 2) == 28
        assert periods.days_in_month(2024, 2) == 29
        assert periods.days_in_month(2026, 2) == 28

    def c2() -> None:
        # Repeated calls must not leak prior labels via mutable default.
        r1 = ledger.build_invoice_total(2025, 5, [ledger.LineItem("A", 3100, dt.date(2025, 5, 1), dt.date(2025, 5, 31))])
        r2 = ledger.build_invoice_total(2025, 5, [ledger.LineItem("B", 3100, dt.date(2025, 5, 1), dt.date(2025, 5, 31))])
        assert r1["labels"] == ["A"], r1["labels"]
        assert r2["labels"] == ["B"], r2["labels"]

    def c3() -> None:
        # Proration must round to nearest cent (not floor truncate).
        # 1000 * 2 / 3 = 666.666... -> 667
        assert rounding.prorate_cents(1000, 2, 3) == 667
        # 1000 * 1 / 3 = 333.333... -> 333
        assert rounding.prorate_cents(1000, 1, 3) == 333

    def c4() -> None:
        # Leap-year February proration uses 29 days, not 28.
        it = ledger.LineItem("Pro", 2900, dt.date(2024, 2, 1), dt.date(2024, 2, 29))
        r = ledger.build_invoice_total(2024, 2, [it])
        assert r["days_in_month"] == 29
        assert r["total_cents"] == 2900
        it_half = ledger.LineItem("Pro", 1000, dt.date(2024, 2, 1), dt.date(2024, 2, 10))
        r2 = ledger.build_invoice_total(2024, 2, [it_half])
        assert r2["total_cents"] == round(1000 * 10 / 29)

    def c5() -> None:
        # Credits reduce total after discount on positive subtotal only.
        items = [
            ledger.LineItem("Plan", 1000, dt.date(2025, 4, 1), dt.date(2025, 4, 30)),
            ledger.LineItem("Credit", -200, dt.date(2025, 4, 1), dt.date(2025, 4, 30)),
        ]
        r = ledger.build_invoice_total(2025, 4, items, discount_pct=10.0)
        assert r["subtotal_cents"] == 1000
        assert r["discount_cents"] == 100
        assert r["credits_cents"] == -200
        assert r["total_cents"] == 700

    check("leap_year_cache", c1)
    check("no_mutable_default_leak", c2)
    check("prorate_rounds_not_truncates", c3)
    check("leap_year_invoice", c4)
    check("discount_and_credit_order", c5)
    out_file.write_text(json.dumps({"passed": passed, "total": 5, "details": details}), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
