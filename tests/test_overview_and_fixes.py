"""Tests for the plain-English overview and verified bug fixes (invented data only)."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from usagenotes import actions, analyze, cache, parsers, reread
from usagenotes.__main__ import main as cli_main
from usagenotes.overview import build_overview, overview_html, overview_lines
from usagenotes.report import render_html


class OverviewTests(unittest.TestCase):
    def _sample_snapshot(self) -> dict:
        return {
            "generated_text": "2026-12-28 12:00",
            "lookback_days": 30,
            "now": {"allowance": [], "codex": [], "claude": {"active": False}, "gemini": {"available": False}},
            "kind_rules": [],
            "where": {
                "claude_window": {"total": 0, "by_thread": [], "by_kind": []},
                "claude_period": {
                    "by_project": [{"key": "Alpha<script>", "value": 3.0, "pct": 60.0}, {"key": "Beta", "value": 2.0, "pct": 40.0}],
                    "by_model": [{"key": "claude-opus-demo", "value": 5.0, "pct": 100.0}],
                    "by_thread": [],
                    "by_kind": [],
                },
                "codex_period": {
                    "by_project": [{"key": "Alpha", "value": 1.0, "pct": 100.0}],
                    "by_model": [{"key": "gpt-demo", "value": 1.0, "pct": 100.0}],
                },
                "gemini_period": {
                    "by_model": [{"model": "gemini-demo", "input": 1000, "cache_read": 4000, "cache_create": 500, "output": 500, "pct": 100.0}],
                },
            },
            "actions": {
                "available": True,
                "days": 30,
                "steps": 50,
                "chats": 10,
                "rows": [
                    {"action": "Thinking (not shown in the chat)", "share_pct": 40.0, "times": 0, "tokens_each": None},
                    {"action": "Reading and searching files", "share_pct": 35.0, "times": 20, "tokens_each": 1200},
                ],
                "openings": [],
            },
            "gemini_actions": {
                "available": True,
                "days": 30,
                "steps": 10,
                "chats": 3,
                "rows": [],
                "openings": [],
            },
            "rereading": {
                "claude": {
                    "available": True,
                    "steps": 100,
                    "chats": 5,
                    "cache_read_share_pct": 50.0,
                    "has_cache_write": True,
                    "token_shares": [
                        {"key": "new_input", "label": "New input", "ratio": 1.0, "tokens": 1000, "share_pct": 5.0},
                        {"key": "cache_read", "label": "Cache read", "ratio": 0.1, "tokens": 500_000, "share_pct": 50.0},
                        {"key": "cache_write_5m", "label": "Cache write (5-min)", "ratio": 1.25, "tokens": 20_000, "share_pct": 15.0},
                        {"key": "cache_write_1h", "label": "Cache write (1-hour)", "ratio": 2.0, "tokens": 10_000, "share_pct": 10.0},
                        {"key": "output", "label": "Output", "ratio": 5.0, "tokens": 5_000, "share_pct": 20.0},
                    ],
                    "starting_text": {
                        "median_tokens": 20_000,
                        "share_of_rereading_pct": 40.0,
                        "chats_counted": 5,
                        "scope": "main chats",
                    },
                    "what_if": [
                        {
                            "threshold": 150_000,
                            "label": "150k",
                            "baseline_cost": 4.54,
                            "cost_low": 4.55,
                            "cost_high": 4.98,
                            "savings_low_pct": -9.6,
                            "savings_high_pct": -0.1,
                            "compactions_low": 2,
                            "compactions_high": 2,
                            "summary_cost_low": 0.18,
                            "summary_cost_high": 0.59,
                            "summary_reread_low": 0.01,
                            "summary_reread_high": 0.04,
                        }
                    ],
                },
                "codex": {
                    "available": True,
                    "steps": 20,
                    "chats": 2,
                    "cache_read_share_pct": 30.0,
                    "has_cache_write": False,
                    "token_shares": [
                        {"key": "new_input", "label": "New input", "ratio": 1.0, "tokens": 5000, "share_pct": 50.0},
                        {"key": "cache_read", "label": "Cache read", "ratio": 0.1, "tokens": 30_000, "share_pct": 30.0},
                        {"key": "output", "label": "Output", "ratio": 4.0, "tokens": 500, "share_pct": 20.0},
                    ],
                    "starting_text": {"median_tokens": 8000, "share_of_rereading_pct": 25.0, "chats_counted": 2, "scope": "chats"},
                    "what_if": [],
                },
                "antigravity": {
                    "available": True,
                    "steps": 15,
                    "chats": 3,
                    "cache_read_share_pct": 40.0,
                    "has_cache_write": True,
                    "token_shares": [
                        {"key": "new_input", "label": "New input", "ratio": 1.0, "tokens": 1000, "share_pct": 20.0},
                        {"key": "cache_read", "label": "Cache read", "ratio": 0.1, "tokens": 4000, "share_pct": 40.0},
                        {"key": "cache_write_other", "label": "Cache write (not split)", "ratio": 1.5, "tokens": 500, "share_pct": 20.0},
                        {"key": "output", "label": "Output", "ratio": 4.0, "tokens": 500, "share_pct": 20.0},
                    ],
                    "starting_text": {"median_tokens": 1500, "share_of_rereading_pct": 20.0, "chats_counted": 3, "scope": "chats"},
                    "what_if": [],
                },
            },
            "models_effort": [],
            "outcomes": {"gh_note": "off", "rows": [], "marks_useful": 0, "marks_not_useful": 0},
            "words": {"enough_data": False, "reason": "not enough"},
            "jobs": [],
            "stats": {
                "claude_files_scanned": 0,
                "claude_files_cached": 0,
                "codex_files_scanned": 0,
                "codex_files_cached": 0,
                "gemini_rows_30d": 0,
                "gemini_dups_skipped": 0,
            },
        }

    def test_overview_no_double_counting_and_honest_labels(self) -> None:
        snap = self._sample_snapshot()
        ov = build_overview(snap)
        by_key = {p["key"]: p for p in ov["providers"]}
        cl = by_key["claude"]
        self.assertAlmostEqual(sum(g["share_pct"] for g in cl["token_groups"]), 100.0, places=1)
        # Starting text is 40% of 50% cache read = 20% of total (not added on top).
        self.assertAlmostEqual(cl["starting_text"]["share_of_total_est_pct"], 20.0, places=1)
        self.assertEqual(cl["starting_text"]["scope"], "main chat")
        self.assertEqual(cl["raw_totals"]["cache_write"], 30_000)

        self.assertIn("Not available from ChatGPT/Codex", by_key["codex"]["actions_note"])
        self.assertIn("Too few chats", by_key["antigravity"]["actions_note"])

        lines = "\n".join(overview_lines(snap))
        self.assertIn("providers kept separate, slices do not stack", lines)
        self.assertIn("measured:", lines)
        self.assertIn("inside re-reading, not extra", lines)

        html_out = render_html(snap)
        self.assertIn("id='overview'", html_out)
        self.assertIn("Where your tokens are going", html_out)
        self.assertIn("do not add shares from different lists together", html_out)
        self.assertIn("Alpha&lt;script&gt;", html_out)
        self.assertNotIn("Alpha<script>", html_out)
        self.assertNotIn("http://", html_out)
        self.assertNotIn("https://", html_out)
        # Singular grammar and unambiguous what-if wording.
        self.assertIn("first step of each main chat", html_out)
        self.assertNotIn("each main chats", html_out)
        self.assertIn("Est. cost effect", html_out)
        self.assertIn("0.1% to 9.6% more", html_out)
        self.assertNotIn("-9.6% to -0.1%", html_out)
        # Gemini table includes Cache write column when cache_create > 0.
        self.assertIn("Cache write", html_out)

    def test_overview_handles_empty_snapshot(self) -> None:
        self.assertEqual(overview_lines({}), [])
        self.assertEqual(overview_html({}), "")


class BugFixTests(unittest.TestCase):
    def test_parsers_claude_multiline_msg_keeps_max_tokens(self) -> None:
        self.assertGreaterEqual(cache.CACHE_SCHEMA_VERSION, 7)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "proj" / "sess1.jsonl"
            p.parent.mkdir(parents=True)
            rows = [
                {
                    "type": "assistant",
                    "timestamp": "2026-12-20T10:00:00Z",
                    "cwd": "/home/u/MyApp",
                    "message": {
                        "id": "msg_stream",
                        "model": "claude-opus-5-6",
                        "content": [{"type": "thinking", "thinking": "..."}],
                        "usage": {
                            "input_tokens": 10,
                            "cache_creation_input_tokens": 1000,
                            "cache_read_input_tokens": 5000,
                            "output_tokens": 4,
                            "cache_creation": {"ephemeral_5m_input_tokens": 600, "ephemeral_1h_input_tokens": 400},
                        },
                    },
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-12-20T10:00:02Z",
                    "cwd": "/home/u/MyApp",
                    "effort": "high",
                    "message": {
                        "id": "msg_stream",
                        "model": "claude-opus-5-6",
                        "content": [{"type": "tool_use", "id": "t1", "name": "Edit", "input": {"file_path": "/home/u/MyApp/a.py"}}],
                        "usage": {
                            "input_tokens": 10,
                            "cache_creation_input_tokens": 1000,
                            "cache_read_input_tokens": 5000,
                            "output_tokens": 1500,
                            "cache_creation": {"ephemeral_5m_input_tokens": 600, "ephemeral_1h_input_tokens": 400},
                        },
                    },
                },
            ]
            p.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
            rec = parsers.parse_claude_file(p, Path(td), 0.0)["msgs"][0]
            self.assertEqual(rec[8], 1500)
            self.assertEqual(rec[12], "high")
            expected_units = (10 + 1.25 * 600 + 2.0 * 400 + 0.1 * 5000 + 5.0 * 1500) / 1e6
            self.assertAlmostEqual(rec[3], expected_units, places=6)
            # Matches reread.step_token_costs exactly.
            rr_total = sum(
                reread.step_token_costs(
                    provider="claude",
                    inp=10,
                    cr=5000,
                    cc=1000,
                    out=1500,
                    cc_5m=600,
                    cc_1h=400,
                    weight=1.0,
                ).values()
            )
            self.assertAlmostEqual(rec[3], rr_total, places=6)

    def test_format_what_if_effect_is_unambiguous(self) -> None:
        self.assertEqual(reread.format_what_if_effect(0.0, 0.0), "no change")
        self.assertEqual(reread.format_what_if_effect(-9.6, -0.1), "0.1% to 9.6% more")
        self.assertEqual(reread.format_what_if_effect(5.0, 15.0), "5.0% to 15.0% less")
        self.assertEqual(reread.format_what_if_effect(-23.2, 5.6), "5.6% less to 23.2% more")
        self.assertEqual(reread.format_what_if_effect(-9.6, -0.1, decimals=0), "0% to 10% more")

    def test_outcomes_includes_projects_past_top_12(self) -> None:
        msgs = [
            {
                "ts": 1000 + i,
                "session_id": f"s{i}",
                "project": f"Proj{i:02d}",
                "title": f"t{i}",
                "model": "claude-opus-5-6",
                "units": 20.0 - i,
                "units_cr": 1.0,
                "kind": "building",
            }
            for i in range(15)
        ]
        bd = analyze._breakdown_claude(msgs)
        self.assertEqual(len(bd["by_project"]), 12)
        self.assertEqual(len(bd["by_project_all"]), 15)
        oc = analyze.analyze_outcomes(
            bd,
            {"by_project": [], "by_project_all": []},
            {"status": "ok", "note": "", "by_project": {"proj14": [{"repo": "me/Proj14", "number": 1}]}},
            {},
        )
        row14 = next(r for r in oc["rows"] if r["project"].lower() == "proj14")
        self.assertAlmostEqual(row14["claude_units"], 6.0, places=2)
        self.assertEqual(row14["merged_prs"], 1)

    def test_breakdown_gemini_includes_cache_create(self) -> None:
        gdata = {
            "by_model": {
                "gemini-demo": {"input": 1000, "cache_read": 2000, "cache_create": 5000, "output": 500, "calls": 2}
            }
        }
        bd = analyze._breakdown_gemini(gdata)
        self.assertEqual(bd["total_tokens"], 8500)
        self.assertEqual(bd["by_model"][0]["cache_create"], 5000)

    def test_actions_skips_injected_harness_noise_for_opening(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "s.jsonl"
            p.write_text(
                "\n".join([
                    json.dumps({"type": "user", "timestamp": "2026-12-20T10:00:00Z", "message": {"role": "user", "content": "<command-name>/clear</command-name>"}}),
                    json.dumps({"type": "user", "timestamp": "2026-12-20T10:00:01Z", "message": {"role": "user", "content": "continue"}}),
                ]),
                encoding="utf-8",
            )
            _, opening = actions._read_steps(p)
            self.assertEqual(opening, "open")

    def test_sample_shows_repeated_file_reads_and_quiet_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["sample", "--data-dir", str(out)])
            self.assertEqual(rc, 0)
            # No leaked temp report.html path in stdout.
            self.assertNotIn("report.html  (", buf.getvalue())
            html_out = (out / "sample-report.html").read_text(encoding="utf-8")
            self.assertIn("Where your tokens are going", html_out)
            self.assertIn("Same text again (same chat)", html_out)
            self.assertNotIn("0.0% same text again", html_out)
            self.assertIn("0.1% to 9.6% more", html_out)


class ConsistencyAndPerfTests(unittest.TestCase):
    def test_actions_and_insights_use_5m_1h_cache_write_weights(self) -> None:
        from usagenotes import insights

        self.assertGreaterEqual(actions.RULES_VERSION, 4)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "s.jsonl"
            rows = [
                {
                    "type": "assistant",
                    "timestamp": "2026-12-20T10:00:00Z",
                    "message": {
                        "id": "m1",
                        "model": "claude-opus-5-6",
                        "content": [],
                        "usage": {
                            "input_tokens": 0,
                            "cache_creation_input_tokens": 10_000,
                            "cache_read_input_tokens": 0,
                            "output_tokens": 100,
                            "cache_creation": {"ephemeral_5m_input_tokens": 10_000, "ephemeral_1h_input_tokens": 0},
                        },
                    },
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-12-20T10:01:00Z",
                    "message": {
                        "id": "m2",
                        "model": "claude-opus-5-6",
                        "content": [],
                        "usage": {
                            "input_tokens": 0,
                            "cache_creation_input_tokens": 4_000,
                            "cache_read_input_tokens": 10_000,
                            "output_tokens": 100,
                            "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 4_000},
                        },
                    },
                },
            ]
            p.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
            got = actions.summarize_file(p, False)
            expected_total = (1.25 * 10_000 + 2.0 * 4_000 + 0.1 * 10_000 + 5.0 * 200)
            self.assertAlmostEqual(sum(d["total"] for d in got["days"].values()), expected_total, places=3)

        # Insights cold-restart warning uses 1.25x (extra 1.15x) when cc_5m is logged.
        msgs = [
            {"ts": 1000.0, "session_id": "s1", "stream_id": "s1", "units": 1.0, "model": "claude-opus-5-6",
             "input": 0, "cache_read": 200_000, "cache_create": 0, "cc_5m": 0, "cc_1h": 0},
            {"ts": 6000.0, "session_id": "s1", "stream_id": "s1", "units": 1.0, "model": "claude-opus-5-6",
             "input": 0, "cache_read": 0, "cache_create": 200_000, "cc_5m": 200_000, "cc_1h": 0},
        ]
        w_5m = insights.usage_warnings(msgs, [], 7000.0)
        self.assertAlmostEqual(w_5m["restart_extra_units"], round(1.15 * 200_000 / 1e6, 2), places=2)
        msgs[1]["cc_5m"] = 0
        msgs[1]["cc_1h"] = 200_000
        w_1h = insights.usage_warnings(msgs, [], 7000.0)
        self.assertAlmostEqual(w_1h["restart_extra_units"], round(1.9 * 200_000 / 1e6, 2), places=2)

    def test_action_of_preserves_rule_priority(self) -> None:
        cases = [
            ("Bash", {"command": "playwright && pytest"}, "Browser work"),
            ("Bash", {"command": "git status && pytest -q"}, "Tests and checks"),
            ("Bash", {"command": "cargo test && cargo build"}, "Tests and checks"),
            ("Bash", {"command": "cargo build --release"}, "Builds and installs"),
            ("Bash", {"command": "gh pr create --title x"}, "Git and GitHub"),
            ("PowerShell", {"CommandLine": "Get-Content foo.py"}, actions.READING),
            ("Bash", {"command": "echo mypytest"}, "Tests and checks"),
            ("Bash", {"command": "echo hello"}, "Other commands"),
        ]
        for tool, inp, expected in cases:
            self.assertEqual(actions.action_of(tool, inp), expected, inp)

    def test_weekly_figure_alignment_and_plain_explanation(self) -> None:
        from usagenotes.plan import build_plan, plan_lines

        now = 1_800_000_000.0
        hour = 3600
        day = 24 * hour
        readings = [
            {"provider": "claude", "at": now - 9 * hour, "source": "t3", "session_left": 0.0,
             "week_left": 60.0, "week_resets_at": now + 3 * day, "units": 100.0},
            {"provider": "claude", "at": now - 2 * hour, "source": "t3", "session_left": 50.0,
             "week_left": 50.0, "week_resets_at": now + 3 * day, "units": 50.0},
        ]
        # 50 units used between week readings => 5 units per 1% of week? No: (60-50)=10%, 100 units => 10 units/%.
        # 40 units used since last reading (now - 2h) => 4% of week est. used since reading.
        steps = [(now - 5 * hour, 100.0), (now - hour, 40.0)]
        snap = {
            "generated_text": "2026-12-28 12:00",
            "lookback_days": 30,
            "now": {
                "allowance": [],
                "codex": [],
                "claude": {"active": False},
                "gemini": {"available": False},
                "readings": {
                    "claude": {
                        "used_pct": 60.0,
                        "week_left": 50.0,
                        "week_resets_at": now + 3 * day,
                        "week_at": now - 2 * hour,
                        "resets_at": now + 3 * hour,
                        "age_seconds": 120.0,
                    },
                    "codex": None,
                    "gemini": None,
                },
            },
            "job_costs": {"rows": [], "with_result": 0, "without_result": 0, "running": 0, "uncalibrated": [],
                          "by_model": [], "by_project": [], "orchestration": []},
            "actions": {"available": False},
            "gemini_actions": {"available": False},
            "warnings": None,
            "reviews": {"jobs": 0, "ask": []},
            "kind_rules": [],
            "where": {
                "claude_window": {"total": 0, "by_thread": [], "by_kind": []},
                "claude_period": {"by_project": [], "by_model": [], "by_thread": [], "by_kind": []},
                "codex_period": {"by_project": [], "by_model": []},
                "gemini_period": {"by_model": []},
            },
            "rereading": {},
            "models_effort": [],
            "outcomes": {"gh_note": "", "marks_useful": 0, "marks_not_useful": 0, "rows": []},
            "words": {"enough_data": False, "reason": "none"},
            "jobs": [],
            "stats": {"claude_files_scanned": 0, "claude_files_cached": 0, "codex_files_scanned": 0,
                      "codex_files_cached": 0, "gemini_rows_30d": 0, "gemini_dups_skipped": 0},
        }
        snap["plan"] = build_plan(snap, {"claude": (readings, steps)}, now, 90.0)
        p = snap["plan"][0]
        self.assertAlmostEqual(p["week_read_left"], 50.0, places=1)
        self.assertAlmostEqual(p["week_since_pct"], 4.0, places=1)
        self.assertAlmostEqual(p["week_left"], 46.0, places=1)
        cli_text = "\n".join(plan_lines(snap))
        self.assertIn("week ~46% left (50% used at reading, ~4 pts est. used since)", cli_text)
        html_out = render_html(snap)
        self.assertIn("Now shows the unadjusted 50% used reading; ~4 pts est. used since", html_out)

    def test_plan_busy_low_uses_p10_and_formats_plainly(self) -> None:
        import datetime as dt
        from usagenotes.insights import fmt_share
        from usagenotes.plan import build_plan

        now = 1_800_000_000.0
        day = 24 * 3600
        # 5 finished jobs with shares 10, 15, 20, 25, 30% (p10=12%, med=20%).
        readings = [{"provider": "claude", "at": now - 60, "source": "t3", "session_left": 50.0, "units": 50.0}]
        finished = [
            {
                "job_id": f"j{i}",
                "provider": "claude",
                "model": "claude-acme",
                "project": "Alpha",
                "finished": True,
                "units": u,
                "pr_states": {"merged": 1},
                "date": dt.datetime.fromtimestamp(now - day).strftime("%Y-%m-%d"),
            }
            for i, u in enumerate((10.0, 15.0, 20.0, 25.0, 30.0))
        ]
        running = {
            "job_id": "run1",
            "provider": "claude",
            "model": "claude-acme",
            "project": "Alpha",
            "finished": False,
            "units": 2.0,
            "pr_states": {},
        }
        rows = [
            {"job_id": j["job_id"], "provider": "claude", "model": "claude-acme", "project": "Alpha",
             "finished": j["finished"], "has_result": j["finished"], "date": "2026-12-27", "share": (j["units"], j["units"])}
            for j in [*finished, running]
        ]
        snap = {
            "now": {"readings": {"claude": {"used_pct": 40.0, "week_left": 80.0, "week_resets_at": now + 3 * day,
                                            "week_at": now, "resets_at": now + 3 * 3600, "age_seconds": 60.0},
                                 "codex": None, "gemini": None}},
            "job_costs": {"rows": rows, "by_model": [{"provider": "claude", "name": "claude-acme", "jobs": 5, "low": 18.0, "high": 22.0}]},
            "jobs": [*finished, running],
            "actions": {"available": False},
            "reviews": {"ask": []},
        }
        p = build_plan(snap, {"claude": (readings, [])}, now, 90.0)[0]
        # p10=12%, med=20%, done=2% => busy=(10.0, 18.0)
        self.assertAlmostEqual(p["busy"][0], 10.0, places=1)
        self.assertAlmostEqual(p["busy"][1], 18.0, places=1)
        self.assertEqual(fmt_share(0.0, 3.8), "up to 3.8% of a session")
        self.assertEqual(fmt_share(10.0, 18.0), "10-18% of a session")

    def test_scan_antigravity_hits_caches_and_replay_matches_bruteforce(self) -> None:
        import datetime as dt
        from usagenotes import forecast, readings

        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gem = root / "gemini"
            data = root / "data"
            log = gem / "brain" / "chat1" / ".system_generated" / "logs" / "transcript.jsonl"
            log.parent.mkdir(parents=True)
            stamp = dt.datetime.fromtimestamp(now - 600, tz=dt.timezone.utc).isoformat()
            log.write_text(
                json.dumps({"status": "ERROR", "created_at": stamp, "error": "RESOURCE_EXHAUSTED try again in 2h"}) + "\n",
                encoding="utf-8",
            )
            first = readings.scan_antigravity_hits(gem, now, data_dir=data)
            self.assertEqual(len(first), 1)
            self.assertTrue((data / "gemini_hits_cache.json").exists())
            real_fn = readings._scan_antigravity_hit_file
            readings._scan_antigravity_hit_file = None  # type: ignore[assignment]
            try:
                second = readings.scan_antigravity_hits(gem, now, data_dir=data)
            finally:
                readings._scan_antigravity_hit_file = real_fn
            self.assertEqual(second, first)

        # Replay sweep matches naive O(N^2) reference on overlapping jobs.
        jobs = []
        for i in range(25):
            st = now - (40 - i) * 3600
            en = st + (1800 if i % 3 else 7200)  # create overlapping jobs
            jobs.append({
                "job_id": f"j{i}",
                "provider": "claude",
                "model": "m-a" if i % 2 == 0 else "m-b",
                "project": "Alpha",
                "finished": True,
                "start_time": dt.datetime.fromtimestamp(st, tz=dt.timezone.utc).isoformat(),
                "end_time": dt.datetime.fromtimestamp(en, tz=dt.timezone.utc).isoformat(),
                "units": float((i % 7) + 1) * 0.5,
            })
        got = forecast.replay_track_record(jobs, now=now)
        # Brute-force check
        items = sorted(
            [
                {
                    "id": j["job_id"],
                    "model": j["model"],
                    "st": forecast._job_start_ts(j),
                    "en": forecast._job_end_ts(j),
                    "u": j["units"],
                }
                for j in jobs
            ],
            key=lambda x: x["st"],
        )
        replayed = []
        actual = {}
        for it in items:
            past = [p for p in items if p["en"] < it["st"]]
            if len(past) < forecast.MIN_GROUP:
                continue
            pv = [p["u"] for p in past]
            mv = [p["u"] for p in past if p["model"] == it["model"]]
            ch = mv if len(mv) >= forecast.MIN_GROUP else pv
            actual[it["id"]] = it["u"]
            replayed.append({
                "job_id": it["id"],
                "provider": "claude",
                "pred_units": forecast.quantile(ch, 0.5),
                "low_units": forecast.quantile(ch, 0.1),
                "high_units": forecast.quantile(ch, 0.9),
                "baseline_units": forecast.quantile(pv, 0.5),
                "baseline_low_units": forecast.quantile(pv, 0.1),
                "baseline_high_units": forecast.quantile(pv, 0.9),
            })
        expected = forecast.score_records(replayed, actual)
        self.assertEqual(got["n"], expected["n"])
        self.assertEqual(got["miss_factor"], expected["miss_factor"])
        self.assertEqual(got["in_range_pct"], expected["in_range_pct"])

    def test_report_uses_plain_english_without_jargon(self) -> None:
        snap = OverviewTests()._sample_snapshot()
        snap["where"]["claude_window"] = {
            "total": 2.0,
            "by_thread": [{"title": "Demo", "project": "Alpha", "value": 2.0, "pct": 100.0}],
            "by_kind": [{"key": "building", "value": 2.0, "pct": 100.0}],
        }
        snap["actions"]["openings"] = [
            {"label": "short", "chats": 5, "median_steps": 10, "median_units": 1.25, "share_pct": 100.0}
        ]
        snap["outcomes"]["rows"] = [
            {"project": "Alpha", "claude_units": 2.0, "codex_units": 1.5, "merged_prs": 1, "prs": []}
        ]
        snap["jobs"] = [
            {"job_id": "claude-1", "date": "2026-12-28", "project": "Alpha", "project_source": "cwd",
             "title": "Demo", "provider": "claude", "units": 2.0, "sent_back": 0, "outcome": "unknown"}
        ]
        snap["now"]["gemini"] = {
            "available": True, "tokens_5h": {}, "tokens_period": {}, "summary_cost_usd": 1.23, "summary_days": "30d"
        }
        snap["models_effort"] = [
            {"provider": "claude", "model": "claude-demo", "effort": "medium", "jobs": 3,
             "median_input": 1000, "median_cache_read": 5000, "median_cache_write": 500, "median_output": 200,
             "median_active_seconds": 60.0, "median_turns": 2.0}
        ]
        snap["repeats"] = {
            "claude": {
                "available": True, "tool_name": "Read", "total_reads": 4, "chats": 2,
                "same_text_pct": 25.0, "same_text_tokens": 500,
                "buckets": {"first_time": {"reads": 3, "approx_tokens": 1500, "share_pct": 75.0},
                            "same_chat": {"reads": 1, "approx_tokens": 500, "share_pct": 25.0},
                            "earlier_chat": {"reads": 0, "approx_tokens": 0, "share_pct": 0.0},
                            "different_part": {"reads": 0, "approx_tokens": 0, "share_pct": 0.0}},
                "by_project": [{"project": "Alpha", "chats": 2, "same_text_pct": 25.0, "same_text_reads": 1,
                                "same_chat_reads": 1, "earlier_chat_reads": 0, "same_text_tokens": 500}],
                "top_files": [{"display_path": "Alpha/a.py", "project": "Alpha", "chats": 2,
                               "same_text_reads": 1, "same_chat_reads": 1, "earlier_chat_reads": 0, "same_text_tokens": 500}],
            }
        }
        html_out = render_html(snap)
        for bad in ("wtd M tok", "ChatGPT (wtd)", "API-equiv", "<th>Ratio</th>", "Approx. tok<", "Med. in", "2.00 u<", "1.50 M<", "1.25 u<"):
            self.assertNotIn(bad, html_out)
        for good in ("est. units", "weighted M", "Price weight", "at API list price", "Approx. tokens", "Median in"):
            self.assertIn(good, html_out)

    def test_reread_float_helper_matches_step_token_costs(self) -> None:
        r = reread.COST_RATIOS["claude"]
        scale = 0.6 / 1e6
        expected = sum(
            reread.step_token_costs(
                provider="claude", inp=120, cr=50_000, cc=4_000, out=900, cc_5m=2_500, cc_1h=1_000, weight=0.6
            ).values()
        )
        got = reread._step_cost_total(
            r["input"], r["cache_read"], r["cache_write_5m"], r["cache_write_1h"], r["cache_write_other"], r["output"],
            120, 50_000, 4_000, 900, 2_500, 1_000, scale,
        )
        self.assertAlmostEqual(got, expected, places=12)


if __name__ == "__main__":
    unittest.main()
