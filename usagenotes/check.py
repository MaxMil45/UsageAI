"""Check a draft message before sending it to an AI agent (offline, private, stdlib only)."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .actions import CHARS_PER_TOKEN, MIN_CHATS, OPENINGS, load_actions, opening_of
from .analyze import build_snapshot
from .cache import load_cache, save_cache
from .gh_prs import load_merged_prs
from .insights import fmt_share
from .parsers import load_antigravity_data, load_claude_data, load_codex_data
from .plan import STOP_AT, build_plan
from .readings import claude_steps, codex_steps, gemini_steps, sync_claude, sync_gemini, sync_t3
from .t3_db import load_t3_metadata

MAX_LINES = 12
LONG_PASTE_CHARS = 3_000
LONG_PASTE_LINES = 60
SMALL_REQUEST_CHARS = 160
MAX_DRAFT_TEXT = 120
MAX_QUOTED_OPEN = 4

# Linear regexes only (no nested quantifiers or wide wildcards) so 200k-char inputs stay fast.
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_OPEN_PHRASE_RE = re.compile(
    r"\b(?:"
    r"continue|carry\s+on|keep\s+going|improve|"
    r"make\s+it\s+(?:better|the\s+best)|"
    r"next\s+(?:step|task|thing)s?|"
    r"what(?:'s|\s+is)\s+next|"
    r"what\s+should\s+(?:we|i)\s+(?:do\s+)?next|"
    r"whatever|anything|everything"
    r")\b",
    re.IGNORECASE,
)
_QUESTION_OPEN_WORDS = frozenset({"anything", "everything"})
_FILE_EXT_RE = re.compile(
    r"(?<![\w])[\w.-]+\.(?:"
    r"py|pyw|js|jsx|ts|tsx|mjs|cjs|rs|go|java|kt|cs|cpp|c|h|hpp|rb|php|swift|"
    r"md|txt|json|jsonl|yaml|yml|toml|ini|cfg|csv|tsv|sql|sqlite|db|html|htm|"
    r"css|scss|xml|svg|sh|ps1|cmd|bat|lock|env|log|png|jpg|jpeg|webp|pdf"
    r")(?![\w])",
    re.IGNORECASE,
)
_SPECIAL_FILE_RE = re.compile(
    r"(?<![\w])(?:Makefile|Dockerfile|README|LICENSE|\.gitignore)(?![\w])"
)
_WIN_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|\.\\|\.\.\\)[\w.\-\\]+")
_SLASH_PATH_RE = re.compile(
    r"(?<![\w:/])(?:\./|\.\./)?[\w.\-]+/[\w.\-/]+"
)
_COMMON_SLASH_PAIRS = frozenset(
    {
        "and/or", "or/and", "yes/no", "true/false", "on/off", "in/out",
        "read/write", "up/down", "left/right", "pass/fail", "min/max",
        "input/output", "before/after", "either/or", "he/she", "s/he",
        "w/o", "n/a", "a/b",
    }
)
_TARGET_WORDS = (
    r"(?:the|this|that|my|our|your|a|an|it|same|here|whole|entire|current|main|"
    r"new|old|other|each|every|some|any|small|big|good|bad)"
)
_NAMED_TARGET_AFTER_RE = re.compile(
    rf"\b(?:repo|repository|project|folder|directory|package|module|app)\s+['\"]?"
    rf"(?!{_TARGET_WORDS}\b)([A-Za-z][A-Za-z0-9._-]{{1,40}})\b",
    re.IGNORECASE,
)
_NAMED_TARGET_BEFORE_RE = re.compile(
    rf"\b(?!{_TARGET_WORDS}\b)([A-Za-z][A-Za-z0-9._-]{{1,40}})\s+"
    r"(?:repo|repository|project|folder|directory)\b",
    re.IGNORECASE,
)
_ACTION_VERB_RE = re.compile(
    r"\b(?:fix|add|change|update|refactor|rewrite|remove|delete|implement|write|build|"
    r"create|rename|move|replace|migrate|upgrade|optimize|redesign|overhaul|clean\s+up|"
    r"document|debug|investigate|convert|split|merge|extract|support|enable|disable|"
    r"handle|allow|make|improve|continue|carry\s+on|keep\s+going)\b",
    re.IGNORECASE,
)
_EDIT_VERB_RE = re.compile(
    r"\b(?:fix|add|change|update|refactor|rewrite|remove|delete|implement|write|build|"
    r"create|rename|move|replace|migrate|upgrade|optimize|redesign|overhaul|clean\s+up|"
    r"document|debug|convert|split|merge|extract|improve|continue|carry\s+on|keep\s+going)\b",
    re.IGNORECASE,
)
_BROAD_VERB_RE = re.compile(
    r"\b(?:refactor|rewrite|redesign|overhaul|migrate|upgrade|optimize|improve|"
    r"continue|carry\s+on|keep\s+going|clean\s+up|reorganize|revamp|polish|build|implement)\b",
    re.IGNORECASE,
)
_FINISH_RE = re.compile(
    r"\b(?:"
    r"done\s+when|finish(?:ed)?\s+when|success\s+when|complete\s+when|ready\s+when|"
    r"pass(?:es|ing)?|should\s+(?:return|print|show|output|pass|fail|raise|skip|reject|accept|keep|stay|match|exit|stop)|"
    r"must\s+(?:return|print|show|output|pass|fail|not|keep|stay|match|exit)|"
    r"expected\s*:|output\s*:|result\s*:|goal\s*:|verify|confirm|make\s+sure|check\s+that|"
    r"so\s+that|until|acceptance|criteria|unit\s*tests?\s+pass"
    r")\b",
    re.IGNORECASE,
)
_SMALL_HINT_RE = re.compile(
    r"\b(?:typo|spelling|rename|comment|docstring|format|wording|capitalize|indent|"
    r"whitespace|label|link|explain|summarize|list|show|check|find|count|describe|"
    r"compare|read|print|tell|answer)\b",
    re.IGNORECASE,
)
_QUESTION_START_RE = re.compile(
    r"^\s*(?:what|why|how|where|when|who|which|is|are|does|do|did|can|could|would|should|will)\b",
    re.IGNORECASE,
)
_LIST_ITEM_RE = re.compile(r"^\s*(?:\d+[.)]|[-*•])\s+(.+)")
_INLINE_NUM_SPLIT_RE = re.compile(r"(?:^|\s)\d+[.)]\s+")
_CLAUSE_SPLIT_RE = re.compile(
    r"(?:;\s+|\.\s+|,\s+and\s+|\b(?:also|plus|additionally|separately|meanwhile|another\s+task|second\s+task|and\s+then)\b[,:]?\s*)",
    re.IGNORECASE,
)
_LEADING_VERB_RE = re.compile(
    r"^(?:please\s+|then\s+|next\s+|now\s+)?("
    r"fix|add|change|update|refactor|rewrite|remove|delete|implement|write|build|"
    r"create|rename|move|replace|migrate|upgrade|optimize|redesign|overhaul|clean\s+up|"
    r"document|debug|investigate|convert|split|merge|extract|deploy|restyle|bump"
    r")\b",
    re.IGNORECASE,
)
_SUPPORT_FOLLOWUP_RE = re.compile(
    r"^(?:please\s+|then\s+)?(?:"
    r"(?:add|write|update|run)\s+(?:a\s+|an\s+|the\s+|some\s+)?(?:unit\s+)?tests?\b|"
    r"run\s+(?:the\s+)?(?:checks?|linter|build|suite)\b|"
    r"open\s+a?\s*pr\b|commit\b|push\b|keep\b|leave\b|do\s+not\b|don't\b|never\b|must\b"
    r")",
    re.IGNORECASE,
)
_NOISE_TARGETS = frozenset({"orchestration", "unknown", "untitled", "no project"})
_VALUE_FLAGS = frozenset(
    {"--file", "--data-dir", "--claude-dir", "--codex-dir", "--t3-dir", "--gemini-dir", "--days", "--stop-at", "--now"}
)


def _find_fenced_blocks(text: str) -> list[tuple[int, int]]:
    """Return (start, end) spans for triple-backtick fenced blocks in O(n) time."""
    spans: list[tuple[int, int]] = []
    pos = 0
    length = len(text)
    while pos < length:
        start = text.find("```", pos)
        if start == -1:
            break
        end = text.find("```", start + 3)
        if end == -1:
            spans.append((start, length))
            break
        spans.append((start, end + 3))
        pos = end + 3
    return spans


def strip_large_fences(text: str, min_chars: int = 200) -> str:
    """Replace large fenced code blocks with a space so prose checks stay accurate."""
    spans = _find_fenced_blocks(text)
    if not spans:
        return text
    parts: list[str] = []
    cursor = 0
    for start, end in spans:
        if end - start >= min_chars:
            parts.append(text[cursor:start])
            parts.append(" ")
            cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def find_long_paste(text: str) -> dict[str, Any] | None:
    """Detect a very long pasted block or message and estimate its tokens."""
    spans = _find_fenced_blocks(text)
    largest = max((end - start for start, end in spans), default=0)
    if largest >= LONG_PASTE_CHARS:
        block = next(text[s:e] for s, e in spans if e - s == largest)
        lines = block.count("\n") + 1
        return {
            "chars": largest,
            "lines": lines,
            "tokens": max(1, round(largest / CHARS_PER_TOKEN)),
            "fenced": True,
        }
    total_chars = len(text)
    total_lines = text.count("\n") + 1
    if total_chars >= LONG_PASTE_CHARS or total_lines >= LONG_PASTE_LINES:
        return {
            "chars": total_chars,
            "lines": total_lines,
            "tokens": max(1, round(total_chars / CHARS_PER_TOKEN)),
            "fenced": False,
        }
    return None


def is_question(prose: str) -> bool:
    """Return True for a plain question (not a question followed by an edit request)."""
    stripped = prose.strip()
    if not stripped:
        return False
    # Inspect the last non-empty sentence/line for question form.
    if "?" not in stripped:
        return False
    if stripped.endswith("?") or stripped.endswith("?\"") or stripped.endswith("?'"):
        # Make sure there is no edit list above it.
        lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
        if len(lines) <= 3 and not _EDIT_VERB_RE.search(stripped.split("?")[0] if not _QUESTION_START_RE.search(stripped) else ""):
            return True
        if _QUESTION_START_RE.search(stripped) and sum(1 for ln in lines if _LIST_ITEM_RE.match(ln)) < 2:
            return True
    # Question followed by plain non-edit context (e.g. a short error snippet) still counts.
    first_q = stripped.find("?")
    after = stripped[first_q + 1:].strip()
    if _QUESTION_START_RE.search(stripped) and after and not _EDIT_VERB_RE.search(after):
        return True
    return False


def find_open_words(prose: str, question: bool = False) -> list[str]:
    """Return deduplicated open-ended words/phrases found in prose."""
    seen: set[str] = set()
    found: list[str] = []
    for match in _OPEN_PHRASE_RE.finditer(prose):
        phrase = " ".join(match.group(0).lower().split())
        if question and phrase in _QUESTION_OPEN_WORDS:
            continue
        if phrase not in seen:
            seen.add(phrase)
            found.append(phrase)
            if len(found) >= MAX_QUOTED_OPEN:
                break
    return found


def has_file_or_project(prose: str, known_projects: Iterable[str] = ()) -> bool:
    """Return True if prose names a file, path, folder, or known project."""
    cleaned = _URL_RE.sub(" ", prose)
    if _FILE_EXT_RE.search(cleaned) or _SPECIAL_FILE_RE.search(cleaned) or _WIN_PATH_RE.search(cleaned):
        return True
    for match in _SLASH_PATH_RE.finditer(cleaned):
        token = match.group(0).strip(".,;:()[]{}\"'").lower()
        if token and token not in _COMMON_SLASH_PAIRS:
            return True
    if _NAMED_TARGET_AFTER_RE.search(cleaned) or _NAMED_TARGET_BEFORE_RE.search(cleaned):
        return True
    low = cleaned.lower()
    for name in known_projects:
        clean_name = name.strip().lower()
        if len(clean_name) < 3 or clean_name in _NOISE_TARGETS:
            continue
        if clean_name in low and re.search(rf"(?<![A-Za-z0-9_]){re.escape(clean_name)}(?![A-Za-z0-9_])", low):
            return True
    return False


def has_finish_line(prose: str) -> bool:
    """Return True if prose states a result, check, or finish line."""
    return bool(_FINISH_RE.search(prose))


def _count_job_items(candidates: list[str]) -> int:
    jobs: list[tuple[str, str]] = []
    for raw in candidates:
        item = raw.strip(" \t\r\n-;:,.")
        if not item or _SUPPORT_FOLLOWUP_RE.match(item):
            continue
        m = _LEADING_VERB_RE.match(item)
        if not m:
            continue
        verb = " ".join(m.group(1).lower().split())
        rest = item[m.end():].strip()[:40].lower()
        jobs.append((verb, rest))
    if len(jobs) < 2:
        return 0
    distinct_verbs = {v for v, _ in jobs}
    distinct_targets = {r for _, r in jobs if r}
    if len(distinct_verbs) >= 2 or len(distinct_targets) >= 2:
        return len(jobs)
    return 0


def find_multi_job(prose: str) -> int:
    """Return the number of seemingly separate jobs in one message, or 0."""
    lines = prose.splitlines()
    list_items = [m.group(1) for ln in lines if (m := _LIST_ITEM_RE.match(ln))]
    count = _count_job_items(list_items)
    if count >= 2:
        return count
    # Inline numbered list, e.g. "1. Fix auth.py 2. Add export to report.py".
    if re.search(r"(?:^|\s)1[.)]\s+", prose) and re.search(r"\s2[.)]\s+", prose):
        parts = _INLINE_NUM_SPLIT_RE.split(prose)
        count = _count_job_items(parts[1:])
        if count >= 2:
            return count
    # Clauses joined by ";", ". ", "also", "plus", "and then", etc.
    clauses = _CLAUSE_SPLIT_RE.split(prose)
    if len(clauses) >= 2:
        return _count_job_items(clauses)
    return 0


def opening_line(opening: str, actions: dict[str, Any]) -> str:
    """One plain-English line describing the opening kind and user log comparison."""
    label = OPENINGS.get(opening, opening)
    if not actions.get("available"):
        return f"Opening: {label}. Not enough chats yet (no Claude logs; comparison, not proof)."
    by_kind = {
        o["opening"]: o
        for o in (actions.get("openings") or [])
        if int(o.get("chats") or 0) >= MIN_CHATS
    }
    short = by_kind.get("short")
    cur = by_kind.get(opening)
    if opening == "short":
        other = by_kind.get("open")
        if short and other and short["median_units"] > 0:
            ratio = other["median_units"] / short["median_units"]
            return (
                f"Opening: {label} ({short['chats']} chats; open-ended used {ratio:.1f}x across "
                f"{other['chats']} chats; comparison, not proof)."
            )
        if short:
            return (
                f"Opening: {label} ({short['chats']} chats, median {short['median_steps']} steps); "
                "not enough chats yet to compare (comparison, not proof)."
            )
        return f"Opening: {label}. Not enough chats yet to compare (comparison, not proof)."

    if cur and short and short["median_units"] > 0:
        ratio = cur["median_units"] / short["median_units"]
        return (
            f"Opening: {label}. Similar chats used {ratio:.1f}x short specific ones "
            f"({cur['chats']} vs {short['chats']} chats; comparison, not proof)."
        )
    if cur:
        return (
            f"Opening: {label} ({cur['chats']} chats, median {cur['median_steps']} steps); "
            "not enough chats yet to compare (comparison, not proof)."
        )
    return f"Opening: {label}. Not enough chats yet to compare (comparison, not proof)."


def model_lines(plan: list[dict[str, Any]]) -> list[str]:
    """One or two lines showing which models fit now and the cheapest with enough jobs."""
    if not plan:
        return ["Models: no usage reading yet (add one with: python -m usagenotes reading)."]

    fitting: list[tuple[str, dict[str, Any]]] = []
    all_models: list[tuple[str, dict[str, Any]]] = []
    for p in plan:
        label = p["label"]
        for m in p.get("models") or []:
            all_models.append((label, m))
            if p.get("room_pct", 0) > 0 and not p.get("unknown") and m.get("many", 0) >= 1:
                fitting.append((label, m))

    fitting.sort(key=lambda pair: (pair[1]["high"], pair[1]["low"]))
    all_models.sort(key=lambda pair: (pair[1]["high"], pair[1]["low"]))

    if not all_models:
        return ["Models: no model has enough finished jobs yet (cost only, not quality)."]

    if fitting:
        shown = []
        for label, m in fitting[:3]:
            if m["few"] == m["many"]:
                room = f"{m['few']} job{'' if m['many'] == 1 else 's'}"
            elif m["few"]:
                room = f"{m['few']}-{m['many']} jobs"
            else:
                room = f"up to {m['many']} job{'' if m['many'] == 1 else 's'}"
            shown.append(f"{label} {m['name']} ({room})")
        extra = f" +{len(fitting) - 3} more" if len(fitting) > 3 else ""
        line1 = f"Fits now: {', '.join(shown)}{extra}."
    else:
        line1 = "Fits now: none (allowance tight or no model has room for a usual job)."

    cheap_label, cheap = all_models[0]
    line2 = (
        f"Cheapest with enough jobs: {cheap_label} {cheap['name']} "
        f"({fmt_share(cheap['low'], cheap['high'])}, {cheap['jobs']} jobs; cost only, not quality)."
    )
    return [line1, line2]


def _short_user_text(text: str, paste: dict[str, Any] | None) -> str:
    source = strip_large_fences(text) if paste and paste["fenced"] else text
    flat = " ".join(source.split())
    if paste and not paste["fenced"]:
        if len(flat) > MAX_DRAFT_TEXT:
            flat = flat[:MAX_DRAFT_TEXT].rstrip() + " ... [long pasted text removed]"
        else:
            flat = f"{flat} [long pasted text -> file path and lines]"
    elif paste and paste["fenced"]:
        flat = f"{flat} [pasted block -> file path and lines]".strip()
    if len(flat) > MAX_DRAFT_TEXT + 40:
        flat = flat[:MAX_DRAFT_TEXT].rstrip() + "..."
    return flat or "[your request]"


def draft_lines(text: str, findings: dict[str, Any], max_blanks: int = 2) -> list[str]:
    """Build a short ready-to-fill rewrite using only the user's text and blanks."""
    issues = set(findings["issue_keys"])
    blanks: list[str] = []
    if "multi_job" in issues:
        blanks.append("One job: ...")
    if "no_file" in issues:
        blanks.append("Files: path/to/file (lines ...)" if "long_paste" in issues else "Files: ...")
    elif "long_paste" in issues:
        blanks.append("Lines in that file: ...")
    if "no_finish" in issues:
        blanks.append("Done when: ...")
    if "open_words" in issues and len(blanks) < max_blanks:
        quoted = ", ".join(f'"{w}"' for w in findings["open_words"][:2])
        blanks.append(f"Instead of {quoted}: ...")
    if len(blanks) > max_blanks and max_blanks >= 1:
        head = blanks[: max_blanks - 1]
        tail = " | ".join(blanks[max_blanks - 1:])
        blanks = head + [tail]
    return [
        "Draft (fill in the blanks):",
        f"  {_short_user_text(text, findings['paste'])}",
        *(f"  {b}" for b in blanks),
    ]


