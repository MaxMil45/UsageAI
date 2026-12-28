"""Read-only streaming parsers for Claude, ChatGPT/Codex, and T3 Gemini/Antigravity logs."""

from __future__ import annotations

import collections
import datetime as dt
import glob
import json
import os
from pathlib import Path
from typing import Any

from .cache import get_cached_entry, put_cached_entry
from .classify import classify_turn
from .privacy import (
    extract_dir_segments_from_path,
    extract_paths_from_text,
    extract_word_counts,
    project_name_from_cwd,
    project_name_from_encoded_dir,
    sanitize_label,
)
from .reread import claude_cache_write_weighted_tokens

HOUR = 3600
CLAUDE_MODEL_WEIGHT = {"opus": 1.0, "fable": 2.0, "sonnet": 0.6, "haiku": 0.2}
KIND_TO_CODE = {
    "building": "b",
    "reading": "r",
    "testing": "t",
    "other": "o",
}
CODE_TO_KIND = {v: k for k, v in KIND_TO_CODE.items()}
KEEP_DAYS_IN_CACHE = 95


import re

_GH_PR_URL_RE = re.compile(r"https?://github\.com/([A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+)/pull/(\d+)", re.IGNORECASE)
_ORCH_TOOL_RE = re.compile(
    r"(?:delegate_task|invoke_subagent|^agent$|send_message|t3_thread_(?:send|read|launch|list|organize|handoff)|"
    r"orchestrator_capabilities|task_status|task_cancel|manage_subagents)",
    re.IGNORECASE,
)


def _is_orch_tool(name: str) -> bool:
    base = (name or "").strip().split("__")[-1]
    return bool(_ORCH_TOOL_RE.search(base))


def _record_tool_folders(inp: Any, cmd_preview: str, folder_counts: collections.Counter[str]) -> None:
    candidates: list[str] = []
    if isinstance(inp, dict):
        for key in ("file_path", "path", "Path", "notebook_path", "cwd", "directory", "target_file"):
            val = inp.get(key)
            if isinstance(val, str):
                candidates.append(val)
    if cmd_preview:
        candidates.extend(extract_paths_from_text(cmd_preview))
    for raw_p in candidates:
        seen_in_path: set[str] = set()
        for seg in extract_dir_segments_from_path(raw_p):
            low = seg.lower()
            if low not in seen_in_path:
                seen_in_path.add(low)
                folder_counts[seg] += 1


def _extract_tool_result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return ""


def _parse_iso_ts(raw: Any) -> float | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        return dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _short_model_name(raw: Any) -> str:
    s = str(raw or "unknown").strip()
    if not s:
        return "unknown"
    # Keep exact model ids (even 24+ char names like gemini-4-hydrogen-tiered-high)
    # without feeding them through the opaque-secret regex.
    cleaned = "".join(ch for ch in s if ch.isalnum() or ch in "._-:/")
    return cleaned[:64] if cleaned else "unknown"


def _claude_model_weight(model: str) -> float:
    low = model.lower()
    return next((v for name, v in CLAUDE_MODEL_WEIGHT.items() if name in low), 1.0)


def _find_rate_limit_hits(obj: Any, out: set[int]) -> None:
    """Recursively locate Claude 5-hour rejected rate_limit_info resetsAt values."""
    if isinstance(obj, dict):
        rl = obj.get("rate_limit_info")
        if (
            isinstance(rl, dict)
            and rl.get("rateLimitType") == "five_hour"
            and rl.get("status") == "rejected"
            and rl.get("resetsAt") is not None
        ):
            try:
                out.add(int(rl["resetsAt"]))
            except (TypeError, ValueError):
                pass
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _find_rate_limit_hits(v, out)
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, (dict, list)):
                _find_rate_limit_hits(v, out)


def _claude_path_info(file_path: Path, claude_projects_dir: Path) -> tuple[str, bool, str]:
    """Return (parent_session_id, is_subagent, encoded_project_dir)."""
    try:
        rel = file_path.relative_to(claude_projects_dir)
        parts = rel.parts
    except ValueError:
        parts = file_path.parts
    enc_proj = parts[0] if len(parts) >= 2 else ""
    stem = file_path.stem
    low_parts = [p.lower() for p in parts]
    if "subagents" in low_parts:
        idx = low_parts.index("subagents")
        parent = parts[idx - 1] if idx >= 1 else stem
        return parent, True, enc_proj
    return stem, False, enc_proj


def _extract_claude_user_text(msg: Any) -> str:
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                txt = item.get("text")
                if isinstance(txt, str):
                    chunks.append(txt)
            elif isinstance(item, str):
                chunks.append(item)
        return "\n".join(chunks)
    return ""


def _tool_cmd_preview(inp: Any) -> str:
    if not isinstance(inp, dict):
        return ""
    for key in ("command", "CommandLine", "cmd", "script"):
        val = inp.get(key)
        if isinstance(val, str):
            return val[:240]
    return ""


