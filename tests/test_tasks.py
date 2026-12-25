"""Each hidden check must pass a correct solution and fail a plausible wrong one."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from usagenotes.compare import _evaluate_reply_checks, _find_unexpected_changes, load_tasks

SOLUTIONS = Path(__file__).resolve().parent / "solutions"


def score(task: dict, kind: str) -> tuple[int, int]:
    with tempfile.TemporaryDirectory() as td:
        ws = Path(td) / "ws"
        shutil.copytree(task["workspace_dir"], ws, ignore=shutil.ignore_patterns("__pycache__"))
        reply, changed = "", []
        for path in sorted((SOLUTIONS / task["id"] / kind).iterdir()):
            if path.name == "reply.txt":
                reply = path.read_text(encoding="utf-8")
            elif path.is_file():
                shutil.copy(path, ws / path.name)
                changed.append(path.name)
        if kind == "correct":
            assert not _find_unexpected_changes(task, changed), (task["id"], changed)
        out = Path(td) / "result.json"
        subprocess.run([sys.executable, str(task["check_script"]), str(ws), str(out)], check=True, timeout=60)
        result = json.loads(out.read_text(encoding="utf-8"))
        passed, total, _ = _evaluate_reply_checks(task, reply)
        return result["passed"] + passed, result["total"] + total


class TaskCheckTests(unittest.TestCase):
    def test_checks_tell_right_from_wrong(self) -> None:
        tasks = load_tasks()
        self.assertGreaterEqual(len(tasks), 20)
        for task in tasks:
            with self.subTest(task["id"]):
                passed, total = score(task, "correct")
                self.assertEqual(passed, total)
                passed, total = score(task, "wrong")
                self.assertLess(passed, total)


if __name__ == "__main__":
    unittest.main()
