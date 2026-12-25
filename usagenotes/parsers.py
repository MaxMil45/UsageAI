"""Read-only streaming parsers for Claude, ChatGPT/Codex, and T3 Gemini/Antigravity logs."""

from __future__ import annotations

import collections
import datetime as dt
import glob
import json
import os
import time
from pathlib import Path
from typing import Any

from .cache import get_cached_entry, prune_cache, put_cached_entry
from .classify import classify_turn
from .privacy import (
    extract_word_counts,
    project_name_from_cwd,
    project_name_from_encoded_dir,
    sanitize_label,
)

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


def parse_claude_file(file_path: Path, claude_projects_dir: Path, cutoff_ts: float) -> dict[str, Any]:
    """Stream a single Claude JSONL log file into a compact privacy-safe summary."""
    parent_session, is_subagent, enc_proj = _claude_path_info(file_path, claude_projects_dir)
    project = project_name_from_encoded_dir(enc_proj) if enc_proj else "unknown"
    cwd_seen = False
    title: str | None = None
    agent_name: str | None = None
    slug: str | None = None
    pr_repos: set[str] = set()
    hits: set[int] = set()
    word_counts: collections.Counter[str] = collections.Counter()
    user_turns = 0

    # Keep first usage record per message id (matches usage.py), while collecting
    # tool calls from all chunks sharing that message id for kind classification.
    msgs: dict[str, list[Any]] = {}
    msg_tools: dict[str, list[tuple[str, str]]] = {}

    with open(file_path, "r", encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            if not line:
                continue
            has_usage = '"usage"' in line
            has_rl = '"rate_limit_info"' in line and '"five_hour"' in line
            has_title = '"custom-title"' in line or '"agent-name"' in line
            has_pr = '"pr-link"' in line
            has_user = '"type":"user"' in line or '"type": "user"' in line
            need_cwd = (not cwd_seen) and ('"cwd"' in line)
            if not (has_usage or has_rl or has_title or has_pr or has_user or need_cwd):
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue

            if not cwd_seen and obj.get("cwd"):
                proj_from_cwd = project_name_from_cwd(obj.get("cwd"))
                if proj_from_cwd != "unknown":
                    project = proj_from_cwd
                    cwd_seen = True

            if slug is None and obj.get("slug"):
                slug = sanitize_label(obj.get("slug"), fallback="", max_len=60) or None

            etype = obj.get("type")
            if etype == "custom-title" and obj.get("customTitle"):
                title = sanitize_label(obj.get("customTitle"), fallback="", max_len=72) or title
            elif etype == "agent-name" and obj.get("agentName"):
                agent_name = sanitize_label(obj.get("agentName"), fallback="", max_len=72) or agent_name
            elif etype == "pr-link":
                repo = obj.get("prRepository")
                if isinstance(repo, str) and "/" in repo:
                    pr_repos.add(repo.strip())

            if has_rl:
                _find_rate_limit_hits(obj, hits)

            if etype == "user" and not is_subagent:
                # Ignore tool results, meta injections, and auto-compaction summaries.
                if (
                    not obj.get("isMeta")
                    and not obj.get("isCompactSummary")
                    and not obj.get("toolUseResult")
                    and not obj.get("sourceToolUseID")
                ):
                    text = _extract_claude_user_text(obj.get("message"))
                    wc = extract_word_counts(text)
                    if wc:
                        word_counts.update(wc)
                        user_turns += 1

            if has_usage:
                msg = obj.get("message")
                if not isinstance(msg, dict):
                    continue
                mid = msg.get("id")
                usage = msg.get("usage")
                if not mid or not isinstance(usage, dict):
                    continue
                # Collect tool uses from every chunk of this message id.
                content = msg.get("content")
                if isinstance(content, list):
                    tlist = msg_tools.setdefault(mid, [])
                    for blk in content:
                        if isinstance(blk, dict) and blk.get("type") == "tool_use":
                            tname = str(blk.get("name") or "")
                            tlist.append((tname, _tool_cmd_preview(blk.get("input"))))
                if mid in msgs:
                    continue
                ts = _parse_iso_ts(obj.get("timestamp"))
                if ts is None or ts < cutoff_ts:
                    continue
                inp = int(usage.get("input_tokens") or 0)
                cc = int(usage.get("cache_creation_input_tokens") or 0)
                cr = int(usage.get("cache_read_input_tokens") or 0)
                out = int(usage.get("output_tokens") or 0)
                cc_detail = usage.get("cache_creation")
                cc_5m = int(cc_detail.get("ephemeral_5m_input_tokens") or 0) if isinstance(cc_detail, dict) else 0
                cc_1h = int(cc_detail.get("ephemeral_1h_input_tokens") or 0) if isinstance(cc_detail, dict) else 0
                model = _short_model_name(msg.get("model"))
                raw_effort = obj.get("perTurnEffort")
                if raw_effort is None:
                    raw_effort = obj.get("effort")
                effort = sanitize_label(str(raw_effort), fallback="", max_len=24).lower() if raw_effort else None
                w = _claude_model_weight(model)
                units_cr = (0.1 * cr) * w / 1e6
                units_new = (inp + 2.0 * cc + 5.0 * out) * w / 1e6
                msgs[mid] = [
                    mid,
                    round(ts, 2),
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
                ]

    for mid, rec in msgs.items():
        tools = msg_tools.get(mid)
        if tools:
            rec[9] = KIND_TO_CODE.get(classify_turn(tools), "o")

    # Prefer repo basename from pr-link if cwd looked like a generic temp/branch folder.
    if pr_repos and project.lower() in {"unknown", "workspace", "scratch", "repo"}:
        first_repo = sorted(pr_repos)[0]
        project = sanitize_label(first_repo.split("/")[-1], fallback=project, max_len=40)

    resolved_title = title or agent_name or slug or parent_session[:8]
    return {
        "provider": "claude",
        "session_id": parent_session,
        "is_subagent": is_subagent,
        "project": project,
        "title": resolved_title,
        "pr_repos": sorted(pr_repos),
        "hits": sorted(hits),
        "user_turns": user_turns,
        "words": dict(word_counts),
        "msgs": list(msgs.values()),
    }


def load_claude_data(
    claude_projects_dir: Path,
    cache: dict[str, Any],
    now: float,
    lookback_days: int = 30,
) -> dict[str, Any]:
    """Scan Claude JSONL logs with caching and global message-id deduplication."""
    if not claude_projects_dir.exists():
        return {"msgs": [], "hits": [], "sessions": {}, "pr_repos": [], "files_scanned": 0, "files_cached": 0}

    scan_cutoff = now - max(lookback_days, 30) * 24 * HOUR
    cache_cutoff = now - KEEP_DAYS_IN_CACHE * 24 * HOUR
    pattern = str(claude_projects_dir / "**" / "*.jsonl")
    files = glob.glob(pattern, recursive=True)

    live_keys: set[str] = set()
    files_scanned = 0
    files_cached = 0
    parsed_entries: list[dict[str, Any]] = []

    for fstr in files:
        fpath = Path(fstr)
        try:
            mtime = fpath.stat().st_mtime
        except OSError:
            continue
        if mtime < scan_cutoff:
            continue
        cached, sig = get_cached_entry(cache, fpath)
        if sig is None:
            continue
        live_keys.add(sig[0])
        if cached is not None and cached.get("provider") == "claude":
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

        for repo in entry.get("pr_repos") or []:
            pr_repos.add(repo)
            sess["pr_repos"].add(repo)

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
    latest_rl: dict[str, Any] | None = None
    latest_rl_ts: float = 0.0
    prev_total: tuple[int, int, int, int] | None = None
    word_counts: collections.Counter[str] = collections.Counter()
    user_turns = 0
    records: list[list[Any]] = []
    try:
        mtime = file_path.stat().st_mtime
    except OSError:
        mtime = 0.0

    with open(file_path, "r", encoding="utf-8", errors="ignore") as fh:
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
                    preview = raw_in[:240] if isinstance(raw_in, str) else ""
                    pending_tools.append((tname, preview))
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
                        "ts": round(ts, 2),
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
                                round(ts, 2),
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
        "rate_limits": latest_rl,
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
        if cached is not None and cached.get("provider") == "codex":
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

    # Pick newest rate_limits by file mtime (matching usage.py's newest-log behavior).
    best_rl: dict[str, Any] | None = None
    best_key = (-1.0, -1.0)
    records: list[dict[str, Any]] = []
    sessions: dict[str, dict[str, Any]] = {}

    for entry in parsed:
        rl = entry.get("rate_limits")
        if isinstance(rl, dict):
            key = (float(rl.get("mtime") or 0), float(rl.get("ts") or 0))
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
            },
        )
        sess["user_turns"] += int(entry.get("user_turns") or 0)
        for w, cnt in (entry.get("words") or {}).items():
            sess["words"][w] += int(cnt)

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

    records.sort(key=lambda r: r["ts"])
    return {
        "records": records,
        "sessions": sessions,
        "rate_limits": best_rl,
        "files_scanned": files_scanned,
        "files_cached": files_cached,
    }


def load_antigravity_data(t3_dir: Path, now: float, lookback_days: int = 30) -> dict[str, Any]:
    """Read T3 Code's Gemini/Antigravity summary and row caches (read-only).

    Deduplicates rows in `usage-antigravity-cache-v1.json` by row[8] (dedup key).
    No percentage limit exists locally for Gemini; returns tokens and API-equivalent estimate.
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
                    if bucket.get("provider") == "antigravity":
                        if bucket.get("costUsd") is not None:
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
                    sess = (
                        str(strings[s_idx])[:8]
                        if isinstance(s_idx, int) and 0 <= s_idx < len(strings)
                        else "unknown"
                    )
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

            for sb in by_session.values():
                sb["model"] = sb["models"].most_common(1)[0][0] if sb["models"] else "unknown"
                del sb["models"]
            out["by_model"] = by_model
            out["by_session"] = by_session
            out["available"] = True
        except (OSError, ValueError):
            pass

    return out
