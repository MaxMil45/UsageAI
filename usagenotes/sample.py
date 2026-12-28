"""A report made from invented logs, so anyone can look before using their own (`python -m usagenotes sample`)."""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import io
import json
import random
import tempfile
import time
import webbrowser
from pathlib import Path
from typing import Any, Callable

NOTICE = "Sample report. Every project, chat and number here is invented."

# project, title, first request, model, files, steps, hours ago
CHATS = [
    ("RecipeBox", "Fix the empty search page", "In src/search.py, show a message when nothing is found. Done when the search tests pass.", "claude-sonnet-5-6", ["src/search.py", "tests/test_search.py"], 14, 1.2),
    ("TrailMap", "Improve the map", "Improve the map and make it nicer", "claude-opus-5-6", ["src/map.ts", "src/tiles.ts", "src/route.ts", "README.md"], 60, 2.4),
    ("RecipeBox", "Add a shopping list", "Add a shopping list page in src/list.py that adds up ingredients. Keep the current style. Done when tests/test_list.py passes.", "claude-opus-5-6", ["src/list.py", "src/units.py", "tests/test_list.py"], 38, 27.0),
    ("TrailMap", "Speed up the route search", "Find why src/route.ts is slow on long walks and fix it. Done when the 50 km test takes under a second.", "claude-opus-5-6", ["src/route.ts", "src/graph.ts", "tests/route.test.ts"], 46, 52.0),
    ("PlantDiary", "Continue", "continue", "claude-sonnet-5-6", ["app/diary.py", "app/photos.py", "app/remind.py"], 72, 75.0),
    ("PlantDiary", "Remind me to water", "In app/remind.py, add a weekly reminder. Done when tests/test_remind.py passes.", "claude-sonnet-5-6", ["app/remind.py", "tests/test_remind.py"], 18, 98.0),
    ("RecipeBox", "Import recipes from a file", "Read recipes from a CSV file in src/load.py and skip broken rows. Done when the tests pass.", "claude-opus-5-6", ["src/load.py", "tests/test_load.py"], 30, 122.0),
    ("TrailMap", "Print a walk", "Add a print view for one walk in src/print.ts. Done when it fits on one page.", "claude-sonnet-5-6", ["src/print.ts", "src/map.ts"], 22, 147.0),
    ("PlantDiary", "Photo upload fails", "Uploading a photo over 10 MB fails in app/photos.py. Fix it and add a test.", "claude-opus-5-6", ["app/photos.py", "tests/test_photos.py"], 26, 171.0),
]


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _chat(n: int, now: float, rng: random.Random) -> tuple[str, list[dict[str, Any]]]:
    project, title, request, model, files, steps, hours = CHATS[n]
    folder = f"/home/sam/{project}"
    session = f"5a3b1e{n:02d}-0000-4000-8000-000000000000"
    start = now - hours * 3600
    rows: list[dict[str, Any]] = [
        {"type": "custom-title", "customTitle": f"{project}: {title}", "sessionId": session},
        {"type": "user", "timestamp": _iso(start), "cwd": folder, "message": {"role": "user", "content": request}},
    ]
    again, added = 0, 21_000  # what a chat starts with, before any work
    file_sizes = {f: rng.randint(1_500, 5_000) for f in files}
    for i in range(steps):
        name = rng.choice(files)
        kind = "Read" if i < len(files) else rng.choice(["Read", "Read", "Edit", "Grep", "Bash", "Bash"])
        given = {
            "Read": {"file_path": f"{folder}/{name}"},
            "Edit": {"file_path": f"{folder}/{name}", "old_string": "a = 1", "new_string": "a = 2\n" * rng.randint(10, 60)},
            "Grep": {"pattern": "total", "path": folder},
            "Bash": {"command": rng.choice(["python -m unittest", "git status", "git diff"])},
        }[kind]
        size = file_sizes[name] if kind == "Read" else {"Edit": 150, "Grep": rng.randint(300, 1_500), "Bash": rng.randint(200, 2_500)}[kind]
        rows.append({
            "type": "assistant", "timestamp": _iso(start + 60 + i * 45), "cwd": folder,
            "message": {
                "id": f"sample-{n}-{i}", "model": model,
                "content": [{"type": "tool_use", "id": f"call-{n}-{i}", "name": kind, "input": given}],
                "usage": {"input_tokens": 4, "cache_creation_input_tokens": added,
                          "cache_read_input_tokens": again, "output_tokens": rng.randint(150, 1_400)},
            },
        })
        # The same file always has the same text, so reading it twice counts as a repeat.
        text = f"{name if kind == 'Read' else i} " + "made up " * (size // 2)
        rows.append({
            "type": "user", "timestamp": _iso(start + 70 + i * 45), "cwd": folder,
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"call-{n}-{i}", "content": text}]},
        })
        again += added
        added = size + rng.randint(200, 900)
    return f"{project}/{session}.jsonl", rows


def sample_main(argv: list[str], run: Callable[[list[str]], int], record: Callable[[list[str]], int], data_dir: Path) -> int:
    parser = argparse.ArgumentParser(prog="python -m usagenotes sample", description="Write a sample report from invented logs. Your own logs are not read.")
    parser.add_argument("--open", action="store_true", help="Open the sample report in your browser")
    parser.add_argument("--data-dir", type=Path, default=data_dir)
    args = parser.parse_args(argv)
    now = time.time()
    rng = random.Random(7)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for n in range(len(CHATS)):
            name, rows = _chat(n, now, rng)
            path = root / "claude" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        dirs = ["--data-dir", str(root / "data"), "--claude-dir", str(root / "claude"),
                "--codex-dir", str(root / "none"), "--t3-dir", str(root / "none" / "none")]
        for ago, session, week in ((2.0, 88, 74), (0.1, 57, 71)):
            with contextlib.redirect_stdout(io.StringIO()):
                record(["claude", "--session-left", str(session), "--session-resets-in", f"{ago + 2.1:.1f}h",
                        "--week-left", str(week), "--week-resets-in", f"{ago + 70:.1f}h", "--now", str(now - ago * 3600), *dirs])
        report = [*dirs, "--gemini-dir", str(root / "none"), "--no-gh", "--no-notes", "--now", str(now)]
        with contextlib.redirect_stdout(io.StringIO()):
            run(report)
        # Say how most of the finished chats turned out, as `mark` does.
        jobs = [json.loads(line) for line in (root / "data" / "jobs.jsonl").read_text(encoding="utf-8").splitlines()]
        (root / "data" / "marks.json").write_text(json.dumps({
            job["job_id"]: {"verdict": "not-useful" if job["title"].endswith("Continue") else "useful", "note": "", "marked_at": ""}
            for job in jobs if not job["title"].endswith("Improve the map")
        }), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            run(report)
        html = (root / "data" / "report.html").read_text(encoding="utf-8")
    html = html.replace("<body>", f"<body><p class='sample'>{NOTICE}</p>", 1)
    out = args.data_dir / "sample-report.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    print(f"\n{NOTICE}\nIt is saved at {out}")
    if args.open:
        webbrowser.open(out.resolve().as_uri())
    return 0
