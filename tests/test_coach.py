"""coach: only typed messages count, and habits are compared without saving text."""

import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from usagenotes.__main__ import _warm_claude_caches
from usagenotes.cache import load_cache
from usagenotes.check import check_message
from usagenotes.coach import _excerpt, analyze, coach_lines, coach_main, read_chats, sample_chats, typed_text
from usagenotes.coach_page import checker_script, render_page
from usagenotes.parsers import list_claude_files
from usagenotes.privacy import extract_word_counts
from usagenotes.readings import CLAUDE_UNIT_RULES, load_readings, record_readings
from usagenotes.repeats import summarize_claude_reads

NOW = 1_800_000_000.0


def user(text, **extra):
    return {"type": "user", "message": {"role": "user", "content": text}, **extra}


class TypedText(unittest.TestCase):
    def test_messages_written_by_programs_are_left_out(self):
        for row in (
            user('[T3 Code: the agent in T3 thread "a" sent this message, not the user.]\n\nDo it'),
            user("Delegated task node:x (Review) in child thread"),
            user("Update on pull request #3 (https://example.test)"),
            user("fix it", turnOrigin={"kind": "task_notification"}),
            user("fix it", entrypoint="sdk-cli"),
            user("ok", toolUseResult={"a": 1}),
        ):
            self.assertIsNone(typed_text(row), row)

    def test_added_blocks_are_removed_and_handoffs_keep_only_the_new_message(self):
        self.assertEqual(
            typed_text(user('Fix it\n\n<t3_context version="1">\nx\n</t3_context>\n[Attached image "a.png"]')),
            ("Fix it", True),
        )
        self.assertEqual(
            typed_text(user("Context handoff (x):\nold words\nUser message:\nhow long?")),
            ("how long?", False),
        )