def list_claude_files(claude_projects_dir: Path) -> list[tuple[Path, float]]:
    """Return sorted (path, mtime) pairs for all JSONL logs under claude_projects_dir."""
    if not claude_projects_dir.exists():
        return []
    found: list[tuple[str, float]] = []
    for root, _, names in os.walk(claude_projects_dir):
        for name in names:
            if not name.endswith(".jsonl"):
                continue
            full = os.path.join(root, name)
            try:
                mtime = os.stat(full).st_mtime
            except OSError:
                continue
            found.append((full, mtime))
    found.sort(key=lambda item: item[0])
    return [(Path(p), mtime) for p, mtime in found]


class _ClaudeFileParser:
    """Streaming accumulator for a single Claude JSONL log file."""

    def __init__(self, file_path: Path, claude_projects_dir: Path, cutoff_ts: float) -> None:
        self.file_path = file_path
        self.parent_session, self.is_subagent, enc_proj = _claude_path_info(file_path, claude_projects_dir)
        self.cutoff_ts = cutoff_ts
        self.project = project_name_from_encoded_dir(enc_proj) if enc_proj else "unknown"
        self.cwd_seen = False
        self.title: str | None = None
        self.agent_name: str | None = None
        self.slug: str | None = None
        self._slug_checked = False
        self.pr_repos: set[str] = set()
        self.pr_links: dict[str, dict[str, Any]] = {}
        self.gh_create_tool_ids: set[str] = set()
        self.folder_counts: collections.Counter[str] = collections.Counter()
        self.total_tool_calls = 0
        self.orch_tool_calls = 0
        self.hits: set[int] = set()
        self.word_counts: collections.Counter[str] = collections.Counter()
        self.user_turns = 0
        self.msgs: dict[str, list[Any]] = {}
        self.msg_tools: dict[str, list[tuple[str, str]]] = {}
        self.seen_tool_ids: set[str] = set()
        self._effort_cache: dict[str, str | None] = {}
        self._stream_id = file_path.stem if self.is_subagent else self.parent_session

    def wants_bytes(self, raw: bytes) -> bool:
        if b'"message"' in raw:
            return True
        return (
            (b'"rate_limit_info"' in raw and b'"five_hour"' in raw)
            or b'"custom-title"' in raw
            or b'"agent-name"' in raw
            or b'"pr-link"' in raw
            or ((not self.cwd_seen) and b'"cwd"' in raw)
        )

    def _sanitize_effort(self, raw_effort: Any) -> str | None:
        if not raw_effort:
            return None
        key = str(raw_effort)
        if key in self._effort_cache:
            return self._effort_cache[key]
        val = sanitize_label(key, fallback="", max_len=24).lower() or None
        self._effort_cache[key] = val
        return val

    def feed(self, obj: dict[str, Any], *, has_rl: bool = True, has_usage: bool = True) -> None:
        if not self.cwd_seen and obj.get("cwd"):
            proj_from_cwd = project_name_from_cwd(obj.get("cwd"))
            if proj_from_cwd != "unknown":
                self.project = proj_from_cwd
            self.cwd_seen = True

        if not self._slug_checked and obj.get("slug"):
            self.slug = sanitize_label(obj.get("slug"), fallback="", max_len=60) or None
            self._slug_checked = True

        etype = obj.get("type")
        if etype == "custom-title" and obj.get("customTitle"):
            self.title = sanitize_label(obj.get("customTitle"), fallback="", max_len=72) or self.title
        elif etype == "agent-name" and obj.get("agentName"):
            self.agent_name = sanitize_label(obj.get("agentName"), fallback="", max_len=72) or self.agent_name
        elif etype == "pr-link":
            repo = obj.get("prRepository")
            num = obj.get("prNumber")
            if isinstance(repo, str) and "/" in repo:
                repo_s = repo.strip()
                self.pr_repos.add(repo_s)
                if num is not None:
                    try:
                        num_i = int(num)
                        url = str(obj.get("prUrl") or f"https://github.com/{repo_s}/pull/{num_i}")
                        self.pr_links[f"{repo_s.lower()}#{num_i}"] = {
                            "repo": repo_s,
                            "number": num_i,
                            "url": url,
                            "state": "unknown",
                            "source": "pr-link",
                        }
                    except (TypeError, ValueError):
                        pass

        if has_rl:
            _find_rate_limit_hits(obj, self.hits)

        if etype == "user":
            msg_u = obj.get("message")
            if self.gh_create_tool_ids and isinstance(msg_u, dict) and isinstance(msg_u.get("content"), list):
                for blk in msg_u["content"]:
                    if isinstance(blk, dict) and blk.get("type") == "tool_result":
                        tid = blk.get("tool_use_id")
                        if tid in self.gh_create_tool_ids:
                            rtext = _extract_tool_result_text(blk.get("content"))
                            for m_pr in _GH_PR_URL_RE.finditer(rtext):
                                repo_s = m_pr.group(1)
                                num_i = int(m_pr.group(2))
                                self.pr_repos.add(repo_s)
                                self.pr_links[f"{repo_s.lower()}#{num_i}"] = {
                                    "repo": repo_s,
                                    "number": num_i,
                                    "url": m_pr.group(0),
                                    "state": "unknown",
                                    "source": "gh_pr_create",
                                }
            if (
                not self.is_subagent
                and not obj.get("isMeta")
                and not obj.get("isCompactSummary")
                and not obj.get("toolUseResult")
                and not obj.get("sourceToolUseID")
            ):
                text = _extract_claude_user_text(msg_u)
                wc = extract_word_counts(text)
                if wc:
                    self.word_counts.update(wc)
                    self.user_turns += 1

        if has_usage:
            msg = obj.get("message")
            if not isinstance(msg, dict):
                return
            mid = msg.get("id")
            usage = msg.get("usage")
            if not mid or not isinstance(usage, dict):
                return
            content = msg.get("content")
            if isinstance(content, list):
                tlist = self.msg_tools.setdefault(mid, [])
                for blk in content:
                    if isinstance(blk, dict) and blk.get("type") == "tool_use":
                        tname = str(blk.get("name") or "")
                        tinp = blk.get("input")
                        cmd_p = _tool_cmd_preview(tinp)
                        tlist.append((tname, cmd_p))
                        tid = blk.get("id")
                        tool_sig = tid if tid else f"{mid}:{tname}:{len(tlist)}"
                        if tool_sig not in self.seen_tool_ids:
                            self.seen_tool_ids.add(tool_sig)
                            self.total_tool_calls += 1
                            if _is_orch_tool(tname):
                                self.orch_tool_calls += 1
                            _record_tool_folders(tinp, cmd_p, self.folder_counts)
                            if tid and "gh pr create" in cmd_p.lower():
                                self.gh_create_tool_ids.add(tid)
            inp = int(usage.get("input_tokens") or 0)
            cc = int(usage.get("cache_creation_input_tokens") or 0)
            cr = int(usage.get("cache_read_input_tokens") or 0)
            out = int(usage.get("output_tokens") or 0)
            cc_detail = usage.get("cache_creation")
            cc_5m = int(cc_detail.get("ephemeral_5m_input_tokens") or 0) if isinstance(cc_detail, dict) else 0
            cc_1h = int(cc_detail.get("ephemeral_1h_input_tokens") or 0) if isinstance(cc_detail, dict) else 0
            rec = self.msgs.get(mid)
            if rec is not None:
                # Streaming chunks share one message.id; keep the fullest token counts.
                rec[5] = max(rec[5], inp)
                rec[6] = max(rec[6], cc)
                rec[7] = max(rec[7], cr)
                rec[8] = max(rec[8], out)
                rec[10] = max(rec[10], cc_5m)
                rec[11] = max(rec[11], cc_1h)
                w = _claude_model_weight(rec[2])
                units_cr = (0.1 * rec[7]) * w / 1e6
                units_new = (rec[5] + claude_cache_write_weighted_tokens(rec[6], rec[10], rec[11]) + 5.0 * rec[8]) * w / 1e6
                rec[3] = round(units_new + units_cr, 6)
                rec[4] = round(units_cr, 6)
                if not rec[12]:
                    raw_effort = obj.get("perTurnEffort")
                    if raw_effort is None:
                        raw_effort = obj.get("effort")
                    effort = self._sanitize_effort(raw_effort)
                    if effort:
                        rec[12] = effort
                return
            ts = _parse_iso_ts(obj.get("timestamp"))
            if ts is None or ts < self.cutoff_ts:
                return
            raw_effort = obj.get("perTurnEffort")
            if raw_effort is None:
                raw_effort = obj.get("effort")
            effort = self._sanitize_effort(raw_effort)
            model = _short_model_name(msg.get("model"))
            w = _claude_model_weight(model)
            units_cr = (0.1 * cr) * w / 1e6
            units_new = (inp + claude_cache_write_weighted_tokens(cc, cc_5m, cc_1h) + 5.0 * out) * w / 1e6
            self.msgs[mid] = [
                mid,
                ts,
                model,
                round(units_new + units_cr, 6),
                round(units_cr, 6),
                inp,
                cc,
                cr,
                out,
                "o",
                cc_5m,
                cc_1h,
                effort,
                self._stream_id,
            ]

    def finish(self) -> dict[str, Any]:
        for mid, rec in self.msgs.items():
            tools = self.msg_tools.get(mid)
            if tools:
                rec[9] = KIND_TO_CODE.get(classify_turn(tools), "o")

        resolved_title = self.title or self.agent_name or self.slug or self.parent_session[:8]
        return {
            "provider": "claude",
            "session_id": self.parent_session,
            "is_subagent": self.is_subagent,
            "project": self.project,
            "title": resolved_title,
            "pr_repos": sorted(self.pr_repos),
            "pr_links": list(self.pr_links.values()),
            "folder_counts": dict(self.folder_counts.most_common(20)),
            "total_tool_calls": self.total_tool_calls,
            "orch_tool_calls": self.orch_tool_calls,
            "hits": sorted(self.hits),
            "user_turns": self.user_turns,
            "words": dict(self.word_counts),
            "msgs": list(self.msgs.values()),
        }


