"""What your own past requests teach: what to stop saying and what to say instead.

Reads Claude Code logs, keeps only messages a person typed, and compares the chats they started.
Offline and read-only. Text is only written when --html, --open, or --sample saves a page
(short scrubbed quotes unless --no-examples is passed).
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import time
import webbrowser
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from .cache import atomic_write_text
from .check import (_EDIT_VERB_RE, check_message, find_vague_words, has_file_or_project, has_finish_line,
                    is_question, safe_write)
from .coach_page import render_page
from .parsers import _extract_claude_user_text, _parse_iso_ts
from .privacy import is_injected_noise, project_name_from_cwd, sanitize_label
from .reread import claude_cache_write_weighted_tokens, claude_weight

MIN_GROUP = 5  # fewer chats on either side and no comparison is shown
EXAMPLE_CHARS = 100

# key from check_message -> (what to stop, what to say instead)
HABITS = {
    "open_words": (
        'Open-ended asks ("improve it", "all the fixes it needs", "continue")',
        "Name the one change: \"On the <screen or file>, make <X> do <Y>.\" "
        "Not sure what to change? Ask first: \"List the 5 biggest problems. Change nothing yet.\"",
    ),
    "no_finish": (
        "No finish line, so the agent decides when to stop",
        "End with \"Done when <something you can check>.\"",
    ),
    "no_file": (
        "Not saying which file, folder or project, so it has to search",
        "Start with where: \"In <project>, <file or screen>: ...\"",
    ),
    "multi_job": (
        "Several separate jobs in one message",
        "Small related ones can stay together. Give each large one its own chat.",
    ),
    "long_paste": (
        "Very long messages or pastes, which are sent again with every later step",
        "Give the file path and line numbers, or only the lines that matter.",
    ),
}
TEMPLATE = (
    "In <project / file / screen>: <the one change you want>.",
    "Done when: <a test, a number, or what you will see>.",
    "Leave alone: <what must not change>.",
    "If something is unclear, ask me before building.",
)
_CORRECTION_RE = re.compile(
    r"^\s*(?:no\b(?!\s+(?:problem|worries|need|rush))|nope\b|wrong\b|that(?:'s|\s+is)\s+(?:not|wrong)|"
    r"that\s+(?:didn't|doesn't)|not\s+what\b|i\s+meant\b|i\s+said\b|still\s+(?:not|broken|wrong|the\s+same)|"
    r"it(?:'s|\s+is)?\s+still\b|you\s+(?:didn't|did\s+not|forgot|missed|broke)\b)",
    re.IGNORECASE,
)
# A file name or path, shown as "[file]" so a quote still reads as a sentence.
_FILE_REF_RE = re.compile(
    r"(?:[A-Za-z]:)?(?:[\w.~-]*[\\/])*[\w-]+(?:\.[\w-]+)*"
    r"\.(?:py|js|jsx|ts|tsx|rs|go|java|cs|cpp|c|h|rb|php|swift|md|txt|json|jsonl|yaml|yml|toml|ini|csv|sql|db|"
    r"html|css|sh|ps1|cmd|log|png|jpg|jpeg|webp|pdf)\b",
    re.IGNORECASE,
)
# Blocks and notes that the app adds around what was typed.
_ADDED_RE = re.compile(
    r"<system-reminder>.*?</system-reminder>|<t3_context\b.*?</t3_context>|"
    r"^\[(?:Attached|User attached|File:)[^\n]*(?:\]|$)",
    re.DOTALL | re.MULTILINE,
)
# Reports that arrive as if they were messages: finished helpers, pull request updates.
_AUTOMATIC = ("[Request interrupted", "Delegated task", "Update on pull request")


def typed_text(row: dict[str, Any]) -> tuple[str, bool] | None:
    """(text, may_open_a_job) for a message a person typed; None for anything a program wrote."""
    if (row.get("type") != "user" or row.get("isMeta") or row.get("isSidechain")
            or row.get("isCompactSummary") or row.get("toolUseResult") or row.get("sourceToolUseID")):
        return None
    origin = row.get("turnOrigin")
    if isinstance(origin, dict):
        origin = origin.get("kind")
    if origin in ("task_notification", "harness") or str(row.get("entrypoint") or "").startswith("sdk"):
        return None
    text = _ADDED_RE.sub(" ", _extract_claude_user_text(row.get("message"))).strip()
    opens = True
    if text.startswith("Context handoff"):
        # T3 Code puts the earlier chat first; only the part after the last marker was typed now.
        _, found, text = text.rpartition("\nUser message:\n")
        if not found:
            return None
        text, opens = text.strip(), False
    if (not text or is_injected_noise(text) or text.startswith(_AUTOMATIC)
            or (text.startswith("[T3 Code:") and "not the user" in text[:200])):
        return None
    return text, opens


GAP_TAGS = {"open_words": "open-ended", "no_finish": "no finish line", "no_file": "no file or project",
            "multi_job": "several jobs", "long_paste": "long paste"}


def _parts(usage: dict[str, Any], model: str) -> dict[str, float]:
    def n(key: str) -> int:
        value = usage.get(key)
        return int(value) if isinstance(value, (int, float)) else 0

    detail = usage.get("cache_creation")
    detail = detail if isinstance(detail, dict) else {}
    written = claude_cache_write_weighted_tokens(
        n("cache_creation_input_tokens"), int(detail.get("ephemeral_5m_input_tokens") or 0),
        int(detail.get("ephemeral_1h_input_tokens") or 0))
    w = claude_weight(model) / 1e6
    return {"new": n("input_tokens") * w, "save": written * w,
            "reread": 0.1 * n("cache_read_input_tokens") * w, "out": 5.0 * n("output_tokens") * w}


def read_chats(claude_dir: Path, now: float, days: int = 30) -> list[dict[str, Any]]:
    """One entry per chat begun in the window: its typed messages and what the whole chat used."""
    cutoff = now - days * 86400
    chats: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()  # resumed chats copy earlier rows into a new file
    replies: dict[str, tuple[str, dict[str, float]]] = {}  # message id -> (chat, units by part)
    files = [*claude_dir.glob("*/*.jsonl"), *claude_dir.glob("*/*/subagents/**/*.jsonl")]

    def stamp(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    for path in sorted((p for p in files if stamp(p) >= cutoff), key=stamp):
        parts = path.relative_to(claude_dir).parts
        session = parts[1] if len(parts) > 2 else path.stem
        chat = chats.setdefault(session, {"messages": [], "units": 0.0, "project": None, "start": None})
        try:
            handle = open(path, "rb")
        except OSError:
            continue
        with handle:
            for line in handle:
                if b'"usage"' not in line and b'"user"' not in line:
                    continue
                # Tool results are most of a log and never typed by a person. Quoted text inside a
                # message is escaped, so it cannot look like this key.
                if b'"tool_use_id"' in line and b'"type":"assistant"' not in line:
                    continue
                try:
                    row = json.loads(line.decode("utf-8", errors="ignore"))
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                ts = _parse_iso_ts(row.get("timestamp"))
                if ts is None or ts > now:
                    continue
                if chat["start"] is None or ts < chat["start"]:
                    chat["start"] = ts
                if chat["project"] is None and row.get("cwd"):
                    chat["project"] = project_name_from_cwd(row.get("cwd"))
                message = row.get("message")
                if row.get("type") == "assistant" and isinstance(message, dict):
                    mid, usage = message.get("id"), message.get("usage")
                    if mid and isinstance(usage, dict):
                        # One reply spans several rows and the counts grow: keep the fullest.
                        parts_now = _parts(usage, str(message.get("model") or ""))
                        owner, most = replies.get(mid, (session, parts_now))
                        replies[mid] = (owner, {k: max(v, most[k]) for k, v in parts_now.items()})
                    continue
                typed = typed_text(row)
                key = str(row.get("uuid") or f"{session}:{ts}")
                if typed and key not in seen:
                    seen.add(key)
                    chat["messages"].append((ts, *typed))
    for owner, used in replies.values():
        chat = chats[owner]
        chat["units"] += sum(used.values())
        split = chat.setdefault("split", dict.fromkeys(used, 0.0))
        for key, value in used.items():
            split[key] += value
    for chat in chats.values():
        chat["messages"].sort(key=lambda m: m[0])
    return [c for c in chats.values() if c["messages"] and c["units"] > 0 and c["start"] >= cutoff]


def _corrected(chat: dict[str, Any]) -> bool:
    return any(_CORRECTION_RE.search(text.replace("\u2019", "'")) for _, text, _ in chat["messages"][1:])


def _group(chats: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "chats": len(chats),
        "median_units": statistics.median(c["units"] for c in chats) if chats else 0.0,
        "corrected_pct": round(100.0 * sum(map(_corrected, chats)) / len(chats)) if chats else 0,
    }


def _excerpt(text: str) -> str:
    """A short, scrubbed piece of one request. Never the whole of a long one."""
    # Logs can hold half of an emoji, which cannot be written to a file.
    text = text.encode("utf-8", errors="replace").decode("utf-8")
    return sanitize_label(_FILE_REF_RE.sub("[file]", text), max_len=EXAMPLE_CHARS).replace("\u2026", "...")


def _weeks(opened: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_monday: dict[date, list[bool]] = {}
    for chat in opened:
        day = date.fromtimestamp(chat["start"])
        by_monday.setdefault(day - timedelta(days=day.weekday()), []).append(not chat["issues"])
    return [{"label": f"{monday:%b} {monday.day}", "chats": len(flags), "clear_pct": round(100 * sum(flags) / len(flags))}
            for monday, flags in sorted(by_monday.items())]


def _worth_copying(text: str, projects: set[str]) -> bool:
    """Says the change, where, and when it is done. A missing gap alone is not enough."""
    return (40 <= len(text) <= 600 and bool(_EDIT_VERB_RE.search(text)) and not is_question(text)
            and has_file_or_project(text, projects) and has_finish_line(text) and not find_vague_words(text))


def _good(opened: list[dict[str, Any]], projects: set[str], count: int = 3) -> list[str]:
    """Requests worth copying that never needed a correction. Cheapest first."""
    picks = [c for c in opened
             if not c["issues"] and not _corrected(c) and _worth_copying(c["messages"][0][1], projects)]
    return [_excerpt(c["messages"][0][1]) for c in sorted(picks, key=lambda c: c["units"])[:count]]


def analyze(chats: list[dict[str, Any]], days: int) -> dict[str, Any]:
    """Count each habit in the opening requests and compare the chats with and without it."""
    projects = {c["project"] for c in chats if c["project"] and c["project"] != "unknown"}
    opened = [c for c in chats if c["messages"][0][2]]
    for chat in opened:
        chat["issues"] = set(check_message(chat["messages"][0][1], {}, [], projects)["issue_keys"])
    habits = []
    for key, (stop, say) in HABITS.items():
        with_it = [c for c in opened if key in c["issues"]]
        if not with_it:
            continue
        without = [c for c in opened if key not in c["issues"]]
        a, b = _group(with_it), _group(without)
        enough = len(with_it) >= MIN_GROUP and len(without) >= MIN_GROUP and b["median_units"] > 0
        dearest = sorted(with_it, key=lambda c: -c["units"])[:2]
        habits.append({
            "key": key, "stop": stop, "say": say, "chats": len(with_it),
            "ratio": a["median_units"] / b["median_units"] if enough else None,
            "corrected_pct": a["corrected_pct"] if enough else None,
            "corrected_pct_without": b["corrected_pct"] if enough else None,
            "examples": [_excerpt(c["messages"][0][1]) for c in dearest],
        })
    # Habits that go with dearer chats first, then the most frequent.
    habits.sort(key=lambda h: (-max((h["ratio"] or 1.0) - 1.0, 0.0) * h["chats"], -h["chats"]))
    total = sum(c["units"] for c in chats)
    split: dict[str, float] = dict.fromkeys(("new", "save", "reread", "out"), 0.0)
    for chat in chats:
        for key, value in (chat.get("split") or {}).items():
            split[key] += value
    heaviest = [{
        "share_pct": 100.0 * c["units"] / total, "project": c["project"] or "unknown",
        "messages": len(c["messages"]), "text": _excerpt(c["messages"][0][1]),
        "gaps": [GAP_TAGS[k] for k in HABITS if k in c["issues"]],
    } for c in sorted(opened, key=lambda c: -c["units"])[:5]]
    return {
        "split": split,
        "heaviest": heaviest,
        "weeks": _weeks(opened),
        "good": _good(opened, projects),
        "days": days,
        "chats": len(opened),
        "messages": sum(len(c["messages"]) for c in chats),
        "corrected": sum(map(_corrected, chats)),
        "clear": sum(1 for c in opened if not c["issues"]),
        "habits": habits,
    }


def _n(count: int, word: str) -> str:
    return f"{count:,} {word}{'' if count == 1 else 's'}"


def coach_lines(result: dict[str, Any], examples: bool = True) -> list[str]:
    if not result["chats"]:
        return [f"No chats that you started were found in the Claude Code logs of the last {result['days']} days.",
                "", "A request that works:", *(f"  {line}" for line in TEMPLATE)]
    out = [
        f"Your requests, last {result['days']} days (Claude Code logs): "
        f"{_n(result['chats'], 'chat')} you started, {_n(result['messages'], 'message')} you typed.",
        f"{result['clear']} opening {'request' if result['clear'] == 1 else 'requests'} had none of the gaps below; "
        f"you had to correct the agent in {_n(result['corrected'], 'chat')}.",
        "This compares different jobs. Big jobs are often asked for loosely, so it is not proof.",
    ]
    for number, habit in enumerate(result["habits"], 1):
        out += ["", f"{number}. Stop: {habit['stop']}"]
        seen = f"   In {habit['chats']} of {_n(result['chats'], 'chat')}."
        if habit["ratio"] is not None:
            seen += (f" A typical one used {habit['ratio']:.1f}x as much as one without."
                     if habit["ratio"] > 1.1 else " In your chats these did not use more than the others.")
            if habit["corrected_pct"] > habit["corrected_pct_without"]:
                seen += f" Corrected in {habit['corrected_pct']}% vs {habit['corrected_pct_without']}%."
        out += [seen, f"   Say: {habit['say']}"]
        if examples:
            out += [f'   You wrote: "{text}"' for text in habit["examples"]]
    out += ["", "A request that works (copy and fill in):", *(f"  {line}" for line in TEMPLATE)]
    out += ["", "See it as a page, with a box that grades a request as you type: python -m usagenotes coach --open"]
    out += ['Check a draft before sending it: python -m usagenotes check "your message"']
    return out


def coach_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m usagenotes coach",
        description=(
            "What to stop saying and what to say instead, from your own past requests "
            "(offline; reads logs only; saves a page only with --html, --open, or --sample)."
        ),
    )
    parser.add_argument("--days", type=int, default=30, help="Lookback window in days (default: 30)")
    parser.add_argument("--no-examples", action="store_true", help="Do not quote your own messages")
    parser.add_argument("--claude-dir", type=Path, default=Path.home() / ".claude" / "projects")
    parser.add_argument("--html", action="store_true", help="Save the coach as a web page")
    parser.add_argument("--open", action="store_true", help="Save the web page and open it")
    parser.add_argument("--sample", action="store_true", help="Web page from invented chats, safe to show others")
    parser.add_argument("--data-dir", type=Path, default=Path(__file__).resolve().parent.parent / "data")
    parser.add_argument("--now", type=float, default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    now = time.time() if args.now is None else args.now
    if args.sample:
        chats = sample_chats(now)
    else:
        chats = read_chats(args.claude_dir, now, args.days)
    result = analyze(chats, args.days)
    if not (args.html or args.open or args.sample):
        safe_write(sys.stdout, "\n".join(coach_lines(result, examples=not args.no_examples)))
        return 0
    projects = [c["project"] for c in chats if c["project"] and c["project"] != "unknown"]
    path = args.data_dir / ("sample-coach.html" if args.sample else "coach.html")
    args.data_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, render_page(result, projects, examples=not args.no_examples, sample=args.sample))
    safe_write(sys.stdout, f"Coach page: {path}")
    if args.open:
        webbrowser.open(path.resolve().as_uri())
    return 0


def sample_chats(now: float) -> list[dict[str, Any]]:
    """Invented chats for a page that shows nothing about anyone."""
    rows = (
        ("BirdLog", "make my app better", 9.0, "no, that is not what I meant"),
        ("BirdLog", "continue", 7.5, None),
        ("BirdLog", "In app/search.py, make search ignore capital letters. Done when the tests pass.", 1.2, None),
        ("TrailMap", "improve the map screen", 6.0, "still not right"),
        ("TrailMap", "In map.ts, keep the zoom level after a reload. Done when a reload shows the same view.", 1.5, None),
        ("TrailMap", "can you do the next task", 4.0, None),
        ("Pantry", "Fix the crash when the list is empty", 2.0, None),
        ("Pantry", "In list.py, add a sort by date button. Done when the newest item shows first.", 1.8, None),
        ("Pantry", "make it look nicer", 5.0, None),
        ("Pantry", "In README.md, add install steps for Windows. Done when a new user can follow them.", 0.8, None),
        ("BirdLog", "In export.py, fix the date format in the CSV. Done when it shows year first.", 0.9, None),
        ("TrailMap", "fix all the things it needs", 8.0, None),
    )
    chats = []
    for number, (project, request, units, follow) in enumerate(rows):
        start = now - (25 - 2 * number) * 86400
        messages = [(start, request, True)] + ([(start + 60, follow, True)] if follow else [])
        split = {"reread": units * 0.55, "save": units * 0.25, "out": units * 0.18, "new": units * 0.02}
        chats.append({"project": project, "start": start, "units": units, "messages": messages, "split": split})
    return chats
