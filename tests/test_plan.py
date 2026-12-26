"""What fits in the allowance that is left (made-up figures)."""

import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from usagenotes.__main__ import main
from usagenotes.plan import (
    MAX_NOTE_LEN,
    PROVIDER_NOTES_FILE,
    build_plan,
    count_text,
    find_fast_drop,
    load_provider_notes,
    plan_lines,
    week_units,
)

NOW = 1_800_000_000.0
HOUR = 3600
DAY = 24 * HOUR


def reading(at, session, week, units=None, reset=NOW + DAY):
    return {"provider": "claude", "at": at, "source": "t3", "session_left": session, "week_left": week,
            "week_resets_at": reset, "units": units}


def job(finished=True, share=(5.0, 10.0), model="opus", days=1, project="P"):
    return {"provider": "claude", "model": model, "finished": finished, "share": share, "project": project,
            "date": datetime.fromtimestamp(NOW - days * DAY).strftime("%Y-%m-%d")}


class PlanTests(unittest.TestCase):
    def plan(self, used=40.0, week=50.0, jobs=(), readings=(), steps=(), resets=NOW + 3 * HOUR, week_resets=NOW + 3 * DAY, stop=90.0, n=5):
        rows = [job(), *jobs]
        snapshot = {
            "now": {"readings": {"claude": {"used_pct": used, "week_left": week, "week_resets_at": week_resets, "week_at": NOW,
                                            "resets_at": resets, "age_seconds": 60.0}, "codex": None, "gemini": None}},
            "job_costs": {"rows": rows, "by_model": [{"provider": "claude", "name": "opus", "jobs": n, "low": 5.0, "high": 10.0}]},
            "actions": {"available": False}, "reviews": {"ask": []},
        }
        snapshot["plan"] = build_plan(snapshot, {"claude": (list(readings), list(steps))}, NOW, stop)
        return snapshot

    def first(self, **kw):
        return self.plan(**kw)["plan"][0]

    # A session is 100 units and a percent of the week is 10 units: a session takes 10% of the week.
    readings = [reading(NOW - 9 * HOUR, 0, 60), reading(NOW - HOUR, 50, 50, units=50.0)]
    steps = [(NOW - 5 * HOUR, 100.0)]

    def test_count_uses_the_dear_and_the_cheap_end(self):
        m = self.first()["models"][0]
        self.assertEqual((m["few"], m["many"]), (5, 10))

    def test_running_jobs_take_their_share_first(self):
        p = self.first(jobs=[job(finished=False, share=(1.0, 2.0)), job(finished=False, share=None),
                             job(finished=False, share=None, project="Orchestration")])
        self.assertEqual(p["busy"], (3.0 + 5.0, 9.0 + 10.0))
        self.assertEqual((p["models"][0]["few"], p["models"][0]["many"]), (3, 8))

    def test_near_the_session_limit(self):
        s = self.plan(used=93.0)
        self.assertEqual(s["plan"][0]["room_pct"], 0)
        self.assertIn("Start nothing here: the session limit", "\n".join(plan_lines(s)))

    def test_the_week_can_be_the_tighter_limit(self):
        self.assertAlmostEqual(week_units(self.readings, self.steps), 10.0)
        p = self.first(week=8.0, readings=self.readings, steps=self.steps)
        self.assertEqual((p["limit"], p["room_pct"], p["sessions_left"]), ("week", 30.0, 0.8))
        self.assertEqual(self.first(week=5.0)["room_pct"], 0)

    def test_short_week_of_unknown_size_gives_no_count(self):
        s = self.plan(week=10.0)
        self.assertEqual((s["plan"][0]["week_pace"], s["plan"][0]["models"]), ("tight", []))
        self.assertIn("Small jobs only", "\n".join(plan_lines(s)))

    def test_week_units_need_one_week_and_a_real_change(self):
        a = reading(NOW - 9 * HOUR, 0, 60)
        self.assertIsNone(week_units([], []))
        self.assertIsNone(week_units([a, reading(NOW, 50, 58)], self.steps))
        self.assertIsNone(week_units([a, reading(NOW, 50, 40, reset=NOW + 8 * DAY)], self.steps))
        self.assertIsNone(week_units([a, reading(NOW, 50, 40)], []))

    def test_use_first_only_when_much_is_left_and_it_resets_soon(self):
        soon = NOW + HOUR
        self.assertTrue(self.first(resets=soon)["use_first"])
        self.assertFalse(self.first()["use_first"])
        self.assertFalse(self.first(resets=soon, used=80.0)["use_first"])
        self.assertFalse(self.first(resets=soon, week=10.0)["use_first"])
        self.assertFalse(self.first(resets=None)["use_first"])

    def test_old_or_rare_models_are_left_out(self):
        self.assertEqual(self.first(n=2)["models"], [])
        snapshot = self.plan()
        snapshot["job_costs"]["rows"] = [job(days=40)]
        self.assertEqual(build_plan(snapshot, {"claude": ([], [])}, NOW)[0]["models"], [])

    def test_wording(self):
        texts = [count_text({"few": a, "many": b}) for a, b in ((0, 0), (1, 1), (0, 1), (2, 4))]
        self.assertEqual(texts, ["no room for a usual job", "room for 1 more job", "room for up to 1 more job", "room for 2 to 4 more jobs"])

    def run_plan(self, *extra):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = ["plan", "--data-dir", str(root / "data"), "--now", str(NOW), *extra]
            for name in ("claude", "codex", "t3", "gemini"):
                args += [f"--{name}-dir", str(root / name / "x")]
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(args), 0)
            return out.getvalue(), (root / "data" / "report.html").read_text(encoding="utf-8")

    def test_command_with_nothing_to_read(self):
        text, report = self.run_plan()
        self.assertIn("No usage reading yet", text)
        self.assertIn("What fits now", report)

    def test_stop_at_is_checked(self):
        self.assertIn("stops at 70%", self.run_plan("--stop-at", "70")[0])
        for bad in ("0", "-5", "101", "nan", "inf", "abc"):
            with self.assertRaises(SystemExit, msg=bad):
                self.run_plan("--stop-at", bad)


