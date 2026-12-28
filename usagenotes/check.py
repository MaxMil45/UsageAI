"""Check a draft message before sending it to an AI agent (offline, private, stdlib only)."""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .actions import CHARS_PER_TOKEN, MIN_CHATS, OPENINGS, opening_of
from .insights import fmt_share
from .plan import STOP_AT

MAX_LINES = 12
LONG_PASTE_CHARS = 3_000
LONG_PASTE_LINES = 60
SMALL_REQUEST_CHARS = 160
FOLLOWUP_CHARS = 60
MAX_DRAFT_TEXT = 120
FOLLOWUP_NOTE = "Fine as a follow-up in a running chat; for a new chat, name the file or project."

# Linear regexes only (no nested quantifiers or wide wildcards) so 200k-char inputs stay fast.
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_OPEN_PHRASE_RE = re.compile(
    r"\b(?:continue|carry\s+on|keep\s+going|improve|"
    r"make\s+(?:it|this|that|(?:my|the)\s+[\w-]+)\s+(?:better|the\s+best)|"
    r"next\s+(?:step|task|thing)s?|what(?:'s|\s+is)\s+next|"
    r"what\s+should\s+(?:we|i)\s+(?:do\s+)?next|whatever|anything|everything|it\s+needs|"
    r"(?:all\s+(?:the\s+|of\s+the\s+)?|any\s+(?:other\s+)?|make\s+)(?:improvements|fixes|enhancements))\b",
    re.IGNORECASE,
)
_QUESTION_OPEN_WORDS = frozenset({"anything", "everything"})
_VAGUE_RESULT_RE = re.compile(
    r"\b(?:nicer|better|cleaner|faster|smoother|simpler|prettier|best|"
    r"more\s+(?:polished|modern|readable|reliable|intuitive|user[- ]friendly)|"
    r"less\s+(?:clunky|slow|messy|confusing)|good\s+enough|look\s+good|work\s+well)\b",
    re.IGNORECASE,
)
_FILE_EXT_RE = re.compile(
    r"(?<![\w])[\w.-]+\.(?:py|pyw|js|jsx|ts|tsx|mjs|cjs|rs|go|java|kt|cs|cpp|c|h|hpp|"
    r"rb|php|swift|md|txt|json|jsonl|yaml|yml|toml|ini|cfg|csv|tsv|sql|sqlite|db|"
    r"html|htm|css|scss|xml|svg|sh|ps1|cmd|bat|lock|env|log|png|jpg|jpeg|webp|pdf)(?![\w])",
    re.IGNORECASE,
)
_SPECIAL_FILE_RE = re.compile(r"(?<![\w])(?:Makefile|Dockerfile|README|LICENSE|\.gitignore)(?![\w])")
_WIN_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|\.\\|\.\.\\)[\w.\-\\]+")
_SLASH_PATH_RE = re.compile(r"(?<![\w:/])(?:\./|\.\./)?[\w.\-]+/[\w.\-/]+")
_CAMEL_RE = re.compile(r"(?<![\w])[A-Z][a-z0-9]+[A-Z][A-Za-z0-9]*(?![\w])")
_SNAKE_RE = re.compile(r"(?<![\w])[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+(?![\w])")
_COMMON_SLASH_PAIRS = frozenset({
    "and/or", "or/and", "yes/no", "true/false", "on/off", "in/out", "read/write",
    "up/down", "left/right", "pass/fail", "min/max", "input/output", "before/after",
    "either/or", "w/o", "n/a", "a/b",
})
_TARGET_STOP = (
    r"(?:the|this|that|my|our|your|a|an|it|same|here|whole|entire|current|main|"
    r"new|old|other|each|every|some|any|small|big|good|bad|and|or|to|for|in|on|of|so|is|are|then|with|"
    r"that|which|at|as|but|if|fully|please|better|nicer|faster|cleaner|look|work)"
)
_NAMED_TARGET_RE = re.compile(
    rf"\b(?:repo|repository|project|folder|directory|package|module|app)\s+['\"]?"
    rf"(?!{_TARGET_STOP}\b)([A-Za-z][A-Za-z0-9._-]{{1,40}})\b|"
    rf"\b(?!{_TARGET_STOP}\b)([A-Za-z][A-Za-z0-9._-]{{1,40}})\s+"
    r"(?:repo|repository|project|folder|directory)\b",
    re.IGNORECASE,
)
_VERBS = (
    r"fix|add|change|update|refactor|rewrite|remove|delete|implement|write|build|create|"
    r"rename|move|replace|migrate|upgrade|optimize|redesign|overhaul|clean\s+up|document|"
    r"debug|convert|split|merge|extract|deploy|restyle|bump|save|use|make|improve|continue|"
    r"carry\s+on|keep\s+going"
)
_EDIT_VERB_RE = re.compile(rf"\b(?:{_VERBS})\b", re.IGNORECASE)
_BROAD_VERB_RE = re.compile(
    r"\b(?:refactor|rewrite|redesign|overhaul|migrate|upgrade|optimize|improve|"
    r"continue|carry\s+on|keep\s+going|clean\s+up|reorganize|revamp|polish|build|implement)\b",
    re.IGNORECASE,
)
_FINISH_RE = re.compile(
    r"\b(?:done\s+when|finish(?:ed)?\s+when|success\s+when|complete\s+when|ready\s+when|"
    r"pass(?:es|ing)?|should\s+(?:return|print|show|output|pass|fail|raise|skip|reject|"
    r"accept|keep|stay|match|exit|stop)|must\s+(?:return|print|show|output|pass|fail|"
    r"not|keep|stay|match|exit)|expected\s*:|output\s*:|result\s*:|goal\s*:|verify|"
    r"confirm|make\s+sure|check\s+that|so\s+that|until|acceptance|criteria|unit\s*tests?\s+pass)\b",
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
_STEPS_LEAD_RE = re.compile(r"\b(?:steps?|plan|order|how|do\s+this|changes)\s*:\s*", re.IGNORECASE)
_INLINE_NUM_SPLIT_RE = re.compile(r"(?:^|\s)\d+[.)]\s+")
_CLAUSE_SPLIT_RE = re.compile(
    r"(?:;\s+|\.\s+|,\s+and\s+|\b(?:also|plus|additionally|separately|meanwhile|another\s+task|second\s+task|and\s+then)\b[,:]?\s*)",
    re.IGNORECASE,
)
_LEADING_VERB_RE = re.compile(rf"^(?:please\s+|then\s+|next\s+|now\s+)?({_VERBS})\b", re.IGNORECASE)
_SUPPORT_RE = re.compile(
    r"^(?:please\s+|then\s+)?(?:(?:add|write|update|run)\s+(?:a\s+|an\s+|the\s+|some\s+)?(?:unit\s+)?tests?\b|"
    r"run\s+(?:the\s+)?(?:checks?|linter|build|suite)\b|open\s+a?\s*pr\b|commit\b|push\b|keep\b|leave\b|"
    r"make\s+sure\b|do\s+not\b|don't\b|never\b|must\b)",
    re.IGNORECASE,
)
_NOISE_TARGETS = frozenset({"orchestration", "unknown", "untitled", "no project"})
_VALUE_FLAGS = frozenset({
    "--file", "--data-dir", "--claude-dir", "--codex-dir", "--t3-dir",
    "--gemini-dir", "--days", "--stop-at", "--now",
})


def _find_fenced_blocks(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    pos, length = 0, len(text)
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
    spans = _find_fenced_blocks(text)
    if not spans:
        return text
    parts: list[str] = []
    cursor = 0
    for start, end in spans:
        if end - start >= min_chars:
            parts.extend((text[cursor:start], " "))
            cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def find_long_paste(text: str) -> dict[str, Any] | None:
    spans = _find_fenced_blocks(text)
    largest = max((end - start for start, end in spans), default=0)
    if largest >= LONG_PASTE_CHARS:
        block = next(text[s:e] for s, e in spans if e - s == largest)
        return {"chars": largest, "lines": block.count("\n") + 1,
                "tokens": max(1, round(largest / CHARS_PER_TOKEN)), "fenced": True}
    lines = text.count("\n") + 1
    if len(text) >= LONG_PASTE_CHARS or lines >= LONG_PASTE_LINES:
        return {"chars": len(text), "lines": lines,
                "tokens": max(1, round(len(text) / CHARS_PER_TOKEN)), "fenced": False}
    return None


def is_question(prose: str) -> bool:
    stripped = prose.strip()
    if "?" not in stripped:
        return False
    if stripped.endswith(("?", '?"', "?'")):
        lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
        if _QUESTION_START_RE.search(stripped) and sum(1 for ln in lines if _LIST_ITEM_RE.match(ln)) < 2:
            return True
        if len(lines) <= 3 and not _EDIT_VERB_RE.search(stripped.split("?", 1)[0]):
            return True
    after = stripped[stripped.find("?") + 1:].strip()
    return bool(_QUESTION_START_RE.search(stripped) and after and not _EDIT_VERB_RE.search(after))


def _dedup_matches(pattern: re.Pattern[str], prose: str, skip: frozenset[str] = frozenset(), limit: int = 4) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for m in pattern.finditer(prose):
        phrase = " ".join(m.group(0).lower().split())
        if phrase in skip or phrase in seen:
            continue
        seen.add(phrase)
        out.append(phrase)
        if len(out) >= limit:
            break
    return out


def find_open_words(prose: str, question: bool = False) -> list[str]:
    return _dedup_matches(_OPEN_PHRASE_RE, prose, _QUESTION_OPEN_WORDS if question else frozenset())


def find_vague_words(prose: str) -> list[str]:
    return _dedup_matches(_VAGUE_RESULT_RE, prose, limit=3)


def has_file_or_project(prose: str, known_projects: Iterable[str] = ()) -> bool:
    cleaned = _URL_RE.sub(" ", prose)
    if (
        _FILE_EXT_RE.search(cleaned)
        or _SPECIAL_FILE_RE.search(cleaned)
        or _WIN_PATH_RE.search(cleaned)
        or _NAMED_TARGET_RE.search(cleaned)
        or _CAMEL_RE.search(cleaned)
        or _SNAKE_RE.search(cleaned)
    ):
        return True
    for m in _SLASH_PATH_RE.finditer(cleaned):
        if m.group(0).strip(".,;:()[]{}\"'").lower() not in _COMMON_SLASH_PAIRS:
            return True
    low = cleaned.lower()
    for name in known_projects:
        target = name.strip().lower()
        if len(target) >= 3 and target not in _NOISE_TARGETS and target in low:
            if re.search(rf"(?<![\w]){re.escape(target)}(?![\w])", low):
                return True
    return False


def has_finish_line(prose: str) -> bool:
    return bool(_FINISH_RE.search(prose))


def _count_job_items(candidates: list[str]) -> int:
    jobs: list[tuple[str, str]] = []
    for raw in candidates:
        item = raw.strip(" \t\r\n-;:,.")
        if not item or _SUPPORT_RE.match(item):
            continue
        m = _LEADING_VERB_RE.match(item)
        if m:
            jobs.append((" ".join(m.group(1).lower().split()), item[m.end():].strip()[:40].lower()))
    if len(jobs) < 2:
        return 0
    return len(jobs) if len({v for v, _ in jobs}) >= 2 or len({r for _, r in jobs if r}) >= 2 else 0


def _distinct_files(items: list[str]) -> int:
    found = {m.group(0).lower() for item in items for m in _FILE_EXT_RE.finditer(item)}
    found |= {m.group(0).lower() for item in items for m in _SLASH_PATH_RE.finditer(item)
              if m.group(0).lower() not in _COMMON_SLASH_PAIRS}
    return len(found)


def find_multi_job(prose: str) -> int:
    """Count separate jobs in one message; numbered steps of one job return 0."""
    first_num = re.search(r"(?:^|[\s:])1[.)]\s+", prose)
    prefix = prose[:first_num.start()].strip() if first_num else ""
    if first_num and _STEPS_LEAD_RE.search(prose[:first_num.end()]):
        return 0

    lines = prose.splitlines()
    list_items = [m.group(1) for ln in lines if (m := _LIST_ITEM_RE.match(ln))]
    if not list_items and first_num and re.search(r"\s2[.)]\s+", prose):
        list_items = _INLINE_NUM_SPLIT_RE.split(prose[first_num.start():])[1:]
    if list_items:
        # An intro task sentence followed by numbered items without separate files reads as steps of one job.
        if prefix and _EDIT_VERB_RE.search(prefix) and _distinct_files(list_items) < 2:
            return 0
        count = _count_job_items(list_items)
        if count >= 2:
            return count

    clauses = _CLAUSE_SPLIT_RE.split(prose)
    return _count_job_items(clauses) if len(clauses) >= 2 else 0


def opening_line(opening: str, actions: dict[str, Any], has_changes: bool = False) -> str:
    label = OPENINGS.get(opening, opening)
    if opening == "short":
        return "Opening: short and specific." if has_changes else "Good: short and specific."
    if not actions.get("available"):
        return f"Opening: {label}. Not enough chats yet (no Claude logs; comparison, not proof)."
    by_kind = {
        o["opening"]: o for o in (actions.get("openings") or []) if int(o.get("chats") or 0) >= MIN_CHATS
    }
    cur, short = by_kind.get(opening), by_kind.get("short")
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


def _room_label(m: dict[str, Any]) -> str:
    unit = "job" if m["many"] == 1 else "jobs"
    if m["few"] == m["many"]:
        return f"{m['few']} {unit}"
    return f"{m['few']}-{m['many']} {unit}" if m["few"] else f"up to {m['many']} {unit}"


def model_lines(plan: list[dict[str, Any]]) -> list[str]:
    """One line per provider with room (use_first first), showing only its cheapest model that fits."""
    if not plan:
        return ["Models: no usage reading yet (add one with: python -m usagenotes reading)."]
    usable = []
    any_models = False
    for p in plan:
        models = p.get("models") or []
        any_models = any_models or bool(models)
        if p.get("room_pct", 0) <= 0 or p.get("unknown"):
            continue
        fitting = [m for m in models if m.get("many", 0) >= 1]
        if fitting:
            best = min(fitting, key=lambda m: (m["high"], m["low"]))
            usable.append((bool(p.get("use_first")), p["label"], best))
    if not usable:
        if any_models:
            return ["Models: no model has room right now (cost only, not quality)."]
        return ["Models: no model has enough finished jobs yet (cost only, not quality)."]
    usable.sort(key=lambda item: not item[0])
    out = []
    for use_first, label, m in usable:
        first_tag = ", use first" if use_first else ""
        out.append(
            f"{label}: {m['name']} ({fmt_share(m['low'], m['high'])}, {_room_label(m)}, "
            f"{m['jobs']} jobs{first_tag}; cost only, not quality)."
        )
    return out


def _short_user_text(text: str, paste: dict[str, Any] | None) -> str:
    source = strip_large_fences(text) if paste and paste["fenced"] else text
    flat = " ".join(source.split())
    if paste and not paste["fenced"]:
        flat = (flat[:MAX_DRAFT_TEXT].rstrip() + " ... [long pasted text removed]"
                if len(flat) > MAX_DRAFT_TEXT else f"{flat} [long pasted text -> file path and lines]")
    elif paste and paste["fenced"]:
        flat = f"{flat} [pasted block -> file path and lines]".strip()
    return flat[:MAX_DRAFT_TEXT].rstrip() + "..." if len(flat) > MAX_DRAFT_TEXT + 40 else (flat or "[your request]")


def draft_lines(text: str, findings: dict[str, Any], max_blanks: int = 2) -> list[str]:
    issues = set(findings["issue_keys"])
    blanks: list[str] = []
    if "no_file" in issues:
        blanks.append("Files: path/to/file (lines ...)" if "long_paste" in issues else "Files: ...")
    elif "long_paste" in issues:
        blanks.append("Lines in that file: ...")
    if "no_finish" in issues:
        blanks.append("Done when: ...")
    if "open_words" in issues and len(blanks) < max_blanks:
        quoted = ", ".join(f'"{w}"' for w in findings["open_words"][:2])
        blanks.append(f"Instead of {quoted}: ...")
    if not blanks:
        return []
    if len(blanks) > max_blanks and max_blanks >= 1:
        blanks = [*blanks[: max_blanks - 1], " | ".join(blanks[max_blanks - 1:])]
    return ["Draft (fill in the blanks):", f"  {_short_user_text(text, findings['paste'])}", *(f"  {b}" for b in blanks)]


def check_message(
    text: str,
    actions: dict[str, Any],
    plan: list[dict[str, Any]],
    known_projects: Iterable[str] = (),
) -> dict[str, Any]:
    """Inspect a message and return structured findings plus <= 12 output lines."""
    if not text or not text.strip():
        return {"empty": True, "opening": None, "issue_keys": [], "changes": [],
                "open_words": [], "paste": None, "lines": ["Nothing to check: the message is empty."]}
    text = text.replace("\u2019", "'")  # phones and voice typing write curly apostrophes

    opening = opening_of(text)
    paste = find_long_paste(text)
    prose = strip_large_fences(text) if paste and paste["fenced"] else text
    question = is_question(prose)
    open_words = find_open_words(prose, question=question)
    vague_words = [] if question else find_vague_words(prose)
    has_target = has_file_or_project(prose, known_projects)
    multi = find_multi_job(prose) if not (paste and not paste["fenced"]) else 0
    is_short_followup = len(text.strip()) < FOLLOWUP_CHARS

    issue_keys: list[str] = []
    notes: list[str] = []
    changes: list[str] = []

    if open_words:
        issue_keys.append("open_words")
        quoted = ", ".join(f'"{w}"' for w in open_words)
        changes.append(f"Replace open-ended wording ({quoted}) with the exact change.")

    if not has_target and not question and _EDIT_VERB_RE.search(prose):
        issue_keys.append("no_file")
        notes.append(FOLLOWUP_NOTE if is_short_followup else "Change: Name the file, folder or project.")

    if not question and not has_finish_line(prose):
        if vague_words:
            issue_keys.append("no_finish")
            quoted = ", ".join(f'"{w}"' for w in vague_words)
            changes.append(f'Add a measurable finish line for {quoted} (e.g. "done when ...").')
        elif open_words or _BROAD_VERB_RE.search(prose) or (
            len(prose.strip()) >= SMALL_REQUEST_CHARS and not _SMALL_HINT_RE.search(prose)
        ):
            issue_keys.append("no_finish")
            changes.append('Add a finish line (e.g. "done when ...").')

    if multi >= 2:
        issue_keys.append("multi_job")
        start_tokens = int(actions.get("start_tokens") or 0)
        start_note = f" (each new chat starts with ~{start_tokens / 1000:.0f}k tokens)" if start_tokens >= 1000 else ""
        changes.append(
            f"{multi} jobs found: small related ones are fine together{start_note}; "
            "give only large ones or ones in different projects their own chat."
        )

    if paste:
        issue_keys.append("long_paste")
        changes.append(
            f"Shorten the long paste (~{paste['tokens']:,} tokens, {paste['lines']:,} lines): "
            "give a file path and line range instead."
        )

    findings = {
        "empty": False, "opening": opening, "issue_keys": issue_keys,
        "changes": changes, "open_words": open_words, "paste": paste,
    }
    change_lines = [*notes, *(f"Change: {c}" for c in changes)]
    has_changes = bool(change_lines)
    lines = [opening_line(opening, actions, has_changes=has_changes)]
    lines += change_lines if has_changes else ["Nothing to change."]
    lines += model_lines(plan)
    if has_changes:
        draft = draft_lines(text, findings, max_blanks=max(1, MAX_LINES - len(lines) - 2))
        if draft and len(lines) + len(draft) <= MAX_LINES:
            lines += draft
    findings["lines"] = lines[:MAX_LINES]
    return findings


def safe_write(stream: Any, text: str) -> None:
    """Write text without crashing on narrow Windows console encodings (e.g. cp1252)."""
    encoding = getattr(stream, "encoding", None) or "utf-8"
    safe = text.encode(encoding, errors="replace").decode(encoding)
    stream.write(safe if safe.endswith("\n") else safe + "\n")


def _split_check_argv(argv: list[str]) -> tuple[list[str], list[str]]:
    flags: list[str] = []
    positionals: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            positionals.extend(argv[i + 1:])
            break
        if tok in ("-h", "--help") or any(tok.startswith(f"{f}=") for f in _VALUE_FLAGS):
            flags.append(tok)
            i += 1
        elif tok in _VALUE_FLAGS:
            flags.extend(argv[i:i + 2])
            i += 2
        else:
            positionals.append(tok)
            i += 1
    return flags, positionals


def _read_message(positionals: list[str], file_path: Path | None) -> tuple[str | None, str | None]:
    if file_path is not None and positionals:
        return None, "Give either a message or --file, not both."
    if file_path is not None:
        try:
            return file_path.read_bytes().decode("utf-8"), None
        except OSError as exc:
            return None, f"Could not read {file_path}: {exc.strerror or exc}"
        except UnicodeDecodeError:
            return None, f"{file_path} is not valid UTF-8 text."
    if not positionals:
        return None, 'Give a message, "-", or --file PATH.'
    if len(positionals) > 1:
        return None, "Wrap the message in quotes so it is one argument."
    if positionals[0] == "-":
        try:
            raw = sys.stdin.buffer.read().decode("utf-8") if hasattr(sys.stdin, "buffer") else sys.stdin.read()
            return raw, None
        except UnicodeDecodeError:
            return None, "Standard input is not valid UTF-8 text."
        except OSError as exc:
            return None, f"Could not read standard input: {exc.strerror or exc}"
    return positionals[0], None


def check_main(argv: list[str], default_data_dir: Path) -> int:
    """Entry point for `python -m usagenotes check`."""
    from .__main__ import _parse_now, load_snapshot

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

    snapshot, _ = load_snapshot(args, _parse_now(args.now), gh_enabled=False, stop_at=args.stop_at, include_reviews=False)
    projects = {
        str(j["project"]) for j in snapshot.get("jobs") or []
        if j.get("project") and str(j["project"]).strip().lower() not in _NOISE_TARGETS
    }
    result = check_message(text, snapshot["actions"], snapshot["plan"], known_projects=projects)
    safe_write(sys.stdout, "\n".join(result["lines"]))
    return 0
