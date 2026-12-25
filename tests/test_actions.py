"""Cost per action, from made-up Claude logs."""

import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from usagenotes import actions
from usagenotes.actions import action_of, advice, load_actions, opening_of, summarize_file
from usagenotes.parsers import _claude_model_weight

NOW = 1_800_000_000.0
MODEL = "claude-opus-5-6"


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def user(content, **extra):
    return {"type": "user", "message": {"role": "user", "content": content}, **extra}


def step(mid, ts, again=0, written=0, out=100, blocks=()):
    return {
        "type": "assistant", "timestamp": iso(ts),
        "message": {"id": mid, "model": MODEL, "content": list(blocks),
                    "usage": {"input_tokens": 0, "cache_creation_input_tokens": written,
                              "cache_read_input_tokens": again, "output_tokens": out}},
    }


def call(tid, name, **inp):
    return {"type": "tool_use", "id": tid, "name": name, "input": inp}


def result(tid, content):
    return user([{"type": "tool_result", "tool_use_id": tid, "content": content}])


def summed(data, key="cost"):
    out = {}
    for day in data["days"].values():
        for label, value in day[key].items():
            out[label] = out.get(label, 0) + value
    return out


class ActionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.logs, self.data = self.root / "projects", self.root / "data"
        self.logs.mkdir()
        self.data.mkdir()

    def write(self, *lines, name="a.jsonl"):
        path = self.logs / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(x if isinstance(x, str) else json.dumps(x) for x in lines), encoding="utf-8")
        os.utime(path, (NOW, NOW))
        return path

    def read(self, *lines, sub=False):
        return summarize_file(self.write(*lines), sub)

    def test_shares_add_up_and_text_is_charged_for_later_reading(self):
        got = self.read(
            user("Fix the bug in a.py"),
            step("m1", NOW - 90, written=10_000, blocks=[call("t1", "Read", file_path="a.py")]),
            result("t1", "x" * 10_000),
            step("m2", NOW - 60, again=10_000, written=4_100),
            step("m3", NOW - 30, again=14_100, written=100),
        )
        cost = summed(got)
        weight = _claude_model_weight(MODEL)
        real = weight * (2 * (10_000 + 4_100 + 100) + 0.1 * (10_000 + 14_100) + 5 * 300)
        self.assertAlmostEqual(sum(cost.values()), real, delta=real * 0.001)
        self.assertAlmostEqual(sum(d["total"] for d in got["days"].values()), real, places=3)
        # The start is written once and read again twice.
        self.assertAlmostEqual(cost[actions.START], weight * (2 * 10_000 + 0.1 * 20_000), delta=1)
        read = cost[actions.READING]
        self.assertGreater(read, weight * 2 * 3_900)
        self.assertLess(read, weight * 2.1 * 4_100 + 1)

    def test_a_shortened_chat_starts_again(self):
        got = self.read(
            step("m1", NOW - 90, written=100_000),
            step("m2", NOW - 60, written=20_000),
            step("m3", NOW - 30, again=20_000, written=100),
        )
        (day,) = got["days"].values()
        self.assertEqual(day["starts"], [100_000, 20_000])
        self.assertAlmostEqual(sum(day["cost"].values()), day["total"], delta=1)

    def test_images_are_counted_apart_from_text(self):
        image = [{"type": "image", "source": {}}, {"type": "text", "text": "ok"}]
        got = self.read(
            step("m1", NOW - 90, written=1_000, out=10, blocks=[call("t", "Read", file_path="a.png")]),
            result("t", image),
            step("m2", NOW - 60, again=1_000, written=1_510, out=10),
        )
        tokens = summed(got, "tokens")
        self.assertGreater(tokens[actions.IMAGES], 1_400)
        self.assertLess(tokens[actions.READING], 50)

    def test_repeated_and_broken_lines(self):
        one = {**step("m1", NOW - 90, written=1_000), "uuid": "u1"}
        got = self.read("{half", "[]", '{"message": null}', '{"message": "x"}', user(None), one, one,
                        {**step("m1", NOW - 89, written=1_000, out=300), "uuid": "u2"},
                        {**step("m2", NOW, written=5), "timestamp": "soon"})
        (day,) = got["days"].values()
        self.assertEqual(day["steps"], 1)
        self.assertAlmostEqual(day["total"], _claude_model_weight(MODEL) * (2_000 + 5 * 300))

    def test_lookups_and_a_lost_cache(self):
        got = self.read(
            step("m1", NOW - 90, written=50_000, blocks=[call("a", "Grep", pattern="x")]),
            step("m2", NOW - 60, again=50_000, written=100, blocks=[call("b", "Bash", command="git log")]),
            step("m3", NOW - 30, written=50_200, blocks=[call("c", "Write", file_path="b")]),
        )
        (day,) = got["days"].values()
        self.assertEqual((day["lookups"], day["lost"]), (1, 1))

    def test_subagent_openings_are_left_out(self):
        lines = (user("continue"), step("m1", NOW - 90, written=1_000))
        self.assertEqual(self.read(*lines)["chat"]["opening"], "open")
        self.assertIsNone(self.read(*lines, sub=True)["chat"])

    def test_names(self):
        for command, label in (("pytest -q", "Tests and checks"), ("git status", "Git and GitHub"),
                               ("cat a.py", actions.READING), ("npm run build", "Builds and installs"), ("foo", "Other commands")):
            self.assertEqual(action_of("Bash", {"command": command}), label)
        self.assertEqual(action_of("Bash", None), "Other commands")
        self.assertEqual(action_of("mcp__x__y", {}), "Connected tools (MCP)")
        self.assertEqual([opening_of(t) for t in ("What's the next step?", "Fix the typo", "x" * 700)], ["open", "short", "brief"])

    def test_cache_is_reused_and_dropped_when_rules_change(self):
        self.write(user("hello"), step("m1", NOW - 90, written=1_000))
        first = load_actions(self.logs, self.data, NOW)
        real, actions.summarize_file = actions.summarize_file, None
        try:
            self.assertEqual(load_actions(self.logs, self.data, NOW), first)
        finally:
            actions.summarize_file = real
        path = self.data / "actions_cache.json"
        self.assertNotIn("hello", path.read_text(encoding="utf-8"))
        old = json.loads(path.read_text(encoding="utf-8"))
        old["rules"] = -1
        old["files"] = {k: {"broken": 1} for k in old["files"]}
        path.write_text(json.dumps(old), encoding="utf-8")
        self.assertEqual(load_actions(self.logs, self.data, NOW), first)

    def test_no_logs(self):
        got = load_actions(self.root / "missing", self.data, NOW)
        self.assertFalse(got["available"])
        self.assertEqual((advice(got), actions.action_lines(got)), ([], []))

    def test_openings_need_enough_chats(self):
        for i in range(8):
            self.write(user("continue"), step("m", NOW - 90, written=9_000), name=f"o{i}.jsonl")
            if i < 7:
                self.write(user("fix a typo"), step("m", NOW - 90, written=1_000), name=f"s{i}.jsonl")
        self.assertEqual([o["opening"] for o in load_actions(self.logs, self.data, NOW)["openings"]], ["open"])
        self.write(user("fix a typo"), step("m", NOW - 90, written=1_000), name="s7.jsonl")
        got = load_actions(self.logs, self.data, NOW)
        self.assertEqual(len(got["openings"]), 2)
        self.assertEqual(advice(got), [])  # 16 steps are too few to advise on
        self.assertTrue(any("not proof" in line for line in advice({**got, "steps": actions.MIN_STEPS})))


if __name__ == "__main__":
    unittest.main()
