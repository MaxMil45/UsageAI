"""Public smoke tests for job graph runner."""

import unittest

from runner import run_graph


class RunnerSmokeTests(unittest.TestCase):
    def test_linear_chain(self) -> None:
        order = []
        deps = {"b": ["a"], "c": ["b"]}
        actions = {
            "a": lambda: order.append("a"),
            "b": lambda: order.append("b"),
            "c": lambda: order.append("c"),
        }
        st = run_graph(deps, actions)
        self.assertEqual(st, {"a": "ok", "b": "ok", "c": "ok"})
        self.assertEqual(order, ["a", "b", "c"])


if __name__ == "__main__":
    unittest.main()