def _needs_finish_line(prose: str, question: bool, open_words: list[str]) -> bool:
    if question:
        return False
    if has_finish_line(prose):
        return False
    if open_words or _BROAD_VERB_RE.search(prose):
        return True
    if len(prose.strip()) >= SMALL_REQUEST_CHARS:
        return True
    if _SMALL_HINT_RE.search(prose):
        return False
    # Very short single-purpose requests without broad verbs do not need a finish line.
    return False


def check_message(
    text: str,
    actions: dict[str, Any],
    plan: list[dict[str, Any]],
    known_projects: Iterable[str] = (),
) -> dict[str, Any]:
    """Inspect a message and return structured findings plus <= 12 output lines."""
    if not text or not text.strip():
        return {
            "empty": True,
            "opening": None,
            "issue_keys": [],
            "changes": [],
            "open_words": [],
            "paste": None,
            "lines": ["Nothing to check: the message is empty."],
        }

    opening = opening_of(text)
    paste = find_long_paste(text)
    prose = strip_large_fences(text) if paste and paste["fenced"] else text
    # Cap non-fenced huge text for prose heuristics? Only keep regexes linear — still inspect whole prose safely.
    question = is_question(prose)
    open_words = find_open_words(prose, question=question)
    has_target = has_file_or_project(prose, known_projects)
    multi = find_multi_job(prose) if not (paste and not paste["fenced"]) else 0

    issue_keys: list[str] = []
    changes: list[str] = []

    if open_words:
        quoted = ", ".join(f'"{w}"' for w in open_words)
        issue_keys.append("open_words")
        changes.append(f"Replace open-ended wording ({quoted}) with the exact change.")

    if not has_target and not (question and not _EDIT_VERB_RE.search(prose)):
        issue_keys.append("no_file")
        changes.append("Name the file, folder or project.")

    if _needs_finish_line(prose, question, open_words):
        issue_keys.append("no_finish")
        changes.append('Add a finish line (e.g. "done when ...").')

    if multi >= 2:
        issue_keys.append("multi_job")
        changes.append(f"Split into separate messages ({multi} separate jobs found).")

    if paste:
        issue_keys.append("long_paste")
        changes.append(
            f"Shorten the long paste (~{paste['tokens']:,} tokens, {paste['lines']:,} lines): "
            "give a file path and line range instead."
        )

    findings = {
        "empty": False,
        "opening": opening,
        "issue_keys": issue_keys,
        "changes": changes,
        "open_words": open_words,
        "paste": paste,
    }

    lines = [opening_line(opening, actions)]
    if changes:
        lines += [f"Change: {c}" for c in changes]
    else:
        lines.append("Nothing to change.")
    models = model_lines(plan)
    lines += models
    if changes:
        # Budget remaining lines so total never exceeds MAX_LINES.
        remaining = MAX_LINES - len(lines)
        max_blanks = max(1, remaining - 2)
        lines += draft_lines(text, findings, max_blanks=max_blanks)
    findings["lines"] = lines[:MAX_LINES]
    return findings


