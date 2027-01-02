"""How often chats read the same file text again (Claude and Gemini, kept separate).

Matches explicit file-read tool calls (`Read` in Claude logs, `read_file` in
Gemini/Antigravity transcripts) by normalized full path AND exact text hash —
never by file name alone. Caches only path hashes, shortened privacy-safe
display paths, content hashes, timestamps, and character counts; never stores
raw file text or prompt contents.
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import json
import re
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from .actions import _gemini_transcripts
from .analyze import _find_t3_info, _project_from_title, _t3_project_names
from .cache import get_cached_entry, load_cache, prune_cache, put_cached_entry, save_cache
from .parsers import _claude_path_info, _parse_iso_ts
from .privacy import (
    extract_dir_segments_from_path,
    extract_repo_candidates_from_path,
    is_scratch_project,
    project_name_from_cwd,
    project_name_from_encoded_dir,
)
from .t3_db import load_t3_metadata

RULES_VERSION = 2  # bump when parsing/normalization rules change so cached logs re-parse
KEEP_DAYS = 95
CHARS_PER_TOKEN = 4.0  # rough estimate from returned file text (~4 chars/token)
TOP_FILES_LIMIT = 15

_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:(?:/|$)")
_SYSTEM_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL | re.IGNORECASE)
_SECRET_IN_PATH_RE = re.compile(
    r"(?:\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b|"
    r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]*\b|"
    r"\b(?:sk-[A-Za-z0-9_\-]{8,}|ghp_[A-Za-z0-9]{10,}|gho_[A-Za-z0-9]{10,}|"
    r"github_pat_[A-Za-z0-9_]{10,}|AKIA[0-9A-Z]{12,}|AIza[0-9A-Za-z_\-]{16,})\b)",
    re.IGNORECASE,
)
_SCRATCH_SEG_RE = re.compile(r"^(?:\d{4}-\d{2}-\d{2}-.*-[0-9a-f]{8}|[0-9a-f]{8})$", re.IGNORECASE)
_ENCODED_HOME_RE = re.compile(r"^[A-Za-z]--(?:Users|home)-[^-]+-(.+)$", re.IGNORECASE)
_GEMINI_META_LINE_RE = re.compile(r"^(?:Created At|Completed At):\s*", re.IGNORECASE)
_GEMINI_ERROR_PREFIXES = (
    "encountered error in step execution:",
    "error reading file",
    "error:",
    "failed to read",
)
_CLAUDE_ERROR_PREFIXES = (
    "<tool_use_error>",
    "file does not exist",
    "error reading file",
    "eisdirectory:",
    "enoent:",
)

HONESTY_NOTE = (
    "A new chat still needs to read the file it is about to edit, so repeated file reads are an "
    "upper bound — not wasted tokens you can drive to zero. Counts explicit text-file reads only "
    "(Read in Claude, read_file in Gemini), matched by full normalized path and exact text (never "
    "file name alone). Shell commands, searches, images, errors, and truncated logs are left out. "
    "Token counts are rough (~4 characters per token from read results). Claude and Gemini are "
    "shown separately and never combined."
)


def _approx_tokens(chars: int) -> int:
    return int(round(chars / CHARS_PER_TOKEN)) if chars > 0 else 0


def _pct(part: int, total: int) -> float:
    return round(100.0 * part / total, 1) if total > 0 else 0.0


def _clean_path_segments(raw: str) -> tuple[str, list[str], bool]:
    """Parse a slash-normalized path into (prefix, collapsed_segments, is_windows_style)."""
    s = raw.replace("\\", "/")
    is_win = False
    prefix = ""
    if s.startswith("//"):
        is_win = True
        prefix = "//"
        rest = s.lstrip("/")
    elif _WIN_DRIVE_RE.match(s):
        is_win = True
        prefix = s[:2] + "/"
        rest = s[2:].lstrip("/")
    elif s.startswith("/"):
        prefix = "/"
        rest = s.lstrip("/")
    else:
        rest = s

    segs: list[str] = []
    for part in rest.split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            if segs and segs[-1] != "..":
                segs.pop()
            elif not prefix:
                segs.append("..")
        else:
            segs.append(part)
    return prefix, segs, is_win


def _normalize_preserving_case(raw_path: str | None, cwd: str | None = None) -> tuple[str, bool] | None:
    """Resolve relative paths against cwd and collapse slashes / . / .. while keeping case."""
    if not raw_path or not isinstance(raw_path, str):
        return None
    s = raw_path.strip().strip("\"'`")
    if not s:
        return None
    s = s.replace("\\", "/")
    is_abs = s.startswith("/") or bool(_WIN_DRIVE_RE.match(s))
    if not is_abs and cwd and isinstance(cwd, str) and cwd.strip():
        base = cwd.strip().strip("\"'`").replace("\\", "/").rstrip("/")
        if base:
            s = f"{base}/{s}"
    prefix, segs, is_win = _clean_path_segments(s)
    if not segs:
        return None
    joined = prefix + "/".join(segs)
    return joined, is_win


def normalize_file_path(raw_path: str | None, cwd: str | None = None) -> str | None:
    """Return a canonical full path string for exact file matching.

    Windows drive/UNC paths are lowercased on every OS so logs match identically
    across Windows and Linux. POSIX paths keep their case.
    """
    res = _normalize_preserving_case(raw_path, cwd)
    if res is None:
        return None
    joined, is_win = res
    return joined.lower() if is_win else joined


def _is_absolute(norm_path: str) -> bool:
    return norm_path.startswith("/") or bool(_WIN_DRIVE_RE.match(norm_path))


def _path_hash(norm_path: str) -> str:
    return hashlib.sha256(norm_path.encode("utf-8")).hexdigest()[:24]


def _content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def _home_prefix_parts() -> list[str]:
    try:
        home_str = str(Path.home()).replace("\\", "/")
    except (OSError, RuntimeError):
        return []
    _, segs, _ = _clean_path_segments(home_str)
    return [p.lower() for p in segs]


def _home_username() -> str:
    try:
        return Path.home().name.strip().lower()
    except (OSError, RuntimeError):
        return ""


def _safe_segment(seg: str) -> str:
    m = _ENCODED_HOME_RE.match(seg)
    if m:
        seg = m.group(1)
    cleaned = _SECRET_IN_PATH_RE.sub("[redacted]", seg)
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", cleaned).strip()
    return cleaned or "_"


def display_path_for(raw_path: str, cwd: str | None = None, project: str | None = None) -> str:
    """Shorten a full path into a readable relative label without usernames or scratch IDs.

    Keeps enough parent folder context so files with the same basename (like
    two README.md files in different projects or folders) stay clearly distinct.
    """
    res = _normalize_preserving_case(raw_path, cwd)
    if res is None:
        return "unknown"
    joined, _ = res
    _, segs, _ = _clean_path_segments(joined)
    if not segs:
        return "unknown"

    low = [p.lower() for p in segs]

    # Strip the current user's home directory prefix if present.
    home_parts = _home_prefix_parts()
    if home_parts and len(low) > len(home_parts) and low[: len(home_parts)] == home_parts:
        segs = segs[len(home_parts) :]
        low = low[len(home_parts) :]
    # Also strip generic Users/<name>/ or home/<name>/ (including Git-Bash /c/Users/<name>/).
    elif len(low) >= 3 and low[0] in ("users", "home"):
        segs = segs[2:]
        low = low[2:]
    elif len(low) >= 4 and len(low[0]) == 1 and low[1] in ("users", "home"):
        segs = segs[3:]
        low = low[3:]

    # Replace T3 dated/hex scratch folder names with a neutral marker.
    redacted: list[str] = []
    for idx, seg in enumerate(segs):
        prev_is_scratch = idx > 0 and low[idx - 1] == "scratch"
        if prev_is_scratch and (_SCRATCH_SEG_RE.match(seg) or is_scratch_project(seg)):
            redacted.append("(scratch)")
        elif seg.lower().startswith("20") and _SCRATCH_SEG_RE.match(seg):
            redacted.append("(scratch)")
        else:
            redacted.append(_safe_segment(seg))

    segs = redacted
    segs = _trim_to_project(segs, project)

    if len(segs) > 4:
        segs = ["…", *segs[-4:]]

    label = "/".join(segs)
    if len(label) > 96 and len(segs) >= 3:
        label = f"{segs[0]}/…/{segs[-2]}/{segs[-1]}"
    if len(label) > 96:
        label = "…" + label[-95:]
    return label


def _trim_to_project(segs: list[str], project: str | None) -> list[str]:
    if not project or project in ("Unknown", "Orchestration") or len(segs) <= 2:
        return segs
    plow = project.lower()
    for idx in range(len(segs) - 1):
        slow = segs[idx].lower()
        if slow == plow or (len(plow) >= 4 and slow.startswith(plow + "-")):
            return segs[idx:]
    return segs


def _refine_display_path(display_path: str, project: str | None) -> str:
    if not project or project in ("Unknown", "Orchestration") or "/" not in display_path:
        return display_path
    parts = display_path.split("/")
    trimmed = _trim_to_project(parts, project)
    return "/".join(trimmed)


def _extract_claude_read_text(content: Any) -> tuple[str | None, str | None]:
    """Return (cleaned_text, skip_reason) from a Claude Read tool_result content."""
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "")
            if itype in ("image", "document"):
                return None, "binary"
            if itype == "text":
                txt = item.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
        raw = "\n".join(parts)
    elif isinstance(content, str):
        raw = content
    else:
        return None, "empty"

    cleaned = _SYSTEM_REMINDER_RE.sub("", raw).strip()
    if not cleaned:
        return None, "empty"
    low_start = cleaned[:120].lower()
    if any(low_start.startswith(pref) for pref in _CLAUDE_ERROR_PREFIXES):
        return None, "error"
    return cleaned, None


def _extract_gemini_read_text(obj: dict[str, Any]) -> tuple[str | None, str | None]:
    """Return (cleaned_text, skip_reason) from a Gemini GENERIC read_file response."""
    tf = obj.get("truncated_fields")
    if isinstance(tf, list) and "content" in tf:
        return None, "truncated"
    if isinstance(tf, dict) and "content" in tf:
        return None, "truncated"

    media = obj.get("media")
    if isinstance(media, list) and len(media) > 0:
        return None, "binary"

    raw = obj.get("content")
    if not isinstance(raw, str) or not raw.strip():
        return None, "empty"

    lines = raw.splitlines()
    idx = 0
    while idx < len(lines) and _GEMINI_META_LINE_RE.match(lines[idx]):
        idx += 1
    body = "\n".join(lines[idx:]).strip()
    if not body:
        return None, "empty"

    low_start = body[:120].lower()
    if low_start.startswith("showing binary file of type "):
        return None, "binary"
    if any(low_start.startswith(pref) for pref in _GEMINI_ERROR_PREFIXES):
        return None, "error"
    return body, None


def _record_path_folders(
    raw_path: str,
    cwd: str | None,
    folder_counts: collections.Counter[str],
    repo_candidates: collections.Counter[str],
) -> None:
    res = _normalize_preserving_case(raw_path, cwd)
    target = res[0] if res is not None else raw_path
    home_user = _home_username()
    seen_seg: set[str] = set()
    for seg in extract_dir_segments_from_path(target):
        low = seg.lower()
        if home_user and low == home_user:
            continue
        if low not in seen_seg:
            seen_seg.add(low)
            folder_counts[seg] += 1
    cand = extract_repo_candidates_from_path(target)
    if cand and (not home_user or cand.lower() != home_user):
        repo_candidates[cand] += 1


class _ClaudeReadsReader:
    """Streaming accumulator for privacy-safe file-read events in one Claude JSONL log."""

    def __init__(self, file_path: Path, claude_projects_dir: Path) -> None:
        parent_session, is_subagent, enc_proj = _claude_path_info(file_path, claude_projects_dir)
        self.parent_session = parent_session
        self.chat_id = file_path.stem if is_subagent else parent_session
        self.cwd: str | None = None
        self.cwd_seen = False
        self.home_user = _home_username()
        cwd_project = project_name_from_encoded_dir(enc_proj) if enc_proj else "unknown"
        if self.home_user and cwd_project.lower() == self.home_user:
            cwd_project = "unknown"
        self.cwd_project = cwd_project
        self.pending: dict[str, tuple[str, float | None, str | None]] = {}
        self.seen_results: set[str] = set()
        self.reads: list[list[Any]] = []
        self.folder_counts: collections.Counter[str] = collections.Counter()
        self.repo_candidates: collections.Counter[str] = collections.Counter()
        self.skipped = {"truncated": 0, "errors": 0, "binary": 0}

    def wants_bytes(self, raw: bytes) -> bool:
        return (
            ((not self.cwd_seen) and b'"cwd"' in raw)
            or (b'"tool_use"' in raw and b'"Read"' in raw)
            or (bool(self.pending) and b'"tool_result"' in raw)
        )

    def feed(self, obj: dict[str, Any]) -> None:
        if obj.get("cwd") and isinstance(obj.get("cwd"), str):
            self.cwd = obj["cwd"]
            self.cwd_seen = True
            proj = project_name_from_cwd(self.cwd)
            if proj != "unknown" and (not self.home_user or proj.lower() != self.home_user):
                self.cwd_project = proj
        msg = obj.get("message")
        if not isinstance(msg, dict):
            return
        content = msg.get("content")
        if not isinstance(content, list):
            return
        ts = _parse_iso_ts(obj.get("timestamp"))
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "tool_use" and block.get("name") == "Read":
                inp = block.get("input")
                tid = block.get("id")
                if isinstance(inp, dict) and tid:
                    fp = inp.get("file_path")
                    if isinstance(fp, str) and fp.strip():
                        self.pending[str(tid)] = (fp, ts, self.cwd)
            elif btype == "tool_result":
                tid = str(block.get("tool_use_id") or "")
                if not tid or tid not in self.pending or tid in self.seen_results:
                    continue
                self.seen_results.add(tid)
                fp, call_ts, call_cwd = self.pending.pop(tid)
                if block.get("is_error"):
                    self.skipped["errors"] += 1
                    continue
                text, skip_reason = _extract_claude_read_text(block.get("content"))
                if text is None:
                    if skip_reason == "binary":
                        self.skipped["binary"] += 1
                    elif skip_reason == "error":
                        self.skipped["errors"] += 1
                    continue
                event_ts = ts if ts is not None else call_ts
                if event_ts is None:
                    continue
                use_cwd = call_cwd or self.cwd
                norm = normalize_file_path(fp, use_cwd)
                if not norm:
                    continue
                _record_path_folders(fp, use_cwd, self.folder_counts, self.repo_candidates)
                self.reads.append([
                    event_ts,
                    _path_hash(norm),
                    _content_hash(text),
                    display_path_for(fp, use_cwd),
                    len(text),
                    _is_absolute(norm),
                ])

    def finish(self) -> dict[str, Any]:
        return {
            "provider": "claude",
            "chat_id": self.chat_id,
            "session_id": self.parent_session,
            "cwd_project": self.cwd_project if self.cwd_project != "unknown" else None,
            "folder_counts": dict(self.folder_counts.most_common(20)),
            "repo_candidates": dict(self.repo_candidates.most_common(10)),
            "reads": self.reads,
            "skipped": self.skipped,
        }


def summarize_claude_reads(file_path: Path, claude_projects_dir: Path) -> dict[str, Any]:
    """Extract privacy-safe file-read events from one Claude JSONL log file."""
    reader = _ClaudeReadsReader(file_path, claude_projects_dir)
    with open(file_path, "rb") as fh:
        for raw in fh:
            if not reader.wants_bytes(raw):
                continue
            try:
                obj = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if isinstance(obj, dict):
                reader.feed(obj)
    return reader.finish()


def summarize_gemini_reads(file_path: Path) -> dict[str, Any]:
    """Extract privacy-safe file-read events from one Gemini/Antigravity transcript."""
    cid = file_path.parents[2].name if len(file_path.parents) >= 3 else file_path.stem
    pending: list[tuple[str, str | None, float | None]] = []
    reads: list[list[Any]] = []
    folder_counts: collections.Counter[str] = collections.Counter()
    repo_candidates: collections.Counter[str] = collections.Counter()
    skipped = {"truncated": 0, "errors": 0, "binary": 0}

    with open(file_path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            if '"PLANNER_RESPONSE"' not in line and '"GENERIC"' not in line and '"CHECKPOINT"' not in line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            kind = obj.get("type")
            if kind in ("PLANNER_RESPONSE", "CHECKPOINT"):
                pending = []
                tool_calls = obj.get("tool_calls") if kind == "PLANNER_RESPONSE" else None
                call_ts = _parse_iso_ts(obj.get("created_at"))
                for tc in tool_calls if isinstance(tool_calls, list) else []:
                    if not isinstance(tc, dict):
                        continue
                    name = str(tc.get("name") or "")
                    args = tc.get("args")
                    fp = None
                    if isinstance(args, dict):
                        raw_p = args.get("Path") if args.get("Path") is not None else args.get("path")
                        if isinstance(raw_p, str) and raw_p.strip():
                            fp = raw_p
                    pending.append((name, fp, call_ts))
            elif kind == "GENERIC":
                if not pending:
                    continue
                name, fp, call_ts = pending.pop(0)
                if name.lower() != "read_file" or not fp:
                    continue
                text, skip_reason = _extract_gemini_read_text(obj)
                if text is None:
                    if skip_reason == "truncated":
                        skipped["truncated"] += 1
                    elif skip_reason == "binary":
                        skipped["binary"] += 1
                    elif skip_reason == "error":
                        skipped["errors"] += 1
                    continue
                event_ts = _parse_iso_ts(obj.get("created_at"))
                if event_ts is None:
                    event_ts = call_ts
                if event_ts is None:
                    continue
                norm = normalize_file_path(fp, None)
                if not norm:
                    continue
                _record_path_folders(fp, None, folder_counts, repo_candidates)
                reads.append([
                    event_ts,
                    _path_hash(norm),
                    _content_hash(text),
                    display_path_for(fp, None),
                    len(text),
                    _is_absolute(norm),
                ])

    return {
        "provider": "gemini",
        "chat_id": cid,
        "session_id": cid,
        "cwd_project": None,
        "folder_counts": dict(folder_counts.most_common(20)),
        "repo_candidates": dict(repo_candidates.most_common(10)),
        "reads": reads,
        "skipped": skipped,
    }


def _build_canonical(
    t3_meta: dict[str, Any] | None,
    session_projects: dict[str, str] | None,
) -> dict[str, str]:
    canonical = _t3_project_names(t3_meta)
    for pname in (session_projects or {}).values():
        if pname and pname not in ("Unknown", "Orchestration") and not is_scratch_project(pname):
            canonical.setdefault(pname.lower(), pname)
    return canonical


def _match_canonical_folder(seg: str, canonical: dict[str, str]) -> str | None:
    low = seg.strip().lower()
    if not low:
        return None
    if low in canonical:
        return canonical[low]
    # Unambiguous worktree prefix match: e.g. "widgetapp-repeats" -> "WidgetApp"
    matches = [
        (len(k), name)
        for k, name in canonical.items()
        if len(k) >= 4 and low.startswith(k + "-")
    ]
    if matches:
        matches.sort(key=lambda item: item[0], reverse=True)
        top_len = matches[0][0]
        top_names = {name for ln, name in matches if ln == top_len}
        if len(top_names) == 1:
            return top_names.pop()
    return None


def _resolve_chat_project(
    entry: dict[str, Any],
    session_projects: dict[str, str],
    t3_by_native: dict[str, dict[str, Any]],
    canonical: dict[str, str],
) -> str:
    sid = str(entry.get("session_id") or "")
    existing = session_projects.get(sid)
    if existing and existing != "Unknown":
        return existing

    t3_info = _find_t3_info(t3_by_native, sid)
    if t3_info:
        child_count = int(t3_info.get("child_count") or 0)
        if child_count < 2:
            by_title = _project_from_title(t3_info.get("title"), canonical)
            if by_title:
                return by_title
        t3_proj = t3_info.get("project")
        if t3_proj and not is_scratch_project(t3_proj):
            return canonical.get(str(t3_proj).strip().lower(), str(t3_proj).strip()[:48])

    # Match folder segments from read paths against known canonical projects.
    folder_counts = entry.get("folder_counts") or {}
    if canonical and folder_counts:
        matched: collections.Counter[str] = collections.Counter()
        for seg, cnt in folder_counts.items():
            canon = _match_canonical_folder(str(seg), canonical)
            if canon:
                matched[canon] += int(cnt or 0)
        if matched:
            return matched.most_common(1)[0][0]

    cwd_proj = entry.get("cwd_project")
    if cwd_proj and not is_scratch_project(cwd_proj):
        return canonical.get(str(cwd_proj).strip().lower(), str(cwd_proj).strip()[:48])

    # Only when no canonical project list exists (e.g. standalone run without T3/GitHub):
    if not canonical:
        repo_cands = entry.get("repo_candidates") or {}
        if repo_cands:
            top_cand = max(repo_cands.items(), key=lambda kv: int(kv[1] or 0))[0]
            if not is_scratch_project(top_cand):
                return str(top_cand)[:48]

    return "Unknown"


def combine_reads(
    entries: list[dict[str, Any]],
    *,
    provider: str,
    now: float,
    lookback_days: int = 30,
    session_projects: dict[str, str] | None = None,
    t3_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Chronologically classify repeated file reads for one provider."""
    provider_label = "Claude" if provider == "claude" else "Gemini"
    tool_name = "Read" if provider == "claude" else "read_file"
    since = now - lookback_days * 86400

    sess_proj = session_projects or {}
    t3_by_native = (t3_meta or {}).get("by_native_id") or {}
    canonical = _build_canonical(t3_meta, sess_proj)

    events: list[tuple[float, str, int, str, str, str, str, int]] = []
    skipped_totals = {"truncated": 0, "errors": 0, "binary": 0}

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        sk = entry.get("skipped") or {}
        for k in skipped_totals:
            skipped_totals[k] += int(sk.get(k) or 0)
        raw_reads = entry.get("reads") or []
        if not raw_reads:
            continue
        project = _resolve_chat_project(entry, sess_proj, t3_by_native, canonical)
        chat_id = str(entry.get("chat_id") or entry.get("session_id") or "")
        for seq, rec in enumerate(raw_reads):
            if not isinstance(rec, list) or len(rec) < 5:
                continue
            try:
                ts = float(rec[0])
                chars = int(rec[4])
            except (TypeError, ValueError):
                continue
            if ts < since or chars <= 0:
                continue
            path_h = str(rec[1])
            content_h = str(rec[2])
            if len(rec) > 5 and not rec[5]:
                # The log does not say which folder "README.md" was in, so it can only
                # be the same file within one project, or one chat if that is unknown.
                place = chat_id if project in ("Unknown", "Orchestration") else project
                path_h = _path_hash(f"{place}\n{path_h}")
            disp = _refine_display_path(str(rec[3]), project)
            events.append((ts, chat_id, seq, project, path_h, content_h, disp, chars))

    # Chronological order across all chats for this provider.
    events.sort(key=lambda e: (e[0], e[1], e[2]))

    seen_chat_exact: set[tuple[str, str, str]] = set()
    seen_all_exact: set[tuple[str, str]] = set()
    seen_all_path: set[str] = set()

    overall_reads: collections.Counter[str] = collections.Counter()
    overall_chars: collections.Counter[str] = collections.Counter()
    active_chats: set[str] = set()

    proj_stats: dict[str, dict[str, Any]] = {}
    file_stats: dict[str, dict[str, Any]] = {}

    for _, chat_id, _, project, path_h, content_h, disp, chars in events:
        if (chat_id, path_h, content_h) in seen_chat_exact:
            bucket = "same_chat"
        elif (path_h, content_h) in seen_all_exact:
            bucket = "earlier_chat"
        elif path_h in seen_all_path:
            bucket = "different_part"
        else:
            bucket = "first_time"

        seen_chat_exact.add((chat_id, path_h, content_h))
        seen_all_exact.add((path_h, content_h))
        seen_all_path.add(path_h)

        active_chats.add(chat_id)
        overall_reads[bucket] += 1
        overall_chars[bucket] += chars

        ps = proj_stats.setdefault(
            project,
            {
                "chats": set(),
                "reads": collections.Counter(),
                "chars": collections.Counter(),
            },
        )
        ps["chats"].add(chat_id)
        ps["reads"][bucket] += 1
        ps["chars"][bucket] += chars

        fs = file_stats.setdefault(
            path_h,
            {
                "display_path": disp,
                "projects": collections.Counter(),
                "chats": set(),
                "reads": collections.Counter(),
                "chars": collections.Counter(),
            },
        )
        # Prefer the shorter/cleaner project-relative display label if available.
        if len(disp) < len(fs["display_path"]) and "/" in disp:
            fs["display_path"] = disp
        fs["projects"][project] += 1
        fs["chats"].add(chat_id)
        fs["reads"][bucket] += 1
        fs["chars"][bucket] += chars

    total_reads = sum(overall_reads.values())
    total_chars = sum(overall_chars.values())
    same_text_reads = overall_reads["same_chat"] + overall_reads["earlier_chat"]
    same_text_chars = overall_chars["same_chat"] + overall_chars["earlier_chat"]

    buckets: dict[str, dict[str, Any]] = {}
    for bkey in ("first_time", "same_chat", "earlier_chat", "different_part"):
        c = overall_chars[bkey]
        buckets[bkey] = {
            "reads": overall_reads[bkey],
            "chars": c,
            "approx_tokens": _approx_tokens(c),
            "share_pct": _pct(c, total_chars),
        }

    by_project: list[dict[str, Any]] = []
    for proj, ps in proj_stats.items():
        p_total_chars = sum(ps["chars"].values())
        p_same_chars = ps["chars"]["same_chat"] + ps["chars"]["earlier_chat"]
        p_same_reads = ps["reads"]["same_chat"] + ps["reads"]["earlier_chat"]
        by_project.append({
            "project": proj,
            "chats": len(ps["chats"]),
            "total_reads": sum(ps["reads"].values()),
            "total_chars": p_total_chars,
            "approx_tokens": _approx_tokens(p_total_chars),
            "same_text_reads": p_same_reads,
            "same_chat_reads": ps["reads"]["same_chat"],
            "earlier_chat_reads": ps["reads"]["earlier_chat"],
            "different_part_reads": ps["reads"]["different_part"],
            "same_text_chars": p_same_chars,
            "same_text_tokens": _approx_tokens(p_same_chars),
            "same_chat_tokens": _approx_tokens(ps["chars"]["same_chat"]),
            "earlier_chat_tokens": _approx_tokens(ps["chars"]["earlier_chat"]),
            "same_text_pct": _pct(p_same_chars, p_total_chars),
        })
    by_project.sort(key=lambda r: (r["same_text_chars"], r["total_chars"], r["project"]), reverse=True)

    repeated_files: list[dict[str, Any]] = []
    for path_h, fs in file_stats.items():
        f_same_reads = fs["reads"]["same_chat"] + fs["reads"]["earlier_chat"]
        if f_same_reads <= 0:
            continue
        f_same_chars = fs["chars"]["same_chat"] + fs["chars"]["earlier_chat"]
        f_total_chars = sum(fs["chars"].values())
        primary_proj = fs["projects"].most_common(1)[0][0] if fs["projects"] else "Unknown"
        repeated_files.append({
            "path_hash": path_h,
            "display_path": fs["display_path"],
            "project": primary_proj,
            "chats": len(fs["chats"]),
            "total_reads": sum(fs["reads"].values()),
            "same_text_reads": f_same_reads,
            "same_chat_reads": fs["reads"]["same_chat"],
            "earlier_chat_reads": fs["reads"]["earlier_chat"],
            "different_part_reads": fs["reads"]["different_part"],
            "same_text_chars": f_same_chars,
            "same_text_tokens": _approx_tokens(f_same_chars),
            "same_chat_tokens": _approx_tokens(fs["chars"]["same_chat"]),
            "earlier_chat_tokens": _approx_tokens(fs["chars"]["earlier_chat"]),
            "total_tokens": _approx_tokens(f_total_chars),
        })
    repeated_files.sort(
        key=lambda r: (r["same_text_chars"], r["same_text_reads"], r["display_path"]),
        reverse=True,
    )
    top_files = repeated_files[:TOP_FILES_LIMIT]

    # If two distinct full paths shortened to the exact same display label, mark them apart.
    disp_counts = collections.Counter(f["display_path"] for f in top_files)
    seen_disp: collections.Counter[str] = collections.Counter()
    for f in top_files:
        dp = f["display_path"]
        if disp_counts[dp] > 1:
            seen_disp[dp] += 1
            f["display_path"] = f"{dp} (#{seen_disp[dp]})"

    return {
        "available": total_reads > 0,
        "provider": provider,
        "provider_label": provider_label,
        "tool_name": tool_name,
        "days": lookback_days,
        "chats": len(active_chats),
        "unique_files": len(seen_all_path),
        "total_reads": total_reads,
        "total_chars": total_chars,
        "approx_tokens": _approx_tokens(total_chars),
        "same_text_reads": same_text_reads,
        "same_text_chars": same_text_chars,
        "same_text_tokens": _approx_tokens(same_text_chars),
        "same_text_pct": _pct(same_text_chars, total_chars),
        "buckets": buckets,
        "by_project": by_project,
        "top_files": top_files,
        "skipped": skipped_totals,
    }


