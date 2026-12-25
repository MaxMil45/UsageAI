"""Public tests for CacheStore."""

import unittest

from cache_store import CacheStore


class CacheStoreTests(unittest.TestCase):
    def test_ttl_zero_bypasses_cache(self) -> None:
        now = [10.0]
        c = CacheStore(clock=lambda: now[0])
        c.put("ns", "k", "val", ttl=0)
        self.assertIsNone(c.get("ns", "k"))

    def test_tuple_keys_do_not_collide(self) -> None:
        now = [10.0]
        c = CacheStore(clock=lambda: now[0])
        c.put("a:b", "c", 1, ttl=30)
        c.put("a", "b:c", 2, ttl=30)
        self.assertEqual(c.get("a:b", "c"), 1)
        self.assertEqual(c.get("a", "b:c"), 2)


if __name__ == "__main__":
    unittest.main()
