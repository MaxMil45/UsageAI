"""Forecast, efficiency, track-record, and plan-spread tests (invented data only)."""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import tempfile
import unittest
from pathlib import Path

from usagenotes.__main__ import main
from usagenotes.forecast import (
    FORECASTS_FILE,
    build_efficiency,
    build_forecast_report,
    forecast_for_model,
    forecast_lines,
    job_raw_tokens,
    job_weighted_units,
    load_forecasts,
    record_forecasts,
    replay_track_record,
)
from usagenotes.plan import build_plan, plan_lines
from usagenotes.report import render_html

NOW = 1_800_000_000.0
HOUR = 3600
DAY = 24 * HOUR


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).isoformat()


def _job(
    job_id: str,
    *,
    provider: str = "claude",
    model: str = "claude-acme-1",
    effort: str | None = "medium",
    project: str = "Alpha",
    start: float = NOW - 10 * HOUR,
    end: float = NOW - 9 * HOUR,
    inp: int | None = 100_000,
    cr: int | None = 2_000_000,
    cc: int | None = 50_000,
    out: int | None = 20_000,
    finished: bool | None = True,
    outcome: str = "merged PR",
    units: float | None = None,
) -> dict:
    row: dict = {
        "job_id": job_id,
        "provider": provider,
        "model": model,
        "effort": effort,
        "project": project,
        "title": f"Task {job_id}",
        "start_time": _iso(start),
        "end_time": _iso(end),
        "input_tokens": inp,
        "cache_read_tokens": cr,
        "cache_write_tokens": cc,
        "output_tokens": out,
        "outcome": outcome,
        "pr_states": {"merged": 1} if outcome == "merged PR" else {},
    }
    if finished is not None:
        row["finished"] = finished
    if units is not None:
        row["units"] = units
    return row


def _reading(provider: str = "claude", session_left: float = 50.0, units: float = 50.0) -> dict:
    return {
        "provider": provider,
        "at": NOW - 60,
        "source": "t3",
        "session_left": session_left,
        "session_resets_at": NOW + 3 * HOUR,
        "units": units,
    }


def _plan_entry(provider: str = "claude", room_pct: float = 40.0, stop_at: float = 90.0, limit: str = "session") -> dict:
    return {
        "provider": provider,
        "label": provider,
        "used_pct": 100.0 - room_pct,
        "room_pct": room_pct,
        "stop_at": stop_at,
        "limit": limit,
        "busy": (0.0, 0.0),
        "unknown": False,
        "note": "",
        "week_pace": None,
    }


class ForecastEdgeCaseTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "data"
        self.data.mkdir()

    def test_no_data_at_all(self) -> None:
        report = build_forecast_report([], {}, [], [], self.data, NOW)
        self.assertEqual(report["forecasts"], [])
        self.assertEqual(report["efficiency"]["rows"], [])
        self.assertEqual(report["track_record"]["recorded"]["n"], 0)
        self.assertEqual(report["track_record"]["replayed"]["n"], 0)
        text = "\n".join(forecast_lines(report))
        self.assertIn("No matching past finished jobs", text)
        self.assertIn("no scored forecasts yet", text)

    def test_one_job_is_too_few(self) -> None:
        jobs = [_job("j1")]
        report = build_forecast_report(jobs, {}, [], [], self.data, NOW)
        self.assertEqual(len(report["forecasts"]), 1)
        self.assertTrue(report["forecasts"][0]["too_few"])
        self.assertTrue(report["efficiency"]["rows"][0]["too_few"])
        text = "\n".join(forecast_lines(report))
        self.assertIn("Too few finished jobs to forecast", text)
        self.assertIn("too few to judge", text)

    def test_unknown_project_and_unknown_model(self) -> None:
        jobs = [_job(f"j{i}", start=NOW - (20 - i) * HOUR, end=NOW - (19 - i) * HOUR) for i in range(6)]
        r_proj = build_forecast_report(jobs, {}, [], [], self.data, NOW, project="NoSuchProj")
        self.assertEqual(r_proj["forecasts"], [])
        self.assertTrue(any("NoSuchProj" in w for w in r_proj["warnings"]))

        r_model = build_forecast_report(jobs, {}, [], [], self.data, NOW, model="mystery-model-9")
        self.assertEqual(r_model["forecasts"], [])
        self.assertTrue(any("mystery-model-9" in w for w in r_model["warnings"]))

        # Unknown model WITH provider falls back to provider history clearly.
        r_fb = build_forecast_report(jobs, {}, [], [], self.data, NOW, provider="claude", model="brand-new-model")
        self.assertEqual(len(r_fb["forecasts"]), 1)
        self.assertEqual(r_fb["forecasts"][0]["basis"], "provider_fallback")
        self.assertIn("fell back to all Claude models", r_fb["forecasts"][0]["basis_text"])

    def test_running_job_is_never_used_as_finished(self) -> None:
        finished = [_job(f"f{i}", inp=100_000, cr=0, cc=0, out=0, start=NOW - (20 - i) * HOUR, end=NOW - (19 - i) * HOUR) for i in range(5)]
        running = _job("run1", inp=99_000_000, cr=0, cc=0, out=0, start=NOW - 600, end=NOW - 60, finished=False)
        fc = forecast_for_model(finished + [running], "claude", "claude-acme-1", now=NOW)
        self.assertIsNotNone(fc)
        self.assertEqual(fc["n_past"], 5)
        self.assertLess(fc["high_units"], 1.0)  # running 99M-token job excluded!

    def test_missing_tokens_and_non_gemini_skipped(self) -> None:
        bad = _job("bad", inp=None, cr=None, cc=None, out=None)
        zero = _job("zero", inp=0, cr=0, cc=0, out=0)
        other_ag = _job("other", provider="antigravity", model="other-model-x")
        self.assertIsNone(job_weighted_units(bad))
        self.assertIsNone(job_raw_tokens(bad))
        self.assertIsNone(job_weighted_units(zero))
        self.assertIsNone(job_weighted_units(other_ag))

    def test_no_calibration_for_provider(self) -> None:
        jobs = [_job(f"j{i}", start=NOW - (20 - i) * HOUR, end=NOW - (19 - i) * HOUR) for i in range(5)]
        report = build_forecast_report(jobs, {}, [_plan_entry("claude", room_pct=50.0)], [], self.data, NOW)
        fc = report["forecasts"][0]
        self.assertFalse(fc["calibrated"])
        self.assertIsNone(fc["pct_med"])
        self.assertEqual(fc["fit"]["status"], "unknown")
        text = "\n".join(forecast_lines(report))
        self.assertIn("no reading to calibrate from yet", text)

    def test_overlapping_jobs_never_leak_into_each_other(self) -> None:
        # j_a starts at t=0, ends at t=100; j_b starts at t=50, ends at t=80 (overlaps j_a!).
        base = NOW - 50 * HOUR
        earlier = [_job(f"e{i}", start=base + i * 100, end=base + i * 100 + 50, inp=100_000, cr=0, cc=0, out=0) for i in range(5)]
        j_a = _job("overlap_a", start=base + 1000, end=base + 2000, inp=50_000_000, cr=0, cc=0, out=0)
        j_b = _job("overlap_b", start=base + 1500, end=base + 1800, inp=100_000, cr=0, cc=0, out=0)
        fc_b = forecast_for_model(earlier + [j_a, j_b], "claude", "claude-acme-1", before_ts=base + 1500, now=NOW)
        self.assertEqual(fc_b["n_past"], 5)
        self.assertLess(fc_b["high_units"], 1.0)  # j_a did not finish before j_b started!

    def test_limit_already_reached(self) -> None:
        jobs = [_job(f"j{i}", start=NOW - (20 - i) * HOUR, end=NOW - (19 - i) * HOUR) for i in range(5)]
        readings = {"claude": [_reading("claude", session_left=5.0, units=50.0)]}
        report = build_forecast_report(jobs, readings, [_plan_entry("claude", room_pct=0.0, stop_at=90.0)], [], self.data, NOW)
        self.assertEqual(report["forecasts"][0]["fit"]["status"], "stop")
        self.assertIn("Limit already reached", report["forecasts"][0]["fit"]["text"])

    def test_orchestration_kept_separate(self) -> None:
        work = [_job(f"w{i}", project="Beta", inp=100_000, cr=0, cc=0, out=0, start=NOW - (20 - i) * HOUR, end=NOW - (19 - i) * HOUR) for i in range(5)]
        orch = [_job("o1", project="Orchestration", inp=80_000_000, cr=0, cc=0, out=0)]
        report = build_forecast_report(work + orch, {}, [], [], self.data, NOW)
        self.assertEqual(report["orchestration_excluded"], 1)
        self.assertEqual(report["forecasts"][0]["n_past"], 5)
        self.assertLess(report["forecasts"][0]["high_units"], 1.0)

    def test_damaged_forecasts_file_and_no_rewrite(self) -> None:
        path = self.data / FORECASTS_FILE
        good_line = json.dumps({
            "job_id": "saved1",
            "provider": "claude",
            "pred_units": 0.5,
            "low_units": 0.1,
            "high_units": 2.0,
            "baseline_units": 0.6,
            "baseline_low_units": 0.1,
            "baseline_high_units": 2.5,
        })
        bad_line = "{not valid json"
        path.write_text(f"{bad_line}\n{good_line}\n", encoding="utf-8")

        loaded, damaged = load_forecasts(self.data)
        self.assertEqual(len(loaded), 1)
        self.assertEqual(damaged, 1)

        # Record a new running job: saved1 and the damaged line are both preserved verbatim!
        finished = [_job(f"f{i}", start=NOW - (20 - i) * HOUR, end=NOW - (19 - i) * HOUR) for i in range(5)]
        running = _job("run_new", start=NOW - 300, end=NOW - 60, finished=False)
        existing_same = _job("saved1", start=NOW - 300, end=NOW - 60, finished=False)
        added = record_forecasts(self.data, finished + [running, existing_same], {}, NOW)
        self.assertEqual(added, 1)
        raw_after = path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(raw_after[0], bad_line)
        self.assertEqual(raw_after[1], good_line)
        self.assertEqual(json.loads(raw_after[2])["job_id"], "run_new")

        # Finished jobs are never newly recorded retroactively.
        self.assertEqual(record_forecasts(self.data, finished + [running, existing_same], {}, NOW), 0)

    def test_old_saved_data_without_new_fields(self) -> None:
        # Simulate old jobs.jsonl records lacking finished, units, effort, pr_states.
        old_jobs = [
            {
                "job_id": f"old{i}",
                "provider": "codex",
                "model": "gpt-demo-1",
                "project": "OldApp",
                "start_time": _iso(NOW - (20 - i) * HOUR),
                "end_time": _iso(NOW - (20 - i) * HOUR + 30 * 60),
                "input_tokens": 50_000,
                "cache_read_tokens": 500_000,
                "cache_write_tokens": 0,
                "output_tokens": 10_000,
            }
            for i in range(6)
        ]
        report = build_forecast_report(old_jobs, {}, [], [], self.data, NOW)
        self.assertEqual(len(report["forecasts"]), 1)
        self.assertEqual(report["forecasts"][0]["n_past"], 6)
        # Replay also works on old rows.
        rep = replay_track_record(old_jobs, now=NOW)
        self.assertEqual(rep["n"], 1)

    def test_raw_tokens_and_weighted_units_kept_separate(self) -> None:
        jobs = [_job(f"j{i}", inp=100_000, cr=5_000_000, cc=0, out=10_000, start=NOW - (20 - i) * HOUR, end=NOW - (19 - i) * HOUR) for i in range(5)]
        fc = forecast_for_model(jobs, "claude", "claude-acme-1", now=NOW)
        self.assertIsNotNone(fc)
        self.assertEqual(fc["raw"]["median_total"], 5_110_000)
        self.assertEqual(fc["raw"]["median_cache_read"], 5_000_000)
        # Weighted (default claude_weight=1.0): (100k + 0.1*5M + 5*10k) / 1e6 = 0.65
        self.assertAlmostEqual(fc["med_units"], 0.65, places=3)
        text = "\n".join(forecast_lines(build_forecast_report(jobs, {}, [], [], self.data, NOW)))
        self.assertIn("Share of a session", text)
        self.assertIn("Tokens (all types summed)", text)
        self.assertIn("cache read", text)
        self.assertNotIn("Weighted units", text)
        self.assertNotIn("10-90%", text)

    def test_efficiency_honest_review_matching(self) -> None:
        jobs = (
            [_job(f"a{i}", provider="claude", model="claude-opus-9-1", effort="medium", start=NOW - (30 - i) * HOUR, end=NOW - (29 - i) * HOUR) for i in range(5)]
            + [_job(f"b{i}", provider="codex", model="gpt-9-star", effort="high", start=NOW - (30 - i) * HOUR, end=NOW - (29 - i) * HOUR) for i in range(5)]
            + [_job(f"c{i}", provider="codex", model="gpt-9-star", effort="medium", start=NOW - (20 - i) * HOUR, end=NOW - (19 - i) * HOUR) for i in range(2)]
        )
        reviews = [
            {"ref": "Repo#1", "model": "Claude Opus 9.1 medium", "result": "merged", "faults": []},
            {"ref": "Repo#2", "model": "GPT-9 Star", "result": "merged", "faults": [{"kind": "wording", "found": "review", "note": "unclear"}]},
            {"ref": "Repo#3", "model": "Mystery Orchestrator", "result": "merged", "faults": []},
        ]
        eff = build_efficiency(jobs, {}, reviews, now=NOW)
        opus = next(r for r in eff["rows"] if r["model"] == "claude-opus-9-1")
        self.assertEqual((opus["reviewed"], opus["clean"]), (1, 1))
        # GPT-9 Star has BOTH high and medium efforts, so effort-less review must NOT attach to one row!
        self.assertEqual(len(eff["model_only_reviews"]), 1)
        self.assertEqual(eff["model_only_reviews"][0]["review_label"], "GPT-9 Star")
        self.assertEqual(len(eff["unmatched_reviews"]), 1)
        self.assertEqual(eff["unmatched_reviews"][0]["review_label"], "Mystery Orchestrator")
        self.assertIn("does not name a best model", eff["note"])

    def test_plan_shows_real_job_spread_and_legacy_fallback(self) -> None:
        # 5 finished jobs spanning 2%, 5%, 10%, 15%, 20% of a session (room = 40%).
        rows = [
            {"provider": "claude", "model": "m1", "finished": True, "has_result": True, "project": "P",
             "date": dt.datetime.fromtimestamp(NOW - DAY).strftime("%Y-%m-%d"), "share": (v, v)}
            for v in (2.0, 5.0, 10.0, 15.0, 20.0)
        ]
        snap = {
            "now": {"readings": {"claude": {"used_pct": 50.0, "week_left": 50.0, "week_resets_at": NOW + 3 * DAY,
                                            "week_at": NOW, "resets_at": NOW + 3 * HOUR, "age_seconds": 60.0},
                                 "codex": None, "gemini": None}},
            "job_costs": {"rows": rows, "by_model": [{"provider": "claude", "name": "m1", "jobs": 5, "low": 9.0, "high": 11.0}]},
            "actions": {"available": False}, "reviews": {"ask": []},
        }
        snap["plan"] = build_plan(snap, {"claude": ([], [])}, NOW, 90.0)
        m = snap["plan"][0]["models"][0]
        self.assertTrue(m["has_job_spread"])
        # p10 of (2,5,10,15,20) = 3.2, median = 10.0, p90 = 18.0; room = 40 -> usual=4, few=2, many=12.
        self.assertEqual((m["usual"], m["few"], m["many"]), (4, 2, 12))
        text = "\n".join(plan_lines(snap))
        self.assertIn("usual 10%", text)
        self.assertIn("most jobs", text)
        self.assertIn("merged/useful jobs", text)
        self.assertIn("room for about 4 usual jobs (range 2 to 12)", text)

        # Wide spread where cheap jobs would otherwise suggest a misleadingly high "up to 15":
        # median 28% in 70% room -> leads with "about 2 usual jobs (range 0 to 14)".
        wide_rows = [
            {"provider": "claude", "model": "m1", "finished": True, "has_result": True, "project": "P",
             "date": dt.datetime.fromtimestamp(NOW - DAY).strftime("%Y-%m-%d"), "share": (v, v)}
            for v in (4.0, 6.0, 28.0, 80.0, 120.0)
        ]
        snap["now"]["readings"]["claude"]["used_pct"] = 20.0
        snap["job_costs"]["rows"] = wide_rows
        snap["plan"] = build_plan(snap, {"claude": ([], [])}, NOW, 90.0)
        wide_text = "\n".join(plan_lines(snap))
        self.assertIn("room for about 2 usual jobs (range 0 to", wide_text)
        self.assertNotIn("room for up to", wide_text)

        # Legacy snapshot with only 1 row in `rows` falls back honestly to calibration range label.
        snap["job_costs"]["rows"] = rows[:1]
        snap["plan"] = build_plan(snap, {"claude": ([], [])}, NOW, 90.0)
        m_leg = snap["plan"][0]["models"][0]
        self.assertFalse(m_leg["has_job_spread"])
        self.assertIsNone(m_leg["usual"])
        self.assertIn("usual job", "\n".join(plan_lines(snap)))
        self.assertIn("calibration range only", "\n".join(plan_lines(snap)))

    def test_outlier_calibration_does_not_hide_fast_drop_or_stop_limit(self) -> None:
        # Even with one wildly outlying calibration reading, fast drop and saved stop limit still trigger.
        readings = [
            {"provider": "gemini", "at": NOW - 900, "source": "t3", "session_left": 85.0,
             "session_resets_at": NOW + 3 * HOUR, "units": 10_000_000.0},
            {"provider": "gemini", "at": NOW - 60, "source": "t3", "session_left": 35.0,
             "session_resets_at": NOW + 3 * HOUR, "units": 200_000.0},
        ]
        jobs = [
            _job(f"g{i}", provider="antigravity", model="gemini-demo-1", inp=100_000, cr=1_000_000, cc=0, out=20_000,
                 start=NOW - (20 - i) * HOUR, end=NOW - (19 - i) * HOUR)
            for i in range(5)
        ]
        rows = [
            {"provider": "antigravity", "model": "gemini-demo-1", "finished": True, "has_result": True,
             "project": "P", "job_id": f"g{i}", "date": dt.datetime.fromtimestamp(NOW - DAY).strftime("%Y-%m-%d"),
             "share": (10.0, 20.0)}
            for i in range(5)
        ]
        snap = {
            "now": {"readings": {"claude": None, "codex": None,
                                 "gemini": {"used_pct": 65.0, "week_left": 70.0, "week_resets_at": NOW + 3 * DAY,
                                            "week_at": NOW, "resets_at": NOW + 3 * HOUR, "age_seconds": 60.0}}},
            "job_costs": {"rows": rows, "by_model": [{"provider": "antigravity", "name": "gemini-demo-1", "jobs": 5, "low": 10.0, "high": 20.0}]},
            "jobs": jobs,
            "actions": {"available": False}, "reviews": {"ask": []},
        }
        snap["plan"] = build_plan(
            snap,
            {"claude": ([], []), "codex": ([], []), "gemini": (readings, [])},
            NOW,
            90.0,
            provider_notes={"gemini": {"note": "Stop early", "stop_at": 60.0}},
            history={"claude": [], "codex": [], "gemini": readings},
        )
        p = snap["plan"][0]
        self.assertIsNotNone(p["fast_drop"])
        self.assertEqual(p["room_pct"], 0.0)
        text = "\n".join(plan_lines(snap))
        self.assertIn("Fast drop:", text)
        self.assertIn("Start nothing here: the session limit is too close.", text)

    def test_html_report_renders_forecast_section_and_escapes(self) -> None:
        jobs = [_job(f"j{i}", model="model-<script>", start=NOW - (20 - i) * HOUR, end=NOW - (19 - i) * HOUR) for i in range(5)]
        fc = build_forecast_report(jobs, {}, [], [], self.data, NOW)
        snap = {
            "generated_text": "2026-12-26 12:00",
            "lookback_days": 30,
            "now": {"allowance": [], "gemini": {"available": False}},
            "plan": [],
            "forecast": fc,
            "actions": {"available": False},
            "gemini_actions": {"available": False},
            "warnings": None,
            "job_costs": {"rows": [], "with_result": 0, "without_result": 0, "running": 0, "uncalibrated": [],
                          "by_model": [], "by_project": [], "orchestration": []},
            "reviews": {"jobs": 0},
            "where": {
                "claude_window": {"total": 0, "by_thread": [], "by_kind": []},
                "claude_period": {"by_project": [], "by_model": [], "by_thread": [], "by_kind": []},
                "codex_period": {"by_project": [], "by_model": []},
                "gemini_period": {"by_model": []},
            },
            "kind_rules": [],
            "rereading": {},
            "models_effort": [],
            "outcomes": {"gh_note": "", "marks_useful": 0, "marks_not_useful": 0, "rows": []},
            "words": {"enough_data": False, "reason": "none"},
            "jobs": [],
            "stats": {"claude_files_scanned": 0, "claude_files_cached": 0, "codex_files_scanned": 0,
                      "codex_files_cached": 0, "gemini_rows_30d": 0, "gemini_dups_skipped": 0},
        }
        html = render_html(snap)
        self.assertIn("id='forecast'", html)
        self.assertIn("Next-job forecast", html)
        self.assertIn("Share of a session", html)
        self.assertIn("Tokens (total)", html)
        self.assertNotIn("Med. wtd units", html)
        self.assertNotIn("Weighted units", html)
        self.assertNotIn("10–90%", html)
        self.assertNotIn("<script>", html)
        self.assertIn("model-&lt;script&gt;", html)

    def test_cli_forecast_empty_dirs(self) -> None:
        args = ["forecast", "--data-dir", str(self.data), "--now", str(NOW)]
        for name in ("claude", "codex", "t3", "gemini"):
            args += [f"--{name}-dir", str(self.root / name / "none")]
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = main(args)
        self.assertEqual(rc, 0)
        self.assertIn("No matching past finished jobs", out.getvalue())

        out_json = io.StringIO()
        with contextlib.redirect_stdout(out_json), contextlib.redirect_stderr(io.StringIO()):
            rc = main([*args, "--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(out_json.getvalue())
        self.assertEqual(parsed["rule"], "model")


if __name__ == "__main__":
    unittest.main()
