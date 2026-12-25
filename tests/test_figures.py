"""One figure per allowance, job costs, warnings and the paired comparison."""

from __future__ import annotations

import datetime as dt
import tempfile
import unittest
from pathlib import Path

from usagenotes.__main__ import main as cli_main
from usagenotes.analyze import analyze_now
from usagenotes.compare_report import render_compare_html
from usagenotes.compare_stats import compare_pair, detectable_lines, sign_test, smallest_pass_gap
from usagenotes.insights import job_costs, usage_warnings, warning_lines
from usagenotes.readings import load_readings

NOW = 1_800_000_000.0
NO_CODEX = {"records": [], "rate_limits": None}


def msg(ts: float, units: float, **extra) -> dict:
    return {"ts": ts, "session_id": "s1", "stream_id": "s1", "units": units, "units_cr": 0.0,
            "model": "claude-opus", "project": "P", "title": "demo", **extra}


def claude_rows(info: dict) -> list[dict]:
    return [r for r in info["allowance"] if r["label"].startswith("Claude")]


class AllowanceTests(unittest.TestCase):
    hit = {"provider": "claude", "at": NOW - 86400, "source": "log", "session_left": 0.0,
           "session_resets_at": NOW - 80000, "units": 100.0}
    msgs = [msg(NOW - 90000, 100.0), msg(NOW - 7200, 30.0), msg(NOW - 60, 10.0)]

    def data(self, *readings) -> dict:
        return {"msgs": self.msgs, "hits": [int(NOW - 80000)], "readings": [self.hit, *readings]}

    def test_reading_of_running_session_replaces_the_range(self) -> None:
        reading = {"provider": "claude", "at": NOW - 3600, "source": "manual",
                   "session_left": 40.0, "session_resets_at": NOW + 3600, "units": 60.0}
        rows = claude_rows(analyze_now(self.data(reading), NO_CODEX, {}, NOW))
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["rough"], rows[0]["used_pct"], rows[0]["level"]), (False, 70.0, "warn"))
        self.assertEqual(rows[0]["figure"], "about 70% used")
        self.assertFalse(rows[0]["runs_out_before_reset"])  # 10%/h with 30% left, 1h to go

    def test_without_a_reading_the_range_is_marked_rough(self) -> None:
        rows = claude_rows(analyze_now(self.data(), NO_CODEX, {}, NOW))
        self.assertTrue(rows[0]["rough"])
        self.assertIn("(rough)", rows[0]["figure"])

    def test_logged_chatgpt_limits_count_as_a_reading(self) -> None:
        codex = {"records": [], "rate_limits": {"ts": NOW - 60, "primary": {
            "used_percent": 62.0, "window_minutes": 300, "resets_at": int(NOW + 3600)}}}
        rows = [r for r in analyze_now({}, codex, {}, NOW)["allowance"] if r["label"].startswith("ChatGPT")]
        self.assertEqual([(r["used_pct"], r["rough"]) for r in rows], [(62.0, False)])

    def test_reading_taken_earlier(self) -> None:
        now = dt.datetime(2026, 12, 25, 16, 0).timestamp()
        for clock, taken in (("14:30", dt.datetime(2026, 12, 25, 14, 30)), ("23:00", dt.datetime(2026, 12, 24, 23, 0))):
            with tempfile.TemporaryDirectory() as td:
                rc = cli_main(["reading", "codex", "--at", clock, "--session-left", "40", "--session-resets-in", "2h",
                               "--data-dir", td, "--codex-dir", str(Path(td) / "none"), "--now", str(now)])
                self.assertEqual(rc, 0)
                saved = load_readings(Path(td))[0]
                self.assertEqual(saved["at"], taken.timestamp())
                self.assertEqual(saved["session_resets_at"], int(taken.timestamp() + 7200))


def job(n: int, **extra) -> dict:
    return {"job_id": f"j{n}", "provider": "claude", "project": "P", "model": "m", "title": "t",
            "date": "d", "finished": True, "units": 10.0, "pr_states": {"merged": 1},
            "outcome": "merged PR", "mark": None, **extra}


class JobCostTests(unittest.TestCase):
    def test_ranges_medians_and_jobs_without_result(self) -> None:
        readings = [{"at": 1, "session_left": 50.0, "units": 50.0}, {"at": 2, "session_left": 0.0, "units": 200.0}]
        jobs = [job(1), job(2, units=30.0), job(3, project="Orchestration"),
                job(4, pr_states={}, outcome="unknown"), job(5, pr_states={}, mark={"verdict": "useful"})]
        costs = job_costs(jobs, {"claude": readings})
        self.assertEqual(costs["rows"][0]["share"], (5.0, 10.0))
        self.assertEqual((costs["with_result"], costs["without_result"]), (4, 1))
        self.assertEqual(costs["by_model"], [{"provider": "claude", "name": "m", "jobs": 3, "low": 5.0, "high": 10.0}])
        self.assertEqual(costs["orchestration"][0]["jobs"], 1)
        self.assertIsNone(job_costs(jobs, {})["rows"][0]["share"])


class WarningTests(unittest.TestCase):
    def test_big_chat_cold_restart_and_subagents(self) -> None:
        held = {"input": 0, "cache_read": 250_000, "cache_create": 0}
        msgs = [msg(NOW - 8000, 1.0, **held),
                msg(NOW - 100, 1.0, input=0, cache_read=0, cache_create=250_000),
                msg(NOW - 50, 2.0, is_subagent=True)]
        w = usage_warnings(msgs, [], NOW)
        self.assertEqual((w["big_chats"][0]["tokens"], w["restarts"], w["subagent_share"]), (250_000, 1, 50.0))
        # Four hours later the chat is probably finished: no advice about it.
        self.assertEqual(usage_warnings(msgs, [], NOW + 4 * 3600)["big_chats"], [])
        self.assertGreater(w["restart_extra_units"], 0)
        self.assertEqual(len(warning_lines(w)), 3)


def run_record(model: str, task: str, ok: bool, tokens: int) -> dict:
    return {"task_set_version": "2.0.0", "cli_version": "1", "provider": "fake", "model": model,
            "task_id": task, "outcome": "ok" if ok else "failed_checks", "checks_passed": int(ok),
            "checks_total": 1, "tokens": {"input": tokens}}


class ComparisonTests(unittest.TestCase):
    def test_paired_statistics(self) -> None:
        self.assertEqual(sign_test(0, 0), 1.0)
        self.assertLess(sign_test(6, 0), 0.05)
        self.assertGreater(sign_test(5, 0), 0.05)
        self.assertTrue(0.3 <= smallest_pass_gap(20) <= 0.45)
        a = {f"t{i}": (1.0, 2000.0 + i) for i in range(20)}
        b = {f"t{i}": (float(i >= 8), 1000.0) for i in range(20)}
        res = compare_pair(a, b)
        self.assertTrue(res["pass_differs"] and res["tokens_differ"])
        self.assertEqual(len(detectable_lines(20)), 2)

    def test_page_wording_and_uninformative_tasks(self) -> None:
        records = [run_record(m, t, ok, 1000) for m in ("a", "b") for t, ok in (("easy", True), ("hard", False))]
        page = render_compare_html(records)
        for text in ("no difference found", "uninformative: all passed", "uninformative: all failed", "exact sign test"):
            self.assertIn(text, page)
        self.assertNotIn("equal", page.lower())


if __name__ == "__main__":
    unittest.main()
