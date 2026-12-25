"""Tests for `python -m usagenotes check` (made-up data only)."""

import contextlib
import io
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from usagenotes.__main__ import main
from usagenotes.check import (
    FOLLOWUP_NOTE,
    MAX_LINES,
    check_main,
    check_message,
    find_long_paste,
    find_multi_job,
    find_open_words,
    find_vague_words,
    has_file_or_project,
    has_finish_line,
    is_question,
    model_lines,
    opening_line,
    safe_write,
)

NOW = 1_800_000_000.0


def sample_actions(open_chats=10, short_chats=12, brief_chats=9, open_units=9.0, short_units=3.0, brief_units=6.0, start_tokens=45_000):
    openings = []
    for key, label, n, units, steps in (
        ("open", "short and open-ended", open_chats, open_units, 18),
        ("short", "short and specific", short_chats, short_units, 6),
        ("brief", "a full brief", brief_chats, brief_units, 12),
    ):
        if n >= 8:
            openings.append({
                "opening": key, "label": label, "chats": n,
                "median_units": units, "median_steps": steps, "share_pct": 33.3,
            })
    return {"available": True, "days": 30, "steps": 500, "rows": [], "openings": openings, "start_tokens": start_tokens}


def sample_plan(models=None, room_pct=50.0, unknown=False, use_first=False, label="Claude"):
    if models is None:
        models = [
            {"name": "mini-fast", "few": 8, "many": 16, "low": 3.0, "high": 6.0, "jobs": 7},
            {"name": "big-pro", "few": 2, "many": 4, "low": 12.0, "high": 20.0, "jobs": 4},
        ]
    return [{
        "provider": label.lower(),
        "label": label,
        "used_pct": 40.0,
        "room_pct": room_pct,
        "limit": "session",
        "unknown": unknown,
        "use_first": use_first,
        "models": models,
    }]


class _NarrowStream:
    """Mimics a Windows cp1252 console stream that crashes on emoji."""

    encoding = "cp1252"

    def __init__(self):
        self.buf = io.StringIO()

    def write(self, s):
        s.encode(self.encoding)
        self.buf.write(s)

    def getvalue(self):
        return self.buf.getvalue()