def parse_claude_file(file_path: Path, claude_projects_dir: Path, cutoff_ts: float) -> dict[str, Any]:
    """Stream a single Claude JSONL log file into a compact privacy-safe summary."""
    parser = _ClaudeFileParser(file_path, claude_projects_dir, cutoff_ts)
    with open(file_path, "rb") as fh:
        for raw in fh:
            if not raw or not parser.wants_bytes(raw):
                continue
            has_usage = b'"usage"' in raw
            has_rl = b'"rate_limit_info"' in raw and b'"five_hour"' in raw
            try:
                obj = json.loads(raw.decode("utf-8", errors="ignore"))
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            parser.feed(obj, has_rl=has_rl, has_usage=has_usage)
    return parser.finish()


def load_claude_data(
    claude_projects_dir: Path,
    cache: dict[str, Any],
    now: float,
    lookback_days: int = 30,
    *,
    claude_files: list[tuple[Path, float]] | None = None,
    pre_scanned_keys: set[str] | None = None,
) -> dict[str, Any]:
    """Scan Claude JSONL logs with caching and global message-id deduplication."""
    if not claude_projects_dir.exists():
        return {"msgs": [], "hits": [], "sessions": {}, "pr_repos": [], "files_scanned": 0, "files_cached": 0}

    scan_cutoff = now - max(lookback_days, 30) * 24 * HOUR
    cache_cutoff = now - KEEP_DAYS_IN_CACHE * 24 * HOUR
    if claude_files is None:
        claude_files = list_claude_files(claude_projects_dir)

    live_keys: set[str] = set()
    files_scanned = 0
    files_cached = 0
    parsed_entries: list[dict[str, Any]] = []

    for fpath, mtime in claude_files:
        if mtime < scan_cutoff:
            continue
        cached, sig = get_cached_entry(cache, fpath)
        if sig is None:
            continue
        live_keys.add(sig[0])
        if cached is not None and cached.get("provider") == "claude":
            if pre_scanned_keys and sig[0] in pre_scanned_keys:
                files_scanned += 1
            else:
                files_cached += 1
            parsed_entries.append(cached)
            continue
        try:
            data = parse_claude_file(fpath, claude_projects_dir, cache_cutoff)
        except OSError:
            continue
        put_cached_entry(cache, sig, data)
        files_scanned += 1
        parsed_entries.append(data)

    # Prune only Claude entries when scanning live dir.
    stale_claude = [
        k for k, v in cache["files"].items()
        if isinstance(v, dict)
        and isinstance(v.get("data"), dict)
        and v["data"].get("provider") == "claude"
        and k not in live_keys
    ]
    for k in stale_claude:
        del cache["files"][k]

    seen_ids: set[str] = set()
    all_msgs: list[dict[str, Any]] = []
    all_hits: set[int] = set()
    sessions: dict[str, dict[str, Any]] = {}
    pr_repos: set[str] = set()

    for entry in parsed_entries:
        sid = str(entry.get("session_id") or "unknown")
        is_sub = bool(entry.get("is_subagent"))
        sess = sessions.setdefault(
            sid,
            {
                "session_id": sid,
                "project": entry.get("project") or "unknown",
                "title": entry.get("title") or sid[:8],
                "user_turns": 0,
                "words": collections.Counter(),
                "pr_repos": set(),
                "pr_links": {},
                "folder_counts": collections.Counter(),
                "total_tool_calls": 0,
                "orch_tool_calls": 0,
                "has_subagents": False,
            },
        )
        if not is_sub:
            if entry.get("title") and entry.get("title") != sid[:8]:
                sess["title"] = entry["title"]
            if entry.get("project") and entry.get("project") != "unknown":
                sess["project"] = entry["project"]
            sess["user_turns"] += int(entry.get("user_turns") or 0)
            for w, cnt in (entry.get("words") or {}).items():
                sess["words"][w] += int(cnt)
        else:
            sess["has_subagents"] = True

        for f_name, f_cnt in (entry.get("folder_counts") or {}).items():
            sess["folder_counts"][f_name] += int(f_cnt)
        sess["total_tool_calls"] += int(entry.get("total_tool_calls") or 0)
        sess["orch_tool_calls"] += int(entry.get("orch_tool_calls") or 0)

        for repo in entry.get("pr_repos") or []:
            pr_repos.add(repo)
            sess["pr_repos"].add(repo)
        for prl in entry.get("pr_links") or []:
            if isinstance(prl, dict) and prl.get("repo") and prl.get("number") is not None:
                key = f"{str(prl['repo']).lower()}#{int(prl['number'])}"
                sess["pr_links"].setdefault(key, prl)

        for h in entry.get("hits") or []:
            all_hits.add(int(h))

        for rec in entry.get("msgs") or []:
            if not isinstance(rec, list) or len(rec) < 10:
                continue
            mid = rec[0]
            if mid in seen_ids:
                continue
            seen_ids.add(mid)
            all_msgs.append(
                {
                    "id": mid,
                    "ts": float(rec[1]),
                    "session_id": sid,
                    "is_subagent": is_sub,
                    "project": sess["project"],
                    "title": sess["title"],
                    "model": rec[2],
                    "units": float(rec[3]),
                    "units_cr": float(rec[4]),
                    "input": int(rec[5]),
                    "cache_create": int(rec[6]),
                    "cache_read": int(rec[7]),
                    "output": int(rec[8]),
                    "kind": CODE_TO_KIND.get(rec[9], "other"),
                    "cc_5m": int(rec[10]) if len(rec) > 10 else 0,
                    "cc_1h": int(rec[11]) if len(rec) > 11 else 0,
                    "effort": rec[12] if len(rec) > 12 and rec[12] else None,
                    "stream_id": str(rec[13]) if len(rec) > 13 and rec[13] else sid,
                }
            )

    all_msgs.sort(key=lambda m: m["ts"])
    # Backfill resolved project/title onto messages collected before main session entry was seen.
    for m in all_msgs:
        sess = sessions.get(m["session_id"])
        if sess:
            m["project"] = sess["project"]
            m["title"] = sess["title"]

    # Convert counters/sets for downstream safety.
    for sess in sessions.values():
        sess["words"] = dict(sess["words"])
        sess["pr_repos"] = sorted(sess["pr_repos"])
        sess["pr_links"] = list(sess["pr_links"].values())
        sess["folder_counts"] = dict(sess["folder_counts"].most_common(20))

    return {
        "msgs": all_msgs,
        "hits": sorted(all_hits),
        "sessions": sessions,
        "pr_repos": sorted(pr_repos),
        "files_scanned": files_scanned,
        "files_cached": files_cached,
    }


