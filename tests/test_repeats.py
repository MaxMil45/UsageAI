"""Tests for repeated file-text reads (Claude and Gemini, invented data only)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from usagenotes import repeats
from usagenotes.__main__ import main
from usagenotes.repeats import (
    combine_reads,
    display_path_for,
    load_claude_repeats,
    load_gemini_repeats,
    load_repeats,
    normalize_file_path,
)

NOW = 1_800_000_000.0
MODEL = "claude-demo-5"


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def c_read_call(tid: str, file_path: str | None, ts: float, cwd: str | None = None, **extra):
    inp = dict(extra)
    if file_path is not None:
        inp["file_path"] = file_path
    rec = {
        "type": "assistant",
        "timestamp": iso(ts),
        "message": {
            "id": f"msg-{tid}",
            "model": MODEL,
            "content": [{"type": "tool_use", "id": tid, "name": "Read", "input": inp}],
            "usage": {"input_tokens": 100, "output_tokens": 20},
        },
    }
    if cwd:
        rec["cwd"] = cwd
    return rec


def c_read_result(tid: str, content, ts: float, is_error: bool = False):
    block = {"type": "tool_result", "tool_use_id": tid, "content": content}
    if is_error:
        block["is_error"] = True
    return {
        "type": "user",
        "timestamp": iso(ts),
        "message": {"role": "user", "content": [block]},
    }


def g_plan(ts: float, tool_calls: list[dict], inp: int = 1000, cr: int = 0, out: int = 50):
    return {
        "type": "PLANNER_RESPONSE",
        "created_at": iso(ts),
        "model": "gemini-demo",
        "input_tokens": inp,
        "cache_read_tokens": cr,
        "output_tokens": out,
        "content": "",
        "tool_calls": tool_calls,
    }


def g_gen(content: str, ts: float, media=None, truncated_fields=None):
    rec = {"type": "GENERIC", "created_at": iso(ts), "content": content}
    if media is not None:
        rec["media"] = media
    if truncated_fields is not None:
        rec["truncated_fields"] = truncated_fields
    return rec


class PathNormalizationTests(unittest.TestCase):
    def test_windows_separators_case_and_dotdot_normalize_identically(self):
        a = normalize_file_path(r"C:\Users\alex\AlphaApp\src\Utils\Helper.py")
        b = normalize_file_path("c:/users/alex/alphaapp/src/utils/helper.py")
        c = normalize_file_path(r"C:\Users\alex\AlphaApp\src\other\..\Utils\.\Helper.py")
        self.assertEqual(a, b)
        self.assertEqual(a, c)
        self.assertEqual(a, "c:/users/alex/alphaapp/src/utils/helper.py")

    def test_relative_path_resolved_against_cwd(self):
        a = normalize_file_path(r"src\app.py", cwd=r"C:\Users\alex\AlphaApp")
        b = normalize_file_path(r"C:\Users\alex\AlphaApp\src\app.py")
        self.assertEqual(a, b)

    def test_different_folders_with_same_basename_never_match(self):
        p1 = normalize_file_path(r"C:\Users\alex\AlphaApp\README.md")
        p2 = normalize_file_path(r"C:\Users\alex\BetaApp\README.md")
        p3 = normalize_file_path(r"C:\Users\alex\AlphaApp\docs\README.md")
        self.assertEqual(len({p1, p2, p3}), 3)

        u1 = normalize_file_path("/home/alex/AlphaApp/README.md")
        u2 = normalize_file_path("/home/alex/BetaApp/README.md")
        self.assertNotEqual(u1, u2)

    def test_display_path_strips_username_and_scratch_id_but_keeps_context(self):
        d1 = display_path_for(r"C:\Users\secretperson\AlphaApp\README.md")
        d2 = display_path_for(r"C:\Users\secretperson\BetaApp\README.md")
        d3 = display_path_for(r"C:\Users\secretperson\AlphaApp\docs\README.md")
        self.assertEqual(d1, "AlphaApp/README.md")
        self.assertEqual(d2, "BetaApp/README.md")
        self.assertEqual(d3, "AlphaApp/docs/README.md")
        self.assertNotIn("secretperson", d1.lower())

        d_unix = display_path_for("/home/secretperson/repos/GammaApp/src/index.ts", project="GammaApp")
        self.assertEqual(d_unix, "GammaApp/src/index.ts")
        self.assertNotIn("secretperson", d_unix.lower())

        d_scratch = display_path_for(r"C:\Users\secretperson\.t3\scratch\2026-12-25-demo-task-abcdef12\notes.md")
        self.assertNotIn("secretperson", d_scratch.lower())
        self.assertNotIn("abcdef12", d_scratch.lower())
        self.assertIn("(scratch)", d_scratch)

        d_gitbash = display_path_for("/c/Users/secretperson/AlphaApp/src/app.py")
        self.assertEqual(d_gitbash, "AlphaApp/src/app.py")
        self.assertNotIn("secretperson", d_gitbash.lower())

        d_enc = display_path_for(r"C:\Users\secretperson\.claude\projects\C--Users-secretperson-AlphaApp\chat.jsonl")
        self.assertNotIn("secretperson", d_enc.lower())
        self.assertIn("AlphaApp", d_enc)

    def test_empty_and_invalid_paths_return_none(self):
        for bad in (None, "", "   ", '""', "/", "C:\\"):
            self.assertIsNone(normalize_file_path(bad))


class RepeatClassificationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.claude = self.root / "claude"
        self.gemini = self.root / "gemini"
        self.t3 = self.root / "t3"
        self.data = self.root / "data"
        self.claude.mkdir()
        self.data.mkdir()

    def write_claude(self, rel_path: str, *lines):
        p = self.claude / rel_path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(x if isinstance(x, str) else json.dumps(x) for x in lines), encoding="utf-8")
        os.utime(p, (NOW, NOW))
        return p

    def write_gemini(self, cid: str, *lines, in_t3: bool = False, name: str = "transcript_full.jsonl"):
        if in_t3:
            logs = self.t3 / "providers" / "antigravity" / "acct1" / "antigravity-acp" / "brain" / cid / ".system_generated" / "logs"
        else:
            logs = self.gemini / "brain" / cid / ".system_generated" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        p = logs / name
        p.write_text("\n".join(x if isinstance(x, str) else json.dumps(x) for x in lines), encoding="utf-8")
        os.utime(p, (NOW, NOW))
        return p

    def test_same_filename_in_different_folders_never_collides(self):
        same_text = "1\t# Project Overview\n2\tStandard template text." * 20
        # Claude: two different README.md files with IDENTICAL text
        self.write_claude(
            "proj-a/sess1.jsonl",
            c_read_call("t1", r"C:\Users\demo\AlphaApp\README.md", NOW - 300, cwd=r"C:\Users\demo\AlphaApp"),
            c_read_result("t1", same_text, NOW - 299),
            c_read_call("t2", r"C:\Users\demo\BetaApp\README.md", NOW - 200),
            c_read_result("t2", same_text, NOW - 199),
            c_read_call("t3", r"C:\Users\demo\AlphaApp\docs\README.md", NOW - 100),
            c_read_result("t3", same_text, NOW - 99),
        )
        got = load_claude_repeats(self.claude, self.data, NOW)
        self.assertTrue(got["available"])
        self.assertEqual(got["total_reads"], 3)
        self.assertEqual(got["unique_files"], 3)
        self.assertEqual(got["buckets"]["first_time"]["reads"], 3)
        self.assertEqual(got["same_text_reads"], 0)
        self.assertEqual(got["same_text_pct"], 0.0)
        self.assertEqual(got["top_files"], [])

        # Gemini: two different README.md files with IDENTICAL text across two chats
        self.write_gemini(
            "g-chat-1",
            g_plan(NOW - 300, [{"name": "read_file", "args": {"Path": r"C:\Users\demo\AlphaApp\README.md"}}]),
            g_gen(f"Created At: 2026-12-01T10:00:00Z\nCompleted At: 2026-12-01T10:00:01Z\nShowing lines 1-2 of 2\n{same_text}", NOW - 299),
        )
        self.write_gemini(
            "g-chat-2",
            g_plan(NOW - 200, [{"name": "read_file", "args": {"Path": r"C:\Users\demo\BetaApp\README.md"}}]),
            g_gen(f"Created At: 2026-12-01T10:05:00Z\nCompleted At: 2026-12-01T10:05:01Z\nShowing lines 1-2 of 2\n{same_text}", NOW - 199),
        )
        g_got = load_gemini_repeats(self.gemini, self.t3, self.data, NOW)
        self.assertEqual(g_got["total_reads"], 2)
        self.assertEqual(g_got["unique_files"], 2)
        self.assertEqual(g_got["same_text_reads"], 0)
        self.assertEqual(g_got["top_files"], [])

    def test_gemini_relative_paths_only_match_within_a_project(self):
        text = "Showing lines 1-2 of 2\n" + "Standard template text." * 20
        for i, cid in enumerate(("alpha-1", "beta-1", "alpha-2", "lost-1", "lost-2")):
            self.write_gemini(
                cid,
                g_plan(NOW - 500 + i * 10, [{"name": "read_file", "args": {"Path": "README.md"}}]),
                g_gen(text, NOW - 499 + i * 10),
            )
        titles = {"alpha-1": "AlphaApp: a", "alpha-2": "AlphaApp: b", "beta-1": "BetaApp: c"}
        t3_meta = {
            "available": True,
            "project_names": ["AlphaApp", "BetaApp"],
            "projects": [],
            "by_native_id": {c: {"title": t, "project": None, "child_count": 0} for c, t in titles.items()},
        }
        got = load_gemini_repeats(self.gemini, self.t3, self.data, NOW, t3_meta=t3_meta)
        self.assertEqual(got["total_reads"], 5)
        self.assertEqual(got["unique_files"], 4)
        self.assertEqual(got["buckets"]["first_time"]["reads"], 4)
        self.assertEqual(got["buckets"]["earlier_chat"]["reads"], 1)

    def test_claude_chronological_four_buckets_and_subagent_and_projects(self):
        v1 = "A" * 400
        v2 = "B" * 800
        # Chat 1 (AlphaApp) at t = NOW - 600: reads app.py (v1), reads again in same chat (v1, with system-reminder & different path casing), reads v2 (changed/other range)
        self.write_claude(
            "C--Users-demo-AlphaApp/sess-1.jsonl",
            c_read_call("r1", r"C:\Users\demo\AlphaApp\src\app.py", NOW - 600, cwd=r"C:\Users\demo\AlphaApp"),
            c_read_result("r1", v1, NOW - 599),
            # Duplicate tool_result for r1 must be ignored
            c_read_result("r1", v1, NOW - 598),
            # Same chat, same path (different slashes/case), same text + injected system reminder
            c_read_call("r2", "c:/users/demo/alphaapp/src/app.py", NOW - 550),
            c_read_result("r2", v1 + "\n<system-reminder>ignore me</system-reminder>", NOW - 549),
            # Same chat, same path, different text (different line range or edited file)
            c_read_call("r3", r"src\app.py", NOW - 500, offset=50, limit=50),
            c_read_result("r3", v2, NOW - 499),
        )
        # Subagent of sess-1 at t = NOW - 400: separate context window reading v1 again -> earlier_chat, attributed to AlphaApp
        self.write_claude(
            "C--Users-demo-AlphaApp/sess-1/subagents/agent-1.jsonl",
            c_read_call("sr1", r"C:\Users\demo\AlphaApp\src\app.py", NOW - 400),
            c_read_result("sr1", v1, NOW - 399),
        )
        # Chat 2 (BetaApp) at t = NOW - 300: reads BetaApp/core.py first time, then Chat 3 (BetaApp) reads it again
        beta_text = "C" * 1000
        self.write_claude(
            "C--Users-demo-BetaApp/sess-2.jsonl",
            c_read_call("b1", r"C:\Users\demo\BetaApp\core.py", NOW - 300, cwd=r"C:\Users\demo\BetaApp"),
            c_read_result("b1", beta_text, NOW - 299),
        )
        self.write_claude(
            "C--Users-demo-BetaApp/sess-3.jsonl",
            c_read_call("b2", r"C:\Users\demo\BetaApp\core.py", NOW - 200, cwd=r"C:\Users\demo\BetaApp"),
            c_read_result("b2", beta_text, NOW - 199),
        )

        got = load_claude_repeats(
            self.claude,
            self.data,
            NOW,
            session_projects={"sess-1": "AlphaApp", "sess-2": "BetaApp", "sess-3": "BetaApp"},
        )
        self.assertEqual(got["total_reads"], 6)
        self.assertEqual(got["chats"], 4)  # sess-1, agent-1, sess-2, sess-3
        self.assertEqual(got["unique_files"], 2)
        b = got["buckets"]
        self.assertEqual(b["first_time"]["reads"], 2)
        self.assertEqual(b["first_time"]["chars"], 400 + 1000)
        self.assertEqual(b["same_chat"]["reads"], 1)
        self.assertEqual(b["same_chat"]["chars"], 400)
        self.assertEqual(b["earlier_chat"]["reads"], 2)
        self.assertEqual(b["earlier_chat"]["chars"], 400 + 1000)
        self.assertEqual(b["different_part"]["reads"], 1)
        self.assertEqual(b["different_part"]["chars"], 800)

        self.assertEqual(got["same_text_reads"], 3)
        self.assertEqual(got["same_text_chars"], 1800)
        self.assertEqual(got["same_text_tokens"], 450)
        self.assertAlmostEqual(got["same_text_pct"], 45.0, places=1)

        by_proj = {p["project"]: p for p in got["by_project"]}
        self.assertEqual(set(by_proj.keys()), {"AlphaApp", "BetaApp"})
        self.assertEqual(by_proj["AlphaApp"]["same_chat_reads"], 1)
        self.assertEqual(by_proj["AlphaApp"]["earlier_chat_reads"], 1)
        self.assertEqual(by_proj["AlphaApp"]["different_part_reads"], 1)
        self.assertEqual(by_proj["BetaApp"]["same_chat_reads"], 0)
        self.assertEqual(by_proj["BetaApp"]["earlier_chat_reads"], 1)
        self.assertEqual(by_proj["BetaApp"]["same_text_pct"], 50.0)

        # Top files: BetaApp/core.py (1000 repeated chars) ahead of AlphaApp/src/app.py (800 repeated chars)
        self.assertEqual([f["display_path"] for f in got["top_files"]], ["BetaApp/core.py", "AlphaApp/src/app.py"])
        self.assertEqual(got["top_files"][1]["same_chat_reads"], 1)
        self.assertEqual(got["top_files"][1]["earlier_chat_reads"], 1)

    def test_gemini_strips_created_at_headers_and_separates_ranges(self):
        part1 = "Showing lines 1-50 of 100\n" + ("x" * 600)
        part2 = "Showing lines 51-100 of 100\n" + ("y" * 600)
        # Chat 1 reads part1, then reads part1 again (different Created At timestamps!), then reads part2
        self.write_gemini(
            "gem-1",
            g_plan(NOW - 500, [
                {"name": "read_file", "args": {"Path": r"C:\Users\demo\GammaApp\main.py", "StartLine": 1, "EndLine": 50}},
                {"name": "read_file", "args": {"Path": "c:/users/demo/gammaapp/main.py", "StartLine": 1, "EndLine": 50}},
                {"name": "read_file", "args": {"Path": r"C:\Users\demo\GammaApp\main.py", "StartLine": 51, "EndLine": 100}},
            ]),
            g_gen("Created At: 2026-12-01T10:00:00Z\nCompleted At: 2026-12-01T10:00:01Z\n" + part1, NOW - 499),
            # Double Created At/Completed At headers as seen in real logs
            g_gen(
                "Created At: 2026-12-01T10:01:00Z\nCompleted At: 2026-12-01T10:01:01Z\n"
                "Created At: 2026-12-01T10:01:01Z\nCompleted At: 2026-12-01T10:01:02Z\n" + part1,
                NOW - 498,
            ),
            g_gen("Created At: 2026-12-01T10:02:00Z\nCompleted At: 2026-12-01T10:02:01Z\n" + part2, NOW - 497),
            in_t3=True,
        )
        # Chat 2 reads part1 later -> earlier_chat (worktree folder name GammaApp-fix maps to canonical GammaApp!)
        self.write_gemini(
            "gem-2",
            g_plan(NOW - 300, [
                {"name": "read_file", "args": {"Path": r"C:\Users\demo\GammaApp\main.py", "StartLine": 1, "EndLine": 50}},
            ]),
            g_gen("Created At: 2026-12-01T11:00:00Z\nCompleted At: 2026-12-01T11:00:01Z\n" + part1, NOW - 299),
        )
        t3_meta = {
            "available": True,
            "project_names": ["GammaApp"],
            "projects": [],
            "by_native_id": {
                "gem-2": {"title": "GammaApp: fix parser", "project": None, "child_count": 0},
            },
        }
        got = load_gemini_repeats(self.gemini, self.t3, self.data, NOW, t3_meta=t3_meta)
        self.assertTrue(got["available"])
        self.assertEqual(got["total_reads"], 4)
        self.assertEqual(got["buckets"]["first_time"]["reads"], 1)
        self.assertEqual(got["buckets"]["same_chat"]["reads"], 1)
        self.assertEqual(got["buckets"]["earlier_chat"]["reads"], 1)
        self.assertEqual(got["buckets"]["different_part"]["reads"], 1)
        self.assertEqual([p["project"] for p in got["by_project"]], ["GammaApp"])
        self.assertEqual(got["top_files"][0]["display_path"], "GammaApp/main.py")

    def test_skips_errors_binary_truncated_corrupt_and_missing_paths(self):
        # Claude edge cases
        self.write_claude(
            "proj/corrupt.jsonl",
            "{not valid json",
            "[]",
            "null",
            c_read_call("no-path", None, NOW - 200),
            c_read_result("no-path", "ignored", NOW - 199),
            c_read_call("err-flag", r"C:\Users\demo\AlphaApp\missing.py", NOW - 190),
            c_read_result("err-flag", "File does not exist", NOW - 189, is_error=True),
            c_read_call("err-tag", r"C:\Users\demo\AlphaApp\missing2.py", NOW - 180),
            c_read_result("err-tag", "<tool_use_error>File does not exist.</tool_use_error>", NOW - 179),
            c_read_call("img", r"C:\Users\demo\AlphaApp\pic.png", NOW - 170),
            c_read_result("img", [{"type": "image", "source": {}}], NOW - 169),
            c_read_call("doc", r"C:\Users\demo\AlphaApp\spec.pdf", NOW - 160),
            c_read_result("doc", [{"type": "document", "source": {}}, {"type": "text", "text": "meta"}], NOW - 159),
            c_read_call("empty", r"C:\Users\demo\AlphaApp\empty.py", NOW - 150),
            c_read_result("empty", "<system-reminder>empty file</system-reminder>", NOW - 149),
            c_read_call("bad-ts", r"C:\Users\demo\AlphaApp\ok.py", NOW - 140),
            {"type": "user", "timestamp": "not-a-time", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "bad-ts", "content": "valid text falls back to call_ts"}
            ]}},
        )
        c_got = load_claude_repeats(self.claude, self.data, NOW)
        self.assertEqual(c_got["total_reads"], 1)
        self.assertEqual(c_got["skipped"]["errors"], 2)
        self.assertEqual(c_got["skipped"]["binary"], 2)

        # Gemini edge cases
        self.write_gemini(
            "edge-gem",
            "{broken",
            "[]",
            g_plan(NOW - 200, [
                {"name": "read_file", "args": {}},  # missing Path
                {"name": "read_file", "args": {"Path": r"C:\Users\demo\AlphaApp\shot.png"}},
                {"name": "read_file", "args": {"Path": r"C:\Users\demo\AlphaApp\shot2.png"}},
                {"name": "read_file", "args": {"Path": r"C:\Users\demo\AlphaApp\nope.py"}},
                {"name": "read_file", "args": {"Path": r"C:\Users\demo\AlphaApp\cut.py"}},
                {"name": "run_command", "args": {"CommandLine": "pytest"}},
                {"name": "read_file", "args": {"Path": r"C:\Users\demo\AlphaApp\good.py"}},
            ]),
            g_gen("Created At: 2026-12-01T10:00:00Z\nsome text", NOW - 199),
            g_gen("Created At: 2026-12-01T10:00:00Z\nShowing binary file of type image/png", NOW - 198, media=[{"mime_type": "image/png"}]),
            g_gen("Created At: 2026-12-01T10:00:00Z\nShowing binary file of type image/jpeg", NOW - 197),
            g_gen("Created At: 2026-12-01T10:00:00Z\nEncountered error in step execution: file does not exist", NOW - 196),
            g_gen("Created At: 2026-12-01T10:00:00Z\npartial", NOW - 195, truncated_fields=["content"]),
            g_gen("Created At: 2026-12-01T10:00:00Z\nok", NOW - 194),
            g_gen("Created At: 2026-12-01T10:00:00Z\nShowing lines 1-2 of 2\nhello world", NOW - 193),
        )
        g_got = load_gemini_repeats(self.gemini, self.t3, self.data, NOW)
        self.assertEqual(g_got["total_reads"], 1)
        self.assertEqual(g_got["skipped"]["binary"], 2)
        self.assertEqual(g_got["skipped"]["errors"], 1)
        self.assertEqual(g_got["skipped"]["truncated"], 1)

    def test_empty_and_missing_dirs(self):
        got = load_repeats(
            claude_dir=self.root / "missing-claude",
            gemini_dir=self.root / "missing-gemini",
            t3_dir=self.root / "missing-t3",
            data_dir=self.data,
            now=NOW,
        )
        self.assertFalse(got["claude"]["available"])
        self.assertFalse(got["gemini"]["available"])
        self.assertEqual(repeats.repeat_summary_lines(got), [])

    def test_cache_reuse_invalidation_and_no_raw_text_saved(self):
        secret_body = "SUPER_PRIVATE_FILE_CONTENT_XYZ_987654321"
        p = self.write_claude(
            "proj/c1.jsonl",
            c_read_call("t1", r"C:\Users\privateuser\AlphaApp\secret.py", NOW - 100),
            c_read_result("t1", secret_body, NOW - 99),
        )
        first = load_claude_repeats(self.claude, self.data, NOW)
        self.assertEqual(first["total_reads"], 1)

        # Cache file must not store raw file text or username
        cache_path = self.data / "claude_repeats_cache.json"
        raw_cache = cache_path.read_text(encoding="utf-8")
        self.assertNotIn(secret_body, raw_cache)
        self.assertNotIn("privateuser", raw_cache.lower())

        # Warm load reuses cache without calling summarize_claude_reads
        real_fn = repeats.summarize_claude_reads
        repeats.summarize_claude_reads = None
        try:
            self.assertEqual(load_claude_repeats(self.claude, self.data, NOW), first)
        finally:
            repeats.summarize_claude_reads = real_fn

        # Modifying the log file invalidates its cache entry
        self.write_claude(
            "proj/c1.jsonl",
            c_read_call("t1", r"C:\Users\privateuser\AlphaApp\secret.py", NOW - 100),
            c_read_result("t1", secret_body, NOW - 99),
            c_read_call("t2", r"C:\Users\privateuser\AlphaApp\secret.py", NOW - 50),
            c_read_result("t2", secret_body, NOW - 49),
        )
        os.utime(p, (NOW + 10, NOW + 10))
        second = load_claude_repeats(self.claude, self.data, NOW + 10)
        self.assertEqual(second["total_reads"], 2)
        self.assertEqual(second["same_text_reads"], 1)

        # Rules version bump rebuilds cache cleanly even if old entry is malformed
        old = json.loads(cache_path.read_text(encoding="utf-8"))
        old["rules"] = -1
        old["files"] = {k: {"broken": 1} for k in old["files"]}
        cache_path.write_text(json.dumps(old), encoding="utf-8")
        self.assertEqual(load_claude_repeats(self.claude, self.data, NOW + 10), second)

    def test_very_many_reads(self):
        lines = []
        for i in range(400):
            body = f"line content for file {i % 20}" * 10
            fp = rf"C:\Users\demo\BigProj\mod_{i % 20}.py"
            lines.append(c_read_call(f"t{i}", fp, NOW - 5000 + i * 5))
            lines.append(c_read_result(f"t{i}", body, NOW - 4999 + i * 5))
        self.write_claude("proj/many.jsonl", *lines)
        got = load_claude_repeats(self.claude, self.data, NOW)
        self.assertEqual(got["total_reads"], 400)
        self.assertEqual(got["unique_files"], 20)
        self.assertEqual(got["buckets"]["first_time"]["reads"], 20)
        self.assertEqual(got["buckets"]["same_chat"]["reads"], 380)
        self.assertEqual(len(got["top_files"]), repeats.TOP_FILES_LIMIT)

    def test_html_escaping_and_existing_data_preserved(self):
        # Pre-seed existing saved data files to verify backward compatibility and zero data loss
        readings_line = json.dumps({"provider": "claude", "at": NOW - 600, "source": "manual", "session_left": 55.0}) + "\n"
        (self.data / "readings.jsonl").write_text(readings_line, encoding="utf-8")
        marks_data = {"claude-12345678-20261201": {"verdict": "useful", "note": "kept safe", "marked_at": "2026-12-01 10:00"}}
        (self.data / "marks.json").write_text(json.dumps(marks_data), encoding="utf-8")
        notes_data = {"codex": {"note": "use carefully", "stop_at": 60.0}}
        (self.data / "provider_notes.json").write_text(json.dumps(notes_data), encoding="utf-8")
        # Legacy cache.json schema
        (self.data / "cache.json").write_text(json.dumps({"schema": 1, "files": {"old": {}}}), encoding="utf-8")

        evil_path = r'C:\Users\demo\<script>alert("p")</script>\bad&file.py'
        body = "same content repeated twice " * 20
        self.write_claude(
            "proj/evil.jsonl",
            c_read_call("e1", evil_path, NOW - 300),
            c_read_result("e1", body, NOW - 299),
            c_read_call("e2", evil_path, NOW - 200),
            c_read_result("e2", body, NOW - 199),
        )
        self.write_gemini(
            "gem-xss",
            g_plan(NOW - 300, [{"name": "read_file", "args": {"Path": evil_path}}]),
            g_gen("Created At: 2026-12-01T10:00:00Z\n" + body, NOW - 299),
            g_plan(NOW - 200, [{"name": "read_file", "args": {"Path": evil_path}}]),
            g_gen("Created At: 2026-12-01T10:02:00Z\n" + body, NOW - 199),
        )

        out = io.StringIO()
        args = [
            "--no-gh", "--no-notes",
            "--data-dir", str(self.data),
            "--claude-dir", str(self.claude),
            "--codex-dir", str(self.root / "missing-codex"),
            "--t3-dir", str(self.t3),
            "--gemini-dir", str(self.gemini),
            "--now", str(NOW),
        ]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(args), 0)

        cli_text = out.getvalue()
        self.assertIn("Same file text read again (Claude", cli_text)
        self.assertIn("Same file text read again (Gemini", cli_text)

        report_html = (self.data / "report.html").read_text(encoding="utf-8")
        self.assertIn("id='repeats'", report_html)
        self.assertIn("Same file text read again", report_html)
        self.assertIn("upper bound", report_html)
        self.assertNotIn('<script>alert("p")</script>', report_html)
        self.assertIn("&lt;script&gt;alert(&quot;p&quot;)&lt;/script&gt;", report_html)

        # Existing saved files remain intact
        self.assertIn("55.0", (self.data / "readings.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(json.loads((self.data / "marks.json").read_text(encoding="utf-8")), marks_data)
        self.assertEqual(json.loads((self.data / "provider_notes.json").read_text(encoding="utf-8")), notes_data)

    def test_repeats_subcommand_text_json_and_validation(self):
        body = "repeated text block " * 25
        self.write_claude(
            "proj/s1.jsonl",
            c_read_call("t1", r"C:\Users\demo\AlphaApp\app.py", NOW - 300, cwd=r"C:\Users\demo\AlphaApp"),
            c_read_result("t1", body, NOW - 299),
            c_read_call("t2", r"C:\Users\demo\AlphaApp\app.py", NOW - 200),
            c_read_result("t2", body, NOW - 199),
        )
        base_args = [
            "repeats",
            "--data-dir", str(self.data),
            "--claude-dir", str(self.claude),
            "--t3-dir", str(self.t3),
            "--gemini-dir", str(self.gemini),
            "--now", str(NOW),
        ]
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(base_args), 0)
        text = out.getvalue()
        self.assertIn("Same file text read again", text)
        self.assertIn("AlphaApp/app.py", text)
        self.assertIn("upper bound", text)

        out_json = io.StringIO()
        with contextlib.redirect_stdout(out_json), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main([*base_args, "--json"]), 0)
        parsed = json.loads(out_json.getvalue())
        self.assertTrue(parsed["claude"]["available"])
        self.assertFalse(parsed["gemini"]["available"])
        self.assertEqual(parsed["claude"]["same_text_reads"], 1)

        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                main([*base_args, "--days", "0"])

    def test_disambiguates_distinct_full_paths_with_same_short_label(self):
        body = "same file text " * 20
        e1 = {
            "provider": "claude",
            "chat_id": "c1",
            "session_id": "c1",
            "cwd_project": None,
            "folder_counts": {},
            "repo_candidates": {"AlphaApp": 2},
            "reads": [
                [NOW - 400, "hash_drive_c", "content_1", "AlphaApp/README.md", len(body)],
                [NOW - 300, "hash_drive_c", "content_1", "AlphaApp/README.md", len(body)],
                [NOW - 200, "hash_drive_d", "content_1", "AlphaApp/README.md", len(body)],
                [NOW - 100, "hash_drive_d", "content_1", "AlphaApp/README.md", len(body)],
            ],
            "skipped": {"truncated": 0, "errors": 0, "binary": 0},
        }
        got = combine_reads([e1], provider="claude", now=NOW)
        self.assertEqual(got["unique_files"], 2)
        self.assertEqual(len(got["top_files"]), 2)
        self.assertEqual(got["top_files"][0]["display_path"], "AlphaApp/README.md (#1)")
        self.assertEqual(got["top_files"][1]["display_path"], "AlphaApp/README.md (#2)")


if __name__ == "__main__":
    unittest.main()
