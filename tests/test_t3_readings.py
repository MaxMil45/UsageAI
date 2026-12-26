"""Readings T3 Code saved (made-up figures)."""

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from usagenotes.readings import current_state, load_readings, read_t3_reading, sync_t3

NOW = 1_800_000_000.0
HOUR = 3600


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


class T3Readings(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.t3, self.data = self.root / "userdata", self.root / "data"
        (self.root / "caches").mkdir()

    def save(self, used=40, week=20, at=NOW, reset=NOW + 2 * HOUR, name="claudeAgent.json", ids=("five_hour", "seven_day")):
        windows = [
            {"id": ids[0], "usedPercent": used, **({"resetsAt": iso(reset)} if reset else {})},
            {"id": ids[1], "usedPercent": week, "resetsAt": iso(NOW + 48 * HOUR)},
            {"id": "other-model", "usedPercent": 99, "resetsAt": iso(NOW + HOUR)},
        ]
        body = {"account": "someone@example.com", "usageLimits": {"checkedAt": iso(at), "windows": windows}}
        (self.root / "caches" / name).write_text(json.dumps(body), encoding="utf-8")

    def sync(self, now=NOW, steps=()):
        return sync_t3(self.data, self.t3, "claude", list(steps), now)

    def test_each_provider_reads_its_own_windows(self):
        for provider, name, ids in (
            ("claude", "claudeAgent.json", ("five_hour", "seven_day")),
            ("codex", "codex.json", ("primary", "secondary")),
            ("gemini", "antigravity.json", ("gemini-5h", "gemini-weekly")),
        ):
            self.save(name=name, ids=ids, used=38.19)
            got = read_t3_reading(self.t3, provider, NOW)
            self.assertEqual((got["session_left"], got["week_left"]), (61.8, 80), provider)
            self.assertEqual(got["session_resets_at"], NOW + 2 * HOUR)

    def test_reading_feeds_the_estimate_and_stores_no_account(self):
        self.save(at=NOW - 60)
        steps = [(NOW - HOUR, 400.0), (NOW - 30, 50.0)]
        state = current_state(self.sync(steps=steps), steps, NOW)
        self.assertEqual(state["used_pct"], 45.0)
        self.assertNotIn("example.com", (self.data / "readings.jsonl").read_text(encoding="utf-8"))

    def test_missing_broken_or_odd_files_are_ignored(self):
        self.assertEqual(self.sync(), [])
        path = self.root / "caches" / "claudeAgent.json"
        for text in ("", "{half", "[]", "null", '{"usageLimits": null}', '{"usageLimits": {"checkedAt": "x", "windows": []}}',
                     '{"usageLimits": {"checkedAt": "2027-01-15T00:00:00Z", "windows": [1]}}'):
            path.write_text(text, encoding="utf-8")
            self.assertEqual(self.sync(), [], text)
        path.write_bytes(b"\xff\xfe\x00")
        self.assertEqual(self.sync(), [])
        self.save(at=NOW + HOUR)  # a clock that is ahead
        self.assertEqual(self.sync(), [])
        for bad in (None, "40", True, -1):
            self.save(used=bad, week=bad)
            self.assertEqual(self.sync(), [], repr(bad))

    def test_ended_session_keeps_only_the_week(self):
        self.save(reset=NOW - HOUR)
        got = self.sync()[0]
        self.assertNotIn("session_left", got)
        self.assertEqual(got["week_left"], 80)

    def test_over_the_limit_and_unused_without_reset(self):
        self.save(used=104)
        self.assertEqual(self.sync()[0]["session_left"], 0)
        self.save(used=0, reset=None)
        self.assertEqual(read_t3_reading(self.t3, "claude", NOW)["session_left"], 100)

    def test_every_check_is_kept_once_but_only_latest_per_session_calibrates(self):
        for i, used in enumerate((10, 20, 30)):
            self.save(used=used, at=NOW + i * 60, reset=NOW + 2 * HOUR + i)
            self.sync(now=NOW + i * 60)
            self.sync(now=NOW + i * 60)
        self.assertEqual([r["session_left"] for r in load_readings(self.data)], [90, 80, 70])
        self.save(used=5, at=NOW + 3 * HOUR, reset=NOW + 7 * HOUR)
        self.assertEqual(len(self.sync(now=NOW + 3 * HOUR)), 2)

    def test_hand_entered_readings_are_never_replaced(self):
        self.data.mkdir()
        manual = {"provider": "claude", "at": NOW - 60, "source": "manual", "session_left": 55, "session_resets_at": NOW + 2 * HOUR}
        (self.data / "readings.jsonl").write_text(json.dumps(manual) + "\n", encoding="utf-8")
        self.save()
        self.assertEqual([r["source"] for r in self.sync()], ["manual", "t3"])


if __name__ == "__main__":
    unittest.main()
