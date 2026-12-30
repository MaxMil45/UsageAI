"""Cost per action, from made-up Claude logs."""

import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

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


        self.assertTrue(any("not proof" in line for line in advice({**got, "steps": actions.MIN_STEPS})))


class GeminiActionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.gemini = self.root / "gemini"
        self.t3 = self.root / "t3"
        self.data = self.root / "data"
        self.data.mkdir()

    def write_chat(self, cid, *lines, in_t3=False, name="transcript_full.jsonl"):
        if in_t3:
            logs = self.t3 / "providers" / "antigravity" / "acct1" / "antigravity-acp" / "brain" / cid / ".system_generated" / "logs"
        else:
            logs = self.gemini / "brain" / cid / ".system_generated" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        path = logs / name
        path.write_text("\n".join(x if isinstance(x, str) else json.dumps(x) for x in lines), encoding="utf-8")
        os.utime(path, (NOW, NOW))
        return path

    @staticmethod
    def g_user(text, ts=NOW - 120, media=None):
        rec = {"type": "USER_INPUT", "created_at": iso(ts), "content": text}
        if media is not None:
            rec["media"] = media
        return rec

    @staticmethod
    def g_plan(ts=NOW - 90, inp=1_000, cr=0, out=100, content="", tool_calls=(), model="gemini-demo"):
        return {
            "type": "PLANNER_RESPONSE", "created_at": iso(ts), "model": model,
            "input_tokens": inp, "cache_read_tokens": cr, "output_tokens": out,
            "content": content, "tool_calls": list(tool_calls),
        }

    @staticmethod
    def g_gen(content, ts=NOW - 80, media=None):
        rec = {"type": "GENERIC", "created_at": iso(ts), "content": content}
        if media is not None:
            rec["media"] = media
        return rec

    def test_shares_add_up_and_gemini_tool_names(self):
        p = self.write_chat(
            "chat1",
            self.g_user("Fix the sorting bug in sort.py"),
            self.g_plan(NOW - 90, inp=10_000, cr=0, out=100,
                        tool_calls=[{"name": "read_file", "args": {"Path": "sort.py"}}]),
            self.g_gen("x" * 10_000),
            self.g_plan(NOW - 60, inp=4_100, cr=10_000, out=100,
                        tool_calls=[{"name": "run_command", "args": {"CommandLine": "pytest -q"}}]),
            self.g_gen("ok"),
            self.g_plan(NOW - 30, inp=200, cr=14_100, out=100),
        )
        got = actions.summarize_gemini_file(p)
        cost = summed(got)
        real = (10_000 + 4_100 + 200) + 0.1 * (10_000 + 14_100) + 4.0 * 300
        self.assertAlmostEqual(sum(cost.values()), real, delta=real * 0.001)
        self.assertAlmostEqual(cost[actions.START], 10_000 + 0.1 * 20_000, delta=1)
        counts = summed(got, "count")
        self.assertEqual((counts[actions.READING], counts["Tests and checks"]), (1, 1))
        self.assertEqual(action_of("run_command", {"CommandLine": "git status"}), "Git and GitHub")
        self.assertEqual(action_of("edit_file", {"Path": "a.py"}), "Saving files (the tool's answer)")
        self.assertEqual(action_of("write_file", {"Path": "a.py"}), "Saving files (the tool's answer)")
        self.assertEqual(action_of("search_web", {"query": "test"}), "Web search and pages")
        self.assertEqual(action_of("invoke_subagent", {}), "Subagents (their reports)")
        self.assertEqual(action_of("mcp_t3-code_delegate_task", {}), "Subagents (their reports)")
        self.assertEqual(action_of("mcp_t3-code_tool_call", {}), "Connected tools (MCP)")
        self.assertEqual(action_of("call_mcp_tool", {}), "Connected tools (MCP)")

    def test_checkpoint_and_images_only_count_image_mime(self):
        p = self.write_chat(
            "chat_cp",
            self.g_user("Inspect files", media=[
                {"mime_type": "image/png", "uri": "a.png"},
                {"mime_type": "application/pdf", "uri": "doc.pdf"},
            ]),
            self.g_plan(NOW - 100, inp=100_000, cr=0, out=50,
                        tool_calls=[{"name": "read_file", "args": {"Path": "shot.png"}}]),
            self.g_gen("ok", media=[{"mime_type": "image/jpeg", "uri": "b.jpg"}]),
            {"type": "CHECKPOINT", "created_at": iso(NOW - 70), "input_tokens": 5_000, "cache_read_tokens": 100_000, "output_tokens": 200},
            self.g_plan(NOW - 40, inp=15_000, cr=0, out=50),
        )
        got = actions.summarize_gemini_file(p)
        (day,) = got["days"].values()
        self.assertEqual(day["steps"], 3)
        self.assertEqual(day["starts"], [100_000, 15_000])
        tokens = summed(got, "tokens")
        self.assertGreater(tokens[actions.IMAGES], 1_000)

    def test_missing_dirs_and_no_or_locked_or_incomplete_t3_db(self):
        import sqlite3
        from usagenotes.t3_db import load_t3_metadata

        got = actions.load_gemini_actions(self.root / "no_gemini", self.root / "no_t3", self.data, NOW)
        self.assertFalse(got["available"])
        self.assertEqual(actions.action_lines(got, provider="Gemini"), [])
        self.assertEqual(actions.advice(got, "Gemini"), [])

        # Missing DB
        self.assertFalse(load_t3_metadata(self.root / "no_t3")["available"])

        # Missing columns / tables DB
        bad_db_dir = self.root / "bad_t3"
        bad_db_dir.mkdir()
        con = sqlite3.connect(bad_db_dir / "statev2.sqlite")
        con.execute("CREATE TABLE other_table (id TEXT)")
        con.commit()
        con.close()
        self.assertFalse(load_t3_metadata(bad_db_dir)["available"])

        # Locked DB: load_t3_metadata fails gracefully, load_gemini_actions still works
        lock_dir = self.root / "lock_t3"
        lock_dir.mkdir()
        lock_db = lock_dir / "statev2.sqlite"
        writer = sqlite3.connect(lock_db, isolation_level=None)
        writer.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT)")
        writer.execute("CREATE TABLE orchestration_v2_projection_provider_threads (thread_id TEXT)")
        writer.execute("BEGIN EXCLUSIVE")
        try:
            with mock.patch("usagenotes.t3_db.LOCK_WAIT_SECONDS", 0.1):
                self.assertFalse(load_t3_metadata(lock_dir)["available"])
                self.assertFalse(actions.load_gemini_actions(self.gemini, lock_dir, self.data, NOW)["available"])
        finally:
            writer.execute("ROLLBACK")
            writer.close()

    def test_empty_chat_missing_fields_interrupted_and_unknown_tool(self):
        self.write_chat("empty_bytes", "")
        self.write_chat("only_user", self.g_user("hello"))
        p_missing = self.write_chat(
            "missing_fields",
            "{broken",
            "[]",
            {"type": "PLANNER_RESPONSE"},
            {"type": "GENERIC"},
            {"type": "PLANNER_RESPONSE", "created_at": iso(NOW - 60), "input_tokens": 2_000,
             "tool_calls": [{"name": "mystery_tool"}, "bad_tc"]},
            {"type": "GENERIC", "content": None},
        )
        # Interrupted chat: 2 calls, only 1 GENERIC before next PLANNER_RESPONSE, then EOF
        p_int = self.write_chat(
            "interrupted",
            self.g_plan(NOW - 90, inp=5_000, tool_calls=[
                {"name": "read_file", "args": {"Path": "a.py"}},
                {"name": "run_command", "args": {"CommandLine": "pytest"}},
            ]),
            self.g_gen("file contents"),
            self.g_plan(NOW - 60, inp=500, cr=5_000, tool_calls=[
                {"name": "edit_file", "args": {"Path": "a.py"}},
            ]),
            self.g_gen("saved ok"),
            self.g_plan(NOW - 30, inp=100, cr=5_500, tool_calls=[
                {"name": "run_command", "args": {"CommandLine": "pytest"}},
            ]),
        )
        got_missing = actions.summarize_gemini_file(p_missing)
        self.assertEqual(summed(got_missing, "count")["Other tools"], 1)
        got_int = actions.summarize_gemini_file(p_int)
        counts = summed(got_int, "count")
        self.assertEqual(counts["Saving files (the tool's answer)"], 1)
        self.assertEqual(counts["Tests and checks"], 2)
        self.assertAlmostEqual(sum(summed(got_int).values()), sum(d["total"] for d in got_int["days"].values()), delta=1)
        got_all = actions.load_gemini_actions(self.gemini, self.t3, self.data, NOW)
        self.assertEqual(got_all["chats"], 2)
        # Too few chats: says so instead of giving a figure
        lines = actions.action_lines(got_all, provider="Gemini")
        self.assertEqual(len(lines), 1)
        self.assertIn("too few chats", lines[0])
        self.assertNotIn("%", lines[0])
        self.assertEqual(actions.advice(got_all, "Gemini"), [])

    def test_very_many_steps(self):
        lines = [self.g_user("Long task")]
        for i in range(600):
            lines.append(self.g_plan(NOW - 10_000 + i * 10, inp=500, cr=10_000 + i * 500, out=50,
                                     tool_calls=[{"name": "read_file", "args": {"Path": f"f{i}.py"}}]))
            lines.append(self.g_gen("x" * 200))
        p = self.write_chat("many_steps", *lines)
        got = actions.summarize_gemini_file(p)
        (day,) = got["days"].values()
        self.assertEqual(day["steps"], 600)
        self.assertAlmostEqual(sum(day["cost"].values()), day["total"], delta=day["total"] * 0.001)

    def test_prefers_full_dedupes_caches_and_separates_from_claude(self):
        # Put short transcript in gemini dir and full in t3 dir for same chat id
        self.write_chat("dup_id", self.g_plan(NOW - 90, inp=1_000), name="transcript.jsonl")
        self.write_chat("dup_id", self.g_plan(NOW - 90, inp=5_000), in_t3=True, name="transcript_full.jsonl")
        for i in range(7):
            self.write_chat(f"c{i}", self.g_plan(NOW - 90, inp=2_000, cr=1_000, out=50), in_t3=(i % 2 == 0))
        first = actions.load_gemini_actions(self.gemini, self.t3, self.data, NOW)
        self.assertEqual(first["chats"], 8)
        self.assertEqual(first["start_tokens"], 3_000)  # median of seven 3k starts + one 5k full transcript
        self.assertIn(5_000, [s for f in actions._gemini_transcripts(self.gemini, self.t3)
                              for d in actions.summarize_gemini_file(f)["days"].values() for s in d["starts"]])
        real, actions.summarize_gemini_file = actions.summarize_gemini_file, None
        try:
            self.assertEqual(actions.load_gemini_actions(self.gemini, self.t3, self.data, NOW), first)
        finally:
            actions.summarize_gemini_file = real
        cache_path = self.data / "gemini_actions_cache.json"
        old = json.loads(cache_path.read_text(encoding="utf-8"))
        old["rules"] = -1
        cache_path.write_text(json.dumps(old), encoding="utf-8")
        self.assertEqual(actions.load_gemini_actions(self.gemini, self.t3, self.data, NOW), first)

        # Advice says Gemini and never blames model switches alone for short-pause reloads
        fake = {**first, "steps": actions.MIN_STEPS, "cache_lost": 12, "cache_lost_share_pct": 2.5}
        lines = actions.action_lines(fake, provider="Gemini")
        self.assertIn("estimate", lines[0])
        self.assertIn("Gemini", lines[0])
        tips = actions.advice(fake, "Gemini")
        self.assertTrue(any("short pauses can also miss the cache" in t for t in tips))
        self.assertFalse(any("Claude" in t for t in tips))


if __name__ == "__main__":
    unittest.main()