class Coach(unittest.TestCase):
    def _chats(self, root):
        def write(n, request, tokens, follow=None):
            stamp = "2027-01-14T10:00:00Z"
            rows = [user(request, uuid=f"u{n}", timestamp=stamp, cwd="/home/sam/App"),
                    {"type": "assistant", "timestamp": stamp,
                     "message": {"id": f"m{n}", "model": "claude-sonnet-x", "usage": {"input_tokens": tokens}}}]
            if follow:
                rows.append(user(follow, uuid=f"f{n}", timestamp="2027-01-14T10:05:00Z"))
            path = root / "App" / f"s{n}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")

        for n in range(5):
            write(n, "Improve it", 3000, "no, that is not what I meant")
            write(n + 5, "In src/a.py, fix the empty case. Done when tests pass.", 1000)
        return read_chats(root, NOW, days=30)

    def test_open_ended_requests_are_compared(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = analyze(self._chats(Path(tmp)), 30)
        self.assertEqual((result["chats"], result["clear"], result["corrected"]), (10, 5, 5))
        habit = next(h for h in result["habits"] if h["key"] == "open_words")
        self.assertAlmostEqual(habit["ratio"], 3.0)
        text = "\n".join(coach_lines(result))
        self.assertIn('You wrote: "Improve it"', text)
        self.assertNotIn("You wrote", "\n".join(coach_lines(result, examples=False)))

    def test_a_reply_written_in_several_rows_counts_its_fullest_row_once(self):
        stamp = "2027-01-14T10:00:00Z"
        replies = [{"type": "assistant", "timestamp": stamp,
                    "message": {"id": "m1", "model": "claude-sonnet-x", "usage": {"output_tokens": n}}}
                   for n in (1, 400, 400)]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "App" / "s.jsonl"
            path.parent.mkdir()
            rows = [user("Improve it", uuid="u1", timestamp=stamp), *replies]
            path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
            one = read_chats(Path(tmp), NOW)[0]["units"]
            path.write_text("\n".join(map(json.dumps, [rows[0], replies[1]])), encoding="utf-8")
            self.assertAlmostEqual(one, read_chats(Path(tmp), NOW)[0]["units"])

    def test_no_chats_still_gives_the_template(self):
        with tempfile.TemporaryDirectory() as tmp:
            lines = coach_lines(analyze(read_chats(Path(tmp), NOW), 30))
        self.assertIn("Done when", "\n".join(lines))


class Page(unittest.TestCase):
    def test_page_is_self_contained_and_escapes_what_was_typed(self):
        chats = sample_chats(NOW)
        chats[0]["messages"][0] = (chats[0]["start"], "improve <script>alert(1)</script>", True)
        chats[0]["units"] = 99.0
        page = render_page(analyze(chats, 30), ["x</script>"])
        self.assertNotIn("<script>alert(1)", page)
        self.assertEqual(page.count("</script>"), 1)
        for outside in ("http://", "https://", "src=", "@import"):
            self.assertNotIn(outside, page.split("<script>")[0])
        self.assertIn("Test a request", page)

    def test_quotes_can_be_left_out(self):
        result = analyze(sample_chats(NOW), 30)
        self.assertNotIn("make my app better\u201d", render_page(result, [], examples=False))
        self.assertNotIn("<q>", render_page(result, [], examples=False))

    def test_quoted_credentials_do_not_reach_examples_or_word_counts(self):
        for entry in (
            '{"password": "orchid glacier"}',
            "api_key='orchid glacier'",
            r'token="orchid \" glacier"',
            'secret="orchid glacier',
            'Authorization: Basic orchid',
            'Authorization: Bearer orchid',
        ):
            with self.subTest(entry=entry):
                text = "Revisit lighthouse " + entry + "\nwalnut"
                for result in (_excerpt(text), extract_word_counts(text)):
                    self.assertNotIn("orchid", result)
                    self.assertNotIn("glacier", result)
                    self.assertIn("lighthouse", result)
                    self.assertIn("walnut", result)

    def test_quotes_hide_paths_but_stay_readable(self):
        self.assertEqual(_excerpt("In C:\\Users\\sam\\app\\main.py, fix it"), "In [file], fix it")

    def test_command_writes_the_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(coach_main(["--sample", "--data-dir", tmp]), 0)
            page = (Path(tmp) / "sample-coach.html").read_text(encoding="utf-8")
            self.assertIn("invented", page)
            self.assertNotIn("of Claude Code", page)
            self.assertIn("Sample chats", page)

    def test_help_states_when_a_page_is_saved(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            with self.assertRaises(SystemExit) as ctx:
                coach_main(["--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertNotIn("nothing saved", buf.getvalue())
        self.assertIn("saves a page only with", buf.getvalue())

    def test_single_chat_uses_singular_wording(self):
        chat = {"project": "BirdLog", "start": NOW - 3600, "units": 2.0,
                "messages": [(NOW - 3600, "Improve it", True)],
                "split": {"reread": 1.0, "save": 0.5, "out": 0.4, "new": 0.1}}
        result = analyze([chat], 30)
        cli = "\n".join(coach_lines(result))
        self.assertIn("1 chat you started, 1 message you typed.", cli)
        self.assertIn("0 opening requests had none", cli)
        self.assertIn("in 0 chats.", cli)
        self.assertIn("In 1 of 1 chat.", cli)
        page = render_page(result, ["BirdLog"])
        self.assertIn("1 chat you started &middot; 1 message you typed", page)
        self.assertIn("Your most expensive chat:", page)
        self.assertIn("1 of 1 chat", page)
        self.assertNotIn("1 chats", page)
        self.assertNotIn("1 messages", page)

    def test_non_ascii_and_long_input_are_safe_and_escaped(self):
        long_text = "Am\u00e9liorer \u65e5\u672c\u8a9e <img src=x onerror=alert(1)> " + ("word " * 1000)
        chat = {"project": "BirdLog", "start": NOW - 3600, "units": 2.0,
                "messages": [(NOW - 3600, long_text, True)],
                "split": {"reread": 1.0, "save": 0.5, "out": 0.4, "new": 0.1}}
        page = render_page(analyze([chat], 30), ["BirdLog"])
        self.assertIn("Am\u00e9liorer \u65e5\u672c\u8a9e", page)
        self.assertNotIn("<img src=x", page)
        self.assertIn("&lt;img src=x", page)
        self.assertIn("BirdLog, the home screen", page)

    def test_half_an_emoji_in_a_log_does_not_stop_the_page(self):
        chat = {"project": "BirdLog", "start": NOW - 3600, "units": 2.0,
                "messages": [(NOW - 3600, "Improve it \ud83d now", True)]}
        page = render_page(analyze([chat], 30), ["BirdLog"])
        self.assertIn("Improve it ? now", page.encode("utf-8").decode("utf-8"))

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_page_checker_agrees_with_check(self):
        code = "```\n" + "continue\n" * 400 + "```\n"
        cases = [
            code + "In src/a.py, fix the loop. Done when tests pass.",
            code + "In src/a.py, fix the loop; add a cache; remove the timer. Done when tests pass.",
            "```\ncontinue\n```\nIn src/a.py, fix the loop. Done when tests pass.",
            "x" * 3000, "make my app better", "In BirdLog, add a sort. Done when the newest is first.",
        ]
        wanted = [sorted(check_message(text, {}, [], ["BirdLog"])["issue_keys"]) for text in cases]
        script = checker_script(["BirdLog"]).split("const $ =")[0]
        script += f"console.log(JSON.stringify({json.dumps(cases)}.map(t => Object.keys(gaps(t)).sort())));"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "checker.js"
            path.write_text(script, encoding="utf-8")
            done = subprocess.run([shutil.which("node"), str(path)], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(done.stdout), wanted)


class SharedLogPass(unittest.TestCase):
    def test_one_shared_pass_gives_the_same_project_as_a_separate_pass(self):
        def row(kind, n, folder, content, **message):
            return {"type": kind, "uuid": f"{kind}{n}", "timestamp": f"2027-01-14T10:0{n}:00Z", "cwd": folder,
                    "message": {"role": kind, "content": content, **message}}

        rows = [
            row("assistant", 1, "/demo/BirdLog", [
                {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "notes.md"}}],
                id="m1", model="claude-sonnet-x", usage={"input_tokens": 10}),
            row("user", 2, "/demo/BirdLog", [{"type": "tool_result", "tool_use_id": "t1", "content": "hello"}]),
            row("user", 3, "/demo/Pantry", "now look at the other one"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            logs, data = Path(tmp) / "logs", Path(tmp) / "data"
            path = logs / "demo" / "s1.jsonl"
            path.parent.mkdir(parents=True)
            path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
            os.utime(path, (NOW - 100, NOW - 100))
            _warm_claude_caches(logs, list_claude_files(logs), load_cache(data / "cache.json"), data, NOW, 30,
                                include_repeats=True)
            saved = load_cache(data / "claude_repeats_cache.json")["files"]
            shared = [entry["data"] for entry in saved.values()]
            self.assertEqual(shared, [summarize_claude_reads(path, logs)])
            self.assertEqual(shared[0]["cwd_project"], "BirdLog")


class UnitsSavedWithOlderWeights(unittest.TestCase):
    def _units(self, saved, now_used, **extra):
        reading = {"provider": "claude", "at": NOW, "source": "manual", "session_left": 50.0,
                   "session_resets_at": NOW + 3600, "units": saved, **extra}
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "readings.jsonl").write_text(json.dumps(reading) + "\n", encoding="utf-8")
            record_readings(Path(tmp), "claude", [], [(NOW - 60, now_used)])
            return load_readings(Path(tmp))[0]["units"]

    def test_older_units_are_counted_again_once(self):
        self.assertEqual(self._units(20.0, 12.5), 12.5)
        self.assertEqual(self._units(20.0, 12.5, unit_rules=CLAUDE_UNIT_RULES), 20.0)

    def test_a_count_from_logs_that_aged_out_is_kept(self):
        self.assertEqual(self._units(20.0, 5.0), 20.0)


class CheckCatchesBroadAsks(unittest.TestCase):
    def test_make_my_app_better_and_curly_apostrophes(self):
        self.assertIn("no_file", check_message("can you make my app better", {}, [])["issue_keys"])
        self.assertIn("open_words", check_message("can you make my app better", {}, [])["issue_keys"])
        self.assertIn("open_words", check_message("What\u2019s next to do here?", {}, [])["issue_keys"])

    def test_all_the_improvements_it_needs_is_not_called_clear(self):
        result = check_message("Look at this project and make all the improvements it needs", {}, [])
        self.assertLessEqual({"open_words", "no_file", "no_finish"}, set(result["issue_keys"]))


if __name__ == "__main__":
    unittest.main()