def _hhmm(ts):
    return datetime.fromtimestamp(ts).strftime("%H:%M")


def _real_reading(at, used_pct, reset=NOW + 3 * HOUR, provider="codex", source="t3"):
    return {
        "provider": provider,
        "at": at,
        "source": source,
        "session_left": round(100.0 - used_pct, 1),
        "session_resets_at": int(reset) if reset is not None else None,
    }


class ProviderNotesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "data"
        self.data.mkdir()

    def _run(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main([*args, "--data-dir", str(self.data)])
        return code, out.getvalue(), err.getvalue()

    def _run_plan(self, *extra):
        args = ["plan", "--now", str(NOW), *extra]
        for name in ("claude", "codex", "t3", "gemini"):
            args += [f"--{name}-dir", str(self.root / name / "missing")]
        code, out, err = self._run(*args)
        self.assertEqual(code, 0, err)
        return out, (self.data / "report.html").read_text(encoding="utf-8")

    def _write_readings(self, rows):
        (self.data / "readings.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def _snapshot(self, providers, notes=None, history=None, stop=90.0, cap_stop=False):
        readings_map = {}
        data_map = {}
        rows = []
        by_model = []
        for key, cfg in providers.items():
            readings_map[key] = {
                "used_pct": cfg.get("used", 40.0),
                "week_left": cfg.get("week", 50.0),
                "week_resets_at": cfg.get("week_resets", NOW + 3 * DAY),
                "week_at": NOW,
                "resets_at": cfg.get("resets", NOW + 3 * HOUR),
                "age_seconds": 60.0,
            }
            data_map[key] = (list(cfg.get("readings", ())), list(cfg.get("steps", ())))
            job_key = "antigravity" if key == "gemini" else key
            rows.append({"provider": job_key, "model": "demo-model", "finished": True, "share": (5.0, 10.0),
                         "project": "P", "date": datetime.fromtimestamp(NOW - DAY).strftime("%Y-%m-%d")})
            by_model.append({"provider": job_key, "name": "demo-model", "jobs": 5, "low": 5.0, "high": 10.0})
        for key in ("claude", "codex", "gemini"):
            readings_map.setdefault(key, None)
        snap = {
            "now": {"readings": readings_map},
            "job_costs": {"rows": rows, "by_model": by_model},
            "actions": {"available": False},
            "reviews": {"ask": []},
        }
        snap["plan"] = build_plan(snap, data_map, NOW, stop, provider_notes=notes, history=history, cap_stop=cap_stop)
        return snap

    def test_save_show_update_and_clear_notes(self):
        code, out, _ = self._run("note")
        self.assertEqual(code, 0)
        self.assertIn("No provider notes saved", out)

        code, out, _ = self._run("note", "codex", "Runs out fast, use Gemini first", "--stop-at", "60")
        self.assertEqual(code, 0)
        self.assertIn("stops at 60%", out)
        self.assertFalse((self.data / f"{PROVIDER_NOTES_FILE}.tmp").exists())
        self.assertFalse((self.data / "notes.md").exists())

        # Updating only text keeps limit; updating only limit keeps text.
        self._run("note", "codex", "Go easy today")
        saved = load_provider_notes(self.data)
        self.assertEqual(saved["codex"], {"note": "Go easy today", "stop_at": 60.0})
        self._run("note", "codex", "--stop-at", "55")
        saved = load_provider_notes(self.data)
        self.assertEqual(saved["codex"], {"note": "Go easy today", "stop_at": 55.0})

        # Note without limit.
        self._run("note", "claude", "Good for careful edits")
        saved = load_provider_notes(self.data)
        self.assertEqual(saved["claude"], {"note": "Good for careful edits", "stop_at": None})

        _, show_all, _ = self._run("note")
        self.assertIn("ChatGPT/Codex (codex): Go easy today (stops at 55%)", show_all)
        self.assertIn("Claude (claude): Good for careful edits", show_all)
        _, show_one, _ = self._run("note", "claude")
        self.assertIn("Good for careful edits", show_one)
        self.assertNotIn("codex", show_one)

        # Clear one, leave the other; clearing missing note succeeds cleanly.
        _, cleared, _ = self._run("note", "codex", "--clear")
        self.assertIn("Cleared note for ChatGPT/Codex (codex).", cleared)
        self.assertNotIn("codex", load_provider_notes(self.data))
        self.assertIn("claude", load_provider_notes(self.data))
        _, cleared_again, _ = self._run("note", "codex", "--clear")
        self.assertIn("No note saved", cleared_again)
        _, show_codex, _ = self._run("note", "codex")
        self.assertIn("No note saved", show_codex)

    def test_validation_rejects_bad_providers_limits_and_text(self):
        # Unknown provider (same list as `reading`: claude, codex, gemini).
        for bad_provider in ("chatgpt", "openai", "unknown"):
            with self.assertRaises(SystemExit, msg=bad_provider):
                self._run("note", bad_provider, "hi")

        # Limits outside 1..100 or not a number.
        for bad_limit in ("0", "0.5", "-10", "100.1", "101", "abc", "nan", "inf", "-inf"):
            with self.assertRaises(SystemExit, msg=bad_limit):
                self._run("note", "codex", "hi", "--stop-at", bad_limit)

        # Boundary limits 1 and 100 and fractional 62.5 are accepted.
        for ok_limit, expected in (("1", 1.0), ("100", 100.0), ("62.5", 62.5)):
            code, _, _ = self._run("note", "gemini", "--stop-at", ok_limit)
            self.assertEqual(code, 0)
            self.assertEqual(load_provider_notes(self.data)["gemini"]["stop_at"], expected)

        # Empty, whitespace-only, or control-only notes are rejected.
        for empty in ("", "   ", "\n\t\x00"):
            with self.assertRaises(SystemExit, msg=repr(empty)):
                self._run("note", "codex", empty)

        # --clear cannot be combined with text or --stop-at; flags need a provider.
        for bad_args in (
            ("note", "codex", "--clear", "hi"),
            ("note", "codex", "--clear", "--stop-at", "60"),
            ("note", "--clear"),
            ("note", "--stop-at", "60"),
        ):
            with self.assertRaises(SystemExit, msg=repr(bad_args)):
                self._run(*bad_args)

    def test_long_multiline_quotes_and_html_note(self):
        long_text = "word " * 80
        code, out, _ = self._run("note", "codex", long_text)
        self.assertEqual(code, 0)
        self.assertIn(f"shortened to {MAX_NOTE_LEN} characters", out)
        saved_note = load_provider_notes(self.data)["codex"]["note"]
        self.assertLessEqual(len(saved_note), MAX_NOTE_LEN)
        self.assertTrue(saved_note.endswith("..."))

        tricky = 'Use "Gemini" first\nline 2\t<script>alert("x")</script> & \'check\''
        self._run("note", "codex", tricky, "--stop-at", "60")
        self._write_readings([_real_reading(NOW - 60, 40.0)])
        text, report = self._run_plan()
        note_line = next(line for line in text.splitlines() if line.strip().startswith("Note:"))
        self.assertEqual(note_line, '  Note: Use "Gemini" first line 2 <script>alert("x")</script> & \'check\'')
        self.assertNotIn("<script>alert", report)
        self.assertIn("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; &#x27;check&#x27;", report)

    def test_missing_and_damaged_notes_file_do_not_break_plan(self):
        self._write_readings([_real_reading(NOW - 60, 40.0)])
        # Missing file: normal plan header with default 90%.
        text, _ = self._run_plan()
        self.assertIn("What fits now (estimates; stops at 90% of a session)", text)
        self.assertNotIn("Note:", text)

        notes_path = self.data / PROVIDER_NOTES_FILE
        for raw in (b"{broken", b"[]", b"null", b"\xff\xfe"):
            notes_path.write_bytes(raw)
            self.assertEqual(load_provider_notes(self.data), {})
            text, _ = self._run_plan()
            self.assertIn("ChatGPT/Codex: 40% of this session used", text)
            with self.assertRaises(SystemExit):
                self._run("note", "codex", "new")
            with self.assertRaises(SystemExit):
                self._run("note", "codex", "--clear")

        # Valid JSON with bad entry types and invalid stop_at values.
        notes_path.write_text(json.dumps({
            "codex": {"note": "Still works", "stop_at": "60"},
            "claude": {"note": "Bool ignored", "stop_at": True},
            "gemini": "not a dict",
            "other": {"note": "ignored", "stop_at": 50},
        }), encoding="utf-8")
        self.assertEqual(load_provider_notes(self.data), {
            "codex": {"note": "Still works", "stop_at": None},
            "claude": {"note": "Bool ignored", "stop_at": None},
        })
        text, _ = self._run_plan()
        self.assertIn("Note: Still works", text)
        self.assertIn("stops at 90% of a session", text)

    def test_limit_already_passed_and_week_tighter_than_lower_limit(self):
        # Limit already passed: 65% used with 60% stop -> start nothing, no use_first, note still shown.
        snap = self._snapshot(
            {"codex": {"used": 65.0, "resets": NOW + 30 * 60}},
            notes={"codex": {"note": "Wait for reset", "stop_at": 60.0}},
        )
        p = snap["plan"][0]
        self.assertEqual((p["room_pct"], p["limit"], p["use_first"]), (0.0, "session", False))
        text = "\n".join(plan_lines(snap))
        self.assertIn("Note: Wait for reset", text)
        self.assertIn("Stops at 60% of this session.", text)
        self.assertIn("Start nothing here: the session limit is too close.", text)
        self.assertNotIn("Use this first:", text)
        self.assertNotIn("demo-model:", text)

        # Week limit tighter than the provider's lower 60% session limit.
        # Session: 40% used, stop at 60% -> room 20%. Week: 6% left, keep 5%, session = 10% of week -> room 10%.
        readings = [reading(NOW - 9 * HOUR, 0, 60), reading(NOW - HOUR, 50, 50, units=50.0)]
        for r in readings:
            r["provider"] = "codex"
        steps = [(NOW - 5 * HOUR, 100.0)]
        snap_week = self._snapshot(
            {"codex": {"used": 40.0, "week": 6.0, "readings": readings, "steps": steps}},
            notes={"codex": {"note": "Careful", "stop_at": 60.0}},
        )
        pw = snap_week["plan"][0]
        self.assertEqual((pw["limit"], pw["room_pct"], pw["stop_at"]), ("week", 10.0, 60.0))
        week_text = "\n".join(plan_lines(snap_week))
        self.assertIn("Stops at 60% of this session.", week_text)
        self.assertIn("The week is the tighter limit here, not the session.", week_text)

    def test_header_stays_true_when_limits_differ(self):
        # Single provider at 60%: header shows 60%.
        s1 = self._snapshot({"codex": {"used": 30.0}}, notes={"codex": {"note": "", "stop_at": 60.0}})
        self.assertEqual(plan_lines(s1)[0], "What fits now (estimates; stops at 60% of a session)")

        # Mixed: one at 90% (default), one at 60%.
        s2 = self._snapshot(
            {"claude": {"used": 30.0}, "codex": {"used": 30.0}},
            notes={"codex": {"note": "Go easy", "stop_at": 60.0}},
        )
        self.assertEqual(plan_lines(s2)[0], "What fits now (estimates; stops at 90% of a session unless noted below)")

        # Mixed: neither uses default 90%.
        s3 = self._snapshot(
            {"claude": {"used": 30.0}, "codex": {"used": 30.0}},
            notes={"claude": {"note": "", "stop_at": 70.0}, "codex": {"note": "", "stop_at": 60.0}},
        )
        self.assertEqual(plan_lines(s3)[0], "What fits now (estimates; stop limit noted under each provider)")

        # Explicit --stop-at caps a higher saved limit.
        self._run("note", "codex", "Easy", "--stop-at", "60")
        self._write_readings([_real_reading(NOW - 60, 40.0), _real_reading(NOW - 60, 40.0, provider="claude")])
        text50, _ = self._run_plan("--stop-at", "50")
        self.assertIn("stops at 50% of a session", text50.splitlines()[0])
        text70, _ = self._run_plan("--stop-at", "70")
        self.assertIn("stops at 70% of a session unless noted below", text70.splitlines()[0])
        self.assertIn("Stops at 60% of this session.", text70)


class FastDropTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "data"
        self.data.mkdir()

    def _run_plan(self):
        args = ["plan", "--data-dir", str(self.data), "--now", str(NOW)]
        for name in ("claude", "codex", "t3", "gemini"):
            args += [f"--{name}-dir", str(self.root / name / "missing")]
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(args), 0)
        return out.getvalue(), (self.data / "report.html").read_text(encoding="utf-8")

    def test_detects_steep_rise_without_predicting(self):
        t1, t2 = NOW - 17 * 60, NOW - 3 * 60
        rows = [_real_reading(t1, 43.0), _real_reading(t2, 69.0)]
        (self.data / "readings.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        text, report = self._run_plan()
        expected = f"Went from 43% to 69% in 14 minutes ({_hhmm(t1)} to {_hhmm(t2)})."
        self.assertIn(f"  Fast drop: {expected}", text)
        self.assertIn(f"<strong>Fast drop:</strong> {expected}", report)
        for predictive in ("will ", "likely", "at this rate", "run out in"):
            self.assertNotIn(predictive, expected.lower())

    def test_detects_multi_step_rise_in_same_session_and_singular_minute(self):
        rows = [
            _real_reading(NOW - 16 * 60, 43.0),
            _real_reading(NOW - 9 * 60, 55.0),
            _real_reading(NOW - 2 * 60, 69.0),
        ]
        drop = find_fast_drop(rows, NOW)
        self.assertIsNotNone(drop)
        self.assertEqual((drop["from_pct"], drop["to_pct"], drop["minutes"]), (43.0, 69.0, 14))

        # Float precision boundary: 19.9% -> 34.9% in 15 min is exactly 15.0 pts at 1.0/min.
        boundary = [_real_reading(NOW - 16 * 60, 19.9), _real_reading(NOW - 60, 34.9)]
        self.assertIsNotNone(find_fast_drop(boundary, NOW))

        # Singular 1 minute wording.
        one_min = [_real_reading(NOW - 120, 30.0), _real_reading(NOW - 60, 50.0)]
        (self.data / "readings.jsonl").write_text("".join(json.dumps(r) + "\n" for r in one_min), encoding="utf-8")
        text, _ = self._run_plan()
        self.assertIn("in 1 minute (", text)

    def test_does_not_warn_on_non_qualifying_cases(self):
        cases = {
            "tiny change": [_real_reading(NOW - 10 * 60, 43.0), _real_reading(NOW - 5 * 60, 50.0)],
            "slow rise": [_real_reading(NOW - 45 * 60, 40.0), _real_reading(NOW - 5 * 60, 58.0)],
            "across session reset": [
                _real_reading(NOW - 20 * 60, 10.0, reset=NOW - 10 * 60),
                _real_reading(NOW - 6 * 60, 45.0, reset=NOW + 4 * HOUR),
            ],
            "missing reset": [
                _real_reading(NOW - 20 * 60, 20.0, reset=None),
                _real_reading(NOW - 6 * 60, 55.0, reset=None),
            ],
            "old latest reading": [
                _real_reading(NOW - 90 * 60, 20.0),
                _real_reading(NOW - 75 * 60, 55.0),
            ],
            "span too wide": [
                _real_reading(NOW - 75 * 60, 20.0),
                _real_reading(NOW - 5 * 60, 60.0),
            ],
            "one reading alone": [_real_reading(NOW - 5 * 60, 69.0)],
            "ended session": [
                _real_reading(NOW - 20 * 60, 20.0, reset=NOW - 2 * 60),
                _real_reading(NOW - 6 * 60, 55.0, reset=NOW - 2 * 60),
            ],
            "sub-minute burst": [
                _real_reading(NOW - 90, 20.0),
                _real_reading(NOW - 60, 55.0),
            ],
            "inferred log hit ignored": [
                _real_reading(NOW - 20 * 60, 20.0, source="t3"),
                _real_reading(NOW - 6 * 60, 100.0, source="log"),
            ],
            "usage fell": [
                _real_reading(NOW - 20 * 60, 60.0),
                _real_reading(NOW - 6 * 60, 30.0),
            ],
        }
        for name, rows in cases.items():
            self.assertIsNone(find_fast_drop(rows, NOW), name)

    def test_existing_readings_file_still_opens_and_no_fast_drop_keeps_output(self):
        # Older format reading without `shown` field and no provider_notes.json.
        legacy = {"provider": "codex", "at": NOW - 60, "source": "manual", "session_left": 60.0, "session_resets_at": int(NOW + 3 * HOUR)}
        (self.data / "readings.jsonl").write_text(json.dumps(legacy) + "\n", encoding="utf-8")
        text, report = self._run_plan()
        self.assertIn("What fits now (estimates; stops at 90% of a session)", text)
        self.assertIn("ChatGPT/Codex: 40% of this session used", text)
        self.assertNotIn("Note:", text)
        self.assertNotIn("Fast drop:", text)
        self.assertNotIn("Fast drop:", report)


if __name__ == "__main__":
    unittest.main()
