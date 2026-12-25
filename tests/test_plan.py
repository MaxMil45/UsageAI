"""What fits in the allowance that is left (made-up figures)."""

import contextlib
import io
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from usagenotes.__main__ import main
from usagenotes.plan import build_plan, count_text, plan_lines, week_units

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
        with self.assertRaises(SystemExit):
            self.run_plan("--stop-at", "0")


if __name__ == "__main__":
    unittest.main()
