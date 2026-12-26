"""Which project a job belongs to. All names are made up."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from usagenotes.analyze import _project_from_title, _repo_name, _resolve_project, build_jobs

KNOWN = {"widgetapp": "WidgetApp", "chess_club": "Chess_Club", "shop-web": "shop-web", "shop-api": "shop-api"}


def resolve(title, folders=None, **more):
    args = dict(folder_counts=folders, tied_prs=[], t3_project=None, cwd_project=None, total_tool_calls=20,
                orch_tool_calls=0, child_count=0, canonical=KNOWN)
    return _resolve_project(title=title, **{**args, **more})


class ProjectTests(unittest.TestCase):
    def test_title_names_the_project(self) -> None:
        self.assertEqual(_project_from_title("WidgetApp: fix the menu", KNOWN), "WidgetApp")
        self.assertEqual(_project_from_title("chess: faster start", KNOWN), "Chess_Club")

    def test_unsure_titles_are_left_alone(self) -> None:
        for title in (None, "", ":", "WidgetApp fix", "Shop: two fit", "Widget: only part of a word", "Research: WidgetApp"):
            self.assertIsNone(_project_from_title(title, KNOWN), title)

    def test_title_comes_before_folders_it_only_read(self) -> None:
        self.assertEqual(resolve("WidgetApp: new page", {"shop-web": 9, "WidgetApp": 2}), ("WidgetApp", "title"))
        self.assertEqual(resolve("New page", {"shop-web": 9, "WidgetApp": 2}), ("shop-web", "folders"))
        self.assertEqual(resolve("New page"), (None, "unknown"))

    def test_managing_other_jobs_is_still_orchestration(self) -> None:
        self.assertEqual(resolve("WidgetApp: run it all", child_count=3)[0], "Orchestration")

    def test_folder_and_its_repository_count_as_one(self) -> None:
        now = 1_800_000_000.0
        msg = dict(ts=now - 60, units=1.0, units_cr=0.0, model="m", kind="writing", effort=None, session_id="s1",
                   input=1, cache_read=0, cache_create=0, output=1)
        claude = {"msgs": [msg], "sessions": {"s1": {"folder_counts": {"widget-engine": 5}, "title": "Tidy up"}}}
        for url in ("https://github.com/demo/WidgetApp.git", "git@github.com:demo/WidgetApp.git",
                    "https://github.com/demo/WidgetApp"):
            with self.subTest(url), tempfile.TemporaryDirectory() as td:
                folder = Path(td) / "widget-engine"
                (folder / ".git").mkdir(parents=True)
                (folder / ".git" / "config").write_text(f'[core]\n\tbare = false\n[remote "origin"]\n\turl = {url}\n')
                t3 = {"project_names": ["widget-engine"],
                      "projects": [{"title": "widget-engine", "workspace_root": str(folder)}]}
                jobs = build_jobs(claude, {}, None, t3, now - 3600, now, {}, {})
                self.assertEqual([j["project"] for j in jobs], ["WidgetApp"])

    def test_folder_without_a_repository_keeps_its_name(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(_repo_name(td))
        self.assertIsNone(_repo_name(""))


if __name__ == "__main__":
    unittest.main()
