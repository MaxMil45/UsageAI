"""Invented checks for the offline audit and the figures saved with a report."""

import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path

from usagenotes.accuracy import OFFER_EDGES, age_detail, exclusion, recorded_by_age, recorded_line, replay, score
from usagenotes.analyze import analyze_now
from usagenotes.parsers import load_codex_data
from usagenotes.readings import current_state, load_readings, record_readings, save_display

T = 1_800_000_000


def reading(at=T, left=60, **extra):
    return dict(provider="claude", source="manual", at=at, session_left=left,
                session_resets_at=T + 3000, **extra)


class AccuracyTests(unittest.TestCase):
    def test_replay_ignores_revised_totals_target_event_and_later_hits(self):
        first = reading(units=999999)
        second = reading(T + 30, 57, units=999999)
        later = dict(reading(T + 40, 0, units=1), source="log")
        pairs, excluded, checks, hits = replay([later, first, second],
                                               [(T - 1, 400), (T + 20, 100), (T + 30, 800), (T + 31, 900)])
        self.assertEqual((pairs, checks, hits), ([(first, second, 50)], 2, 1))
        self.assertFalse(excluded)
        self.assertIn("7.00 vs repeating the last reading 3.00", score(pairs))
        self.assertIn("higher error", score(pairs))

    def test_boundaries_and_missing_calibration(self):
        a, b = reading(), reading(T + 10)
        self.assertIsNone(exclusion(a, b))
        self.assertEqual(replay([a, a, b], [])[1], {"no calibration": 1, "duplicate": 1})
        self.assertEqual(exclusion(a, dict(b, session_left=75)), "usage fell")
        self.assertEqual(exclusion(a, dict(b, session_resets_at=None)), "missing reset")
        self.assertEqual(exclusion(a, dict(b, at=T + 3000)), "different or expired reset")
        for edge in OFFER_EDGES:
            before = dict(a, at=edge - 1, session_resets_at=edge + 60)
            self.assertEqual(exclusion(before, dict(before, at=edge)), "offer changed")

    def test_actual_display_is_frozen_and_only_used_once(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            (path / "readings.jsonl").write_text(json.dumps(reading(units=400)) + "\n", encoding="utf-8")
            state = current_state(load_readings(path), [(T + 1, 50)], T + 10)
            save_display(path, {"claude": state}, T + 10)
            for units in (700, 9000):
                record_readings(path, "claude", [reading(T + 20, 54), reading(T + 30, 50)], [(T - 1, units)])
            rows = load_readings(path)
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[1]["shown"]["used"], 45)
            line = recorded_line(rows, "claude", T + 40)
            self.assertIn("recorded at the time", line)
            self.assertIn("1 pair, median absolute error 1.00 vs repeating the last reading 6.00", line)
            self.assertIn("not enough readings", recorded_line(rows, "claude", T + 15))

    def test_recorded_age_uses_display_time_and_ignores_future_checks(self):
        rows = []
        for i, age in enumerate([899] * 10 + [900, 3599, 3600, 4000]):
            at = T + i * 20000
            prior = dict(reading(at), session_resets_at=at + 18000)
            shown = dict(prior, shown_at=at + age, used=44)
            rows.extend([prior, dict(prior, at=at + age + 30, session_left=55, shown=shown)])
        now = rows[-1]["at"] - 1
        young, middle, old = recorded_by_age(rows, "claude", now)
        self.assertIn("10 pairs, median absolute error 1.00 vs repeating the last reading 5.00", young)
        self.assertIn("2 of 10 pairs", middle)
        self.assertIn("1 of 10 pairs, insufficient evidence", old)
        self.assertTrue(all("0 of 10" in line for line in recorded_by_age(rows, "codex", now)))

    def test_age_detail_reports_tail_error_and_single_window(self):
        rows = [reading()]
        for i in range(10):
            prior = rows[-1]
            shown = {k: v for k, v in prior.items() if k != "shown"}
            shown.update(shown_at=prior["at"] + 1, used=40 + i)
            rows.append(reading(prior["at"] + 10, shown=shown))
        line = age_detail(rows, "claude", T + 101, rows[-1])
        self.assertIn("8.00 percentage points", line)
        self.assertIn("one session window", line)

    def test_age_detail_matches_only_current_readings(self):
        state = dict(reading(), session_resets_at=T + 7200)
        self.assertIsNone(age_detail([], "claude", T + 7200, state))
        self.assertIsNone(age_detail([], "claude", T, None))
        line = age_detail([], "claude", T + 3600, state)
        self.assertIn("60 min or more", line)
        self.assertIn("Refresh", line)
        self.assertIn("0/10 checks", line)
        self.assertNotIn("Compared with", line)
        self.assertIn("insufficient evidence", line)

    def test_age_and_estimated_part_are_capped_at_the_displayed_limit(self):
        data = {"readings": [reading(left=5, units=950)],
                "msgs": [{"ts": T + 1, "units": 200, "session_id": "a", "stream_id": "a"}]}
        row = analyze_now(data, {}, {}, T + 120)["allowance"][0]
        self.assertIn("Reading 2m old, 95% used + 5.0 percentage points estimated.", row["detail"])

    def test_codex_uses_latest_check_even_if_an_older_file_changed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            logs = root / "archived_sessions"
            logs.mkdir()
            for i in (1, 2):
                file = logs / f"{i}.jsonl"
                event = {"timestamp": dt.datetime.fromtimestamp(T + i, dt.timezone.utc).isoformat(),
                         "type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
                             "primary": {"used_percent": i, "resets_at": T + 60}}}}
                file.write_text(json.dumps(event) + "\n", encoding="utf-8")
                os.utime(file, (T - i, T - i))
            data = load_codex_data(root, {"files": {}}, T + 3)
            self.assertEqual(data["rate_limits"]["ts"], T + 2)
            self.assertEqual(len(data["checks"]), 2)

    def test_provider_histories_stay_isolated(self):
        rows = []
        for i in range(10):
            at = T + i * 20000
            prior = dict(reading(at), session_resets_at=at + 18000)
            shown = dict(prior, shown_at=at + 120, used=42)
            rows.extend([prior, dict(prior, at=at + 150, session_left=55, shown=shown)])
        now = rows[-1]["at"] + 1
        claude_young = next(recorded_by_age(rows, "claude", now))
        codex_lines = recorded_by_age(rows, "codex", now)
        self.assertIn("10 pairs", claude_young)
        self.assertTrue(all("0 of 10" in line for line in codex_lines))
        detail = age_detail(rows, "codex", now, dict(reading(at=now - 60), provider="codex", session_resets_at=now + 3600))
        self.assertIn("0/10 checks", detail)
        self.assertNotIn("Compared with", detail)

    def test_record_readings_preserves_damaged_and_unrecognized_lines(self):
        damaged = [
            '{"provider":"claude","at":1800000000',
            '[]',
            '{"provider":"","at":1800000000,"source":"manual"}',
            '{"provider":"claude","at":true,"source":"manual"}',
            '{"provider":"claude","at":NaN,"source":"manual"}',
            '{"future_schema":true}',
        ]
        valid = reading(T - 60, left=70)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            rfile = path / "readings.jsonl"
            rfile.write_text("\n".join([json.dumps(valid), *damaged]) + "\n", encoding="utf-8")
            # Adding two readings in a row preserves every damaged line exactly once.
            record_readings(path, "claude", [reading(T + 10, left=60)], [])
            archive = load_readings(path)
            record_readings(path, "codex", [dict(reading(T + 20, left=55), provider="codex")], [], existing_readings=archive)
            raw_lines = rfile.read_text(encoding="utf-8").splitlines()
            for line in damaged:
                self.assertEqual(raw_lines.count(line), 1, f"lost or duplicated: {line}")
            self.assertEqual(len(load_readings(path)), 3)

            # A file containing only damaged lines keeps them when the first valid reading arrives.
            only_bad = Path(folder) / "only_bad"
            only_bad.mkdir()
            bad_file = only_bad / "readings.jsonl"
            bad_file.write_text(damaged[0] + "\n", encoding="utf-8")
            record_readings(only_bad, "gemini", [dict(reading(T, left=80), provider="gemini")], [])
            lines = bad_file.read_text(encoding="utf-8").splitlines()
            self.assertIn(damaged[0], lines)
            self.assertEqual(len(load_readings(only_bad)), 1)

    def test_no_reading_hints_reflect_automatic_sources(self):
        rows = {row["label"]: row["detail"] for row in analyze_now({}, {}, {}, T)["allowance"]}
        codex_hint = " ".join(rows["ChatGPT 5 hours"])
        gemini_hint = " ".join(rows["Gemini 5 hours"])
        self.assertIn("Codex logs its own limits", codex_hint)
        self.assertIn("T3 Code", codex_hint)
        self.assertIn("python -m usagenotes reading codex", codex_hint)
        self.assertIn("T3 Code saves this automatically", gemini_hint)
        self.assertIn("python -m usagenotes reading gemini", gemini_hint)

    def test_warm_runs_skip_rewriting_unchanged_caches(self):
        from usagenotes.__main__ import main as cli_main
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            claude = root / "claude" / "demo"
            claude.mkdir(parents=True)
            log = claude / "s1.jsonl"
            stamp = dt.datetime.fromtimestamp(T - 60, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            log.write_text(json.dumps({
                "type": "assistant", "timestamp": stamp, "cwd": "/work/demo",
                "message": {
                    "id": "m1", "model": "claude-sonnet-4-5",
                    "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/work/demo/a.py"}}],
                    "usage": {"input_tokens": 10, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 200, "output_tokens": 50},
                },
            }) + "\n", encoding="utf-8")
            os.utime(log, (T - 60, T - 60))
            data_dir = root / "data"
            argv = [
                "--data-dir", str(data_dir), "--claude-dir", str(root / "claude"),
                "--codex-dir", str(root / "none"), "--t3-dir", str(root / "none"),
                "--gemini-dir", str(root / "none"), "--no-gh", "--no-notes", "--now", str(T),
            ]
            import contextlib, io
            with contextlib.redirect_stdout(io.StringIO()):
                cli_main(argv)
            cache_names = (
                "cache.json", "actions_cache.json", "gemini_actions_cache.json",
                "claude_repeats_cache.json", "gemini_repeats_cache.json",
            )
            before = {name: (data_dir / name).stat().st_mtime_ns for name in cache_names}
            with contextlib.redirect_stdout(io.StringIO()):
                cli_main(["plan", *argv])
            after = {name: (data_dir / name).stat().st_mtime_ns for name in cache_names}
            self.assertEqual(before, after)
            # Deleting the log must prune and rewrite the caches.
            log.unlink()
            with contextlib.redirect_stdout(io.StringIO()):
                cli_main(argv)
            cache_obj = json.loads((data_dir / "cache.json").read_text(encoding="utf-8"))
            self.assertEqual(cache_obj["files"], {})
            act_obj = json.loads((data_dir / "actions_cache.json").read_text(encoding="utf-8"))
            self.assertEqual(act_obj["files"], {})
            rep_obj = json.loads((data_dir / "claude_repeats_cache.json").read_text(encoding="utf-8"))
            self.assertEqual(rep_obj["files"], {})
