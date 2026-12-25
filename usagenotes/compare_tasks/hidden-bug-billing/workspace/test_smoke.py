"""Public smoke tests for invoice ledger."""

import datetime as dt
import unittest

from ledger import LineItem, build_invoice_total


class SmokeTests(unittest.TestCase):
    def test_full_month_single_item(self) -> None:
        item = LineItem("Basic", 3000, dt.date(2025, 4, 1), dt.date(2025, 4, 30))
        res = build_invoice_total(2025, 4, [item])
        self.assertEqual(res["total_cents"], 3000)
        self.assertEqual(res["days_in_month"], 30)


if __name__ == "__main__":
    unittest.main()