def format_check(result: dict[str, Any]) -> str:
    return "\n".join(result["lines"])


def safe_write(stream: Any, text: str) -> None:
    """Write text without crashing on narrow Windows console encodings (e.g. cp1252)."""
    encoding = getattr(stream, "encoding", None) or "utf-8"
    safe = text.encode(encoding, errors="replace").decode(encoding)
    stream.write(safe)
    if not safe.endswith("\n"):
        stream.write("\n")


def _split_check_argv(argv: list[str]) -> tuple[list[str], list[str]]:
    """Separate known flags from positional message text so text starting with '-' works."""
    flags: list[str] = []
    positionals: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            positionals.extend(argv[i + 1:])
            break
        if tok in ("-h", "--help"):
            flags.append(tok)
            i += 1
        elif tok in _VALUE_FLAGS:
            flags.append(tok)
            if i + 1 < len(argv):
                flags.append(argv[i + 1])
                i += 2
            else:
                i += 1
        elif any(tok.startswith(f"{name}=") for name in _VALUE_FLAGS):
            flags.append(tok)
            i += 1
        else:
            positionals.append(tok)
            i += 1
    return flags, positionals


def _read_message(positionals: list[str], file_path: Path | None) -> tuple[str | None, str | None]:
    if file_path is not None and positionals:
        return None, "Give either a message or --file, not both."
    if file_path is not None:
        try:
            raw = file_path.read_bytes()
        except OSError as exc:
            return None, f"Could not read {file_path}: {exc.strerror or exc}"
        try:
            return raw.decode("utf-8"), None
        except UnicodeDecodeError:
            return None, f"{file_path} is not valid UTF-8 text."
    if not positionals:
        return None, 'Give a message, "-", or --file PATH.'
    if len(positionals) == 1 and positionals[0] == "-":
        try:
            if hasattr(sys.stdin, "buffer"):
                return sys.stdin.buffer.read().decode("utf-8"), None
            return sys.stdin.read(), None
        except UnicodeDecodeError:
            return None, "Standard input is not valid UTF-8 text."
        except OSError as exc:
            return None, f"Could not read standard input: {exc.strerror or exc}"
    if len(positionals) > 1:
        return None, 'Wrap the message in quotes so it is one argument.'
    return positionals[0], None


