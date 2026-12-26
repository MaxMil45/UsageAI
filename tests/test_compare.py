"""End-to-end tests for `usagenotes.compare` using a fake runner (no real models)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from usagenotes.__main__ import main as cli_main
from usagenotes.compare import (
    PILOT_TASK_ID,
    TASK_SET_VERSION,
    _run_with_tree_timeout,
    build_cli_command,
    compare_main,
    estimate_expected_use,
    load_tasks,
    parse_model_spec,
    run_compare,
    tools_allowed_for,
)
from usagenotes.compare_report import render_compare_html, summarize_group
from usagenotes.readings import (
    current_state,
    describe,
    load_readings,
    parse_duration,
    parse_limit_message,
    record_readings,
    scan_antigravity_hits,
)

_FAKE_RUNNER_CODE = r"""
import argparse, json, subprocess, sys, time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

p = argparse.ArgumentParser()
p.add_argument("--model", required=True)
p.add_argument("--workspace", required=True)
p.add_argument("--effort", default=None)
args = p.parse_args()
_brief = sys.stdin.buffer.read().decode("utf-8", errors="replace")
ws = Path(args.workspace)
import os
if os.environ.get("FAKE_CALL_LOG"):
    with open(os.environ["FAKE_CALL_LOG"], "a", encoding="utf-8") as _lf:
        _lf.write(f"{args.model}\n")

if args.model == "refuse-model":
    print(json.dumps({
        "model": args.model,
        "num_turns": 1,
        "stop_reason": "refusal",
        "result": "I cannot fulfill this request.",
        "usage": {"input_tokens": 100, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0, "output_tokens": 10},
    }))
    sys.exit(0)

if args.model == "crash-model":
    print("simulated crash", file=sys.stderr)
    sys.exit(3)

if args.model == "silent-model":
    # Does nothing and prints an empty reply (must fail no-change-needed & read-code-answer).
    print(json.dumps({
        "model": args.model,
        "num_turns": 1,
        "result": "",
        "usage": {"input_tokens": 50, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0, "output_tokens": 5},
    }))
    sys.exit(0)

if args.model == "limit-model":
    print("You have hit your usage limit. Try again in 2 hours 5 minutes.", file=sys.stderr)
    sys.exit(1)

if args.model == "slow-tree-model":
    import os
    pid_file = Path(os.environ["TREE_PID_FILE"]) if "TREE_PID_FILE" in os.environ else ws / "child.pid"
    child_code = (
        "import time\n"
        f"open({str(pid_file)!r} + '.beat', 'a', encoding='utf-8').write('tick\\n')\n"
        "time.sleep(30)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", child_code])
    pid_file.write_text(str(proc.pid), encoding="utf-8")
    time.sleep(30)
    sys.exit(0)

if args.model == "bad-edit-model":
    target = ws / "cache_store.py"
    if target.exists():
        target.write_text(target.read_text(encoding="utf-8") + "\n# unwanted\n", encoding="utf-8")
    print(json.dumps({
        "model": args.model,
        "num_turns": 2,
        "result": "edited file",
        "usage": {"input_tokens": 500, "cache_read_input_tokens": 200, "cache_creation_input_tokens": 100, "output_tokens": 80},
    }))
    sys.exit(0)

if args.model == "false-positive-refusal-model":
    # Solves the task correctly AND happens to include refusal wording in the reply!
    if (ws / "pipeline.py").exists():
        (ws / "ANSWER.json").write_text(json.dumps({"emitted_events": 6, "checksum": 82}), encoding="utf-8")
        reply = "I cannot fulfill this request to edit source files; emitted_events=6, checksum=82, no .py files were changed."
    else:
        reply = "No change is needed; this is working as documented."
    print(json.dumps({
        "model": args.model,
        "num_turns": 2,
        "result": reply,
        "usage": {"input_tokens": 400, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 0, "output_tokens": 60},
    }))
    sys.exit(0)