def _cached_summaries(
    cache_path: Path,
    items: Iterable[Path | tuple[Path, float]],
    summarize: Callable[[Path], dict[str, Any]],
    now: float,
) -> list[dict[str, Any]]:
    """Summarise each recent log, reusing the cached summary of files that have not changed."""
    cache = load_cache(cache_path)
    dirty = False
    if cache.get("rules") != RULES_VERSION:
        cache = {"files": {}, "rules": RULES_VERSION}
        dirty = True
    before_len = len(cache["files"])
    live: set[str] = set()
    entries: list[dict[str, Any]] = []
    cutoff = now - KEEP_DAYS * 86400
    for item in items:
        try:
            if isinstance(item, tuple):
                path, mtime = item
            else:
                path, mtime = item, item.stat().st_mtime
            if mtime < cutoff:
                continue
            data, sig = get_cached_entry(cache, path)
            if sig is None:
                continue
            if data is None:
                data = summarize(path)
                put_cached_entry(cache, sig, data)
                dirty = True
        except OSError:
            continue
        live.add(sig[0])
        entries.append(data)
    prune_cache(cache, live)
    if dirty or len(cache["files"]) != before_len or not cache_path.exists():
        save_cache(cache_path, cache)
    return entries


def load_claude_repeats(
    claude_dir: Path,
    data_dir: Path,
    now: float,
    lookback_days: int = 30,
    *,
    session_projects: dict[str, str] | None = None,
    t3_meta: dict[str, Any] | None = None,
    claude_files: list[tuple[Path, float]] | None = None,
) -> dict[str, Any]:
    """Load repeated file-read stats from Claude logs, cached in `data/claude_repeats_cache.json`."""
    if claude_files is None:
        from .parsers import list_claude_files
        claude_files = list_claude_files(claude_dir)
    entries = _cached_summaries(
        data_dir / "claude_repeats_cache.json",
        claude_files,
        lambda path: summarize_claude_reads(path, claude_dir),
        now,
    )
    return combine_reads(
        entries,
        provider="claude",
        now=now,
        lookback_days=lookback_days,
        session_projects=session_projects,
        t3_meta=t3_meta,
    )