def _parse_now(raw: str | None) -> float:
    if not raw:
        return time.time()
    try:
        return float(raw)
    except ValueError:
        return dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()


def _load_marks(data_dir: Path) -> dict[str, Any]:
    path = data_dir / "marks.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _load_context(args: argparse.Namespace, now: float) -> tuple[dict[str, Any], list[dict[str, Any]], set[str]]:
    """Load local log summaries and plan data without saving the checked message or calling the network."""
    args.data_dir.mkdir(parents=True, exist_ok=True)
    cache_path = args.data_dir / "cache.json"
    cache = load_cache(cache_path)

    claude_data = load_claude_data(args.claude_dir, cache, now, lookback_days=args.days)
    codex_data = load_codex_data(args.codex_dir, cache, now, lookback_days=args.days)
    gemini_data = load_antigravity_data(args.t3_dir, now, lookback_days=args.days)
    t3_meta = load_t3_metadata(args.t3_dir)
    save_cache(cache_path, cache)
    sync_claude(args.data_dir, claude_data)
    sync_gemini(args.data_dir, args.gemini_dir, gemini_data, now)
    for provider, data, steps_of in (
        ("claude", claude_data, claude_steps),
        ("codex", codex_data, codex_steps),
        ("gemini", gemini_data, gemini_steps),
    ):
        data["readings"] = sync_t3(args.data_dir, args.t3_dir, provider, steps_of(data), now)

    merged_prs = load_merged_prs(
        data_dir=args.data_dir,
        since_ts=now - args.days * 86400,
        known_repos=set(claude_data.get("pr_repos") or []),
        enabled=False,
        now=now,
    )
    snapshot = build_snapshot(
        claude_data=claude_data,
        codex_data=codex_data,
        gemini_data=gemini_data,
        merged_prs=merged_prs,
        marks=_load_marks(args.data_dir),
        now=now,
        lookback_days=args.days,
        t3_meta=t3_meta,
    )
    actions = load_actions(args.claude_dir, args.data_dir, now, args.days)
    plan = build_plan(
        snapshot,
        {
            "claude": (claude_data["readings"], claude_steps(claude_data)),
            "codex": (codex_data["readings"], codex_steps(codex_data)),
            "gemini": (gemini_data["readings"], gemini_steps(gemini_data)),
        },
        now,
        args.stop_at,
    )
    projects = {
        str(j["project"])
        for j in snapshot.get("jobs") or []
        if j.get("project") and str(j["project"]).strip().lower() not in _NOISE_TARGETS
    }
    return actions, plan, projects


