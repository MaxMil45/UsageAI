"""Focused unit tests using invented data only (no real logs or private text)."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from usagenotes.__main__ import main as cli_main
from usagenotes.analyze import analyze_models_effort, analyze_now, analyze_words, build_snapshot
from usagenotes.cache import load_cache
from usagenotes.gh_prs import load_merged_prs
from usagenotes.notes import update_notes
from usagenotes.parsers import load_antigravity_data, load_claude_data, load_codex_data
from usagenotes.privacy import extract_word_counts, is_scratch_project
from usagenotes.report import render_html
from usagenotes.t3_db import load_t3_metadata


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _make_fake_t3_db(db_path: Path, ag_native_id: str, claude_native_id: str, now: float) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    try:
        con.execute("CREATE TABLE projection_projects (project_id TEXT, title TEXT, workspace_root TEXT, deleted_at TEXT)")
        con.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT, project_id TEXT, title TEXT, default_provider TEXT, created_at TEXT, updated_at TEXT, payload_json TEXT)")
        con.execute("CREATE TABLE orchestration_v2_projection_provider_threads (provider_thread_id TEXT, thread_id TEXT, provider TEXT, payload_json TEXT)")
        con.execute("CREATE TABLE orchestration_v2_projection_runs (run_id TEXT, thread_id TEXT, status TEXT, requested_at TEXT, completed_at TEXT, payload_json TEXT)")
        con.execute("CREATE TABLE orchestration_v2_projection_subagents (thread_id TEXT, child_thread_id TEXT, provider TEXT)")

        con.execute("INSERT INTO projection_projects VALUES ('p1', 'WidgetApp', 'C:\\\\Work\\\\WidgetApp', NULL)")
        con.execute("INSERT INTO projection_projects VALUES ('p2', 'No project', 'C:\\\\Users\\\\demo\\\\.t3\\\\scratch', NULL)")

        t1_payload = {
            "modelSelection": {"model": "gemini-9-ultra", "options": [{"id": "thought_level", "value": "high"}]},
            "pullRequests": [
                {"repository": "demo/WidgetApp", "number": 42, "url": "https://example.invalid/demo/WidgetApp/pull/42", "source": "created", "snapshot": {"state": "merged"}}
            ],
        }
        con.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES ('t-ag', 'p1', 'Fix chart layout', 'antigravity', ?, ?, ?)",
            (_iso(now - 3600), _iso(now - 3000), json.dumps(t1_payload)),
        )
        con.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES ('pt-ag', 't-ag', 'antigravity', ?)",
            (json.dumps({"nativeThreadRef": {"nativeId": ag_native_id}}),),
        )
        con.execute(
            "INSERT INTO orchestration_v2_projection_runs VALUES ('r1', 't-ag', 'completed', ?, ?, ?)",
            (_iso(now - 3600), _iso(now - 3480), json.dumps({"startedAt": _iso(now - 3590)})),
        )
        con.execute(
            "INSERT INTO orchestration_v2_projection_runs VALUES ('r2', 't-ag', 'completed', ?, ?, ?)",
            (_iso(now - 3200), _iso(now - 3140), json.dumps({"startedAt": _iso(now - 3190)})),
        )

        # Claude thread in scratch project with 3 child subagents -> Orchestration
        con.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES ('t-cl', 'p2', 'Daily coordinator', 'claudeAgent', ?, ?, ?)",
            (_iso(now - 5000), _iso(now - 4000), json.dumps({"modelSelection": {"model": "claude-opus-new"}})),
        )
        con.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES ('pt-cl', 't-cl', 'claudeAgent', ?)",
            (json.dumps({"nativeThreadRef": {"nativeId": claude_native_id}}),),
        )
        for i in range(3):
            con.execute("INSERT INTO orchestration_v2_projection_subagents VALUES ('t-cl', ?, 'claudeAgent')", (f"child-{i}",))

        con.commit()
    finally:
        con.close()


class UsageNotesTests(unittest.TestCase):
    def test_scratch_detection_and_folder_project_resolution(self) -> None:
        self.assertTrue(is_scratch_project("deadbeef"))
        self.assertTrue(is_scratch_project("2026-12-25-some-task-a1b2c3d4"))
        self.assertTrue(is_scratch_project("No project"))
        self.assertFalse(is_scratch_project("WidgetApp"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cdir = root / "claude_projects"
            sess = "cccccccc-1111-2222-3333-444444444444"
            now = 1_800_000_000.0
            ts1 = now - 3600
            _write_jsonl(
                cdir / "C--Users-demo--t3-scratch-2026-12-25-task-abcd1234" / f"{sess}.jsonl",
                [
                    {
                        "type": "assistant",
                        "timestamp": _iso(ts1),
                        "cwd": r"C:\Users\demo\.t3\scratch\2026-12-25-task-abcd1234",
                        "effort": "high",
                        "message": {
                            "id": "m_f1",
                            "model": "claude-sonnet-99-preview",
                            "usage": {"input_tokens": 100_000, "output_tokens": 2_000},
                            "content": [
                                {"type": "tool_use", "id": "tu1", "name": "Read", "input": {"file_path": r"C:\Work\SampleRepo\.worktrees\fix\src\app.py"}},
                                {"type": "tool_use", "id": "tu2", "name": "Edit", "input": {"file_path": r"C:\Work\SampleRepo\src\app.py"}},
                            ],
                        },
                    },
                    {
                        "type": "assistant",
                        "timestamp": _iso(ts1 + 60),
                        "cwd": r"C:\Users\demo\.t3\scratch\2026-12-25-task-abcd1234",
                        "message": {
                            "id": "m_f2",
                            "model": "claude-sonnet-99-preview",
                            "usage": {"input_tokens": 100_000, "output_tokens": 2_000},
                            "content": [
                                {"type": "tool_use", "id": "tu3", "name": "Bash", "input": {"command": "gh pr create --title demo"}},
                            ],
                        },
                    },
                    {
                        "type": "user",
                        "timestamp": _iso(ts1 + 65),
                        "message": {
                            "content": [
                                {"type": "tool_result", "tool_use_id": "tu3", "content": "https://github.com/demo/SampleRepo/pull/77"}
                            ]
                        },
                    },
                ],
            )
            cache = load_cache(root / "cache.json")
            cdata = load_claude_data(cdir, cache, now)
            snap = build_snapshot(
                claude_data=cdata,
                codex_data={"records": [], "sessions": {}, "rate_limits": None},
                gemini_data={"available": False},
                merged_prs={
                    "status": "ok",
                    "note": "ok",
                    "by_project": {"samplerepo": [{"repo": "demo/SampleRepo", "number": 77, "merged_at": _iso(now), "url": ""}]},
                    "pr_states": {"demo/samplerepo#77": {"repo": "demo/SampleRepo", "number": 77, "state": "open", "url": ""}},
                },
                marks={},
                now=now,
                lookback_days=30,
            )
            self.assertEqual(len(snap["jobs"]), 1)
            j = snap["jobs"][0]
            self.assertEqual(j["project"], "SampleRepo")
            self.assertEqual(j["project_source"], "folders")
            self.assertEqual(j["outcome"], "open PR")
            self.assertEqual(j["pr_states"]["open"], 1)

    def test_unrelated_project_pr_does_not_credit_job(self) -> None:
        now = 1_800_000_000.0
        claude_data = {
            "msgs": [
                {"id": "m1", "ts": now - 3600, "session_id": "s1", "project": "Alpha", "title": "Check logs", "model": "opus", "units": 1.0, "units_cr": 0.1, "input": 1000, "cache_create": 0, "cache_read": 0, "output": 100, "kind": "reading", "effort": "medium"}
            ],
            "hits": [],
            "sessions": {"s1": {"project": "Alpha", "title": "Check logs", "user_turns": 1, "words": {}, "pr_links": [], "folder_counts": {"Alpha": 3}, "total_tool_calls": 3, "orch_tool_calls": 0}},
            "pr_repos": [],
        }
        # Another job merged PR #99 in Alpha, NOT tied to s1!
        merged_prs = {
            "status": "ok",
            "note": "ok",
            "by_project": {"alpha": [{"repo": "demo/Alpha", "number": 99, "merged_at": _iso(now - 100), "url": ""}]},
            "pr_states": {"demo/alpha#99": {"repo": "demo/Alpha", "number": 99, "state": "merged", "url": ""}},
        }
        snap = build_snapshot(
            claude_data=claude_data,
            codex_data={"records": [], "sessions": {}, "rate_limits": None},
            gemini_data={"available": False},
            merged_prs=merged_prs,
            marks={},
            now=now,
            lookback_days=30,
        )
        self.assertEqual(snap["jobs"][0]["outcome"], "unknown")
        self.assertEqual(snap["jobs"][0]["pr_count"], 0)
        # Project-level PR count stays separate in outcomes!
        self.assertEqual(snap["outcomes"]["rows"][0]["merged_prs"], 1)

    def test_t3_sqlite_readonly_enrichment_for_gemini_and_orchestration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            t3_dir = root / "t3"
            now = 1_800_000_000.0
            ag_id = "11111111-2222-3333-4444-555555555555"
            cl_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
            _make_fake_t3_db(t3_dir / "statev2.sqlite", ag_id, cl_id, now)

            ts_ms = int((now - 3500) * 1000)
            ag_obj = {
                "version": 1,
                "strings": ["gemini-9-ultra", ag_id],
                "databases": {"db1": {"f": "x", "m": [], "c": [[ts_ms, 0, 1, 5000, 20000, 0, 400, 100, "k1"]]}},
            }
            (t3_dir / "usage-antigravity-cache-v1.json").write_text(json.dumps(ag_obj), encoding="utf-8")

            t3_meta = load_t3_metadata(t3_dir)
            self.assertTrue(t3_meta["available"])
            gdata = load_antigravity_data(t3_dir, now)
            cdata = {
                "msgs": [
                    {"id": "cm1", "ts": now - 4500, "session_id": cl_id, "project": "unknown", "title": "old", "model": "claude-opus-new", "units": 2.0, "units_cr": 1.2, "input": 100, "cache_create": 0, "cache_read": 1000, "output": 50, "kind": "other", "effort": "medium"}
                ],
                "hits": [],
                "sessions": {cl_id: {"project": "unknown", "title": "old", "user_turns": 2, "words": {}, "pr_links": [], "folder_counts": {}, "total_tool_calls": 10, "orch_tool_calls": 6}},
                "pr_repos": [],
            }
            snap = build_snapshot(
                claude_data=cdata,
                codex_data={"records": [], "sessions": {}, "rate_limits": None},
                gemini_data=gdata,
                merged_prs={"status": "disabled", "note": "off", "by_project": {}, "pr_states": {}},
                marks={},
                now=now,
                lookback_days=30,
                t3_meta=t3_meta,
            )
            by_prov = {j["provider"]: j for j in snap["jobs"]}
            ag_j = by_prov["antigravity"]
            self.assertEqual(ag_j["project"], "WidgetApp")
            self.assertEqual(ag_j["title"], "Fix chart layout")
            self.assertEqual(ag_j["effort"], "high")
            self.assertEqual(ag_j["active_seconds"], 160.0)  # (110s + 50s) from T3 runs
            self.assertEqual(ag_j["active_time_source"], "t3_runs")
            self.assertEqual(ag_j["turns"], 2)
            self.assertEqual(ag_j["sent_back"], 1)
            self.assertEqual(ag_j["outcome"], "merged PR")

            cl_j = by_prov["claude"]
            self.assertEqual(cl_j["project"], "Orchestration")
            self.assertEqual(cl_j["project_source"], "orchestration")

    def test_no_gh_preserves_saved_github_cache_and_notes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            now = 1_800_000_000.0
            saved = {
                "status": "ok",
                "since_day": "2026-11-25",
                "checked_repos": 2,
                "fetched_at": now - 3600,
                "by_project": {"demo": [{"repo": "owner/Demo", "number": 5, "merged_at": _iso(now - 7200), "url": ""}]},
                "pr_states": {"owner/demo#5": {"repo": "owner/Demo", "number": 5, "state": "merged", "url": ""}},
            }
            (data_dir / "gh_cache.json").write_text(json.dumps(saved), encoding="utf-8")
            res = load_merged_prs(data_dir=data_dir, since_ts=now - 30 * 86400, known_repos=set(), enabled=False, now=now)
            self.assertEqual(res["status"], "cached_offline")
            self.assertIn("2026", res["note"])
            self.assertEqual(len(res["by_project"]["demo"]), 1)
            self.assertEqual(res["pr_states"]["owner/demo#5"]["state"], "merged")

    def test_claude_double_counting_and_subagents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cdir = root / "claude_projects"
            sess = "aaaaaaaa-1111-2222-3333-444444444444"
            now = 1_800_000_000.0
            ts1 = now - 3600
            _write_jsonl(
                cdir / "C--Demo-Alpha" / f"{sess}.jsonl",
                [
                    {"type": "custom-title", "customTitle": "Fix parser bug", "sessionId": sess},
                    {"type": "assistant", "timestamp": _iso(ts1), "cwd": r"C:\Demo\Alpha", "effort": "high", "message": {"id": "msg_dup_1", "model": "claude-sonnet-99-preview", "usage": {"input_tokens": 1_000_000, "output_tokens": 0}, "content": [{"type": "text", "text": "Working"}]}},
                    {"type": "assistant", "timestamp": _iso(ts1 + 2), "cwd": r"C:\Demo\Alpha", "effort": "high", "message": {"id": "msg_dup_1", "model": "claude-sonnet-99-preview", "usage": {"input_tokens": 1_000_000, "output_tokens": 0}, "content": [{"type": "tool_use", "name": "Edit", "input": {}}]}},
                ],
            )
            _write_jsonl(
                cdir / "C--Demo-Alpha" / sess / "subagents" / "agent-1.jsonl",
                [
                    {"type": "assistant", "timestamp": _iso(ts1 + 60), "cwd": r"C:\Demo\Alpha", "message": {"id": "msg_dup_1", "model": "claude-sonnet-99-preview", "usage": {"input_tokens": 1_000_000, "output_tokens": 0}, "content": []}},
                    {"type": "assistant", "timestamp": _iso(ts1 + 120), "cwd": r"C:\Demo\Alpha", "message": {"id": "msg_sub_2", "model": "claude-opus-4-fake", "usage": {"input_tokens": 500_000, "output_tokens": 0}, "content": [{"type": "tool_use", "name": "Read", "input": {}}]}},
                ],
            )
            cache = load_cache(root / "cache.json")
            data = load_claude_data(cdir, cache, now, lookback_days=30)
            self.assertEqual([m["id"] for m in data["msgs"]], ["msg_dup_1", "msg_sub_2"])
            self.assertEqual(data["msgs"][0]["kind"], "building")
            self.assertEqual(data["msgs"][0]["model"], "claude-sonnet-99-preview")
            self.assertAlmostEqual(sum(m["units"] for m in data["msgs"]), 1.1, places=4)

    def test_codex_and_antigravity_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            now = 1_800_000_000.0
            ts1 = now - 600
            xdir = root / "codex"
            _write_jsonl(
                xdir / "sessions" / "2026" / "12" / "25" / "rollout-demo.jsonl",
                [
                    {"type": "session_meta", "timestamp": _iso(ts1), "payload": {"id": "sess-codex-1", "cwd": r"C:\Work\Widget"}},
                    {"type": "turn_context", "timestamp": _iso(ts1), "payload": {"model": "gpt-new-99", "effort": "medium"}},
                    {"type": "event_msg", "timestamp": _iso(ts1 + 10), "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 1000, "cached_input_tokens": 200, "output_tokens": 50, "reasoning_output_tokens": 10}, "last_token_usage": {"input_tokens": 1000, "cached_input_tokens": 200, "output_tokens": 50, "reasoning_output_tokens": 10}}, "rate_limits": {"primary": {"used_percent": 65.0, "window_minutes": 300, "resets_at": int(now + 7200)}}}},
                    {"type": "event_msg", "timestamp": _iso(ts1 + 12), "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 1000, "cached_input_tokens": 200, "output_tokens": 50, "reasoning_output_tokens": 10}, "last_token_usage": {"input_tokens": 1000, "cached_input_tokens": 200, "output_tokens": 50, "reasoning_output_tokens": 10}}}},
                ],
            )
            cache = load_cache(root / "cache.json")
            xdata = load_codex_data(xdir, cache, now)
            self.assertEqual(len(xdata["records"]), 1)
            self.assertEqual(xdata["records"][0]["input"], 800)

            t3dir = root / "t3"
            t3dir.mkdir(parents=True)
            ts_ms = int((now - 1000) * 1000)
            ag_obj = {"version": 1, "strings": ["gemini-9-ultra", "ag-sess-1111"], "databases": {"db1": {"f": "x", "m": [], "c": [[ts_ms, 0, 1, 100, 500, 0, 40, 10, "dedup-1"]]}, "db2": {"f": "y", "m": [], "c": [[ts_ms, 0, 1, 100, 500, 0, 40, 10, "dedup-1"]]}}}
            (t3dir / "usage-antigravity-cache-v1.json").write_text(json.dumps(ag_obj), encoding="utf-8")
            gdata = load_antigravity_data(t3dir, now)
            self.assertEqual(gdata["rows_30d"], 1)
            self.assertEqual(gdata["dups_skipped"], 1)

    def test_window_reset_pace_and_warnings(self) -> None:
        now = dt.datetime(2026, 12, 25, 16, 0, 0, tzinfo=dt.timezone.utc).timestamp()
        hit1 = int(now - 10 * 3600)
        claude_data = {
            "hits": [hit1],
            "msgs": [
                {"id": "h1", "ts": hit1 - 3600, "session_id": "old", "project": "P", "title": "old", "model": "opus", "units": 10.0, "units_cr": 1.0, "input": 0, "cache_create": 0, "cache_read": 0, "output": 0, "kind": "other", "effort": None},
                {"id": "c1", "ts": now - 2 * 3600 + 60, "session_id": "cur", "project": "P", "title": "cur", "model": "opus", "units": 8.2, "units_cr": 4.0, "input": 0, "cache_create": 0, "cache_read": 0, "output": 0, "kind": "building", "effort": "high"},
            ],
            "sessions": {},
        }
        codex_data = {"rate_limits": {"mtime": now - 60, "ts": now - 60, "primary": {"used_percent": 62.0, "window_minutes": 300, "resets_at": int(now + 3 * 3600)}}}
        info = analyze_now(claude_data, codex_data, {"available": False}, now)
        self.assertEqual(info["claude"]["level"], "danger")
        self.assertAlmostEqual(info["claude"]["pct_high"], 82.0, places=1)
        self.assertEqual(info["codex"][0]["level"], "warn")
        self.assertFalse(info["gemini"]["has_percentage"])

    def test_word_rule_filters_projects_boilerplate_and_weak_results(self) -> None:
        base = {"provider": "claude", "project": "DemoProj", "model": "claude-opus-5", "length_bucket": "medium"}
        many = []
        for i in range(14):
            words = {"demoproj": 1, "subagent": 1}
            if i < 8:
                words["migration"] = 1
                words["profiling"] = 1
                units = 2.4
            else:
                units = 0.8
            if i < 7:
                words["rare"] = 1
            many.append({**base, "units": units, "words": words})
        res = analyze_words(many, exclude_names={"DemoProj"})
        self.assertTrue(res["enough_data"])
        shown = {item["word"] for item in res["higher"] + res["lower"]}
        self.assertIn("migration", shown)
        self.assertIn("profiling", shown)
        self.assertNotIn("demoproj", shown)
        self.assertNotIn("subagent", shown)
        self.assertNotIn("rare", shown)

        # Weak difference (< 20%) must be hidden
        weak = [{**base, "units": 1.0 + (0.05 if i < 8 else 0.0), "words": {"alpha": 1} if i < 8 else {}} for i in range(14)]
        self.assertFalse(analyze_words(weak)["enough_data"])

    def test_secret_email_path_filename_and_number_skipped(self) -> None:
        text = (
            "Please check alice@example.com with sk-1234567890abcdef and "
            "ghp_abcdefghijklmnopqrstuvwxyz1234 and bearer eyJhbGciOiJIUzI1NiJ9.abcdef123456.xyz123456 "
            "token=supersecret999 C:\\Users\\alice\\private\\keys.txt /etc/shadow/file "
            "update server.py line 42 order 987654321 and fix the parser timeout"
        )
        wc = extract_word_counts(text)
        self.assertIn("parser", wc)
        self.assertIn("timeout", wc)
        for forbidden in ("alice", "example", "supersecret", "shadow", "keys", "server", "987654321"):
            self.assertNotIn(forbidden, wc)

    def test_notes_no_filler_and_edited_kept(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            plain_job = {
                "job_id": "claude-plain111-20261225",
                "provider": "claude",
                "project": "Demo",
                "title": "Small tweak",
                "model": "claude-opus-new",
                "msg_count": 3,
                "units": 0.4,
                "unit_label": "est. units",
                "cache_read_share": 10.0,
                "top_kind": "building",
                "has_subagents": False,
                "tied_prs": [],
                "pr_states": {"merged": 0, "open": 0, "closed": 0, "unknown": 0},
                "date": "2026-12-25",
                "finished": True,
                "mark": None,
                "sent_back": 0,
                "peer_n": 2,
                "peer_median": None,
                "peer_ratio": None,
            }
            update_notes(data_dir, [plain_job])
            notes_path = data_dir / "notes.md"
            text = notes_path.read_text(encoding="utf-8")
            self.assertNotIn("**Lesson:**", text)
            self.assertNotIn("Normal size", text)

            # Edit note and ensure rerun keeps it untouched.
            edited = text.replace("Small tweak", "My edited title")
            notes_path.write_text(edited, encoding="utf-8")
            s2 = update_notes(data_dir, [{**plain_job, "units": 8.0, "cache_read_share": 70.0, "msg_count": 40}])
            self.assertEqual(s2["kept_edited"], 1)
            self.assertIn("My edited title", notes_path.read_text(encoding="utf-8"))

            # Heavy job with backed lesson includes exact number.
            backed_job = {**plain_job, "job_id": "claude-heavy222-20261225", "units": 5.0, "cache_read_share": 64.0, "msg_count": 45, "peer_n": 10, "peer_median": 2.0, "peer_ratio": 2.5}
            update_notes(data_dir, [backed_job])
            after = notes_path.read_text(encoding="utf-8")
            self.assertIn("64% of the cost was old chat read again over 45 steps", after)
            self.assertIn("2.5x the usual Demo / claude-opus-new job", after)

    def test_end_to_end_cli_and_no_external_urls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cdir = root / "claude"
            data_dir = root / "data"
            now = dt.datetime(2026, 12, 25, 16, 0, 0, tzinfo=dt.timezone.utc).timestamp()
            sess = "bbbbbbbb-1111-2222-3333-444444444444"
            _write_jsonl(
                cdir / "C--Demo-Beta" / f"{sess}.jsonl",
                [
                    {"type": "user", "timestamp": _iso(now - 7200), "cwd": r"C:\Demo\Beta", "message": {"content": "Fix parser sk-secret1234567890"}},
                    {"type": "assistant", "timestamp": _iso(now - 7190), "cwd": r"C:\Demo\Beta", "effort": "low", "message": {"id": "m1", "model": "brand-new-model-x", "usage": {"input_tokens": 50000, "cache_read_input_tokens": 10000, "cache_creation_input_tokens": 5000, "output_tokens": 2000}, "content": []}},
                    {"type": "assistant", "timestamp": _iso(now - 7100), "cwd": r"C:\Demo\Beta", "effort": "low", "message": {"id": "m2", "model": "brand-new-model-x", "usage": {"input_tokens": 50000, "cache_read_input_tokens": 10000, "cache_creation_input_tokens": 5000, "output_tokens": 2000}, "content": []}},
                ],
            )
            rc = cli_main(["--no-gh", "--data-dir", str(data_dir), "--claude-dir", str(cdir), "--codex-dir", str(root / "codex"), "--t3-dir", str(root / "t3"), "--gemini-dir", str(root / "gemini"), "--now", _iso(now)])
            self.assertEqual(rc, 0)
            html_text = (data_dir / "report.html").read_text(encoding="utf-8")
            self.assertNotIn("http://", html_text)
            self.assertNotIn("https://", html_text)
            rec = json.loads((data_dir / "jobs.jsonl").read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(rec["active_seconds"], 90.0)
            self.assertEqual(rec["active_time_source"], "gap_estimate")
            self.assertEqual(rec["model"], "brand-new-model-x")
            self.assertEqual(rec["project"], "Beta")
            self.assertEqual(rec["project_source"], "cwd")


if __name__ == "__main__":
    unittest.main()
