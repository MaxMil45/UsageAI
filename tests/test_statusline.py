"""Tests for the Claude Code status line command (invented data only)."""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from usagenotes import statusline
from usagenotes.__main__ import main as cli_main
from usagenotes.accuracy import replay
from usagenotes.readings import load_readings, record_readings, sync_t3

NOW = 1_800_000_000.0
HOUR = 3600
REPO_ROOT = Path(__file__).resolve().parent.parent


def _payload(
    *,
    five_hour: dict | None = None,
    seven_day: dict | None = None,
    include_limits: bool = True,
    extra: dict | None = None,
) -> dict:
    body: dict = {
        "session_id": "secret-session-12345",
        "cwd": r"C:\Users\PrivateName\SecretProject",
        "transcript_path": r"C:\Users\PrivateName\.claude\projects\secret.jsonl",
        "workspace": {"current_dir": r"C:\Users\PrivateName\SecretProject"},
        "model": {"display_name": "Claude Private"},
        "cost": {"total_cost_usd": 12.34},
    }
    if include_limits:
        rl: dict = {}
        if five_hour is not None:
            rl["five_hour"] = five_hour
        if seven_day is not None:
            rl["seven_day"] = seven_day
        body["rate_limits"] = rl
    if extra:
        body.update(extra)
    return body


def _run_main(raw: bytes | str, data_dir: Path, *extra_args: str, now: float = NOW) -> tuple[int, str, str]:
    raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else raw
    stdin = io.TextIOWrapper(io.BytesIO(raw_bytes), encoding="utf-8", errors="replace")
    out = io.StringIO()
    err = io.StringIO()
    argv = ["--data-dir", str(data_dir), "--now", str(now), *extra_args]
    with mock.patch.object(sys, "stdin", stdin), mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
        rc = statusline.main(argv)
    return rc, out.getvalue(), err.getvalue()


class StatuslineTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "data"

    def test_saves_only_limits_and_prints_short_line(self) -> None:
        reset_5h = int(NOW + 2 * HOUR)
        reset_7d = int(NOW + 48 * HOUR)
        raw = json.dumps(
            _payload(
                five_hour={"used_percentage": 42, "resets_at": reset_5h},
                seven_day={"used_percentage": 18, "resets_at": reset_7d},
            )
        )
        rc, out, err = _run_main(raw, self.data)
        self.assertEqual((rc, err), (0, ""))
        expected_clock = dt.datetime.fromtimestamp(reset_5h).strftime("%H:%M")
        self.assertEqual(out.strip(), f"Session 42% used, resets {expected_clock} | Week 18% used")

        text = (self.data / "readings.jsonl").read_text(encoding="utf-8")
        for leaked in ("secret-session", "PrivateName", "SecretProject", "secret.jsonl", "12.34", "Claude Private"):
            self.assertNotIn(leaked, text)
        rows = load_readings(self.data)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(
            set(row.keys()),
            {"provider", "at", "source", "session_left", "session_resets_at", "week_left", "week_resets_at", "shown"},
        )
        self.assertEqual((row["provider"], row["source"], row["at"]), ("claude", "statusline", NOW))
        self.assertEqual((row["session_left"], row["week_left"]), (58.0, 82.0))
        self.assertEqual((row["session_resets_at"], row["week_resets_at"]), (reset_5h, reset_7d))

    def test_empty_invalid_missing_limits_and_bad_bytes(self) -> None:
        cases = [
            b"",
            b"   \n  ",
            b"{half",
            b"[]",
            b"null",
            b'"text"',
            b"\xff\xfe\x00",
            json.dumps(_payload(include_limits=False)),
            json.dumps({"rate_limits": None}),
            json.dumps({"rate_limits": {}}),
            json.dumps({"rate_limits": {"five_hour": "bad", "seven_day": []}}),
        ]
        for raw in cases:
            with self.subTest(raw=raw[:40]):
                rc, out, err = _run_main(raw, self.data)
                self.assertEqual((rc, err), (0, ""))
                self.assertEqual(out.strip(), statusline.NO_LIMITS_LINE)
        self.assertFalse((self.data / "readings.jsonl").exists())

    def test_one_window_only_and_decimal_or_out_of_range_percentages(self) -> None:
        # Session only with decimal
        reset_5h = int(NOW + HOUR)
        raw = json.dumps(_payload(five_hour={"used_percentage": 23.4, "resets_at": reset_5h}))
        rc, out, err = _run_main(raw, self.data)
        expected_clock = dt.datetime.fromtimestamp(reset_5h).strftime("%H:%M")
        self.assertEqual((rc, err, out.strip()), (0, "", f"Session 23.4% used, resets {expected_clock}"))

        # Week only with reset clock
        week_data = self.root / "week_only"
        reset_7d = int(NOW + 24 * HOUR)
        raw = json.dumps(_payload(seven_day={"used_percentage": 19.5, "resets_at": reset_7d}))
        rc, out, err = _run_main(raw, week_data)
        expected_day = dt.datetime.fromtimestamp(reset_7d).strftime("%a %H:%M")
        self.assertEqual((rc, err, out.strip()), (0, "", f"Week 19.5% used, resets {expected_day}"))

        # Over 100 clamps to 100% used (0% left)
        over_data = self.root / "over"
        raw = json.dumps(_payload(five_hour={"used_percentage": 105, "resets_at": reset_5h}))
        rc, out, err = _run_main(raw, over_data)
        self.assertEqual((rc, err), (0, ""))
        self.assertTrue(out.strip().startswith("Session 100% used"))
        self.assertEqual(load_readings(over_data)[0]["session_left"], 0.0)

        # Negative, huge, bool, string, NaN, inf are ignored cleanly
        bad_data = self.root / "bad_pct"
        for bad in (-5, 1500, True, "42", None, float("nan"), float("inf")):
            with self.subTest(bad=bad):
                raw = json.dumps({"rate_limits": {"five_hour": {"used_percentage": bad, "resets_at": reset_5h}}})
                rc, out, err = _run_main(raw, bad_data)
                self.assertEqual((rc, err, out.strip()), (0, "", statusline.NO_LIMITS_LINE))
        self.assertFalse((bad_data / "readings.jsonl").exists())

    def test_past_and_invalid_reset_times(self) -> None:
        reset_7d = int(NOW + 24 * HOUR)
        # Session reset already past -> keep week only
        raw = json.dumps(
            _payload(
                five_hour={"used_percentage": 90, "resets_at": int(NOW - 60)},
                seven_day={"used_percentage": 30, "resets_at": reset_7d},
            )
        )
        rc, out, err = _run_main(raw, self.data)
        self.assertEqual((rc, err), (0, ""))
        self.assertTrue(out.strip().startswith("Week 30% used"))
        row = load_readings(self.data)[0]
        self.assertNotIn("session_left", row)
        self.assertEqual(row["week_left"], 70.0)

        # Huge reset time does not crash fromtimestamp
        huge_data = self.root / "huge"
        raw = json.dumps(_payload(five_hour={"used_percentage": 10, "resets_at": 10**20}))
        rc, out, err = _run_main(raw, huge_data)
        self.assertEqual((rc, err, out.strip()), (0, "", "Session 10% used"))
        self.assertNotIn("session_resets_at", load_readings(huge_data)[0])

        # Both resets already past -> nothing to show, no write
        past_data = self.root / "past"
        raw = json.dumps(
            _payload(
                five_hour={"used_percentage": 50, "resets_at": int(NOW - 10)},
                seven_day={"used_percentage": 50, "resets_at": int(NOW - 10)},
            )
        )
        rc, out, err = _run_main(raw, past_data)
        self.assertEqual((rc, err, out.strip()), (0, "", statusline.NO_LIMITS_LINE))
        self.assertFalse((past_data / "readings.jsonl").exists())

    def test_skips_write_when_nothing_meaningful_changed(self) -> None:
        reset_5h = int(NOW + 2 * HOUR)
        reset_7d = int(NOW + 48 * HOUR)
        for offset, used, res_shift in (
            (0, 40.0, 0),    # saved
            (5, 40.0, 0),    # identical -> skip
            (10, 40.3, 5),   # tiny jitter -> skip
            (15, 40.6, 5),   # cumulative 0.6 >= 0.5 -> saved
            (20, 40.6, 900), # reset shifted 15m >= 10m -> saved
        ):
            raw = json.dumps(
                _payload(
                    five_hour={"used_percentage": used, "resets_at": reset_5h + res_shift},
                    seven_day={"used_percentage": 10.0, "resets_at": reset_7d},
                )
            )
            rc, _, err = _run_main(raw, self.data, now=NOW + offset)
            self.assertEqual((rc, err), (0, ""))
        rows = load_readings(self.data)
        self.assertEqual([r["session_left"] for r in rows], [60.0, 59.4, 59.4])
        self.assertEqual(rows[-1]["session_resets_at"], reset_5h + 900)

    def test_idle_window_with_old_numbers_is_not_saved_as_new(self) -> None:
        reset_5h, reset_7d = int(NOW + 2 * HOUR), int(NOW + 48 * HOUR)

        def send(five: float, week: float, at: float, r5: int = reset_5h) -> None:
            body = _payload(five_hour={"used_percentage": five, "resets_at": r5},
                            seven_day={"used_percentage": week, "resets_at": reset_7d})
            self.assertEqual(_run_main(json.dumps(body), self.data, now=at)[0], 0)

        send(20, 10, NOW)
        send(40, 13, NOW + 60)
        send(20, 10, NOW + 120)  # the idle window sends its old limits again
        self.assertEqual(load_readings(self.data)[-1]["session_left"], 60.0)
        self.assertEqual(load_readings(self.data)[-1]["at"], NOW + 60)
        send(45, 14, NOW + 180)
        self.assertEqual(load_readings(self.data)[-1]["session_left"], 55.0)
        send(3, 15, NOW + 3 * HOUR, r5=int(NOW + 7 * HOUR))  # a new session starts low
        self.assertEqual(load_readings(self.data)[-1]["session_left"], 97.0)

    @unittest.skipUnless(os.name == "nt", "Windows paths")
    def test_windows_command_is_quoted_only_when_needed(self) -> None:
        build = statusline.build_statusline_command
        self.assertEqual(build(r"C:\Py\python.exe", Path(r"C:\a\s.py")), "C:/Py/python.exe C:/a/s.py")
        self.assertEqual(build(r"C:\My Py\python.exe", Path(r"C:\a\s.py")), '"C:/My Py/python.exe" C:/a/s.py')

    def test_locked_damaged_or_unwritable_storage_never_breaks_statusline(self) -> None:
        # Locked readings.jsonl (PermissionError on read): do not overwrite, exit 0
        self.data.mkdir(parents=True)
        rpath = self.data / "readings.jsonl"
        original = json.dumps({"provider": "claude", "at": NOW - 60, "source": "manual", "session_left": 70.0}) + "\n"
        rpath.write_text(original, encoding="utf-8")
        raw = json.dumps(_payload(five_hour={"used_percentage": 40, "resets_at": int(NOW + HOUR)}))
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("locked")):
            rc, out, err = _run_main(raw, self.data)
        self.assertEqual((rc, err), (0, ""))
        self.assertTrue(out.strip().startswith("Session 40% used"))
        self.assertEqual(rpath.read_text(encoding="utf-8"), original)

        # Damaged readings.jsonl (binary garbage + bad `at` types)
        damaged = self.root / "damaged"
        damaged.mkdir()
        (damaged / "readings.jsonl").write_bytes(
            b"\xff\xfe{not json\n"
            + b'{"provider":"claude","at":"bad","source":"statusline","session_left":50}\n'
            + b'{"provider":"claude","at":true,"source":"statusline","session_left":50}\n'
        )
        rc, out, err = _run_main(raw, damaged)
        self.assertEqual((rc, err), (0, ""))
        self.assertTrue(out.strip().startswith("Session 40% used"))
        self.assertEqual(len(load_readings(damaged)), 1)

        # Data dir path is actually a file (cannot mkdir)
        blocker = self.root / "not_a_dir"
        blocker.write_text("file", encoding="utf-8")
        rc, out, err = _run_main(raw, blocker)
        self.assertEqual((rc, err), (0, ""))
        self.assertTrue(out.strip().startswith("Session 40% used"))

    def test_concurrent_writers_do_not_corrupt_or_lose_readings(self) -> None:
        self.data.mkdir(parents=True)
        reset_5h = int(NOW + 2 * HOUR)
        barrier = threading.Barrier(6)
        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                raw = json.dumps(_payload(five_hour={"used_percentage": 10 + idx * 10, "resets_at": reset_5h}))
                reading = statusline.parse_statusline_reading(raw, NOW + idx)
                assert reading is not None
                barrier.wait(timeout=2)
                statusline._try_save_reading(self.data, reading)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        self.assertEqual(errors, [])
        self.assertFalse((self.data / "readings.jsonl.lock").exists())
        self.assertEqual(list(self.data.glob("*.tmp")), [])
        rows = load_readings(self.data)
        self.assertGreaterEqual(len(rows), 1)
        # File is valid JSONL on every line
        for line in (self.data / "readings.jsonl").read_text(encoding="utf-8").splitlines():
            self.assertIsInstance(json.loads(line), dict)

    def test_works_next_to_t3_without_double_counting_or_stale_overwrite(self) -> None:
        t3_dir = self.root / "userdata"
        caches = self.root / "caches"
        caches.mkdir()
        reset_5h = int(NOW + 2 * HOUR)
        iso = lambda ts: dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat().replace("+00:00", "Z")
        (caches / "claudeAgent.json").write_text(
            json.dumps(
                {
                    "usageLimits": {
                        "checkedAt": iso(NOW),
                        "windows": [{"id": "five_hour", "usedPercent": 40, "resetsAt": iso(reset_5h)}],
                    }
                }
            ),
            encoding="utf-8",
        )
        # T3 records 40% used at NOW
        sync_t3(self.data, t3_dir, "claude", [], NOW)
        # Statusline with identical figure right after -> skipped
        raw_same = json.dumps(_payload(five_hour={"used_percentage": 40, "resets_at": reset_5h}))
        _run_main(raw_same, self.data, now=NOW + 5)
        self.assertEqual(len(load_readings(self.data)), 1)

        # Older statusline arriving later does NOT replace newer T3 in active calibration
        raw_older = json.dumps(_payload(five_hour={"used_percentage": 35, "resets_at": reset_5h}))
        _run_main(raw_older, self.data, now=NOW - 120)
        active = record_readings(self.data, "claude", [], [])
        self.assertEqual(len(active), 1)
        self.assertEqual((active[0]["source"], active[0]["session_left"]), ("t3", 60.0))

        # Newer statusline replaces older T3 in active calibration (one per session)
        raw_newer = json.dumps(_payload(five_hour={"used_percentage": 45, "resets_at": reset_5h}))
        _run_main(raw_newer, self.data, now=NOW + 120)
        active = record_readings(self.data, "claude", [], [])
        self.assertEqual(len(active), 1)
        self.assertEqual((active[0]["source"], active[0]["session_left"]), ("statusline", 55.0))

        # Manual reading is never replaced
        manual = {"provider": "claude", "at": NOW - 60, "source": "manual", "session_left": 58.0, "session_resets_at": reset_5h}
        active = record_readings(self.data, "claude", [manual], [])
        self.assertEqual([r["source"] for r in active], ["manual", "statusline"])

        # Replay treats statusline the same as t3 (does not keep both in active history)
        rows = load_readings(self.data)
        pairs, _, checks, _ = replay(rows, [(NOW - 300, 350), (NOW - 10, 50), (NOW + 60, 50)])
        self.assertEqual(checks, 4)
        self.assertGreaterEqual(len(pairs), 1)

    def test_setup_prints_snippet_without_editing_and_handles_existing_statusline(self) -> None:
        settings = self.root / "settings.json"
        # Missing settings file: prints snippet, does not create file
        rc, out, err = _run_main("", self.data, "--setup", "--settings", str(settings))
        self.assertEqual((rc, err), (0, ""))
        self.assertFalse(settings.exists())
        self.assertIn("did not change any settings file", out)
        self.assertIn("statusLine", out)
        self.assertIn("statusline.py", out)
        self.assertIn("v2.1.80", out)

        # Existing statusLine: warns, explains how to keep both, never modifies file
        original = json.dumps({"statusLine": {"type": "command", "command": "my-custom-statusline.sh"}}, indent=2)
        settings.write_text(original, encoding="utf-8")
        rc, out, err = _run_main("", self.data, "--setup", "--settings", str(settings))
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(settings.read_text(encoding="utf-8"), original)
        self.assertIn("Existing statusLine found", out)
        self.assertIn("my-custom-statusline.sh", out)
        self.assertIn("--quiet", out)
        self.assertIn("statusline-with-usagenotes.py", out)

        # Damaged settings file: still prints snippet cleanly
        settings.write_text("{broken", encoding="utf-8")
        rc, out, err = _run_main("", self.data, "--setup", "--settings", str(settings))
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(settings.read_text(encoding="utf-8"), "{broken")
        self.assertIn("Could not read", out)

    def test_quiet_flag_and_module_dispatch(self) -> None:
        reset_5h = int(NOW + 2 * HOUR)
        raw = json.dumps(_payload(five_hour={"used_percentage": 25, "resets_at": reset_5h}))
        rc, out, err = _run_main(raw, self.data, "--quiet")
        self.assertEqual((rc, out, err), (0, "", ""))
        self.assertEqual(len(load_readings(self.data)), 1)

        # `python -m usagenotes statusline` dispatch
        stdin = io.TextIOWrapper(io.BytesIO(raw.encode("utf-8")), encoding="utf-8")
        buf = io.StringIO()
        with mock.patch.object(sys, "stdin", stdin), mock.patch.object(sys, "stdout", buf):
            rc = cli_main(["statusline", "--data-dir", str(self.data), "--now", str(NOW + 60)])
        self.assertEqual(rc, 0)
        self.assertTrue(buf.getvalue().strip().startswith("Session 25% used"))

    def test_runs_from_other_folder_with_spaces_in_path(self) -> None:
        spaced_repo = self.root / "My Usage Notes"
        spaced_cwd = self.root / "Other Folder With Spaces"
        spaced_data = self.root / "Data With Spaces"
        spaced_cwd.mkdir()
        shutil.copytree(REPO_ROOT / "usagenotes", spaced_repo / "usagenotes")

        script = spaced_repo / "usagenotes" / "statusline.py"
        reset_5h = int(NOW + 2 * HOUR)
        raw = json.dumps(_payload(five_hour={"used_percentage": 33, "resets_at": reset_5h}))
        proc = subprocess.run(
            [sys.executable, str(script), "--data-dir", str(spaced_data), "--now", str(NOW)],
            input=raw,
            text=True,
            capture_output=True,
            cwd=str(spaced_cwd),
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertTrue(proc.stdout.strip().startswith("Session 33% used"))
        self.assertEqual(load_readings(spaced_data)[0]["session_left"], 67.0)

        # Verify command format quotes paths with spaces properly
        cmd = statusline.build_statusline_command(python_exe=sys.executable, script_path=script)
        self.assertIn("My Usage Notes", cmd)
        if os.name == "nt":
            self.assertTrue(cmd.endswith('"'), cmd)
            self.assertNotIn("\\", cmd)

    def test_statusline_preserves_damaged_lines_in_readings(self) -> None:
        self.data.mkdir(parents=True, exist_ok=True)
        bad_line = '{"provider":"claude","at":1800000000'
        rfile = self.data / "readings.jsonl"
        rfile.write_text(bad_line + "\n", encoding="utf-8")
        reset_5h = int(NOW + 2 * HOUR)
        raw = json.dumps(_payload(five_hour={"used_percentage": 40, "resets_at": reset_5h}))
        rc, out, err = _run_main(raw, self.data)
        self.assertEqual((rc, err), (0, ""))
        self.assertIn("Session 40% used", out)
        lines = rfile.read_text(encoding="utf-8").splitlines()
        self.assertIn(bad_line, lines)
        self.assertEqual(len(load_readings(self.data)), 1)


if __name__ == "__main__":
    unittest.main()
