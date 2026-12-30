"""Strictly read-only metadata reader for T3 Code's statev2.sqlite.

Never writes, never copies, never holds a lock, and never opens secrets,
clerk, providers, or server-owner.sqlite. Used only to enrich job records
with titles, real project names, effort options, run times, parent/child
counts, and linked PRs — never to count tokens twice.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path
from typing import Any

from .privacy import sanitize_label

# How long to wait for T3 Code to finish writing before giving up on its database.
LOCK_WAIT_SECONDS = 3.0


def _parse_iso(raw: Any) -> float | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        return dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _extract_effort_from_model_selection(ms: Any) -> str | None:
    if not isinstance(ms, dict):
        return None
    opts = ms.get("options")
    if not isinstance(opts, list):
        return None
    wanted = ("effort", "reasoningEffort", "thought_level", "thoughtLevel")
    for key in wanted:
        for opt in opts:
            if isinstance(opt, dict) and opt.get("id") == key and opt.get("value") is not None:
                val = str(opt["value"]).strip().lower()
                if val:
                    return val[:24]
    return None


def _extract_model_from_selection(ms: Any) -> str | None:
    if not isinstance(ms, dict):
        return None
    m = ms.get("model")
    if not m or not isinstance(m, str):
        return None
    cleaned = "".join(ch for ch in m.strip() if ch.isalnum() or ch in "._-:/")
    return cleaned[:64] if cleaned else None


def _norm_pr_state(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if s in ("merged", "open", "closed"):
        return s
    return "unknown"


def _extract_thread_prs(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract PR metadata linked to a single T3 thread (deduped by repo#number)."""
    found: dict[str, dict[str, Any]] = {}

    def _add(item: Any, fallback_source: str) -> None:
        if not isinstance(item, dict):
            return
        repo = str(item.get("repository") or "").strip()
        num = item.get("number")
        if not repo or num is None:
            return
        try:
            num_i = int(num)
        except (TypeError, ValueError):
            return
        key = f"{repo.lower()}#{num_i}"
        snap = item.get("snapshot") if isinstance(item.get("snapshot"), dict) else {}
        state = _norm_pr_state(snap.get("state") or item.get("state"))
        source = str(item.get("source") or fallback_source)
        url = str(item.get("url") or f"https://github.com/{repo}/pull/{num_i}")
        existing = found.get(key)
        if existing:
            if existing["state"] == "unknown" and state != "unknown":
                existing["state"] = state
            if existing["source"] not in ("created", "branch") and source in ("created", "branch"):
                existing["source"] = source
            return
        found[key] = {
            "repo": repo,
            "number": num_i,
            "url": url,
            "state": state,
            "source": source,
        }

    for pr in payload.get("pullRequests") or []:
        _add(pr, "agent")
    _add(payload.get("linkedPullRequest"), "linked")
    _add(payload.get("branchPullRequest"), "branch")
    return list(found.values())