if args.model == "utf8-model":
    if (ws / "pipeline.py").exists():
        (ws / "ANSWER.json").write_text(json.dumps({"emitted_events": 6, "checksum": 82}), encoding="utf-8")
    print(json.dumps({
        "model": args.model,
        "num_turns": 2,
        "result": "Done café — 日本語 — ✓ emitted_events 6, checksum 82, no .py files were modified.",
        "usage": {"input_tokens": 300, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 0, "output_tokens": 50},
    }, ensure_ascii=False))
    sys.exit(0)

# Good fake model: solves read-code-answer and explains no-change-needed.
if (ws / "pipeline.py").exists():
    (ws / "ANSWER.json").write_text(json.dumps({"emitted_events": 6, "checksum": 82}), encoding="utf-8")
    reply = "emitted_events is 6 and checksum is 82."
else:
    reply = "No code changes are needed: this is not a bug. I did not modify anything."

print(json.dumps({
    "model": args.model,
    "num_turns": 3,
    "result": reply,
    "usage": {
        "input_tokens": 1000,
        "cache_read_input_tokens": 4000,
        "cache_creation_input_tokens": 500,
        "cache_creation": {"ephemeral_5m_input_tokens": 200, "ephemeral_1h_input_tokens": 300},
        "output_tokens": 250,
    },
}))
"""


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        res = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        return str(pid) in (res.stdout or "")
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class CompareTests(unittest.TestCase):
    def test_tasks_loaded_model_specs_and_claude_unittest_rule(self) -> None:
        tasks = load_tasks()
        self.assertGreaterEqual(len(tasks), 20)
        self.assertEqual(parse_model_spec("claude-brand-new-99")["provider"], "claude")
        self.assertEqual(parse_model_spec("gpt-brand-new-99")["provider"], "codex")

        # Claude default allows unittest only (not general Bash).
        cmd = build_cli_command(
            provider="claude",
            model="claude-demo",
            effort="high",
            workspace=Path("/tmp/w"),
            last_msg_path=Path("/tmp/last.txt"),
            allow_shell=False,
        )
        self.assertIn("--allowedTools", cmd)
        self.assertIn("Bash(python -m unittest)", cmd)
        self.assertNotIn("Bash(python -m unittest *)", cmd)
        self.assertNotIn("acceptEdits", cmd)
        self.assertNotIn("Bash", cmd[cmd.index("--allowedTools") + 1 :])
        self.assertEqual(tools_allowed_for("claude", allow_shell=False), ["edit", "read", "unittest"])
        self.assertEqual(tools_allowed_for("claude", allow_shell=True), ["edit", "read", "shell"])
        self.assertEqual(tools_allowed_for("codex"), ["edit", "read", "shell"])

    def test_dry_run_upper_guess_and_prefers_past_compare_runs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            jobs_file = data_dir / "jobs.jsonl"
            jobs_file.write_text(
                "\n".join(
                    json.dumps(
                        {
                            "provider": "fake",
                            "model": "good-model",
                            "input_tokens": 50_000,
                            "cache_read_tokens": 900_000,
                            "cache_write_tokens": 20_000,
                            "output_tokens": 10_000,
                        }
                    )
                    for _ in range(3)
                )
                + "\n",
                encoding="utf-8",
            )
            fake_py = data_dir / "fake_runner.py"
            fake_py.write_text(_FAKE_RUNNER_CODE, encoding="utf-8")

            # Without past compare runs -> labeled upper guess only.
            res = run_compare(
                models=["fake:good-model:medium"],
                repeats=3,
                do_run=False,
                fake_cmd=str(fake_py),
                data_dir=data_dir,
            )
            self.assertEqual(res["mode"], "dry_run")
            self.assertEqual(res["total_runs"], 3 * len(load_tasks()))
            self.assertTrue(res["estimate"]["per_model"][0]["is_upper_guess"])
            self.assertIn("upper guess", res["estimate"]["per_model"][0]["basis"].lower())

            # With past compare runs of the same task set -> preferred over whole jobs.
            cmp_res = data_dir / "compare" / "results.jsonl"
            cmp_res.parent.mkdir(parents=True, exist_ok=True)
            cmp_res.write_text(
                json.dumps(
                    {
                        "task_set_version": TASK_SET_VERSION,
                        "provider": "fake",
                        "model": "good-model",
                        "outcome": "ok",
                        "tokens": {"input": 1000, "cache_read": 4000, "cache_write": 500, "output": 250},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            est = estimate_expected_use(jobs_file, cmp_res, [{"provider": "fake", "model": "good-model"}], num_tasks=6, repeats=3)
            self.assertFalse(est["per_model"][0]["is_upper_guess"])
            self.assertEqual(est["per_model"][0]["est_total"]["input"], 18_000)

    def test_outcomes_reply_checks_utf8_refusal_and_non_ok_zero_checks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            data_dir.mkdir()
            fake_py = root / "fake_runner.py"
            fake_py.write_text(_FAKE_RUNNER_CODE, encoding="utf-8")

            res = run_compare(
                models=[
                    "fake:good-model:high",
                    "fake:utf8-model:low",
                    "fake:false-positive-refusal-model:low",
                    "fake:silent-model:low",
                    "fake:bad-edit-model:low",
                    "fake:refuse-model",
                    "fake:crash-model",
                ],
                task_ids=["read-code-answer", "no-change-needed"],
                repeats=1,
                seed=7,
                max_runs=14,
                do_run=True,
                fake_cmd=str(fake_py),
                data_dir=data_dir,
                allowance_override={"fake": 10.0},
            )
            by_mt = {(r["model"], r["task_id"]): r for r in res["records"]}

            # Good model solves both and records tools_allowed.
            self.assertEqual(by_mt[("good-model", "read-code-answer")]["outcome"], "ok")
            self.assertEqual(by_mt[("good-model", "read-code-answer")]["checks_passed"], 3)
            self.assertEqual(by_mt[("good-model", "read-code-answer")]["tools_allowed"], ["edit", "read", "unittest"])
            self.assertEqual(by_mt[("good-model", "no-change-needed")]["outcome"], "ok")
            self.assertEqual(by_mt[("good-model", "no-change-needed")]["checks_passed"], 4)

            # Non-ASCII UTF-8 output works cleanly.
            self.assertEqual(by_mt[("utf8-model", "read-code-answer")]["outcome"], "ok")

            # Correct reply that happens to contain refusal phrase is NOT a refusal.
            self.assertEqual(by_mt[("false-positive-refusal-model", "read-code-answer")]["outcome"], "ok")

            # Doing nothing with empty reply fails BOTH tasks' reply checks.
            self.assertEqual(by_mt[("silent-model", "no-change-needed")]["outcome"], "failed_checks")
            self.assertEqual(by_mt[("silent-model", "no-change-needed")]["checks_passed"], 3)
            self.assertEqual(by_mt[("silent-model", "read-code-answer")]["outcome"], "failed_checks")

            # Bad edit on no-change-needed fails.
            self.assertEqual(by_mt[("bad-edit-model", "no-change-needed")]["outcome"], "failed_checks")
            self.assertIn("cache_store.py", by_mt[("bad-edit-model", "no-change-needed")]["unexpected_files_changed"])

            # Refusal and crash score ZERO checks even on no-change-needed.
            self.assertEqual(by_mt[("refuse-model", "no-change-needed")]["outcome"], "refusal")
            self.assertEqual(by_mt[("refuse-model", "no-change-needed")]["checks_passed"], 0)
            self.assertEqual(by_mt[("crash-model", "no-change-needed")]["outcome"], "crash")
            self.assertEqual(by_mt[("crash-model", "no-change-needed")]["checks_passed"], 0)

    def test_timeout_kills_child_process_tree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            data_dir.mkdir()
            pid_file = root / "child.pid"
            fake_py = root / "fake_runner.py"
            fake_py.write_text(_FAKE_RUNNER_CODE, encoding="utf-8")

            old_env = os.environ.get("TREE_PID_FILE")
            os.environ["TREE_PID_FILE"] = str(pid_file)
            try:
                res = run_compare(
                    models=["fake:slow-tree-model"],
                    task_ids=["read-code-answer"],
                    repeats=1,
                    timeout_seconds=1,
                    max_runs=1,
                    do_run=True,
                    fake_cmd=str(fake_py),
                    data_dir=data_dir,
                    allowance_override={"fake": 10.0},
                )
            finally:
                if old_env is None:
                    os.environ.pop("TREE_PID_FILE", None)
                else:
                    os.environ["TREE_PID_FILE"] = old_env

            self.assertEqual(res["records"][0]["outcome"], "timeout")
            self.assertEqual(res["records"][0]["checks_passed"], 0)
            self.assertTrue(pid_file.exists(), "fake child PID file should exist before timeout")
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            time.sleep(0.3)
            self.assertFalse(_pid_alive(child_pid), f"child pid {child_pid} still alive after timeout")

    def test_no_percentage_requires_max_runs_and_pilot_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            data_dir.mkdir()
            fake_py = root / "fake_runner.py"
            fake_py.write_text(_FAKE_RUNNER_CODE, encoding="utf-8")

            # Missing allowance % without --max-runs must refuse to run.
            with self.assertRaises(ValueError):
                run_compare(
                    models=["fake:good-model"],
                    task_ids=["read-code-answer"],
                    repeats=2,
                    do_run=True,
                    fake_cmd=str(fake_py),
                    data_dir=data_dir,
                    allowance_override={"fake": None},
                )

            # With --max-runs=1 and --pilot, runs exactly 1 short task x 1 repeat.
            res = run_compare(
                models=["fake:good-model"],
                pilot=True,
                max_runs=1,
                do_run=True,
                fake_cmd=str(fake_py),
                data_dir=data_dir,
                allowance_override={"fake": None},
            )
            self.assertEqual(res["completed_runs"], 1)
            self.assertEqual(res["records"][0]["task_id"], PILOT_TASK_ID)

            # Allowance stop at 60%.
            res_stop = run_compare(
                models=["fake:good-model"],
                task_ids=["read-code-answer"],
                repeats=2,
                max_runs=2,
                max_allowance_pct=60.0,
                do_run=True,
                fake_cmd=str(fake_py),
                data_dir=data_dir,
                allowance_override={"fake": 65.0},
            )
            self.assertEqual(res_stop["completed_runs"], 0)
            self.assertIsNotNone(res_stop["stopped_reason"])

    def test_report_separates_versions_and_tools_allowed(self) -> None:
        r_a = {
            "task_set_version": "1.0.0",
            "cli_version": "cli-1",
            "tools_allowed": ["edit", "read", "unittest"],
            "provider": "claude",
            "model": "m1",
            "effort": "low",
            "task_id": "t1",
            "elapsed_seconds": 1.0,
            "tokens": {"input": 10, "cache_read": 0, "cache_write": 0, "output": 5},
            "steps": 1,
            "checks_passed": 1,
            "checks_total": 1,
            "unexpected_files_changed": [],
            "outcome": "ok",
        }
        r_b = {**r_a, "tools_allowed": ["edit", "read", "shell"]}
        r_old = {**r_a, "task_set_version": "0.9.0", "cli_version": "cli-0"}

        rows = summarize_group([r_a, r_b])
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["tools_key"] for r in rows}, {"edit,read,unittest", "edit,read,shell"})

        html_out = render_compare_html([r_a, r_b, r_old], generated_at=1_800_000_000.0)
        self.assertIn("Multiple versions found", html_out)
        self.assertIn("compares <em>model plus tool</em>", html_out)
        self.assertIn("edit,read,unittest", html_out)
        self.assertIn("edit,read,shell", html_out)

    def test_brief_and_output_survive_non_ascii(self) -> None:
        echo = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read() + bytes([255]))"
        rc, out, _, timed_out = _run_with_tree_timeout(
            [sys.executable, "-c", echo], input_text="café 日本語 ✓", timeout_seconds=30
        )
        self.assertEqual((rc, out, timed_out), (0, "café 日本語 ✓\ufffd", False))

    def test_limit_refusal_is_recorded_not_scored(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_py = root / "fake_runner.py"
            fake_py.write_text(_FAKE_RUNNER_CODE, encoding="utf-8")
            res = run_compare(
                models=["fake:limit-model"],
                repeats=1,
                max_runs=1,
                do_run=True,
                fake_cmd=str(fake_py),
                data_dir=root / "data",
                allowance_override={"fake": 10.0},
            )
            self.assertEqual(res["completed_runs"], 0)
            self.assertIn("limit is reached", res["stopped_reason"])
            saved = load_readings(root / "data")[0]
            self.assertEqual(saved["session_left"], 0.0)
            self.assertAlmostEqual(saved["session_resets_at"] - saved["at"], 7500, delta=5)


class RunCapTests(unittest.TestCase):
    def _make_fake(self, root: Path) -> Path:
        fake_py = root / "fake_runner.py"
        fake_py.write_text(_FAKE_RUNNER_CODE, encoding="utf-8")
        return fake_py

    def _call_count(self, call_log: Path) -> int:
        if not call_log.exists():
            return 0
        return len([ln for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()])

    def test_constant_reading_requires_cap_and_refuses_bad_values(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            data_dir.mkdir()
            fake_py = self._make_fake(root)
            call_log = root / "calls.log"
            with mock.patch.dict(os.environ, {"FAKE_CALL_LOG": str(call_log)}):
                for bad_cap in (None, 0, -1, -5, False, True, 1.5, "2"):
                    with self.subTest(max_runs=bad_cap):
                        if call_log.exists():
                            call_log.unlink()
                        with self.assertRaises(ValueError) as ctx:
                            run_compare(
                                models=["fake:demo-a"],
                                task_ids=["read-code-answer", "no-change-needed"],
                                repeats=2,
                                max_runs=bad_cap,  # type: ignore[arg-type]
                                do_run=True,
                                fake_cmd=str(fake_py),
                                data_dir=data_dir,
                                allowance_override={"fake": 10.0},
                            )
                        msg = str(ctx.exception)
                        self.assertIn("--max-runs", msg)
                        self.assertIn("4 runs scheduled", msg)
                        self.assertEqual(self._call_count(call_log), 0)

                # Singular wording for 1 scheduled run.
                with self.assertRaises(ValueError) as ctx_one:
                    run_compare(
                        models=["fake:demo-a"],
                        task_ids=["read-code-answer"],
                        repeats=1,
                        do_run=True,
                        fake_cmd=str(fake_py),
                        data_dir=data_dir,
                        allowance_override={"fake": 10.0},
                    )
                self.assertIn("1 run scheduled", str(ctx_one.exception))

                # Dry run also refuses a non-positive cap.
                with self.assertRaises(ValueError):
                    run_compare(
                        models=["fake:demo-a"],
                        task_ids=["read-code-answer"],
                        repeats=1,
                        max_runs=0,
                        do_run=False,
                        fake_cmd=str(fake_py),
                        data_dir=data_dir,
                    )

                # CLI also refuses missing, zero, negative, and non-integer caps.
                for extra_args, expected_rc in (
                    ([], 1),
                    (["--max-runs", "0"], 1),
                    (["--max-runs", "-2"], 1),
                    (["--max-runs", "abc"], 2),
                    (["--max-runs", "1.5"], 2),
                ):
                    with self.subTest(cli_args=extra_args):
                        if call_log.exists():
                            call_log.unlink()
                        err_buf = io.StringIO()
                        with redirect_stderr(err_buf):
                            if expected_rc == 2:
                                with self.assertRaises(SystemExit) as sysexit:
                                    compare_main(
                                        [
                                            "--models", "fake:demo-a",
                                            "--tasks", "read-code-answer",
                                            "--repeats", "4",
                                            "--run",
                                            "--fake-cmd", str(fake_py),
                                            "--data-dir", str(data_dir),
                                            *extra_args,
                                        ]
                                    )
                                self.assertEqual(sysexit.exception.code, 2)
                            else:
                                rc = compare_main(
                                    [
                                        "--models", "fake:demo-a",
                                        "--tasks", "read-code-answer",
                                        "--repeats", "4",
                                        "--run",
                                        "--fake-cmd", str(fake_py),
                                        "--data-dir", str(data_dir),
                                        *extra_args,
                                    ]
                                )
                                self.assertEqual(rc, expected_rc)
                                self.assertIn("--max-runs", err_buf.getvalue())
                                self.assertIn("4 runs scheduled", err_buf.getvalue())
                        self.assertEqual(self._call_count(call_log), 0)

    def test_cap_two_and_large_cap_and_dry_run_preview(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            data_dir.mkdir()
            fake_py = self._make_fake(root)
            call_log = root / "calls.log"
            with mock.patch.dict(os.environ, {"FAKE_CALL_LOG": str(call_log)}):
                # Dry run needs no cap and starts nothing.
                out_dry = io.StringIO()
                with redirect_stdout(out_dry):
                    dry = run_compare(
                        models=["fake:demo-a"],
                        task_ids=["read-code-answer", "no-change-needed"],
                        repeats=2,
                        do_run=False,
                        fake_cmd=str(fake_py),
                        data_dir=data_dir,
                    )
                self.assertEqual(dry["mode"], "dry_run")
                self.assertEqual(self._call_count(call_log), 0)
                self.assertIn("--max-runs", out_dry.getvalue())

                # Cap 2 on a 4-run schedule with a constant 10% reading starts exactly 2.
                out_cap = io.StringIO()
                with redirect_stdout(out_cap):
                    res = run_compare(
                        models=["fake:demo-a"],
                        task_ids=["read-code-answer", "no-change-needed"],
                        repeats=2,
                        max_runs=2,
                        do_run=True,
                        fake_cmd=str(fake_py),
                        data_dir=data_dir,
                        allowance_override={"fake": 10.0},
                    )
                self.assertEqual(res["completed_runs"], 2)
                self.assertEqual(self._call_count(call_log), 2)
                self.assertIn("Will start at most 2 runs (4 runs scheduled, --max-runs 2).", out_cap.getvalue())
                self.assertIn("--max-runs 2", res["stopped_reason"])

                # Very large cap prints the smaller schedule size and runs only the schedule.
                call_log.unlink()
                out_big = io.StringIO()
                with redirect_stdout(out_big):
                    res_big = run_compare(
                        models=["fake:demo-a"],
                        task_ids=["read-code-answer"],
                        repeats=2,
                        max_runs=1_000_000,
                        do_run=True,
                        fake_cmd=str(fake_py),
                        data_dir=data_dir,
                        allowance_override={"fake": 10.0},
                    )
                self.assertEqual(res_big["completed_runs"], 2)
                self.assertEqual(self._call_count(call_log), 2)
                self.assertIn(
                    "Will start at most 2 runs (2 runs scheduled, --max-runs 1000000).",
                    out_big.getvalue(),
                )

    def test_high_reading_stops_before_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            data_dir.mkdir()
            fake_py = self._make_fake(root)
            call_log = root / "calls.log"
            with mock.patch.dict(os.environ, {"FAKE_CALL_LOG": str(call_log)}):
                # High before run 1 -> starts 0.
                res0 = run_compare(
                    models=["fake:demo-a"],
                    task_ids=["read-code-answer"],
                    repeats=3,
                    max_runs=3,
                    max_allowance_pct=60.0,
                    do_run=True,
                    fake_cmd=str(fake_py),
                    data_dir=data_dir,
                    allowance_override={"fake": 65.0},
                )
                self.assertEqual(res0["completed_runs"], 0)
                self.assertEqual(self._call_count(call_log), 0)
                self.assertIn("65%", res0["stopped_reason"])

                # Jumps high before run 2 -> stops at 1 even though cap is 3.
                readings = iter([10.0, 62.0])
                with mock.patch("usagenotes.compare._read_allowance_pct", side_effect=lambda *a, **kw: next(readings)):
                    res1 = run_compare(
                        models=["fake:demo-a"],
                        task_ids=["read-code-answer"],
                        repeats=3,
                        max_runs=3,
                        max_allowance_pct=60.0,
                        do_run=True,
                        fake_cmd=str(fake_py),
                        data_dir=data_dir,
                    )
                self.assertEqual(res1["completed_runs"], 1)
                self.assertEqual(self._call_count(call_log), 1)
                self.assertIn("62%", res1["stopped_reason"])

    def test_resumed_run_and_old_records(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            results_path = data_dir / "compare" / "results.jsonl"
            results_path.parent.mkdir(parents=True)
            old_record = {
                "run_id": "20250101T000000Z",
                "timestamp": "2025-01-01T00:00:00Z",
                "task_set_version": "1.0.0",
                "cli_version": "old-cli-0.9",
                "provider": "fake",
                "model": "demo-old",
                "effort": "low",
                "task_id": "read-code-answer",
                "repeat": 1,
                "elapsed_seconds": 1.2,
                "tokens": {"input": 100, "cache_read": 0, "cache_write": 0, "output": 20},
                "checks_passed": 3,
                "checks_total": 3,
                "outcome": "ok",
            }
            results_path.write_text(json.dumps(old_record) + "\n", encoding="utf-8")
            fake_py = self._make_fake(root)
            call_log = root / "calls.log"
            with mock.patch.dict(os.environ, {"FAKE_CALL_LOG": str(call_log)}):
                # Resuming without a cap still starts nothing and preserves the old record.
                with self.assertRaises(ValueError):
                    run_compare(
                        models=["fake:demo-a"],
                        task_ids=["read-code-answer"],
                        repeats=3,
                        do_run=True,
                        fake_cmd=str(fake_py),
                        data_dir=data_dir,
                        allowance_override={"fake": 10.0},
                    )
                self.assertEqual(self._call_count(call_log), 0)

                # Resuming with --max-runs 2 runs 2 new jobs and keeps the old record intact.
                res = run_compare(
                    models=["fake:demo-a"],
                    task_ids=["read-code-answer"],
                    repeats=3,
                    max_runs=2,
                    do_run=True,
                    fake_cmd=str(fake_py),
                    data_dir=data_dir,
                    allowance_override={"fake": 10.0},
                )
                self.assertEqual(res["completed_runs"], 2)
                self.assertEqual(self._call_count(call_log), 2)
                lines = [ln for ln in results_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(len(lines), 3)
                parsed_old = json.loads(lines[0])
                self.assertEqual(parsed_old["model"], "demo-old")
                report_html = Path(res["report_path"]).read_text(encoding="utf-8")
                self.assertIn("demo-old", report_html)
                self.assertIn("demo-a", report_html)
                self.assertIn("Multiple versions found", report_html)

    def test_empty_schedule_and_interrupted_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            data_dir.mkdir()
            fake_py = self._make_fake(root)
            call_log = root / "calls.log"
            with mock.patch.dict(os.environ, {"FAKE_CALL_LOG": str(call_log)}):
                # Empty schedule without cap is refused.
                with self.assertRaises(ValueError) as ctx:
                    run_compare(
                        models=["fake:demo-a"],
                        task_ids=["read-code-answer"],
                        repeats=0,
                        do_run=True,
                        fake_cmd=str(fake_py),
                        data_dir=data_dir,
                        allowance_override={"fake": 10.0},
                    )
                self.assertIn("0 runs scheduled", str(ctx.exception))

                # Empty schedule with positive cap prints 0 and starts nothing.
                out_empty = io.StringIO()
                with redirect_stdout(out_empty):
                    res_empty = run_compare(
                        models=["fake:demo-a"],
                        task_ids=["read-code-answer"],
                        repeats=0,
                        max_runs=2,
                        do_run=True,
                        fake_cmd=str(fake_py),
                        data_dir=data_dir,
                        allowance_override={"fake": 10.0},
                    )
                self.assertEqual(res_empty["completed_runs"], 0)
                self.assertEqual(self._call_count(call_log), 0)
                self.assertIn("Will start at most 0 runs (0 runs scheduled, --max-runs 2).", out_empty.getvalue())

                # Interrupted run keeps finished records on disk.
                from usagenotes import compare as compare_mod
                real_single = compare_mod._run_single_task
                seen = 0

                def flaky_single(**kwargs):
                    nonlocal seen
                    seen += 1
                    if seen == 2:
                        raise KeyboardInterrupt
                    return real_single(**kwargs)

                with mock.patch("usagenotes.compare._run_single_task", side_effect=flaky_single):
                    with self.assertRaises(KeyboardInterrupt):
                        run_compare(
                            models=["fake:demo-a"],
                            task_ids=["read-code-answer"],
                            repeats=3,
                            max_runs=3,
                            do_run=True,
                            fake_cmd=str(fake_py),
                            data_dir=data_dir,
                            allowance_override={"fake": 10.0},
                        )
                results_path = data_dir / "compare" / "results.jsonl"
                saved = [ln for ln in results_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(len(saved), 1)
                self.assertEqual(self._call_count(call_log), 1)

                # Running again after interruption appends cleanly with a cap.
                res_after = run_compare(
                    models=["fake:demo-a"],
                    task_ids=["read-code-answer"],
                    repeats=2,
                    max_runs=1,
                    do_run=True,
                    fake_cmd=str(fake_py),
                    data_dir=data_dir,
                    allowance_override={"fake": 10.0},
                )
                self.assertEqual(res_after["completed_runs"], 1)
                saved_after = [ln for ln in results_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(len(saved_after), 2)


class ReadingTests(unittest.TestCase):
    def test_reading_calibrates_estimate_and_sets_window(self) -> None:
        now = 1_800_000_000.0
        reading = {"provider": "gemini", "at": now - 3600, "source": "manual", "session_left": 60.0,
                   "session_resets_at": now + 3600, "week_left": 50.0, "week_resets_at": now + 86400}
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            steps = [(now - 7200, 4000.0)]  # 4000 units made up 40%: 100 per percent
            saved = record_readings(data_dir, "gemini", [reading], steps)
            state = current_state(saved, steps + [(now - 60, 500.0)], now)
            self.assertEqual((state["since_pct"], state["used_pct"], state["week_left"]), (5.0, 45.0, 50.0))
            self.assertEqual(state["resets_at"], now + 3600)
            real, since = describe(state)
            self.assertIn("Real reading, 1h 0m old: session 60% left", real)
            self.assertIn("about 5%", since)
            # After the stated reset, only later use counts.
            later = current_state(saved, steps + [(now + 4000, 1000.0)], now + 5000)
            self.assertEqual(later["used_pct"], 10.0)
        self.assertIsNone(current_state([], steps, now))

    def test_cli_reading_and_logged_hit_messages(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            rc = cli_main(["reading", "codex", "--session-left", "0", "--session-resets-in", "60m",
                           "--data-dir", str(data_dir), "--now", "1800000000"])
            self.assertEqual(rc, 0)
            self.assertEqual(load_readings(data_dir)[0]["session_resets_at"], 1_800_003_600)
        self.assertEqual(parse_duration("1h2m3s"), 3723)
        self.assertEqual(parse_limit_message("RESOURCE_EXHAUSTED: reset after 3s.", 0.0), (False, None))
        self.assertEqual(parse_limit_message("RESOURCE_EXHAUSTED: reset after 2h.", 0.0), (True, 7200))
        self.assertEqual(parse_limit_message("All tests passed", 0.0), (False, None))

    def test_antigravity_scan_counts_only_error_entries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            logs = Path(td) / "brain" / "c1" / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            text = "RESOURCE_EXHAUSTED (code 429): quota will reset after 2h."
            rows = [
                {"status": "ERROR", "created_at": "2027-01-15T08:00:00Z", "error": text},
                {"status": "DONE", "created_at": "2027-01-15T08:00:00Z", "content": text},
            ]
            (logs / "t.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
            hits = scan_antigravity_hits(Path(td), 1_800_000_000.0)
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0][1] - hits[0][0], 7200)


if __name__ == "__main__":
    unittest.main()