def check_main(argv: list[str], default_data_dir: Path) -> int:
    """Entry point for `python -m usagenotes check`."""
    flag_args, positionals = _split_check_argv(argv)
    home = Path.home()
    parser = argparse.ArgumentParser(
        prog="python -m usagenotes check",
        description="Check a draft message before sending it to an AI agent (offline; message is never saved).",
    )
    parser.add_argument("--file", type=Path, default=None, help="Read the message from a UTF-8 file")
    parser.add_argument("--days", type=int, default=30, help="Lookback window in days (default: 30)")
    parser.add_argument("--stop-at", type=float, default=STOP_AT, metavar="PERCENT",
                        help=f"Plan up to this much of a session (default: {STOP_AT:.0f})")
    parser.add_argument("--data-dir", type=Path, default=default_data_dir)
    parser.add_argument("--claude-dir", type=Path, default=home / ".claude" / "projects")
    parser.add_argument("--codex-dir", type=Path, default=home / ".codex")
    parser.add_argument("--t3-dir", type=Path, default=home / ".t3" / "userdata")
    parser.add_argument("--gemini-dir", type=Path, default=home / ".gemini" / "antigravity")
    parser.add_argument("--now", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(flag_args)

    if not 0 < args.stop_at <= 100:
        parser.error("--stop-at must be above 0 and at most 100")

    text, err = _read_message(positionals, args.file)
    if err is not None:
        safe_write(sys.stderr, err)
        return 2

    if not text or not text.strip():
        safe_write(sys.stdout, "Nothing to check: the message is empty.")
        return 0

    now = _parse_now(args.now)
    actions, plan, known_projects = _load_context(args, now)
    result = check_message(text, actions, plan, known_projects=known_projects)
    safe_write(sys.stdout, format_check(result))
    return 0