def load_t3_metadata(t3_dir: Path) -> dict[str, Any]:
    """Read metadata maps from statev2.sqlite in strict read-only mode.

    Returns:
      {
        "available": bool,
        "projects": list[dict],          # [{title, workspace_root}]
        "project_names": list[str],      # non-scratch project names
        "by_native_id": dict[str, dict], # native session/conversation id -> metadata
      }
    """
    db_path = t3_dir / "statev2.sqlite"
    empty: dict[str, Any] = {
        "available": False,
        "projects": [],
        "project_names": [],
        "by_native_id": {},
    }
    if not db_path.exists():
        return empty

    uri = f"file:{db_path.as_posix()}?mode=ro"
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(uri, uri=True, timeout=LOCK_WAIT_SECONDS)
        tables = {
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        required = {
            "orchestration_v2_projection_threads",
            "orchestration_v2_projection_provider_threads",
        }
        if not required.issubset(tables):
            return empty

        # 1. Projects
        proj_by_id: dict[str, str] = {}
        projects: list[dict[str, str]] = []
        if "projection_projects" in tables:
            for pid, title, ws_root in con.execute(
                "SELECT project_id, title, workspace_root FROM projection_projects WHERE deleted_at IS NULL"
            ).fetchall():
                clean_title = sanitize_label(title, fallback="", max_len=48)
                ws = str(ws_root or "")
                if clean_title:
                    proj_by_id[str(pid)] = clean_title
                    projects.append({"title": clean_title, "workspace_root": ws})

        # 2. Subagent parent -> count of children
        child_counts: dict[str, int] = {}
        if "orchestration_v2_projection_subagents" in tables:
            for tid, cnt in con.execute(
                "SELECT thread_id, COUNT(*) FROM orchestration_v2_projection_subagents GROUP BY thread_id"
            ).fetchall():
                child_counts[str(tid)] = int(cnt or 0)

        # 3. Run stats (active duration, count, first/last run timestamps, latest effort/model)
        run_stats: dict[str, dict[str, Any]] = {}
        if "orchestration_v2_projection_runs" in tables:
            for tid, status, req_at, comp_at, pj in con.execute(
                "SELECT thread_id, status, requested_at, completed_at, payload_json "
                "FROM orchestration_v2_projection_runs ORDER BY requested_at ASC"
            ).fetchall():
                tid_s = str(tid)
                st = run_stats.setdefault(
                    tid_s,
                    {
                        "total_runs": 0,
                        "completed_runs": 0,
                        "active_seconds": 0.0,
                        "has_duration": False,
                        "first_start": None,
                        "last_end": None,
                        "effort_counts": {},
                        "model_counts": {},
                    },
                )
                st["total_runs"] += 1
                obj = {}
                if pj:
                    try:
                        obj = json.loads(pj)
                    except ValueError:
                        obj = {}
                t_start = _parse_iso(obj.get("startedAt") or req_at)
                t_end = _parse_iso(comp_at or obj.get("completedAt"))
                if t_start is not None and (st["first_start"] is None or t_start < st["first_start"]):
                    st["first_start"] = t_start
                if t_end is not None and (st["last_end"] is None or t_end > st["last_end"]):
                    st["last_end"] = t_end
                if t_start is not None and t_end is not None and t_end >= t_start:
                    # Only count reasonable completed run durations.
                    if str(status).lower() in ("completed", "cancelled", "failed", "error") or comp_at:
                        st["active_seconds"] += (t_end - t_start)
                        st["has_duration"] = True
                        st["completed_runs"] += 1
                ms = obj.get("modelSelection")
                eff = _extract_effort_from_model_selection(ms)
                if eff:
                    st["effort_counts"][eff] = st["effort_counts"].get(eff, 0) + 1
                mdl = _extract_model_from_selection(ms)
                if mdl:
                    st["model_counts"][mdl] = st["model_counts"].get(mdl, 0) + 1

        # 4. Thread records
        threads: dict[str, dict[str, Any]] = {}
        for tid, pid, title, def_prov, created_at, updated_at, pj in con.execute(
            "SELECT thread_id, project_id, title, default_provider, created_at, updated_at, payload_json "
            "FROM orchestration_v2_projection_threads"
        ).fetchall():
            obj = {}
            if pj:
                try:
                    obj = json.loads(pj)
                except ValueError:
                    obj = {}
            tid_s = str(tid)
            ms = obj.get("modelSelection")
            rs = run_stats.get(tid_s)
            effort = _extract_effort_from_model_selection(ms)
            if not effort and rs and rs["effort_counts"]:
                effort = max(rs["effort_counts"], key=rs["effort_counts"].get)
            model = _extract_model_from_selection(ms)
            if not model and rs and rs["model_counts"]:
                model = max(rs["model_counts"], key=rs["model_counts"].get)

            proj_name = proj_by_id.get(str(pid or ""), "")
            prs = _extract_thread_prs(obj)
            t_first = rs["first_start"] if rs and rs["first_start"] is not None else _parse_iso(created_at)
            t_last = rs["last_end"] if rs and rs["last_end"] is not None else _parse_iso(updated_at)

            threads[tid_s] = {
                "thread_id": tid_s,
                "project": proj_name or None,
                "title": sanitize_label(title, fallback="", max_len=80) or None,
                "provider": str(def_prov or ""),
                "model": model,
                "effort": effort,
                "total_runs": rs["total_runs"] if rs else 0,
                "completed_runs": rs["completed_runs"] if rs else 0,
                "active_seconds": round(rs["active_seconds"], 1) if rs and rs["has_duration"] else None,
                "first_ts": t_first,
                "last_ts": t_last,
                "child_count": child_counts.get(tid_s, 0),
                "prs": prs,
            }

        # 5. Map nativeThreadRef.nativeId -> thread metadata
        by_native_id: dict[str, dict[str, Any]] = {}
        for tid, prov, pj in con.execute(
            "SELECT thread_id, provider, payload_json FROM orchestration_v2_projection_provider_threads"
        ).fetchall():
            if not pj:
                continue
            try:
                obj = json.loads(pj)
            except ValueError:
                continue
            nid = (obj.get("nativeThreadRef") or {}).get("nativeId")
            if not nid:
                continue
            tinfo = threads.get(str(tid))
            if not tinfo:
                continue
            entry = dict(tinfo)
            if not entry.get("title"):
                nm = obj.get("nativeMetadata")
                if isinstance(nm, dict) and nm.get("title"):
                    entry["title"] = sanitize_label(nm["title"], fallback="", max_len=80) or None
            by_native_id[str(nid)] = entry

        # Collect non-scratch project names for folder matching.
        proj_names = [
            p["title"]
            for p in projects
            if p["title"].lower() not in ("no project", "scratch", "unknown")
        ]
        return {
            "available": True,
            "projects": projects,
            "project_names": sorted(set(proj_names), key=len, reverse=True),
            "by_native_id": by_native_id,
        }
    except (sqlite3.Error, OSError):
        return empty
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass
