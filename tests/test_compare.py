"""End-to-end tests for `usagenotes.compare` using a fake runner (no real models)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from usagenotes.compare import TASK_SET_VERSION, load_tasks, parse_model_spec, run_compare
from usagenotes.compare_report import render_compare_html

_FAKE_RUNNER_CODE = r"""
import argparse, json, sys, time
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument("--model", required=True)
p.add_argument("--workspace", required=True)
p.add_argument("--effort", default=None)
args = p.parse_args()
_brief = sys.stdin.read()
ws = Path(args.workspace)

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

if args.model == "slow-model":
    time.sleep(5)
    sys.exit(0)

if args.model == "bad-edit-model":
    # Violates no-change-needed by editing a protected file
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

# Good fake model: solves read-code-answer and leaves no-change-needed untouched
if (ws / "pipeline.py").exists():
    (ws / "ANSWER.json").write_text(json.dumps({"emitted_events": 6, "checksum": 82}), encoding="utf-8")

print(json.dumps({
    "model": args.model,
    "num_turns": 3,
    "result": "done",
    "usage": {
        "input_tokens": 1000,
        "cache_read_input_tokens": 4000,
        "cache_creation_input_tokens": 500,
        "cache_creation": {"ephemeral_5m_input_tokens": 200, "ephemeral_1h_input_tokens": 300},
        "output_tokens": 250,
    },
}))
"""


class CompareTests(unittest.TestCase):
    def test_tasks_loaded_and_model_specs(self) -> None:
        tasks = load_tasks()
        self.assertEqual(len(tasks), 6)
        ids = {t["id"] for t in tasks}
        self.assertIn("read-code-answer", ids)
        self.assertIn("no-change-needed", ids)
        self.assertEqual(parse_model_spec("claude-brand-new-99")["provider"], "claude")
        self.assertEqual(parse_model_spec("gpt-brand-new-99")["provider"], "codex")
        sp = parse_model_spec("codex:custom-x:high")
        self.assertEqual((sp["provider"], sp["model"], sp["effort"]), ("codex", "custom-x", "high"))

    def test_dry_run_is_default_and_estimates_from_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            jobs_file = data_dir / "jobs.jsonl"
            jobs_file.write_text(
                "\n".join(
                    json.dumps(
                        {
                            "provider": "fake",
                            "model": "good-model",
                            "input_tokens": 2000,
                            "cache_read_tokens": 10000,
                            "cache_write_tokens": 500,
                            "output_tokens": 400,
                        }
                    )
                    for _ in range(3)
                )
                + "\n",
                encoding="utf-8",
            )
            fake_py = data_dir / "fake_runner.py"
            fake_py.write_text(_FAKE_RUNNER_CODE, encoding="utf-8")

            res = run_compare(
                models=["fake:good-model:medium"],
                repeats=3,
                do_run=False,
                fake_cmd=str(fake_py),
                data_dir=data_dir,
            )
            self.assertEqual(res["mode"], "dry_run")
            self.assertEqual(res["total_runs"], 18)
            self.assertEqual(res["records"], [])
            self.assertFalse((data_dir / "compare" / "results.jsonl").exists())
            est_tot = res["estimate"]["per_model"][0]["est_total"]
            self.assertEqual(est_tot["input"], 36_000)

    def test_full_fake_run_outcomes_unexpected_files_and_allowance_stop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            data_dir.mkdir()
            fake_py = root / "fake_runner.py"
            fake_py.write_text(_FAKE_RUNNER_CODE, encoding="utf-8")

            res = run_compare(
                models=[
                    "fake:good-model:high",
                    "fake:bad-edit-model:low",
                    "fake:refuse-model",
                    "fake:crash-model",
                ],
                task_ids=["read-code-answer", "no-change-needed"],
                repeats=1,
                seed=7,
                do_run=True,
                fake_cmd=str(fake_py),
                data_dir=data_dir,
                allowance_override={"fake": 10.0},
            )
            self.assertEqual(res["completed_runs"], 8)
            recs = res["records"]
            by_mt = {(r["model"], r["task_id"]): r for r in recs}

            self.assertEqual(by_mt[("good-model", "read-code-answer")]["outcome"], "ok")
            self.assertEqual(by_mt[("good-model", "read-code-answer")]["checks_passed"], 2)
            self.assertEqual(by_mt[("good-model", "read-code-answer")]["unexpected_files_changed"], [])
            self.assertEqual(by_mt[("good-model", "no-change-needed")]["outcome"], "ok")
            self.assertEqual(by_mt[("good-model", "no-change-needed")]["files_changed"], [])

            self.assertEqual(by_mt[("bad-edit-model", "no-change-needed")]["outcome"], "failed_checks")
            self.assertIn("cache_store.py", by_mt[("bad-edit-model", "no-change-needed")]["unexpected_files_changed"])

            self.assertEqual(by_mt[("refuse-model", "read-code-answer")]["outcome"], "refusal")
            self.assertEqual(by_mt[("crash-model", "read-code-answer")]["outcome"], "crash")

            for r in recs:
                self.assertEqual(r["task_set_version"], TASK_SET_VERSION)
                self.assertEqual(r["cli_version"], "fake-runner-1.0")

            # Timeout outcome
            res_to = run_compare(
                models=["fake:slow-model"],
                task_ids=["read-code-answer"],
                repeats=1,
                timeout_seconds=1,
                do_run=True,
                fake_cmd=str(fake_py),
                data_dir=data_dir,
                allowance_override={"fake": 10.0},
            )
            self.assertEqual(res_to["records"][0]["outcome"], "timeout")

            # Allowance stop at default 60%
            res_stop = run_compare(
                models=["fake:good-model"],
                task_ids=["read-code-answer"],
                repeats=2,
                max_allowance_pct=60.0,
                do_run=True,
                fake_cmd=str(fake_py),
                data_dir=data_dir,
                allowance_override={"fake": 65.0},
            )
            self.assertEqual(res_stop["completed_runs"], 0)
            self.assertIsNotNone(res_stop["stopped_reason"])

            report_html = (data_dir / "compare" / "report.html").read_text(encoding="utf-8")
            self.assertIn("Difference is not clear", report_html)
            self.assertIn("Never declare a winner from a single run", report_html)
            self.assertIn("What this test does not measure", report_html)

    def test_report_separates_different_versions(self) -> None:
        r_old = {
            "task_set_version": "0.9.0",
            "cli_version": "cli-1",
            "provider": "fake",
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
        r_new = {**r_old, "task_set_version": "1.0.0", "cli_version": "cli-2"}
        html_out = render_compare_html([r_old, r_new], generated_at=1_800_000_000.0)
        self.assertIn("Multiple versions found", html_out)
        self.assertIn("0.9.0", html_out)
        self.assertIn("1.0.0", html_out)


if __name__ == "__main__":
    unittest.main()
