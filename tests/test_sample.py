"""The sample report must use invented logs only."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from usagenotes.__main__ import main
from usagenotes.sample import CHATS, NOTICE


class SampleTests(unittest.TestCase):
    def test_sample_reads_only_invented_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, out = Path(tmp) / "home", Path(tmp) / "out"
            real = home / ".claude" / "projects" / "Mine"
            real.mkdir(parents=True)
            (real / "a.jsonl").write_text('{"type":"custom-title","customTitle":"PrivateThing: secret"}\n', encoding="utf-8")
            with mock.patch.object(Path, "home", return_value=home), contextlib.redirect_stdout(io.StringIO()) as said:
                self.assertEqual(main(["sample", "--data-dir", str(out)]), 0)
            html = (out / "sample-report.html").read_text(encoding="utf-8")
            self.assertEqual([p.name for p in out.iterdir()], ["sample-report.html"])
        self.assertIn(NOTICE, html)
        self.assertIn(NOTICE, said.getvalue())
        self.assertNotIn("PrivateThing", html)
        for project, title, *_ in CHATS:
            self.assertIn(f"{project}: {title}", html)
        self.assertIn("<td>RecipeBox</td>", html)


if __name__ == "__main__":
    unittest.main()