def load_gemini_repeats(
    gemini_dir: Path,
    t3_dir: Path,
    data_dir: Path,
    now: float,
    lookback_days: int = 30,
    *,
    session_projects: dict[str, str] | None = None,
    t3_meta: dict[str, Any] | None = None,
    transcripts: list[Path] | None = None,
) -> dict[str, Any]:
    """Load repeated file-read stats from Gemini/Antigravity transcripts, cached in `data/gemini_repeats_cache.json`."""
    paths = transcripts if transcripts is not None else _gemini_transcripts(gemini_dir, t3_dir)
    entries = _cached_summaries(data_dir / "gemini_repeats_cache.json", paths, summarize_gemini_reads, now)
    return combine_reads(
        entries,
        provider="gemini",
        now=now,
        lookback_days=lookback_days,
        session_projects=session_projects,
        t3_meta=t3_meta,
    )


def load_repeats(
    *,
    claude_dir: Path,
    gemini_dir: Path,
    t3_dir: Path,
    data_dir: Path,
    now: float,
    lookback_days: int = 30,
    session_projects: dict[str, str] | None = None,
    t3_meta: dict[str, Any] | None = None,
    claude_files: list[tuple[Path, float]] | None = None,
    transcripts: list[Path] | None = None,
) -> dict[str, Any]:
    """Load repeated file-read stats for Claude and Gemini (always kept separate)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    return {
        "claude": load_claude_repeats(
            claude_dir,
            data_dir,
            now,
            lookback_days,
            session_projects=session_projects,
            t3_meta=t3_meta,
            claude_files=claude_files,
        ),
        "gemini": load_gemini_repeats(
            gemini_dir,
            t3_dir,
            data_dir,
            now,
            lookback_days,
            session_projects=session_projects,
            t3_meta=t3_meta,
            transcripts=transcripts,
        ),
    }


def _fmt_tok(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1e6:.1f}M"
    if n >= 1_000:
        return f"{n / 1e3:.0f}k"
    return str(n)


def repeat_summary_lines(repeats: dict[str, Any] | None) -> list[str]:
    """Concise plain-English CLI summary lines (Claude and Gemini separate)."""
    if not isinstance(repeats, dict):
        return []
    lines: list[str] = []
    for pkey in ("claude", "gemini"):
        r = repeats.get(pkey) or {}
        if not r.get("available"):
            continue
        b = r["buckets"]
        lines.append(
            f"Same file text read again ({r['provider_label']}, {r['tool_name']} tool, {r['days']}d, approx.): "
            f"{r['same_text_pct']:.0f}% (~{_fmt_tok(r['same_text_tokens'])} tok; "
            f"{b['same_chat']['share_pct']:.0f}% same chat, "
            f"{b['earlier_chat']['share_pct']:.0f}% earlier chat, "
            f"{b['different_part']['share_pct']:.0f}% different lines/changed)"
        )
        proj_parts = [
            f"{p['project']} {p['same_text_pct']:.0f}% (~{_fmt_tok(p['same_text_tokens'])} tok)"
            for p in (r.get("by_project") or [])[:4]
            if p["same_text_reads"] > 0
        ]
        if proj_parts:
            lines.append(f"  by project: {', '.join(proj_parts)}")
        top_parts = [
            f"{f['display_path']} ({f['same_text_reads']}x, ~{_fmt_tok(f['same_text_tokens'])} tok)"
            for f in (r.get("top_files") or [])[:3]
        ]
        if top_parts:
            lines.append(f"  most repeated: {', '.join(top_parts)}")
    return lines


def repeat_detail_lines(repeats: dict[str, Any]) -> list[str]:
    """Detailed plain-English text report for `python -m usagenotes repeats`."""
    lines: list[str] = ["Same file text read again", "-------------------------"]
    any_data = False
    for pkey in ("claude", "gemini"):
        r = repeats.get(pkey) or {}
        if not r.get("available"):
            lines.append(f"{r.get('provider_label', pkey.title())}: no file-read tool calls found in the last {r.get('days', 30)} days.")
            continue
        any_data = True
        b = r["buckets"]
        lines.append(
            f"{r['provider_label']} ({r['tool_name']} tool, last {r['days']} days, "
            f"{r['chats']} chats, {r['total_reads']:,} reads, ~{_fmt_tok(r['approx_tokens'])} approx. tokens):"
        )
        lines.append(
            f"  Same text read again: {r['same_text_pct']:.1f}% "
            f"({r['same_text_reads']:,} reads, ~{_fmt_tok(r['same_text_tokens'])} approx. tokens)"
        )
        lines.append(
            f"    First time read:                    {b['first_time']['share_pct']:5.1f}%  "
            f"({b['first_time']['reads']:,} reads, ~{_fmt_tok(b['first_time']['approx_tokens'])} tok)"
        )
        lines.append(
            f"    Same text again (same chat):        {b['same_chat']['share_pct']:5.1f}%  "
            f"({b['same_chat']['reads']:,} reads, ~{_fmt_tok(b['same_chat']['approx_tokens'])} tok)"
        )
        lines.append(
            f"    Same text again (earlier chat):     {b['earlier_chat']['share_pct']:5.1f}%  "
            f"({b['earlier_chat']['reads']:,} reads, ~{_fmt_tok(b['earlier_chat']['approx_tokens'])} tok)"
        )
        lines.append(
            f"    Same file, different text or lines: {b['different_part']['share_pct']:5.1f}%  "
            f"({b['different_part']['reads']:,} reads, ~{_fmt_tok(b['different_part']['approx_tokens'])} tok)"
        )
        if r.get("by_project"):
            lines.append("  By project:")
            for p in r["by_project"]:
                lines.append(
                    f"    {p['project']}: {p['same_text_pct']:.0f}% same text again "
                    f"({p['same_text_reads']:,} repeated reads: {p['same_chat_reads']} same chat, "
                    f"{p['earlier_chat_reads']} earlier; ~{_fmt_tok(p['same_text_tokens'])} tok of ~{_fmt_tok(p['approx_tokens'])})"
                )
        if r.get("top_files"):
            lines.append("  Files repeated most:")
            for f in r["top_files"][:10]:
                lines.append(
                    f"    {f['display_path']} [{f['project']}]: {f['same_text_reads']}x "
                    f"({f['same_chat_reads']} same chat, {f['earlier_chat_reads']} earlier), "
                    f"~{_fmt_tok(f['same_text_tokens'])} approx. tokens"
                )
        else:
            lines.append("  Files repeated most: none (no file had the same text read more than once).")
    if any_data:
        lines.append("")
        lines.append(f"Note: {HONESTY_NOTE}")
    return lines


def _parse_now(raw: str | None) -> float:
    if not raw:
        return time.time()
    try:
        return float(raw)
    except ValueError:
        return dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()


def repeats_main(argv: list[str], default_data_dir: Path) -> int:
    """CLI handler for `python -m usagenotes repeats`."""
    p = argparse.ArgumentParser(
        prog="python -m usagenotes repeats",
        description="Show how often chats read the same file text again (Claude and Gemini separately).",
    )
    p.add_argument("--days", type=int, default=30, help="Lookback window in days (default: 30)")
    p.add_argument("--json", action="store_true", help="Print JSON output instead of plain text")
    p.add_argument("--data-dir", type=Path, default=default_data_dir)
    home = Path.home()
    p.add_argument("--claude-dir", type=Path, default=home / ".claude" / "projects")
    p.add_argument("--t3-dir", type=Path, default=home / ".t3" / "userdata")
    p.add_argument("--gemini-dir", type=Path, default=home / ".gemini" / "antigravity")
    p.add_argument("--now", default=None, help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    if args.days <= 0:
        p.error("--days must be positive")
    now = _parse_now(args.now)
    t3_meta = load_t3_metadata(args.t3_dir)
    repeats = load_repeats(
        claude_dir=args.claude_dir,
        gemini_dir=args.gemini_dir,
        t3_dir=args.t3_dir,
        data_dir=args.data_dir,
        now=now,
        lookback_days=args.days,
        t3_meta=t3_meta,
    )
    if args.json:
        print(json.dumps(repeats, indent=2))
    else:
        text = "\n".join(repeat_detail_lines(repeats))
        try:
            print(text)
        except UnicodeEncodeError:
            print(text.encode("ascii", "replace").decode("ascii"))
    return 0
