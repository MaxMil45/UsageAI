"""Public tests for config_loader."""

import unittest

from config_loader import load_config


class ConfigTests(unittest.TestCase):
    def test_defaults(self) -> None:
        cfg = load_config()
        self.assertEqual(cfg["port"], 8080)
        self.assertFalse(cfg["debug"])


if __name__ == "__main__":
    unittest.main()