def _extract_codex_user_text(payload: dict[str, Any]) -> str:
    content = payload.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                txt = item.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
        return "\n".join(parts)
    return ""


def parse_codex_file(file_path: Path, cutoff_ts: float) -> dict[str, Any]:
    """Stream a single ChatGPT/Codex JSONL log into a compact privacy-safe summary."""
    session_id = file_path.stem[:8]
    project = "unknown"
    current_model = "unknown"
    current_effort: str | None = None
    pending_tools: list[tuple[str, str]] = []
    folder_counts: collections.Counter[str] = collections.Counter()
    pr_links: dict[str, dict[str, Any]] = {}
    gh_create_call_ids: set[str] = set()
    total_tool_calls = 0
    orch_tool_calls = 0
    latest_rl: dict[str, Any] | None = None
    latest_rl_ts: float = 0.0
    checks = []
    prev_total: tuple[int, int, int, int] | None = None
    word_counts: collections.Counter[str] = collections.Counter()
    user_turns = 0
    records: list[list[Any]] = []
    try:
        mtime = file_path.stat().st_mtime
    except OSError:
        mtime = 0.0

    with open(file_path, encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            etype = obj.get("type")
            payload = obj.get("payload")
            if not isinstance(payload, dict):
                continue
            ts = _parse_iso_ts(obj.get("timestamp")) or mtime

            if etype == "session_meta":
                sid = payload.get("id") or payload.get("session_id")
                if sid:
                    session_id = str(sid)[:36]
                if payload.get("cwd"):
                    project = project_name_from_cwd(payload.get("cwd"))
            elif etype == "turn_context":
                if payload.get("model"):
                    current_model = _short_model_name(payload.get("model"))
                if payload.get("effort"):
                    current_effort = sanitize_label(str(payload.get("effort")), fallback="", max_len=24).lower() or None
                if payload.get("cwd") and project == "unknown":
                    project = project_name_from_cwd(payload.get("cwd"))
            elif etype == "response_item":
                ptype = payload.get("type")
                if ptype in ("custom_tool_call", "function_call"):
                    tname = str(payload.get("name") or "")
                    raw_in = payload.get("input") or payload.get("arguments") or ""
                    preview = raw_in[:600] if isinstance(raw_in, str) else ""
                    pending_tools.append((tname, preview[:240]))
                    total_tool_calls += 1
                    if _is_orch_tool(tname):
                        orch_tool_calls += 1
                    _record_tool_folders(None, preview, folder_counts)
                    cid = payload.get("call_id")
                    if cid and "gh pr create" in preview.lower():
                        gh_create_call_ids.add(str(cid))
                elif ptype in ("custom_tool_call_output", "function_call_output"):
                    cid = str(payload.get("call_id") or "")
                    if cid and cid in gh_create_call_ids:
                        out_raw = payload.get("output")
                        out_txt = out_raw if isinstance(out_raw, str) else json.dumps(out_raw)
                        for m_pr in _GH_PR_URL_RE.finditer(out_txt):
                            repo_s = m_pr.group(1)
                            num_i = int(m_pr.group(2))
                            pr_links[f"{repo_s.lower()}#{num_i}"] = {
                                "repo": repo_s,
                                "number": num_i,
                                "url": m_pr.group(0),
                                "state": "unknown",
                                "source": "gh_pr_create",
                            }
                elif ptype == "message" and payload.get("role") == "user":
                    text = _extract_codex_user_text(payload)
                    wc = extract_word_counts(text)
                    if wc:
                        word_counts.update(wc)
                        user_turns += 1
            elif etype == "event_msg" and payload.get("type") == "token_count":
                rl = payload.get("rate_limits")
                if isinstance(rl, dict) and (rl.get("primary") or rl.get("secondary")):
                    cleaned_rl: dict[str, Any] = {
                        "ts": ts,
                        "mtime": round(mtime, 2),
                        "plan_type": rl.get("plan_type"),
                    }
                    for key in ("primary", "secondary"):
                        win = rl.get(key)
                        if isinstance(win, dict) and win.get("resets_at") is not None:
                            cleaned_rl[key] = {
                                "used_percent": float(win.get("used_percent") or 0.0),
                                "window_minutes": int(win.get("window_minutes") or (300 if key == "primary" else 10080)),
                                "resets_at": int(win["resets_at"]),
                            }
                    primary = cleaned_rl.get("primary")
                    if (primary and primary["window_minutes"] == 300
                            and rl.get("limit_id") in (None, "codex")
                            and (rl.get("primary") or {}).get("used_percent") is not None
                            and _parse_iso_ts(obj.get("timestamp")) is not None and ts >= cutoff_ts):
                        checks.append([ts, primary["used_percent"], primary["resets_at"]])
                    if ts >= latest_rl_ts:
                        latest_rl = cleaned_rl
                        latest_rl_ts = ts

                info = payload.get("info")
                if isinstance(info, dict):
                    tot = info.get("total_token_usage") or {}
                    last = info.get("last_token_usage") or {}
                    if isinstance(tot, dict) and tot:
                        sig_tot = (
                            int(tot.get("input_tokens") or 0),
                            int(tot.get("cached_input_tokens") or 0),
                            int(tot.get("output_tokens") or 0),
                            int(tot.get("reasoning_output_tokens") or 0),
                        )
                        if sig_tot == prev_total:
                            continue
                        prev_total = sig_tot
                    if ts >= cutoff_ts and isinstance(last, dict) and last:
                        inp_all = int(last.get("input_tokens") or 0)
                        cached = int(last.get("cached_input_tokens") or 0)
                        cc = int(last.get("cache_write_input_tokens") or 0)
                        out = int(last.get("output_tokens") or 0)
                        reasoning = int(last.get("reasoning_output_tokens") or 0)
                        uncached = max(0, inp_all - cached)
                        kind = classify_turn(pending_tools)
                        pending_tools = []
                        records.append(
                            [
                                ts,
                                current_model,
                                uncached,
                                cached,
                                cc,
                                out,
                                reasoning,
                                KIND_TO_CODE.get(kind, "o"),
                                current_effort,
                            ]
                        )

    title = f"{project} ({session_id[:8]})" if project != "unknown" else f"codex-{session_id[:8]}"
    return {
        "provider": "codex",
        "session_id": session_id,
        "project": project,
        "title": sanitize_label(title, fallback=session_id[:8], max_len=64),
        "pr_links": list(pr_links.values()),
        "folder_counts": dict(folder_counts.most_common(20)),
        "total_tool_calls": total_tool_calls,
        "orch_tool_calls": orch_tool_calls,
        "rate_limits": latest_rl,
        "checks": checks,
        "user_turns": user_turns,
        "words": dict(word_counts),
        "records": records,
    }


def load_codex_data(
    codex_dir: Path,
    cache: dict[str, Any],
    now: float,
    lookback_days: int = 30,
) -> dict[str, Any]:
    """Scan ChatGPT/Codex JSONL logs with caching."""
    if not codex_dir.exists():
        return {"records": [], "sessions": {}, "rate_limits": None, "files_scanned": 0, "files_cached": 0}

    files = glob.glob(str(codex_dir / "archived_sessions" / "*.jsonl")) + glob.glob(
        str(codex_dir / "sessions" / "*" / "*" / "*" / "*.jsonl")
    )
    files.sort(key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0, reverse=True)

    scan_cutoff = now - max(lookback_days, 30) * 24 * HOUR
    cache_cutoff = now - KEEP_DAYS_IN_CACHE * 24 * HOUR

    live_keys: set[str] = set()
    files_scanned = 0
    files_cached = 0
    parsed: list[dict[str, Any]] = []

    for idx, fstr in enumerate(files):
        fpath = Path(fstr)
        try:
            mtime = fpath.stat().st_mtime
        except OSError:
            continue
        if mtime < scan_cutoff and idx >= 8:
            continue
        cached, sig = get_cached_entry(cache, fpath)
        if sig is None:
            continue
        live_keys.add(sig[0])
        if cached is not None and cached.get("provider") == "codex" and "checks" in cached:
            files_cached += 1
            parsed.append(cached)
            continue
        try:
            data = parse_codex_file(fpath, cache_cutoff)
        except OSError:
            continue
        put_cached_entry(cache, sig, data)
        files_scanned += 1
        parsed.append(data)

    stale_codex = [
        k for k, v in cache["files"].items()
        if isinstance(v, dict)
        and isinstance(v.get("data"), dict)
        and v["data"].get("provider") == "codex"
        and k not in live_keys
    ]
    for k in stale_codex:
        del cache["files"][k]

    # A later file edit does not make an older meter check current.
    best_rl: dict[str, Any] | None = None
    best_key = (-1.0, -1.0)
    records: list[dict[str, Any]] = []
    sessions: dict[str, dict[str, Any]] = {}

    for entry in parsed:
        rl = entry.get("rate_limits")
        if isinstance(rl, dict):
            key = (float(rl.get("ts") or 0), float(rl.get("mtime") or 0))
            if key > best_key:
                best_key = key
                best_rl = rl

        sid = str(entry.get("session_id") or "unknown")
        sess = sessions.setdefault(
            sid,
            {
                "session_id": sid,
                "project": entry.get("project") or "unknown",
                "title": entry.get("title") or sid[:8],
                "user_turns": 0,
                "words": collections.Counter(),
                "pr_links": {},
                "folder_counts": collections.Counter(),
                "total_tool_calls": 0,
                "orch_tool_calls": 0,
            },
        )
        sess["user_turns"] += int(entry.get("user_turns") or 0)
        for w, cnt in (entry.get("words") or {}).items():
            sess["words"][w] += int(cnt)
        for f_name, f_cnt in (entry.get("folder_counts") or {}).items():
            sess["folder_counts"][f_name] += int(f_cnt)
        sess["total_tool_calls"] += int(entry.get("total_tool_calls") or 0)
        sess["orch_tool_calls"] += int(entry.get("orch_tool_calls") or 0)
        for prl in entry.get("pr_links") or []:
            if isinstance(prl, dict) and prl.get("repo") and prl.get("number") is not None:
                key = f"{str(prl['repo']).lower()}#{int(prl['number'])}"
                sess["pr_links"].setdefault(key, prl)

        for rec in entry.get("records") or []:
            if not isinstance(rec, list) or len(rec) < 8:
                continue
            records.append(
                {
                    "ts": float(rec[0]),
                    "session_id": sid,
                    "project": sess["project"],
                    "title": sess["title"],
                    "model": rec[1],
                    "input": int(rec[2]),
                    "cache_read": int(rec[3]),
                    "cache_create": int(rec[4]),
                    "output": int(rec[5]),
                    "reasoning": int(rec[6]),
                    "kind": CODE_TO_KIND.get(rec[7], "other"),
                    "effort": rec[8] if len(rec) > 8 and rec[8] else None,
                }
            )

    for sess in sessions.values():
        sess["words"] = dict(sess["words"])
        sess["pr_links"] = list(sess["pr_links"].values())
        sess["folder_counts"] = dict(sess["folder_counts"].most_common(20))

    records.sort(key=lambda r: r["ts"])
    return {
        "records": records,
        "sessions": sessions,
        "rate_limits": best_rl,
        "checks": [c for entry in parsed for c in entry["checks"]],
        "files_scanned": files_scanned,
        "files_cached": files_cached,
    }


def load_antigravity_data(t3_dir: Path, now: float, lookback_days: int = 30) -> dict[str, Any]:
    """Read T3 Code's Gemini/Antigravity summary and row caches (read-only).

    Deduplicates rows in `usage-antigravity-cache-v1.json` by row[8] (dedup key).
    These files hold no percentage (T3 Code's usage page shows one); returns tokens and API-equivalent estimate.
    """
    summary_path = t3_dir / "usage-summary-cache-v1.json"
    ag_path = t3_dir / "usage-antigravity-cache-v1.json"
    out: dict[str, Any] = {
        "available": False,
        "read_at": None,
        "summary_cost_usd": None,
        "summary_days": None,
        "rows_30d": 0,
        "dups_skipped": 0,
        "tokens_5h": {"input": 0, "cache_read": 0, "cache_create": 0, "output": 0, "reasoning": 0},
        "tokens_period": {"input": 0, "cache_read": 0, "cache_create": 0, "output": 0, "reasoning": 0},
        "by_model": {},
        "by_session": {},
        "steps": [],
    }

    if summary_path.exists():
        try:
            raw = json.loads(summary_path.read_text(encoding="utf-8"))
            entries = raw.get("entries") or []
            if entries and isinstance(entries[0], dict):
                summary = entries[0].get("summary") or {}
                out["read_at"] = summary.get("readAt")
                since_d = summary.get("sinceDay")
                until_d = summary.get("untilDay")
                if since_d and until_d:
                    out["summary_days"] = f"{since_d} to {until_d}"
                cost_total = 0.0
                got_cost = False
                for bucket in summary.get("buckets") or []:
                    if bucket.get("provider") == "antigravity" and bucket.get("costUsd") is not None:
                        cost_total += float(bucket["costUsd"])
                        got_cost = True
                if got_cost:
                    out["summary_cost_usd"] = round(cost_total, 2)
                out["available"] = True
        except (OSError, ValueError):
            pass

    if ag_path.exists():
        try:
            raw = json.loads(ag_path.read_text(encoding="utf-8"))
            strings = raw.get("strings") or []
            dbs = raw.get("databases") or {}
            seen_keys: set[str] = set()
            cutoff_period_ms = (now - lookback_days * 24 * HOUR) * 1000.0
            cutoff_5h_ms = (now - 5 * HOUR) * 1000.0
            by_model: dict[str, dict[str, int]] = {}
            by_session: dict[str, dict[str, Any]] = {}
            steps: list[list[Any]] = []

            for db_val in dbs.values():
                if not isinstance(db_val, dict):
                    continue
                for row in db_val.get("c") or []:
                    if not isinstance(row, list) or len(row) < 8:
                        continue
                    dk = row[8] if len(row) > 8 and isinstance(row[8], str) else None
                    if dk:
                        if dk in seen_keys:
                            out["dups_skipped"] += 1
                            continue
                        seen_keys.add(dk)
                    ts_ms = float(row[0] or 0)
                    if ts_ms < cutoff_period_ms:
                        continue
                    m_idx = row[1]
                    s_idx = row[2]
                    model = (
                        _short_model_name(strings[m_idx])
                        if isinstance(m_idx, int) and 0 <= m_idx < len(strings)
                        else "unknown"
                    )
                    sess_full = (
                        str(strings[s_idx])
                        if isinstance(s_idx, int) and 0 <= s_idx < len(strings)
                        else "unknown"
                    )
                    sess = sess_full
                    inp = int(row[3] or 0)
                    cr = int(row[4] or 0)
                    cc = int(row[5] or 0)
                    out_tok = int(row[6] or 0)
                    reas = int(row[7] or 0)

                    out["rows_30d"] += 1
                    tp = out["tokens_period"]
                    tp["input"] += inp
                    tp["cache_read"] += cr
                    tp["cache_create"] += cc
                    tp["output"] += out_tok
                    tp["reasoning"] += reas

                    if ts_ms >= cutoff_5h_ms:
                        t5 = out["tokens_5h"]
                        t5["input"] += inp
                        t5["cache_read"] += cr
                        t5["cache_create"] += cc
                        t5["output"] += out_tok
                        t5["reasoning"] += reas

                    mb = by_model.setdefault(
                        model,
                        {"input": 0, "cache_read": 0, "cache_create": 0, "output": 0, "reasoning": 0, "calls": 0},
                    )
                    mb["input"] += inp
                    mb["cache_read"] += cr
                    mb["cache_create"] += cc
                    mb["output"] += out_tok
                    mb["reasoning"] += reas
                    mb["calls"] += 1

                    sb = by_session.setdefault(
                        sess,
                        {
                            "session_id": sess,
                            "models": collections.Counter(),
                            "input": 0,
                            "cache_read": 0,
                            "cache_create": 0,
                            "output": 0,
                            "reasoning": 0,
                            "calls": 0,
                            "first_ts": ts_ms / 1000.0,
                            "last_ts": ts_ms / 1000.0,
                            "timestamps": [],
                        },
                    )
                    if model and model != "unknown":
                        sb["models"][model] += 1
                    sb["input"] += inp
                    sb["cache_read"] += cr
                    sb["cache_create"] += cc
                    sb["output"] += out_tok
                    sb["reasoning"] += reas
                    sb["calls"] += 1
                    ts_s = ts_ms / 1000.0
                    sb["timestamps"].append(ts_s)
                    if ts_s < sb["first_ts"]:
                        sb["first_ts"] = ts_s
                    if ts_s > sb["last_ts"]:
                        sb["last_ts"] = ts_s
                    steps.append([ts_s, sess_full, model, inp, cr, cc, out_tok])

            for sb in by_session.values():
                sb["model"] = sb["models"].most_common(1)[0][0] if sb["models"] else "unknown"
                del sb["models"]
            out["by_model"] = by_model
            out["by_session"] = by_session
            out["steps"] = steps
            out["available"] = True
        except (OSError, ValueError):
            pass

    return out
