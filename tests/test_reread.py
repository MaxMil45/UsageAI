"""Focused unit tests for Part A re-reading analysis (invented data only)."""

from __future__ import annotations

import unittest

from usagenotes.reread import analyze_rereading_provider
from usagenotes.report import render_html


class RereadAnalysisTests(unittest.TestCase):
    def _make_long_claude_chat(self, sid: str, title: str, n_steps: int, step_growth: int, start_ctx: int) -> list[dict]:
        steps = []
        base_ts = 1_800_000_000.0
        for i in range(n_steps):
            ctx = start_ctx + i * step_growth
            cc = start_ctx if i == 0 else step_growth
            cr = max(0, ctx - cc - 100)
            cc_5m = cc if i % 2 == 0 else 0
            cc_1h = 0 if i % 2 == 0 else cc
            steps.append(
                {
                    "ts": base_ts + i * 30.0,
                    "session_id": sid,
                    "is_subagent": False,
                    "title": title,
                    "project": "DemoApp",
                    "model": "claude-opus-99",
                    "input": 100,
                    "cache_read": cr,
                    "cache_create": cc,
                    "output": 500,
                    "cc_5m": cc_5m,
                    "cc_1h": cc_1h,
                }
            )
        return steps

    def test_token_shares_split_5m_and_1h_and_buckets(self) -> None:
        steps = self._make_long_claude_chat("sess-1", "Long refactor", n_steps=16, step_growth=30_000, start_ctx=40_000)
        res = analyze_rereading_provider("claude", steps)
        self.assertTrue(res["available"])
        self.assertTrue(res["has_cache_write_split"])
        keys = {s["key"] for s in res["token_shares"]}
        self.assertIn("cache_write_5m", keys)
        self.assertIn("cache_write_1h", keys)
        self.assertIn("new_input", keys)
        self.assertIn("cache_read", keys)
        self.assertIn("output", keys)
        self.assertAlmostEqual(sum(s["share_pct"] for s in res["token_shares"]), 100.0, delta=0.5)

        buckets = {b["label"]: b for b in res["by_chat_size"]}
        self.assertEqual(set(buckets.keys()), {"under 100k", "100k to 200k", "200k to 400k", "over 400k"})
        self.assertGreater(buckets["over 400k"]["cache_read_tokens"], 0)
        self.assertAlmostEqual(sum(b["share_pct"] for b in res["by_chat_size"]), 100.0, delta=0.5)

        st = res["starting_text"]
        self.assertEqual(st["median_tokens"], 40_100)
        self.assertGreater(st["share_of_rereading_pct"], 0.0)
        self.assertLessEqual(st["share_of_rereading_pct"], 100.0)

    def test_top_ten_chats_and_what_if_ranges(self) -> None:
        all_steps: list[dict] = []
        for idx in range(12):
            all_steps.extend(
                self._make_long_claude_chat(
                    f"s-{idx}",
                    f"Demo chat {idx}",
                    n_steps=4 + idx * 2,
                    step_growth=25_000,
                    start_ctx=30_000,
                )
            )
        res = analyze_rereading_provider("claude", all_steps)
        self.assertEqual(len(res["top_chats"]), 10)
        self.assertEqual(res["top_chats"][0]["title"], "Demo chat 11")
        self.assertGreater(res["top_chats"][0]["max_size"], 400_000)

        wi = {w["label"]: w for w in res["what_if"]}
        self.assertEqual(set(wi.keys()), {"150k", "200k", "300k"})
        for label in ("150k", "200k", "300k"):
            item = wi[label]
            self.assertLessEqual(item["cost_low"], item["cost_high"])
            self.assertLessEqual(item["savings_low_pct"], item["savings_high_pct"])
            self.assertGreaterEqual(item["compactions_high"], 1)
            self.assertGreater(item["summary_cost_high"], 0.0)
            self.assertGreater(item["summary_reread_high"], 0.0)

    def test_subagents_isolated_from_main_starting_text(self) -> None:
        steps = self._make_long_claude_chat("parent-1", "Main chat", n_steps=5, step_growth=20_000, start_ctx=50_000)
        # Tiny subagent starting text should not lower main chat median.
        steps.append(
            {
                "ts": 1_800_000_200.0,
                "session_id": "parent-1",
                "is_subagent": True,
                "title": "Main chat",
                "project": "DemoApp",
                "model": "claude-sonnet-99",
                "input": 500,
                "cache_read": 1_000,
                "cache_create": 500,
                "output": 200,
                "cc_5m": 500,
                "cc_1h": 0,
            }
        )
        res = analyze_rereading_provider("claude", steps)
        self.assertEqual(res["starting_text"]["median_tokens"], 50_100)
        self.assertEqual(res["starting_text"]["scope"], "main chats")
        self.assertEqual(res["chats"], 1)
        self.assertEqual(res["context_windows"], 2)

    def test_parallel_subagents_with_distinct_stream_ids_do_not_interleave(self) -> None:
        base_ts = 1_800_000_000.0
        steps = []
        for i in range(6):
            steps.append(
                {
                    "ts": base_ts + i * 20,
                    "session_id": "parent-x",
                    "stream_id": "sub-a",
                    "is_subagent": True,
                    "title": "Main",
                    "project": "DemoApp",
                    "model": "claude-opus-99",
                    "input": 100,
                    "cache_read": 250_000,
                    "cache_create": 5_000,
                    "output": 200,
                    "cc_5m": 0,
                    "cc_1h": 5_000,
                }
            )
            steps.append(
                {
                    "ts": base_ts + i * 20 + 5,
                    "session_id": "parent-x",
                    "stream_id": "sub-b",
                    "is_subagent": True,
                    "title": "Main",
                    "project": "DemoApp",
                    "model": "claude-opus-99",
                    "input": 100,
                    "cache_read": 40_000,
                    "cache_create": 5_000,
                    "output": 200,
                    "cc_5m": 0,
                    "cc_1h": 5_000,
                }
            )
        res = analyze_rereading_provider("claude", steps)
        self.assertEqual(res["context_windows"], 2)
        wi_150 = {w["label"]: w for w in res["what_if"]}["150k"]
        # sub-a starts above 150k so compaction cannot reduce it below 150k; sub-b is < 150k.
        self.assertEqual(wi_150["compactions_high"], 0)

    def test_mid_chat_slice_starting_near_threshold_never_compacts_every_step(self) -> None:
        base_ts = 1_800_000_000.0
        # Starts at 295k (just below 300k). With 25k summary, new_ctx=320k >= 300k.
        # Must NOT compact on every step in a loop.
        steps = [
            {
                "ts": base_ts + i * 20,
                "session_id": "mid-1",
                "stream_id": "mid-1",
                "is_subagent": False,
                "title": "Mid chat",
                "project": "DemoApp",
                "model": "claude-opus-99",
                "input": 100,
                "cache_read": 295_000 + i * 3_000,
                "cache_create": 3_000,
                "output": 200,
                "cc_5m": 0,
                "cc_1h": 3_000,
            }
            for i in range(25)
        ]
        res = analyze_rereading_provider("claude", steps)
        wi_300 = {w["label"]: w for w in res["what_if"]}["300k"]
        self.assertEqual(wi_300["compactions_high"], 0)
        self.assertEqual(wi_300["compactions_low"], 0)

    def test_codex_without_cache_write_split_renders_in_report(self) -> None:
        steps = [
            {
                "ts": 1_800_000_000.0 + i * 20,
                "session_id": "cx-1",
                "is_subagent": False,
                "title": "Codex demo",
                "project": "Sample",
                "model": "gpt-demo-9",
                "input": 2_000,
                "cache_read": 40_000 + i * 30_000,
                "cache_create": 0,
                "output": 300,
                "cc_5m": 0,
                "cc_1h": 0,
            }
            for i in range(6)
        ]
        rr_cx = analyze_rereading_provider("codex", steps)
        self.assertFalse(rr_cx["has_cache_write"])
        self.assertFalse(rr_cx["has_cache_write_split"])

        snap = {
            "generated_text": "2026-12-25 12:00",
            "lookback_days": 30,
            "now": {"codex": [], "claude": {"active": False}, "gemini": {"available": False}},
            "kind_rules": [],
            "where": {
                "claude_window": {"total": 0, "by_thread": [], "by_kind": []},
                "claude_period": {"by_project": [], "by_model": [], "by_thread": [], "by_kind": []},
                "codex_period": {"by_project": [], "by_model": []},
                "gemini_period": {"by_model": []},
            },
            "rereading": {
                "claude": analyze_rereading_provider("claude", []),
                "codex": rr_cx,
                "antigravity": analyze_rereading_provider("antigravity", []),
            },
            "models_effort": [],
            "outcomes": {"gh_note": "off", "rows": [], "marks_useful": 0, "marks_not_useful": 0},
            "words": {"enough_data": False, "reason": "not enough"},
            "jobs": [],
            "stats": {
                "claude_files_scanned": 0,
                "claude_files_cached": 0,
                "codex_files_scanned": 1,
                "codex_files_cached": 0,
                "gemini_rows_30d": 0,
                "gemini_dups_skipped": 0,
            },
        }
        html_out = render_html(snap)
        self.assertIn("Re-reading &amp; what-if shortening", html_out)
        self.assertIn("150k", html_out)
        self.assertIn("200k", html_out)
        self.assertIn("300k", html_out)
        self.assertIn("approximation", html_out.lower())


if __name__ == "__main__":
    unittest.main()
