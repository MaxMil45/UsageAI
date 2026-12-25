"""Focused unit tests using invented data only (no real logs or private text)."""

from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

from usagenotes.__main__ import main as cli_main
from usagenotes.analyze import analyze_models_effort, analyze_now, analyze_words, build_snapshot
from usagenotes.cache import load_cache
from usagenotes.notes import update_notes
from usagenotes.parsers import load_antigravity_data, load_claude_data, load_codex_data
from usagenotes.privacy import extract_word_counts
from usagenotes.report import render_html


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


class UsageNotesTests(unittest.TestCase):
    def test_claude_double_counting_and_subagents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cdir = root / "claude_projects"
            sess = "aaaaaaaa-1111-2222-3333-444444444444"
            now = 1_800_000_000.0
            ts1 = now - 3600

            # Same message id repeated on two lines (chunk 1 has text, chunk 2 has Edit tool_use)
            main_log = cdir / "C--Demo-Alpha" / f"{sess}.jsonl"
            _write_jsonl(
                main_log,
                [
                    {"type": "custom-title", "customTitle": "Fix parser bug", "sessionId": sess},
                    {
                        "type": "assistant",
                        "timestamp": _iso(ts1),
                        "cwd": r"C:\Demo\Alpha",
                        "effort": "high",
                        "message": {
                            "id": "msg_dup_1",
                            "model": "claude-sonnet-99-preview",
                            "usage": {
                                "input_tokens": 1_000_000,
                                "cache_creation_input_tokens": 0,
                                "cache_read_input_tokens": 0,
                                "output_tokens": 0,
                            },
                            "content": [{"type": "text", "text": "Working"}],
                        },
                    },
                    {
                        "type": "assistant",
                        "timestamp": _iso(ts1 + 2),
                        "cwd": r"C:\Demo\Alpha",
                        "effort": "high",
                        "message": {
                            "id": "msg_dup_1",
                            "model": "claude-sonnet-99-preview",
                            "usage": {
                                "input_tokens": 1_000_000,
                                "cache_creation_input_tokens": 0,
                                "cache_read_input_tokens": 0,
                                "output_tokens": 0,
                            },
                            "content": [{"type": "tool_use", "name": "Edit", "input": {}}],
                        },
                    },
                ],
            )

            # Subagent log repeating msg_dup_1 (must skip) plus one new message msg_sub_2
            sub_log = cdir / "C--Demo-Alpha" / sess / "subagents" / "agent-1.jsonl"
            _write_jsonl(
                sub_log,
                [
                    {
                        "type": "assistant",
                        "timestamp": _iso(ts1 + 60),
                        "cwd": r"C:\Demo\Alpha",
                        "message": {
                            "id": "msg_dup_1",
                            "model": "claude-sonnet-99-preview",
                            "usage": {"input_tokens": 1_000_000, "output_tokens": 0},
                            "content": [],
                        },
                    },
                    {
                        "type": "assistant",
                        "timestamp": _iso(ts1 + 120),
                        "cwd": r"C:\Demo\Alpha",
                        "message": {
                            "id": "msg_sub_2",
                            "model": "claude-opus-4-fake",
                            "usage": {"input_tokens": 500_000, "output_tokens": 0},
                            "content": [{"type": "tool_use", "name": "Read", "input": {}}],
                        },
                    },
                ],
            )

            cache = load_cache(root / "cache.json")
            data = load_claude_data(cdir, cache, now, lookback_days=30)
            ids = [m["id"] for m in data["msgs"]]
            self.assertEqual(ids, ["msg_dup_1", "msg_sub_2"])
            # Merged tool_use from chunk 2 classifies msg_dup_1 as building
            self.assertEqual(data["msgs"][0]["kind"], "building")
            self.assertEqual(data["msgs"][1]["kind"], "reading")
            # Subagent attributed to parent session
            self.assertEqual(data["msgs"][1]["session_id"], sess)
            self.assertTrue(data["sessions"][sess]["has_subagents"])
            # Unseen model name preserved verbatim and works with fallback weight
            self.assertEqual(data["msgs"][0]["model"], "claude-sonnet-99-preview")
            self.assertEqual(data["msgs"][0]["effort"], "high")
            # sonnets weight 0.6 * 1.0 = 0.6; opus 1.0 * 0.5 = 0.5 -> total 1.1
            self.assertAlmostEqual(sum(m["units"] for m in data["msgs"]), 1.1, places=4)

    def test_codex_and_antigravity_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            now = 1_800_000_000.0
            ts1 = now - 600
            xdir = root / "codex"
            xlog = xdir / "sessions" / "2026" / "12" / "25" / "rollout-demo.jsonl"
            _write_jsonl(
                xlog,
                [
                    {"type": "session_meta", "timestamp": _iso(ts1), "payload": {"id": "sess-codex-1", "cwd": r"C:\Work\Widget"}},
                    {"type": "turn_context", "timestamp": _iso(ts1), "payload": {"model": "gpt-new-99", "effort": "medium"}},
                    {
                        "type": "event_msg",
                        "timestamp": _iso(ts1 + 10),
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": {"input_tokens": 1000, "cached_input_tokens": 200, "output_tokens": 50, "reasoning_output_tokens": 10},
                                "last_token_usage": {"input_tokens": 1000, "cached_input_tokens": 200, "output_tokens": 50, "reasoning_output_tokens": 10},
                            },
                            "rate_limits": {
                                "primary": {"used_percent": 65.0, "window_minutes": 300, "resets_at": int(now + 7200)},
                                "secondary": {"used_percent": 82.0, "window_minutes": 10080, "resets_at": int(now + 86400)},
                            },
                        },
                    },
                    # Duplicate cumulative total -> must be ignored
                    {
                        "type": "event_msg",
                        "timestamp": _iso(ts1 + 12),
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": {"input_tokens": 1000, "cached_input_tokens": 200, "output_tokens": 50, "reasoning_output_tokens": 10},
                                "last_token_usage": {"input_tokens": 1000, "cached_input_tokens": 200, "output_tokens": 50, "reasoning_output_tokens": 10},
                            },
                        },
                    },
                ],
            )
            cache = load_cache(root / "cache.json")
            xdata = load_codex_data(xdir, cache, now)
            self.assertEqual(len(xdata["records"]), 1)
            self.assertEqual(xdata["records"][0]["input"], 800)  # 1000 - 200 cached
            self.assertEqual(xdata["records"][0]["model"], "gpt-new-99")
            self.assertEqual(xdata["records"][0]["effort"], "medium")

            # Antigravity dedup by row[8]
            t3dir = root / "t3"
            t3dir.mkdir(parents=True)
            ts_ms = int((now - 1000) * 1000)
            ag_obj = {
                "version": 1,
                "strings": ["gemini-9-ultra", "ag-sess-1111"],
                "databases": {
                    "db1": {"f": "x", "m": [], "c": [[ts_ms, 0, 1, 100, 500, 0, 40, 10, "dedup-1"]]},
                    "db2": {"f": "y", "m": [], "c": [[ts_ms, 0, 1, 100, 500, 0, 40, 10, "dedup-1"]]},
                },
            }
            (t3dir / "usage-antigravity-cache-v1.json").write_text(json.dumps(ag_obj), encoding="utf-8")
            gdata = load_antigravity_data(t3dir, now)
            self.assertEqual(gdata["rows_30d"], 1)
            self.assertEqual(gdata["dups_skipped"], 1)
            self.assertEqual(gdata["tokens_period"]["input"], 100)

    def test_window_reset_pace_and_warnings(self) -> None:
        # 2026-12-25 14:30:00 UTC -> active window started at 14:00, ends at 19:00
        now = dt.datetime(2026, 12, 25, 16, 0, 0, tzinfo=dt.timezone.utc).timestamp()
        hit1 = int(now - 10 * 3600)
        claude_data = {
            "hits": [hit1],
            "msgs": [
                # Earlier window total = 10.0 units
                {"id": "h1", "ts": hit1 - 3600, "session_id": "old", "project": "P", "title": "old", "model": "opus", "units": 10.0, "units_cr": 1.0, "input": 0, "cache_create": 0, "cache_read": 0, "output": 0, "kind": "other", "effort": None},
                # Current window started at 14:00 UTC (2h elapsed), 8.2 units -> 82% (>=80% danger)
                {"id": "c1", "ts": now - 2 * 3600 + 60, "session_id": "cur", "project": "P", "title": "cur", "model": "opus", "units": 8.2, "units_cr": 4.0, "input": 0, "cache_create": 0, "cache_read": 0, "output": 0, "kind": "building", "effort": "high"},
            ],
            "sessions": {},
        }
        codex_data = {
            "rate_limits": {
                "mtime": now - 60,
                "ts": now - 60,
                "primary": {"used_percent": 62.0, "window_minutes": 300, "resets_at": int(now + 3 * 3600)},
                "secondary": {"used_percent": 30.0, "window_minutes": 10080, "resets_at": int(now + 5 * 86400)},
            }
        }
        gemini_data = {"available": False}
        info = analyze_now(claude_data, codex_data, gemini_data, now)
        self.assertEqual(info["claude"]["level"], "danger")
        self.assertAlmostEqual(info["claude"]["pct_high"], 82.0, places=1)
        self.assertTrue(info["claude"]["runs_out_before_reset"])
        self.assertEqual(info["codex"][0]["level"], "warn")
        self.assertEqual(info["codex"][1]["level"], "ok")
        self.assertFalse(info["gemini"]["has_percentage"])

    def test_eight_job_word_rule(self) -> None:
        base = {
            "provider": "claude",
            "project": "Demo",
            "model": "claude-opus-5",
            "length_bucket": "medium",
        }
        # 5 jobs only -> too little data
        few = [{**base, "units": 1.0 + i * 0.2, "words": {"refactor": 1}} for i in range(5)]
        res_few = analyze_words(few)
        self.assertFalse(res_few["enough_data"])
        self.assertEqual(res_few["higher"], [])

        # 12 comparable jobs: "audit" appears in 8 high-usage jobs, "rare" in 7 -> "rare" hidden
        many = []
        for i in range(12):
            words = {"common": 1}
            if i < 8:
                words["audit"] = 1
                units = 2.0
            else:
                units = 0.8
            if i < 7:
                words["rare"] = 1
            many.append({**base, "units": units, "words": words})
        res_many = analyze_words(many)
        self.assertTrue(res_many["enough_data"])
        shown = {item["word"] for item in res_many["higher"] + res_many["lower"]}
        self.assertIn("audit", shown)
        self.assertNotIn("rare", shown)
        self.assertNotIn("common", shown)  # appears in 100% of jobs

    def test_secret_email_path_and_long_number_skipped(self) -> None:
        text = (
            "Please check alice@example.com with sk-1234567890abcdef and "
            "ghp_abcdefghijklmnopqrstuvwxyz1234 and bearer eyJhbGciOiJIUzI1NiJ9.abcdef123456.xyz123456 "
            "token=supersecret999 C:\\Users\\alice\\private\\keys.txt /etc/shadow/file "
            "order 987654321 and fix the parser timeout"
        )
        wc = extract_word_counts(text)
        self.assertIn("parser", wc)
        self.assertIn("timeout", wc)
        joined = " ".join(wc.keys())
        for forbidden in ("alice", "example", "supersecret", "shadow", "keys", "987654321", "eyjh"):
            self.assertNotIn(forbidden, joined)

    def test_edited_notes_kept_and_active_time_gap_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            job = {
                "job_id": "claude-abcd1234-20261225",
                "provider": "claude",
                "project": "Demo",
                "title": "Sample <script>x</script>",
                "model": "claude-opus-new",
                "effort": "high",
                "turns": 3,
                "msg_count": 4,
                "units": 1.5,
                "unit_label": "est. units",
                "cache_read_share": 40.0,
                "top_kind": "building",
                "has_subagents": False,
                "pr_count": 1,
                "outcome": "merged PR",
                "input_tokens": 1000,
                "cache_read_tokens": 5000,
                "cache_write_tokens": 200,
                "output_tokens": 300,
                "active_seconds": 120.0,
                "date": "2026-12-25",
                "finished": True,
                "mark": None,
            }
            s1 = update_notes(data_dir, [job])
            self.assertEqual(s1["added"], 1)

            notes_path = data_dir / "notes.md"
            text = notes_path.read_text(encoding="utf-8")
            target_line = "Merged PR(s) landed in this project; mark useful/not-useful if it saved real time."
            self.assertIn(target_line, text)
            edited = text.replace(target_line, "My custom lesson: keep this.")
            edited += "\nFree-form user reminder.\n"
            notes_path.write_text(edited, encoding="utf-8")

            # Change job cost & rerun: edited entry MUST stay untouched!
            job_changed = {**job, "units": 9.9, "pr_count": 2}
            s2 = update_notes(data_dir, [job_changed])
            self.assertEqual(s2["kept_edited"], 1)
            self.assertEqual(s2["updated"], 0)
            after = notes_path.read_text(encoding="utf-8")
            self.assertIn("My custom lesson: keep this.", after)
            self.assertIn("Free-form user reminder.", after)
            self.assertNotIn("9.90 est. units", after)

            # HTML escapes script tags and has no external http links when no PR urls exist.
            snap = build_snapshot(
                claude_data={"msgs": [], "hits": [], "sessions": {}},
                codex_data={"records": [], "sessions": {}, "rate_limits": None},
                gemini_data={"available": False},
                merged_prs={"status": "disabled", "note": "off", "by_project": {}},
                marks={},
                now=1_800_000_000.0,
                lookback_days=30,
            )
            snap["jobs"] = [job]
            snap["models_effort"] = analyze_models_effort([job])
            page = render_html(snap, s2)
            self.assertNotIn("<script>", page)
            self.assertNotIn("http://", page)
            self.assertNotIn("https://", page)
            self.assertIn("not a fair test", page)

    def test_end_to_end_cli_jobs_jsonl_and_mark(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cdir = root / "claude"
            xdir = root / "codex"
            t3dir = root / "t3"
            data_dir = root / "data"
            now = dt.datetime(2026, 12, 25, 16, 0, 0, tzinfo=dt.timezone.utc).timestamp()
            sess = "bbbbbbbb-1111-2222-3333-444444444444"
            # Two steps 60s apart, then a 1-hour pause waiting for user, then one step 30s later -> active = 90s
            _write_jsonl(
                cdir / "C--Demo-Beta" / f"{sess}.jsonl",
                [
                    {"type": "user", "timestamp": _iso(now - 7200), "cwd": r"C:\Demo\Beta", "message": {"content": "Fix parser sk-secret1234567890"}},
                    {"type": "assistant", "timestamp": _iso(now - 7190), "cwd": r"C:\Demo\Beta", "effort": "low", "message": {"id": "m1", "model": "brand-new-model-x", "usage": {"input_tokens": 50000, "cache_read_input_tokens": 10000, "cache_creation_input_tokens": 5000, "output_tokens": 2000}, "content": []}},
                    {"type": "assistant", "timestamp": _iso(now - 7130), "cwd": r"C:\Demo\Beta", "effort": "low", "message": {"id": "m2", "model": "brand-new-model-x", "usage": {"input_tokens": 50000, "cache_read_input_tokens": 10000, "cache_creation_input_tokens": 5000, "output_tokens": 2000}, "content": []}},
                    {"type": "assistant", "timestamp": _iso(now - 3530), "cwd": r"C:\Demo\Beta", "effort": "low", "message": {"id": "m3", "model": "brand-new-model-x", "usage": {"input_tokens": 50000, "cache_read_input_tokens": 10000, "cache_creation_input_tokens": 5000, "output_tokens": 2000}, "content": []}},
                    {"type": "assistant", "timestamp": _iso(now - 3500), "cwd": r"C:\Demo\Beta", "effort": "low", "message": {"id": "m4", "model": "brand-new-model-x", "usage": {"input_tokens": 50000, "cache_read_input_tokens": 10000, "cache_creation_input_tokens": 5000, "output_tokens": 2000}, "content": []}},
                ],
            )
            rc = cli_main([
                "--no-gh",
                "--data-dir", str(data_dir),
                "--claude-dir", str(cdir),
                "--codex-dir", str(xdir),
                "--t3-dir", str(t3dir),
                "--now", _iso(now),
            ])
            self.assertEqual(rc, 0)
            jobs_file = data_dir / "jobs.jsonl"
            records = [json.loads(line) for line in jobs_file.read_text(encoding="utf-8").splitlines() if line]
            self.assertEqual(len(records), 1)
            rec = records[0]
            self.assertEqual(rec["model"], "brand-new-model-x")
            self.assertEqual(rec["effort"], "low")
            self.assertEqual(rec["active_seconds"], 90.0)
            self.assertEqual(rec["input_tokens"], 200000)
            self.assertEqual(rec["cache_read_tokens"], 40000)
            self.assertEqual(rec["cache_write_tokens"], 20000)
            self.assertEqual(rec["output_tokens"], 8000)
            self.assertEqual(rec["outcome"], "unknown")
            # Ensure secret never appears anywhere in data/
            for p in data_dir.rglob("*"):
                if p.is_file():
                    self.assertNotIn("sk-secret1234567890", p.read_text(encoding="utf-8", errors="ignore"))

            # Mark job useful and confirm outcome updates
            rc2 = cli_main(["mark", rec["job_id"], "useful", "--data-dir", str(data_dir), "--now", _iso(now)])
            self.assertEqual(rc2, 0)
            cli_main([
                "--no-gh",
                "--data-dir", str(data_dir),
                "--claude-dir", str(cdir),
                "--codex-dir", str(xdir),
                "--t3-dir", str(t3dir),
                "--now", _iso(now),
            ])
            rec2 = json.loads(jobs_file.read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(rec2["outcome"], "useful")


if __name__ == "__main__":
    unittest.main()
