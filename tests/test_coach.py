"""coach: only typed messages count, and habits are compared without saving text."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from usagenotes.check import check_message
from usagenotes.coach import _excerpt, analyze, coach_lines, coach_main, read_chats, sample_chats, typed_text
from usagenotes.coach_page import render_page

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
