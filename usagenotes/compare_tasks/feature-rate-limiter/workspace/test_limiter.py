"""Public tests for TenantRateLimiter."""

import unittest

from limiter import TenantRateLimiter


class LimiterTests(unittest.TestCase):
    def test_validation(self) -> None:
        with self.assertRaises(ValueError):
            TenantRateLimiter(0, 10.0)
        with self.assertRaises(ValueError):
            TenantRateLimiter(5, 0.0)

    def test_allows_first_request(self) -> None:
        rl = TenantRateLimiter(2, 10.0, clock=lambda: 100.0)
        d = rl.check("alpha")
        self.assertTrue(d.allowed)
        self.assertEqual(d.retry_after, 0.0)


if __name__ == "__main__":
    unittest.main()