class CheckLogicTests(unittest.TestCase):
    def test_good_message_plain_first_line_no_comparison_no_draft(self):
        msg = "In src/billing.py, round totals to cents in calc_total. Done when python -m unittest tests/test_billing.py passes."
        res = check_message(msg, sample_actions(), sample_plan())
        text = "\n".join(res["lines"])
        self.assertEqual(res["issue_keys"], [])
        self.assertEqual(res["lines"][0], "Good: short and specific.")
        self.assertNotIn("3.0x", text)
        self.assertIn("Nothing to change.", text)
        self.assertNotIn("Draft (", text)
        self.assertIn("Claude: mini-fast", text)
        self.assertNotIn("Cheapest", text)
        self.assertIn("cost only, not quality", text)
        self.assertLessEqual(len(res["lines"]), MAX_LINES)

    def test_vague_message_flags_open_words_file_and_finish_with_comparison(self):
        res = check_message("Please continue and improve the app.", sample_actions(), sample_plan())
        text = "\n".join(res["lines"])
        self.assertEqual(set(res["issue_keys"]), {"open_words", "no_file", "no_finish"})
        self.assertIn("3.0x short specific ones", res["lines"][0])
        self.assertIn("10 vs 12 chats", res["lines"][0])
        self.assertIn("comparison, not proof", res["lines"][0])
        self.assertIn('"continue"', text)
        self.assertIn('"improve"', text)
        self.assertIn(FOLLOWUP_NOTE, text)  # 36 chars < 60
        self.assertIn("Draft (fill in the blanks):", text)
        self.assertIn("Files: ...", text)
        self.assertIn("Done when: ...", text)
        self.assertLessEqual(len(res["lines"]), MAX_LINES)

    def test_vague_result_words_ask_for_finish_line(self):
        msg = "make the login page look nicer"
        res = check_message(msg, sample_actions(), sample_plan())
        text = "\n".join(res["lines"])
        self.assertIn("no_finish", res["issue_keys"])
        self.assertIn("no_file", res["issue_keys"])
        self.assertIn('"nicer"', text)
        self.assertIn("Done when: ...", text)
        self.assertEqual(text.count(FOLLOWUP_NOTE), 1)
        self.assertEqual(res["lines"][0], "Opening: short and specific.")
        self.assertNotIn("3.0x", text)
        for word in ("cleaner", "faster", "better", "best"):
            self.assertIn(word, find_vague_words(f"make auth.py {word}"))

    def test_camelcase_and_snake_case_targets_accepted(self):
        self.assertTrue(has_file_or_project("In ExampleApp add a dark mode."))
        self.assertTrue(has_file_or_project("Update parse_row behavior."))
        example = (
            "In ExampleApp add a dark mode. Steps: 1. add the setting 2. save it "
            "3. use it on every page. Done when it is remembered after a restart"
        )
        res = check_message(example, sample_actions(), sample_plan())
        self.assertEqual(res["issue_keys"], [])
        self.assertEqual(res["lines"][0], "Good: short and specific.")
        self.assertIn("Nothing to change.", res["lines"])

    def test_short_followup_note_only_when_short_and_missing_file(self):
        short_res = check_message("fix the crash in the login screen", sample_actions(), sample_plan())
        self.assertEqual(short_res["lines"].count(FOLLOWUP_NOTE), 1)
        long_msg = "fix the crash in the login screen when an empty password is submitted twice in a row"
        long_res = check_message(long_msg, sample_actions(), sample_plan())
        self.assertIn("no_file", long_res["issue_keys"])
        self.assertNotIn(FOLLOWUP_NOTE, long_res["lines"])
        self.assertIn("Change: Name the file, folder or project.", long_res["lines"])

    def test_plain_question_and_small_request_avoid_false_alarms(self):
        for msg in (
            "How does the retry loop work?",
            "Does src/cache.py break anything when the folder is empty?",
            "Fix the typo in README.md.",
            "Rename old_var to new_var in src/parser.py.",
            "Yes, go ahead and check the status.",
        ):
            res = check_message(msg, sample_actions(), sample_plan())
            self.assertEqual(res["issue_keys"], [], f"unexpected flags for {msg!r}: {res['changes']}")
            self.assertIn("Nothing to change.", res["lines"])

    def test_multi_job_warns_about_start_cost_and_has_no_one_job_blank(self):
        multi_list = "1. Fix login timeout in auth.py\n2. Add CSV export to report.py\n3. Update docs/setup.md"
        self.assertEqual(find_multi_job(multi_list), 3)
        res = check_message(multi_list, sample_actions(start_tokens=42_000), sample_plan())
        text = "\n".join(res["lines"])
        self.assertIn("multi_job", res["issue_keys"])
        self.assertIn("small related ones are fine together", text)
        self.assertIn("~42k tokens", text)
        self.assertNotIn("Split into separate messages", text)
        self.assertNotIn("One job:", text)
        self.assertNotIn("Draft (", text)

        inline_num = "1. Fix auth.py 2. Add export in report.py"
        self.assertEqual(find_multi_job(inline_num), 2)
        clauses = "Fix the crash in parser.py, also add dark mode to styles.css, and rewrite docs/guide.md."
        self.assertGreaterEqual(find_multi_job(clauses), 2)

        # Single job with tests or "make sure" must not trigger multi_job.
        one_job = "Fix the crash in parser.py and add a unit test for it.\nMake sure it handles empty input."
        self.assertEqual(find_multi_job(one_job), 0)

    def test_models_per_provider_use_first_and_never_name_models_without_room(self):
        claude = sample_plan(
            models=[
                {"name": "claude-no-room", "few": 0, "many": 0, "low": 2.0, "high": 3.0, "jobs": 5},
                {"name": "claude-cheap", "few": 2, "many": 4, "low": 5.0, "high": 8.0, "jobs": 6},
                {"name": "claude-dear", "few": 1, "many": 1, "low": 15.0, "high": 20.0, "jobs": 4},
            ],
            use_first=False,
            label="Claude",
        )[0]
        codex = sample_plan(
            models=[{"name": "codex-cheap", "few": 3, "many": 5, "low": 6.0, "high": 9.0, "jobs": 4}],
            use_first=True,
            label="ChatGPT/Codex",
        )[0]
        gemini = sample_plan(
            models=[{"name": "gemini-full", "few": 0, "many": 0, "low": 1.0, "high": 2.0, "jobs": 4}],
            room_pct=0.0,
            label="Gemini",
        )[0]
        lines = model_lines([claude, codex, gemini])
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("ChatGPT/Codex: codex-cheap"))
        self.assertIn("use first", lines[0])
        self.assertTrue(lines[1].startswith("Claude: claude-cheap"))
        joined = "\n".join(lines)
        self.assertNotIn("claude-no-room", joined)
        self.assertNotIn("claude-dear", joined)
        self.assertNotIn("gemini-full", joined)
        self.assertNotIn("Cheapest", joined)

        self.assertIn("no usage reading yet", model_lines([])[0].lower())
        self.assertIn("no model has enough finished jobs yet", model_lines(sample_plan(models=[]))[0].lower())
        tight = "\n".join(model_lines(sample_plan(room_pct=0.0)))
        self.assertIn("no model has room right now", tight.lower())
        self.assertNotIn("mini-fast", tight)

    def test_long_paste_estimates_tokens_and_ignores_code_keywords(self):
        code = "def step():\n    continue\n" * 400
        msg = f"Look at this error in src/worker.py.\n```python\n{code}```\nDone when it returns 0."
        paste = find_long_paste(msg)
        self.assertIsNotNone(paste)
        self.assertTrue(paste["fenced"])
        res = check_message(msg, sample_actions(), sample_plan())
        text = "\n".join(res["lines"])
        self.assertIn("long_paste", res["issue_keys"])
        self.assertNotIn("open_words", res["issue_keys"])
        self.assertIn("tokens", text)
        self.assertIn("file path and line range", text)
        self.assertIn("Lines in that file: ...", text)
        self.assertLessEqual(len(res["lines"]), MAX_LINES)

    def test_all_issues_at_once_stays_within_line_limit(self):
        code = "x = 1\n" * 600
        msg = f"1. Continue the cleanup\n2. Improve everything\n```\n{code}```"
        res = check_message(msg, sample_actions(), sample_plan())
        self.assertLessEqual(len(res["lines"]), MAX_LINES)
        self.assertIn("long_paste", res["issue_keys"])
        self.assertIn("open_words", res["issue_keys"])

    def test_opening_line_not_enough_chats_and_no_logs(self):
        no_logs = opening_line("open", {"available": False, "openings": []})
        self.assertIn("not enough chats yet", no_logs.lower())
        self.assertIn("comparison, not proof", no_logs)

        too_few = opening_line("open", sample_actions(open_chats=5, short_chats=5))
        self.assertIn("not enough chats yet", too_few.lower())
        self.assertIn("comparison, not proof", too_few)

        one_side = opening_line("brief", sample_actions(brief_chats=9, short_chats=4))
        self.assertIn("9 chats", one_side)
        self.assertIn("not enough chats yet", one_side.lower())
        self.assertIn("comparison, not proof", one_side)

        tiny = opening_line("open", {"available": True, "openings": [{"opening": "open", "chats": 2, "median_units": 9, "median_steps": 5}]})
        self.assertIn("not enough chats yet", tiny.lower())

    def test_helpers_edge_cases(self):
        self.assertFalse(has_file_or_project("Choose yes/no or and/or at https://example.com/a/b"))
        self.assertTrue(has_file_or_project("Fix the bug in demoapp", known_projects={"demoapp"}))
        self.assertTrue(has_file_or_project("Check src/app/main.py line 10"))
        self.assertTrue(has_file_or_project("In the DemoRepo repo, fix timeout"))
        self.assertFalse(has_file_or_project("In the repo, fix timeout"))
        self.assertTrue(is_question("What does parse_row do?"))
        self.assertFalse(is_question("Why does a.py fail? Fix it and add logging."))
        self.assertTrue(has_finish_line("Done when all unit tests pass."))
        self.assertEqual(find_open_words("Does it break anything?", question=True), [])
        self.assertEqual(find_open_words("Improve everything and continue.", question=False), ["improve", "everything", "continue"])

    def test_very_long_200k_text_is_fast(self):
        cases = [
            "lorem ipsum dolor sit amet " * 8000,
            "what " * 40_000,
            "1. item " * 25_000,
            "a/" * 100_000,
            "```" * 10_000 + "x" * 170_000,
        ]
        for idx, msg in enumerate(cases):
            self.assertGreaterEqual(len(msg), 200_000)
            t0 = time.perf_counter()
            res = check_message(msg, sample_actions(), sample_plan())
            self.assertLess(time.perf_counter() - t0, 2.0, f"case {idx} too slow")
            self.assertLessEqual(len(res["lines"]), MAX_LINES)


class CheckCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "data"

    def _base_args(self, *extra):
        args = ["check", "--data-dir", str(self.data), "--now", str(NOW)]
        for name in ("claude", "codex", "t3", "gemini"):
            args += [f"--{name}-dir", str(self.root / name / "missing")]
        return [*args, *extra]

    def _run(self, *extra, stdin_text=None):
        out, err = io.StringIO(), io.StringIO()
        fake_in = io.TextIOWrapper(io.BytesIO((stdin_text or "").encode("utf-8")), encoding="utf-8")
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch("sys.stdin", fake_in):
            code = main(self._base_args(*extra))
        return code, out.getvalue(), err.getvalue()

    def test_empty_and_whitespace_only(self):
        for msg in ("", "   \n\t  "):
            code, out, err = self._run(msg)
            self.assertEqual(code, 0)
            self.assertIn("empty", out.lower())
            self.assertEqual(err, "")

    def test_no_logs_and_no_reading(self):
        code, out, err = self._run("Fix typo in README.md.")
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("Good: short and specific.", out)
        self.assertIn("no usage reading yet", out.lower())
        self.assertIn("Nothing to change.", out)

        code2, out2, _ = self._run("Please continue.")
        self.assertEqual(code2, 0)
        self.assertIn("not enough chats yet", out2.lower())
        self.assertIn("comparison, not proof", out2)

    def test_leading_dash_text(self):
        for args in (("- fix the bug in src/app.py",), ("--", "--weird start in src/app.py")):
            code, out, err = self._run(*args)
            self.assertEqual(code, 0, err)
            self.assertIn("Nothing to change.", out)

    def test_file_input_missing_and_non_utf8(self):
        good = self.root / "msg.txt"
        good.write_text("Fix the typo in README.md.\n", encoding="utf-8")
        code, out, err = self._run("--file", str(good))
        self.assertEqual(code, 0, err)
        self.assertIn("Nothing to change.", out)

        code, _, err = self._run("--file", str(self.root / "missing.txt"))
        self.assertEqual(code, 2)
        self.assertIn("Could not read", err)

        bad = self.root / "bad.txt"
        bad.write_bytes(b"\xff\xfe\x00\x00invalid")
        code, _, err = self._run("--file", str(bad))
        self.assertEqual(code, 2)
        self.assertIn("UTF-8", err)

        code, _, err = self._run("--file", str(good), "extra text")
        self.assertEqual(code, 2)
        self.assertIn("not both", err)

    def test_stdin_utf8_with_emoji_and_non_english(self):
        code, out, err = self._run("-", stdin_text="Fix the typo in café.md 🚀 日本語")
        self.assertEqual(code, 0, err)
        self.assertIn("Nothing to change.", out)

    def test_emoji_and_non_english_on_cp1252_console(self):
        msg = "Improve 🚀 café 日本語"
        narrow = _NarrowStream()
        safe_write(narrow, "\n".join(check_message(msg, sample_actions(), sample_plan())["lines"]))
        self.assertIn("Improve", narrow.getvalue())

        narrow2 = _NarrowStream()
        args = self._base_args(msg)[1:]
        with contextlib.redirect_stdout(narrow2), contextlib.redirect_stderr(io.StringIO()):
            code = check_main(args, self.data)
        self.assertEqual(code, 0)
        self.assertIn("Opening:", narrow2.getvalue())

    def test_privacy_message_is_never_saved_or_sent(self):
        sentinel = "PRIVATE_SENTINEL_TOKEN_987654_DO_NOT_SAVE"
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("must not run external commands")):
            code, out, err = self._run(f"Continue and improve {sentinel}")
        self.assertEqual(code, 0, err)
        self.assertIn(sentinel, out)
        for path in self.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(sentinel, path.read_text(encoding="utf-8", errors="replace"), f"leaked into {path}")
        for name in ("report.html", "jobs.jsonl", "notes.md"):
            self.assertFalse((self.data / name).exists(), f"{name} should not be written by check")

    def test_stop_at_validation_and_bad_args(self):
        with self.assertRaises(SystemExit):
            self._run("--stop-at", "0", "Fix typo in README.md.")
        code, _, err = self._run()
        self.assertEqual(code, 2)
        self.assertIn("Give a message", err)
        code, _, err = self._run("one", "two")
        self.assertEqual(code, 2)
        self.assertIn("quotes", err)

    def test_non_utf8_stdin(self):
        bad_stdin = io.TextIOWrapper(io.BytesIO(b"\xff\xfe"), encoding="latin-1")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch("sys.stdin", bad_stdin):
            code = main(self._base_args("-"))
        self.assertEqual(code, 2)
        self.assertIn("UTF-8", err.getvalue())

    def test_cli_with_real_json_reading(self):
        self.data.mkdir(parents=True, exist_ok=True)
        (self.data / "readings.jsonl").write_text(
            json.dumps({"provider": "claude", "at": NOW - 60, "source": "manual", "session_left": 60, "session_resets_at": NOW + 3600}) + "\n",
            encoding="utf-8",
        )
        code, out, err = self._run("Fix typo in README.md.")
        self.assertEqual(code, 0, err)
        self.assertIn("no model has enough finished jobs yet", out.lower())


if __name__ == "__main__":
    unittest.main()
