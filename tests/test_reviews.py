import argparse
import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from usagenotes.reviews import _fault, load_reviews, review_lines, review_main, save_review, summarize

NOW = 1_800_000_000.0


def fault(kind="edge-case", found="review", note="empty list"):
    return {"kind": kind, "found": found, "note": note}


class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = review_main([*argv, "--data-dir", str(self.dir)], self.dir, NOW)
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def test_a_later_fault_is_added_and_nothing_is_lost(self):
        save_review(self.dir, "Demo#1", NOW, "Model A", "merged", True, [fault()])
        save_review(self.dir, "demo#1", NOW, faults=[fault("build", "after-merge", "zip failed"), fault()])
        (row,) = load_reviews(self.dir)
        self.assertEqual((row["model"], row["result"], row["seen"]), ("Model A", "merged", True))
        self.assertEqual([f["kind"] for f in row["faults"]], ["edge-case", "build"])

    def test_first_review_needs_a_model(self):
        with self.assertRaises(ValueError):
            save_review(self.dir, "Demo#1", NOW)
        self.assertEqual(load_reviews(self.dir), [])

    def test_a_damaged_file_is_read_but_never_overwritten(self):
        save_review(self.dir, "Demo#1", NOW, "Model A")
        path = self.dir / "reviews.jsonl"
        path.write_text(path.read_text(encoding="utf-8") + "{broken\n", encoding="utf-8")
        before = path.read_bytes()
        self.assertEqual(len(load_reviews(self.dir)), 1)
        code, _, err = self.run_cli("Demo#2", "--model", "Model A")
        self.assertEqual(code, 2)
        self.assertIn("cannot be read", err)
        self.assertEqual(path.read_bytes(), before)

    def test_advice_needs_two_changes_not_two_faults(self):
        save_review(self.dir, "Demo#1", NOW, "Model A", faults=[fault(note="one"), fault(note="two")])
        self.assertEqual(summarize(load_reviews(self.dir))["ask"], [])
        save_review(self.dir, "Demo#2", NOW, "Model B", faults=[fault(note="three")])
        s = summarize(load_reviews(self.dir))
        self.assertEqual([(a["kind"], a["jobs"]) for a in s["ask"]], [("edge-case", 2)])
        self.assertEqual(s["kinds"][0]["example"], "three")

    def test_counts_per_model(self):
        save_review(self.dir, "Demo#1", NOW, "Model A", "merged", True)
        save_review(self.dir, "Demo#2", NOW, "Model A", "undone", False, [fault(found="after-merge")])
        save_review(self.dir, "Demo#3", NOW, "Model A", "dropped")
        save_review(self.dir, "Demo#4", NOW, "Model A", "merged")
        s = summarize(load_reviews(self.dir))
        self.assertEqual(s["models"], [{"model": "Model A", "jobs": 4, "clean": 2, "late": 1, "undone": 1, "seen": 1}])
        self.assertEqual(s["not_seen"], ["Demo#4"])
        self.assertIn("too few to judge", "\n".join(review_lines(s)))

    def test_private_text_is_removed_from_notes(self):
        row = save_review(self.dir, "Demo#1", NOW, "Model A", faults=[fault(note="mail someone@example.com failed")])
        self.assertNotIn("someone@example.com", str(row))

    def test_command_checks_its_input(self):
        for argv in (["Demo"], ["Demo#0", "--model", "A"], ["--model", "A"], ["Demo#1", "--model", "A", "--fault", "odd:review:x"]):
            self.assertEqual(self.run_cli(*argv)[0], 2, argv)
        self.assertFalse((self.dir / "reviews.jsonl").exists())
        for raw in ("wording:review", "wording:review: ", "wording:nobody:x"):
            with self.assertRaises(argparse.ArgumentTypeError):
                _fault(raw)
        self.assertEqual(_fault("wording:review:said a: b")["note"], "said a: b")

    def test_command_saves_and_shows(self):
        self.assertIn("No reviews yet", self.run_cli()[1])
        code, out, _ = self.run_cli("Demo#1", "--model", "Model A", "--result", "merged", "--no-seen", "--fault", "build:tests:no zip")
        self.assertEqual((code, out), (0, "Saved Demo#1: merged, 1 fault(s), not seen working.\n"))
        self.assertIn("not yet seen working: Demo#1", self.run_cli()[1])


if __name__ == "__main__":
    unittest.main()
