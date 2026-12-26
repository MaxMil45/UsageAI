"""Analysis logic: allowance pacing, breakdowns, PR pairing, word comparisons, and jobs."""

from __future__ import annotations

import collections
import datetime as dt
import re
import statistics
from pathlib import Path
from typing import Any

from .classify import KIND_RULES, KINDS
from .privacy import BRIEF_BOILERPLATE_WORDS, is_scratch_project
from .insights import job_costs, usage_warnings
from .readings import ago, claude_steps, codex_steps, current_state, gemini_steps
from .reread import analyze_rereading

HOUR = 3600
MIN_JOBS_PER_WORD = 8
MIN_ELAPSED_FOR_PACE = 300  # 5 minutes
ACTIVE_GAP_CAP_SECONDS = 300  # Gaps > 5 min are treated as waiting for the user
MIN_WORD_DIFF_PCT = 20.0  # Hide weak word associations below +/-20%


def _norm_project_name(raw: str | None, canonical: dict[str, str]) -> str | None:
    if not raw or is_scratch_project(raw):
        return None
    low = raw.strip().lower()
    if low in canonical:
        return canonical[low]
    return raw.strip()[:48]


def _repo_name(folder: str) -> str | None:
    """The name of the GitHub repository a folder was cloned from, read from its .git/config."""
    if not folder:
        return None
    try:
        text = (Path(folder) / ".git" / "config").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = re.search(r'\[remote "origin"\][^\[]*?\burl\s*=\s*\S*github\.com[:/][^/\s]+/([\w.-]+)', text)
    return m.group(1).removesuffix(".git") if m else None


def _project_from_title(title: str | None, canonical: dict[str, str]) -> str | None:
    """The known project a title starts with, as in "MyApp: fix the menu". None when unsure."""
    head, colon, _ = (title or "").partition(":")
    head = head.strip().lower()
    if not colon or not head:
        return None
    if head in canonical:
        return canonical[head]
    # "MyApp" also stands for a project called "MyApp_Project" or "myapp-web", if only one fits.
    fits = {name for low, name in canonical.items() if re.split(r"[-_ .]", low)[0] == head}
    return fits.pop() if len(fits) == 1 else None


def _resolve_project(
    *,
    title: str | None = None,
    folder_counts: dict[str, int] | None,
    tied_prs: list[dict[str, Any]],
    t3_project: str | None,
    cwd_project: str | None,
    total_tool_calls: int,
    orch_tool_calls: int,
    child_count: int,
    canonical: dict[str, str],
) -> tuple[str | None, str]:
    """Resolve (project_name_or_None, source) without ever returning a scratch id.

    A title that names one known project ("MyApp: fix the menu") comes before all of these,
    except for a job that mostly manages others.

    Order:
      1. Folders the job's own tool calls used (or Orchestration if mostly managing jobs)
      2. Job's own PR link
      3. T3 Code project (if non-scratch)
      4. cwd (if non-scratch)
      5. Orchestration (if managing jobs) else Unknown (None)
    """
    # Match tool path segments strictly against known real project names (runtime-derived)
    # so parent container folders and tool install paths are never picked as a project.
    clean_folders: dict[str, int] = {}
    for name, cnt in (folder_counts or {}).items():
        low = name.strip().lower()
        if low in canonical:
            canon = canonical[low]
            clean_folders[canon] = clean_folders.get(canon, 0) + int(cnt or 0)
    # Fallback only if NO known repo matched AND folder_counts looks like a single non-scratch folder.
    if not clean_folders and folder_counts:
        # In unit tests or repos not yet in T3/GitHub, pick top segment only if no canonical list exists.
        if not canonical:
            for name, cnt in folder_counts.items():
                norm = _norm_project_name(name, canonical)
                if norm:
                    clean_folders[norm] = clean_folders.get(norm, 0) + int(cnt or 0)

    is_orch = (
        child_count >= 2
        or (total_tool_calls >= 3 and (orch_tool_calls / total_tool_calls) >= 0.35)
        or (len(clean_folders) >= 3 and orch_tool_calls >= 2)
    )

    t3_clean = _norm_project_name(t3_project, canonical)
    cwd_clean = _norm_project_name(cwd_project, canonical)

    # If the thread is mostly managing other jobs across scratch/multiple repos, label Orchestration.
    if is_orch and not cwd_clean and not t3_clean:
        return "Orchestration", "orchestration"
    if child_count >= 2 and len(clean_folders) >= 2:
        return "Orchestration", "orchestration"

    named = _project_from_title(title, canonical)
    if named and not is_orch:
        return named, "title"

    # 1. Most-used repo folder from the job's own tool calls.
    if clean_folders:
        top_folder, top_cnt = max(clean_folders.items(), key=lambda kv: kv[1])
        total_fc = sum(clean_folders.values())
        if len(clean_folders) >= 3 and orch_tool_calls >= 1 and top_cnt < total_fc * 0.55:
            return "Orchestration", "orchestration"
        return top_folder, "folders"

    # 2. Job's own PR link (created / pr-link / branch / linked).
    pr_repo_counts: collections.Counter[str] = collections.Counter()
    for pr in tied_prs:
        repo = str(pr.get("repo") or "")
        if "/" in repo:
            rname = _norm_project_name(repo.split("/")[-1], canonical)
            if rname:
                pr_repo_counts[rname] += 1
    if pr_repo_counts:
        top_pr_proj = pr_repo_counts.most_common(1)[0][0]
        if len(pr_repo_counts) >= 3 and is_orch:
            return "Orchestration", "orchestration"
        return top_pr_proj, "pr_link"

    # 3. T3 Code project.
    if t3_clean:
        return t3_clean, "t3_project"

    # 4. Working directory (cwd).
    if cwd_clean:
        return cwd_clean, "cwd"

    # 5. Orchestration fallback or Unknown.
    if is_orch:
        return "Orchestration", "orchestration"
    return None, "unknown"


def _merge_tied_prs(
    log_prs: list[dict[str, Any]] | None,
    t3_prs: list[dict[str, Any]] | None,
    gh_pr_states: dict[str, dict[str, Any]],
    is_orchestration: bool,
) -> list[dict[str, Any]]:
    """Combine PRs strictly tied to this job and enrich their state (merged/open/closed)."""
    combined: dict[str, dict[str, Any]] = {}

    def _add(item: dict[str, Any], allow_agent_source: bool) -> None:
        repo = str(item.get("repo") or "").strip()
        num = item.get("number")
        if not repo or num is None:
            return
        source = str(item.get("source") or "")
        if not allow_agent_source and source == "agent":
            return
        key = f"{repo.lower()}#{int(num)}"
        gh_info = gh_pr_states.get(key)
        state = str(item.get("state") or "unknown").lower()
        url = str(item.get("url") or f"https://github.com/{repo}/pull/{int(num)}")
        if gh_info:
            gh_state = str(gh_info.get("state") or "unknown").lower()
            if gh_state in ("merged", "open", "closed"):
                state = gh_state
            if gh_info.get("url"):
                url = str(gh_info["url"])
        existing = combined.get(key)
        if existing:
            if existing["state"] == "unknown" and state in ("merged", "open", "closed"):
                existing["state"] = state
            return
        combined[key] = {
            "repo": repo,
            "number": int(num),
            "url": url,
            "state": state if state in ("merged", "open", "closed") else "unknown",
            "source": source,
        }

    for pr in log_prs or []:
        _add(pr, True)
    for pr in t3_prs or []:
        # On orchestration threads, ignore watched/agent-linked PRs from other jobs.
        _add(pr, allow_agent_source=not is_orchestration)
    return list(combined.values())


def _derive_outcome_from_prs(mark: dict[str, Any] | None, tied_prs: list[dict[str, Any]]) -> str:
    if isinstance(mark, dict) and mark.get("verdict") in ("useful", "not-useful"):
        return str(mark["verdict"])
    states = {p.get("state") for p in tied_prs}
    if "merged" in states:
        return "merged PR"
    if "open" in states:
        return "open PR"
    if "closed" in states:
        return "closed PR"
    return "unknown"


def _pr_state_counts(tied_prs: list[dict[str, Any]]) -> dict[str, int]:
    c = collections.Counter(p.get("state") for p in tied_prs)
    return {
        "merged": c["merged"],
        "open": c["open"],
        "closed": c["closed"],
        "unknown": c["unknown"],
    }


def _find_t3_info(t3_by_native: dict[str, dict[str, Any]], session_id: str) -> dict[str, Any] | None:
    if not t3_by_native or not session_id:
        return None
    if session_id in t3_by_native:
        return t3_by_native[session_id]
    # Fallback prefix match for truncated ids if unique.
    if len(session_id) >= 8:
        matches = [v for k, v in t3_by_native.items() if k.startswith(session_id)]
        if len(matches) == 1:
            return matches[0]
    return None


def _iso_utc(ts: float | None) -> str | None:
    if not ts:
        return None
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _estimate_active_seconds(timestamps: list[float]) -> float | None:
    """Estimate active working time by summing consecutive gaps <= 5 minutes.

    Returns None when fewer than 2 timestamped steps exist (never invents a duration).
    """
    if len(timestamps) < 2:
        return None
    ordered = sorted(timestamps)
    total = 0.0
    for a, b in zip(ordered, ordered[1:]):
        gap = b - a
        if 0 < gap <= ACTIVE_GAP_CAP_SECONDS:
            total += gap
    return round(total, 1)


def _derive_outcome(mark: dict[str, Any] | None, pr_count: int) -> str:
    if isinstance(mark, dict) and mark.get("verdict") in ("useful", "not-useful"):
        return str(mark["verdict"])
    if pr_count > 0:
        return "merged PR"
    return "unknown"


def _top_effort(efforts: list[str | None]) -> str | None:
    vals = [e for e in efforts if e]
    if not vals:
        return None
    return collections.Counter(vals).most_common(1)[0][0]


def fmt_clock(ts: float | None) -> str:
    if not ts:
        return "—"
    return dt.datetime.fromtimestamp(ts).strftime("%a %H:%M")


def fmt_duration(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    if seconds < 60:
        return f"{seconds}s"
    mins = seconds // 60
    if mins < 60:
        return f"{mins}m"
    hours, rem_m = divmod(mins, 60)
    if hours < 48:
        return f"{hours}h {rem_m}m" if rem_m else f"{hours}h"
    days, rem_h = divmod(hours, 24)
    return f"{days}d {rem_h}h" if rem_h else f"{days}d"


def warning_level(pct: float | None) -> str:
    if pct is None:
        return "none"
    if pct >= 80:
        return "danger"
    if pct >= 60:
        return "warn"
    return "ok"


def _pace_projection(
    *,
    used_pct: float,
    window_start: float,
    resets_at: float,
    now: float,
) -> dict[str, Any]:
    if resets_at <= now:
        return {"text": "Window ended", "runs_out_before_reset": False, "run_out_at": None}
    if used_pct >= 100:
        return {"text": "Already at limit", "runs_out_before_reset": True, "run_out_at": now}
    elapsed = now - window_start
    if used_pct <= 0.1 or elapsed < MIN_ELAPSED_FOR_PACE:
        return {"text": "Too early to estimate pace", "runs_out_before_reset": False, "run_out_at": None}
    rate_per_sec = used_pct / elapsed
    secs_left = (100.0 - used_pct) / rate_per_sec
    run_out_at = now + secs_left
    if run_out_at < resets_at:
        return {
            "text": f"Would run out around {fmt_clock(run_out_at)} ({fmt_duration(secs_left)} from now)",
            "runs_out_before_reset": True,
            "run_out_at": run_out_at,
        }
    return {
        "text": f"Safe at present pace (would pass 100% after reset, ~{fmt_clock(run_out_at)})",
        "runs_out_before_reset": False,
        "run_out_at": run_out_at,
    }


def _length_bucket(turns: int) -> str:
    if turns <= 10:
        return "short"
    if turns <= 40:
        return "medium"
    return "long"


def _logged_codex_reading(rl: Any, steps: list[tuple[float, float]]) -> dict[str, Any] | None:
    """The limits Codex itself logged, in the shape of a reading."""
    if not isinstance(rl, dict):
        return None
    at = float(rl.get("ts") or rl.get("mtime") or 0)
    if not at:
        return None
    out: dict[str, Any] = {"provider": "codex", "at": at, "source": "log"}
    for key, default_min in (("primary", 300), ("secondary", 10080)):
        win = rl.get(key)
        if not isinstance(win, dict):
            continue
        minutes = int(win.get("window_minutes") or default_min)
        name = "session" if minutes <= 360 else "week"
        resets_at = int(win["resets_at"])
        out[f"{name}_left"] = max(0.0, 100.0 - float(win["used_percent"]))
        out[f"{name}_resets_at"] = resets_at
        if name == "session":
            out["units"] = sum(u for t, u in steps if resets_at - minutes * 60 < t <= at)
    return out if len(out) > 3 else None


def _allowance_rows(
    states: dict[str, dict[str, Any] | None], claude_now: dict[str, Any], now: float
) -> list[dict[str, Any]]:
    """One figure per allowance window. A reading of the running session beats any range."""
    rows: list[dict[str, Any]] = []

    def add(label: str, figure: str, pct: float | None, rough: bool, detail: list[str],
            resets_at: float | None, pace: dict[str, Any] | None, assumed: bool = False) -> None:
        resets = ""
        if resets_at and resets_at > now:
            resets = f"{fmt_clock(resets_at)} (in {fmt_duration(resets_at - now)})"
            if assumed:
                resets += ", reset time assumed"
        rows.append({
            "label": label,
            "figure": figure,
            "used_pct": None if pct is None else round(pct, 1),
            "rough": rough,
            "level": warning_level(pct),
            "detail": [d for d in detail if d] + (["Entire figure estimated."] if rough and pct is not None else []),
            "resets_text": resets,
            "pace_text": pace["text"] if pace else "",
            "runs_out_before_reset": bool(pace and pace["runs_out_before_reset"]),
        })

    def pace_for(pct: float, resets_at: float, length: float) -> dict[str, Any]:
        return _pace_projection(used_pct=pct, window_start=resets_at - length, resets_at=resets_at, now=now)

    for key, name in (("claude", "Claude"), ("codex", "ChatGPT"), ("gemini", "Gemini")):
        state = states.get(key)
        label = f"{name} 5 hours"
        covered = bool(
            state
            and state["session_left"] is not None
            and (state["session_resets_at"] or state["at"] + 5 * HOUR) > now
        )
        earlier = ""
        if state and not covered:
            earlier = f"Last real reading is {ago(state['age_seconds'])} old and not for the running session."
        if covered:
            used = float(state["used_pct"])
            reset = state["session_resets_at"]
            assumed = not reset
            if assumed:
                log_end = claude_now.get("resets_at") if key == "claude" else None
                reset = log_end if log_end and log_end > now else state["at"] + 5 * HOUR
            word = "at least" if state["since_pct"] is None else "about"
            measured = 100 - state["session_left"]
            detail = f"Reading {ago(state['age_seconds'])} old, {measured:g}% used"
            if state["since_pct"] is None:
                detail += ". Use since then is unknown."
            else:
                detail += f" + {min(used, 100) - measured:.1f} percentage points estimated."
            add(label, f"{word} {min(used, 100):.0f}% used", used, False, [detail],
                reset, pace_for(used, reset, 5 * HOUR), assumed)
        elif key == "claude" and claude_now.get("pct_high") and claude_now["active"]:
            low, high = claude_now["pct_low"], claude_now["pct_high"]
            add(label, f"{low:.0f}-{high:.0f}% used (rough)", high, True,
                [earlier, "Rough range from past limit hits. Leaves out claude.ai web and desktop chats."],
                claude_now["resets_at"],
                {"text": "Could already be at the limit" if low < 100 <= high else claude_now["pace_text"],
                 "runs_out_before_reset": claude_now["runs_out_before_reset"]})
        elif state and state["used_pct"] is not None:
            used = float(state["used_pct"])
            reset = state["resets_at"]
            add(label, f"about {min(used, 100):.0f}% used (rough)", used, True, [earlier],
                reset, pace_for(used, reset, 5 * HOUR) if reset else None)
        elif key == "claude" and not claude_now["active"]:
            add(label, "0% used (rough)", 0.0, True, [earlier, "No session running in the logs."], None, None)
        elif key == "claude":
            add(label, "no percentage yet", None, True,
                [earlier, "Enter a reading with: python -m usagenotes reading claude"], claude_now.get("resets_at"), None)
        else:
            add(label, "no reading", None, True,
                [earlier, f"Enter one with: python -m usagenotes reading {key}"], None, None)

        if state and state["week_left"] is not None:
            used = 100.0 - state["week_left"]
            reset = state["week_resets_at"]
            add(f"{name} week", f"{used:.0f}% used", used, False,
                [f"Real reading, {ago(now - state['week_at'])} old. No estimated use added."],
                reset, pace_for(used, reset, 7 * 24 * HOUR) if reset else None)
    return rows


def analyze_now(
    claude_data: dict[str, Any],
    codex_data: dict[str, Any],
    gemini_data: dict[str, Any],
    now: float,
) -> dict[str, Any]:
    # --- ChatGPT / Codex ---
    rl = codex_data.get("rate_limits")
    codex_windows: list[dict[str, Any]] = []
    if isinstance(rl, dict):
        read_ts = float(rl.get("mtime") or rl.get("ts") or 0)
        for label, key, default_min in (("5 hours", "primary", 300), ("Week", "secondary", 10080)):
            win = rl.get(key)
            if not isinstance(win, dict):
                continue
            resets_at = int(win["resets_at"])
            win_sec = int(win.get("window_minutes") or default_min) * 60
            active = resets_at > now
            pct = float(win["used_percent"]) if active else 0.0
            pace = _pace_projection(
                used_pct=pct,
                window_start=resets_at - win_sec,
                resets_at=resets_at,
                now=now,
            ) if active else {"text": "Reset already passed; no newer usage logged", "runs_out_before_reset": False, "run_out_at": None}
            codex_windows.append(
                {
                    "label": label,
                    "used_pct": round(pct, 1),
                    "active": active,
                    "resets_at": resets_at,
                    "resets_text": fmt_clock(resets_at),
                    "resets_in": fmt_duration(resets_at - now) if active else "passed",
                    "pace_text": pace["text"],
                    "runs_out_before_reset": pace["runs_out_before_reset"],
                    "level": warning_level(pct if active else None),
                    "read_text": fmt_clock(read_ts) if read_ts else "—",
                }
            )

    # --- Claude (estimate matching usage.py) ---
    msgs = claude_data.get("msgs") or []
    hits = sorted(int(h) for h in (claude_data.get("hits") or []))
    # Only include hits inside the last ~35 days if older hits exist (keeps consistent with usage.py).
    recent_cutoff = now - 35 * 24 * HOUR
    hits_for_limit = [h for h in hits if h >= recent_cutoff] or hits
    full = [
        round(sum(m["units"] for m in msgs if h - 5 * HOUR <= m["ts"] < h), 2)
        for h in hits_for_limit
    ]
    full_nonzero = [x for x in full if x > 0]
    end = max(hits_for_limit, default=0)
    start = 0
    for m in msgs:
        t = m["ts"]
        if t >= end:
            start = int(t // HOUR * HOUR)
            end = start + 5 * HOUR

    if end <= now:
        claude_now: dict[str, Any] = {
            "active": False,
            "is_estimate": True,
            "used_units": 0.0,
            "limit_hits": full_nonzero,
            "pct_high": 0.0,
            "pct_low": 0.0,
            "start_at": None,
            "resets_at": None,
            "resets_text": "no window running",
            "resets_in": "—",
            "pace_text": "No 5-hour window running right now.",
            "runs_out_before_reset": False,
            "level": "ok",
            "window_msgs": [],
        }
    else:
        win_msgs = [m for m in msgs if start <= m["ts"] <= now + 60]
        used_units = sum(m["units"] for m in win_msgs)
        pct_high = round(100.0 * used_units / min(full_nonzero), 1) if full_nonzero else None
        pct_low = round(100.0 * used_units / max(full_nonzero), 1) if full_nonzero else None
        pace_pct = pct_high if pct_high is not None else 0.0
        pace = _pace_projection(
            used_pct=pace_pct,
            window_start=start,
            resets_at=end,
            now=now,
        ) if pct_high is not None else {
            "text": "No earlier limit hit on record to pace against",
            "runs_out_before_reset": False,
            "run_out_at": None,
        }
        claude_now = {
            "active": True,
            "is_estimate": True,
            "used_units": round(used_units, 2),
            "limit_hits": full_nonzero,
            "pct_high": pct_high,
            "pct_low": pct_low,
            "start_at": start,
            "start_text": fmt_clock(start),
            "resets_at": end,
            "resets_text": fmt_clock(end),
            "resets_in": fmt_duration(end - now),
            "pace_text": pace["text"],
            "runs_out_before_reset": pace["runs_out_before_reset"],
            "level": warning_level(pct_high),
            "window_msgs": win_msgs,
        }

    # --- Gemini / Antigravity ---
    gemini_now = {
        "available": bool(gemini_data.get("available")),
        "has_percentage": False,
        "read_at": gemini_data.get("read_at"),
        "summary_days": gemini_data.get("summary_days"),
        "summary_cost_usd": gemini_data.get("summary_cost_usd"),
        "tokens_5h": gemini_data.get("tokens_5h") or {},
        "tokens_period": gemini_data.get("tokens_period") or {},
        "rows_30d": int(gemini_data.get("rows_30d") or 0),
        "dups_skipped": int(gemini_data.get("dups_skipped") or 0),
    }

    x_steps = codex_steps(codex_data)
    x_readings = list(codex_data.get("readings") or [])
    logged = _logged_codex_reading(rl, x_steps)
    if logged:
        x_readings.append(logged)
    states = {
        "claude": current_state(claude_data.get("readings") or [], claude_steps(claude_data), now),
        "codex": current_state(x_readings, x_steps, now),
        "gemini": current_state(gemini_data.get("readings") or [], gemini_steps(gemini_data), now),
    }

    return {
        "readings": states,
        "allowance": _allowance_rows(states, claude_now, now),
        "codex": codex_windows,
        "claude": claude_now,
        "gemini": gemini_now,
    }


def _breakdown_claude(msgs: list[dict[str, Any]]) -> dict[str, Any]:
    total = sum(m["units"] for m in msgs)
    by_project: collections.Counter[str] = collections.Counter()
    by_thread: collections.Counter[tuple[str, str, str]] = collections.Counter()
    by_model: collections.Counter[str] = collections.Counter()
    by_kind: collections.Counter[str] = collections.Counter()

    for m in msgs:
        u = m["units"]
        u_cr = min(u, m["units_cr"])
        u_new = max(0.0, u - u_cr)
        proj = m.get("project") or "unknown"
        sid = m.get("session_id") or "unknown"
        title = m.get("title") or sid[:8]
        by_project[proj] += u
        by_thread[(sid, title, proj)] += u
        by_model[m.get("model") or "unknown"] += u
        by_kind["chat history read again"] += u_cr
        by_kind[m.get("kind") or "other"] += u_new

    def _rows(counter: collections.Counter[Any], limit: int = 12) -> list[dict[str, Any]]:
        rows = []
        for k, v in counter.most_common(limit):
            pct = (100.0 * v / total) if total > 0 else 0.0
            rows.append({"key": k, "value": round(v, 2), "pct": round(pct, 1)})
        return rows

    thread_rows = []
    for (sid, title, proj), v in by_thread.most_common(12):
        pct = (100.0 * v / total) if total > 0 else 0.0
        thread_rows.append(
            {
                "session_id": sid,
                "title": title,
                "project": proj,
                "value": round(v, 2),
                "pct": round(pct, 1),
            }
        )

    kind_rows = [
        {
            "key": k,
            "value": round(by_kind.get(k, 0.0), 2),
            "pct": round((100.0 * by_kind.get(k, 0.0) / total) if total > 0 else 0.0, 1),
        }
        for k in KINDS
    ]

    return {
        "total": round(total, 2),
        "by_project": _rows(by_project),
        "by_thread": thread_rows,
        "by_model": _rows(by_model),
        "by_kind": kind_rows,
    }


def _breakdown_codex(records: list[dict[str, Any]]) -> dict[str, Any]:
    # Weighted rough token index only for relative share inside ChatGPT/Codex.
    def _tok_weight(r: dict[str, Any]) -> float:
        return (r["input"] + 0.1 * r["cache_read"] + 1.5 * r["cache_create"] + 4.0 * r["output"]) / 1e6

    total = sum(_tok_weight(r) for r in records)
    by_project: collections.Counter[str] = collections.Counter()
    by_model: collections.Counter[str] = collections.Counter()
    by_kind: collections.Counter[str] = collections.Counter()
    by_thread: collections.Counter[tuple[str, str, str]] = collections.Counter()

    for r in records:
        w = _tok_weight(r)
        w_cr = (0.1 * r["cache_read"]) / 1e6
        w_new = max(0.0, w - w_cr)
        proj = r.get("project") or "unknown"
        sid = r.get("session_id") or "unknown"
        title = r.get("title") or sid[:8]
        by_project[proj] += w
        by_thread[(sid, title, proj)] += w
        by_model[r.get("model") or "unknown"] += w
        by_kind["chat history read again"] += w_cr
        by_kind[r.get("kind") or "other"] += w_new

    def _rows(counter: collections.Counter[Any], limit: int = 10) -> list[dict[str, Any]]:
        return [
            {
                "key": k,
                "value": round(v, 2),
                "pct": round((100.0 * v / total) if total > 0 else 0.0, 1),
            }
            for k, v in counter.most_common(limit)
        ]

    kind_rows = [
        {
            "key": k,
            "value": round(by_kind.get(k, 0.0), 2),
            "pct": round((100.0 * by_kind.get(k, 0.0) / total) if total > 0 else 0.0, 1),
        }
        for k in KINDS
    ]

    return {
        "total": round(total, 2),
        "by_project": _rows(by_project),
        "by_thread": [
            {"session_id": sid, "title": title, "project": proj, "value": round(v, 2), "pct": round((100.0 * v / total) if total > 0 else 0.0, 1)}
            for (sid, title, proj), v in by_thread.most_common(10)
        ],
        "by_model": _rows(by_model),
        "by_kind": kind_rows,
    }


def _breakdown_gemini(gemini_data: dict[str, Any]) -> dict[str, Any]:
    by_model_raw = gemini_data.get("by_model") or {}
    rows = []
    total_tok = 0
    for model, d in by_model_raw.items():
        toks = int(d["input"]) + int(d["cache_read"]) + int(d["output"])
        total_tok += toks
        rows.append((model, toks, int(d["input"]), int(d["cache_read"]), int(d["output"]), int(d["calls"])))
    rows.sort(key=lambda item: item[1], reverse=True)
    return {
        "total_tokens": total_tok,
        "by_model": [
            {
                "model": m,
                "total_tokens": t,
                "input": i,
                "cache_read": cr,
                "output": o,
                "calls": c,
                "pct": round((100.0 * t / total_tok) if total_tok > 0 else 0.0, 1),
            }
            for m, t, i, cr, o, c in rows[:12]
        ],
    }


def build_jobs(
    claude_data: dict[str, Any],
    codex_data: dict[str, Any],
    gemini_data: dict[str, Any] | None,
    t3_meta: dict[str, Any] | None,
    period_start: float,
    now: float,
    merged_prs: dict[str, Any],
    marks: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build per-job records using tool folders, tied PRs, and read-only T3 metadata."""
    jobs: list[dict[str, Any]] = []
    gh_pr_states = merged_prs.get("pr_states") or {}
    t3_by_native = (t3_meta or {}).get("by_native_id") or {}

    # Canonical project names from T3 Code + GitHub PR repos.
    canonical: dict[str, str] = {}
    for pname in (t3_meta or {}).get("project_names") or []:
        if not is_scratch_project(pname):
            canonical[pname.lower()] = pname
    # A folder can have another name than its GitHub repository. Count both as the repository.
    for proj in (t3_meta or {}).get("projects") or []:
        root = str(proj.get("workspace_root") or "").rstrip("\\/")
        repo_name = _repo_name(root)
        if repo_name and not is_scratch_project(repo_name):
            for name in (str(proj.get("title") or ""), re.split(r"[\\/]", root)[-1], repo_name):
                if name and not is_scratch_project(name):
                    canonical[name.lower()] = repo_name
    for pr_info in gh_pr_states.values():
        repo = str(pr_info.get("repo") or "")
        if "/" in repo:
            rn = repo.split("/")[-1]
            if not is_scratch_project(rn):
                canonical.setdefault(rn.lower(), rn)
    for repo in claude_data.get("pr_repos") or []:
        if "/" in repo:
            rn = repo.split("/")[-1]
            if not is_scratch_project(rn):
                canonical.setdefault(rn.lower(), rn)

    # --- Claude jobs ---
    claude_by_sess: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for m in claude_data.get("msgs") or []:
        if m["ts"] >= period_start:
            claude_by_sess[m["session_id"]].append(m)

    claude_sessions = claude_data.get("sessions") or {}
    for sid, smsgs in claude_by_sess.items():
        total_u = sum(m["units"] for m in smsgs)
        if total_u < 0.01:
            continue
        cr_u = sum(min(m["units"], m["units_cr"]) for m in smsgs)
        timestamps = [m["ts"] for m in smsgs]
        first_ts = min(timestamps)
        last_ts = max(timestamps)
        model_counts = collections.Counter(m["model"] for m in smsgs)
        top_model = model_counts.most_common(1)[0][0]
        sess = claude_sessions.get(sid) or {}
        t3_info = _find_t3_info(t3_by_native, sid)
        effort = _top_effort([m.get("effort") for m in smsgs]) or (t3_info.get("effort") if t3_info else None)
        kind_u = collections.Counter()
        for m in smsgs:
            u = m["units"]
            ucr = min(u, m["units_cr"])
            kind_u["chat history read again"] += ucr
            kind_u[m["kind"]] += max(0.0, u - ucr)
        top_kind = kind_u.most_common(1)[0][0]

        log_prs = sess.get("pr_links") or []
        t3_prs = t3_info.get("prs") if t3_info else []
        child_count = int(t3_info.get("child_count") or 0) if t3_info else 0
        total_tc = int(sess.get("total_tool_calls") or 0)
        orch_tc = int(sess.get("orch_tool_calls") or 0)
        pre_proj, proj_src = _resolve_project(
            title=(t3_info.get("title") if t3_info else None) or sess.get("title"),
            folder_counts=sess.get("folder_counts"),
            tied_prs=log_prs + (t3_prs or []),
            t3_project=t3_info.get("project") if t3_info else None,
            cwd_project=sess.get("project"),
            total_tool_calls=total_tc,
            orch_tool_calls=orch_tc,
            child_count=child_count,
            canonical=canonical,
        )
        tied_prs = _merge_tied_prs(log_prs, t3_prs, gh_pr_states, is_orchestration=(pre_proj == "Orchestration"))
        title = (t3_info.get("title") if t3_info and t3_info.get("title") else None) or sess.get("title") or sid[:8]

        # Active time: prefer T3 completed run durations when available.
        t3_active = t3_info.get("active_seconds") if t3_info else None
        if t3_active is not None:
            active_s: float | None = float(t3_active)
            active_src: str | None = "t3_runs"
        else:
            active_s = _estimate_active_seconds(timestamps)
            active_src = "gap_estimate" if active_s is not None else None

        user_turns = int(sess.get("user_turns") or 0)
        t3_runs = int(t3_info.get("total_runs") or 0) if t3_info else 0
        if user_turns > 0:
            turns: int | None = user_turns
        elif t3_runs > 0:
            turns = t3_runs
        else:
            turns = None
        if t3_runs >= 1:
            sent_back: int | None = max(0, t3_runs - 1)
            sent_back_src: str | None = "t3_runs"
        elif user_turns >= 1:
            sent_back = max(0, user_turns - 1)
            sent_back_src = "log_turns"
        else:
            sent_back = None
            sent_back_src = None

        date_tag = dt.datetime.fromtimestamp(first_ts).strftime("%Y%m%d")
        job_id = f"claude-{sid[:8]}-{date_tag}"
        mark = marks.get(job_id)
        pr_states = _pr_state_counts(tied_prs)
        jobs.append(
            {
                "job_id": job_id,
                "provider": "claude",
                "session_id": sid,
                "project": pre_proj,
                "project_source": proj_src,
                "title": title,
                "model": top_model,
                "effort": effort,
                "turns": turns,
                "sent_back": sent_back,
                "sent_back_source": sent_back_src,
                "msg_count": len(smsgs),
                "length_bucket": _length_bucket(len(smsgs)),
                "units": round(total_u, 2),
                "cache_read_share": round((100.0 * cr_u / total_u) if total_u > 0 else 0.0, 1),
                "input_tokens": sum(int(m.get("input") or 0) for m in smsgs),
                "cache_read_tokens": sum(int(m.get("cache_read") or 0) for m in smsgs),
                "cache_write_tokens": sum(int(m.get("cache_create") or 0) for m in smsgs),
                "output_tokens": sum(int(m.get("output") or 0) for m in smsgs),
                "top_kind": top_kind,
                "has_subagents": bool(sess.get("has_subagents")) or child_count > 0,
                "first_ts": first_ts,
                "last_ts": last_ts,
                "start_time": _iso_utc(first_ts),
                "end_time": _iso_utc(last_ts),
                "active_seconds": active_s,
                "active_time_source": active_src,
                "date": dt.datetime.fromtimestamp(last_ts).strftime("%Y-%m-%d"),
                "finished": (now - last_ts) >= 30 * 60,
                "tied_prs": tied_prs,
                "pr_states": pr_states,
                "pr_count": len(tied_prs),
                "outcome": _derive_outcome_from_prs(mark, tied_prs),
                "words": sess.get("words") or {},
                "mark": mark,
                "unit_label": "est. units",
            }
        )

    # --- Codex jobs ---
    codex_by_sess: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for r in codex_data.get("records") or []:
        if r["ts"] >= period_start:
            codex_by_sess[r["session_id"]].append(r)
    codex_sessions = codex_data.get("sessions") or {}
    for sid, srecs in codex_by_sess.items():
        total_w = sum((r["input"] + 0.1 * r["cache_read"] + 1.5 * r["cache_create"] + 4.0 * r["output"]) / 1e6 for r in srecs)
        if total_w < 0.01:
            continue
        cr_w = sum((0.1 * r["cache_read"]) / 1e6 for r in srecs)
        timestamps = [r["ts"] for r in srecs]
        first_ts = min(timestamps)
        last_ts = max(timestamps)
        top_model = collections.Counter(r["model"] for r in srecs).most_common(1)[0][0]
        sess = codex_sessions.get(sid) or {}
        t3_info = _find_t3_info(t3_by_native, sid)
        effort = _top_effort([r.get("effort") for r in srecs]) or (t3_info.get("effort") if t3_info else None)
        kind_w = collections.Counter()
        for r in srecs:
            w = (r["input"] + 0.1 * r["cache_read"] + 1.5 * r["cache_create"] + 4.0 * r["output"]) / 1e6
            wcr = (0.1 * r["cache_read"]) / 1e6
            kind_w["chat history read again"] += wcr
            kind_w[r["kind"]] += max(0.0, w - wcr)
        top_kind = kind_w.most_common(1)[0][0]

        log_prs = sess.get("pr_links") or []
        t3_prs = t3_info.get("prs") if t3_info else []
        child_count = int(t3_info.get("child_count") or 0) if t3_info else 0
        pre_proj, proj_src = _resolve_project(
            title=(t3_info.get("title") if t3_info else None) or sess.get("title"),
            folder_counts=sess.get("folder_counts"),
            tied_prs=log_prs + (t3_prs or []),
            t3_project=t3_info.get("project") if t3_info else None,
            cwd_project=sess.get("project"),
            total_tool_calls=int(sess.get("total_tool_calls") or 0),
            orch_tool_calls=int(sess.get("orch_tool_calls") or 0),
            child_count=child_count,
            canonical=canonical,
        )
        tied_prs = _merge_tied_prs(log_prs, t3_prs, gh_pr_states, is_orchestration=(pre_proj == "Orchestration"))
        title = (
            (t3_info.get("title") if t3_info and t3_info.get("title") else None)
            or (f"{pre_proj} ({sid.replace('-', '')[-8:]})" if pre_proj else f"codex-{sid.replace('-', '')[-8:]}")
        )

        t3_active = t3_info.get("active_seconds") if t3_info else None
        if t3_active is not None:
            active_s = float(t3_active)
            active_src = "t3_runs"
        else:
            active_s = _estimate_active_seconds(timestamps)
            active_src = "gap_estimate" if active_s is not None else None

        user_turns = int(sess.get("user_turns") or 0)
        t3_runs = int(t3_info.get("total_runs") or 0) if t3_info else 0
        turns = user_turns if user_turns > 0 else (t3_runs if t3_runs > 0 else None)
        if t3_runs >= 1:
            sent_back = max(0, t3_runs - 1)
            sent_back_src = "t3_runs"
        elif user_turns >= 1:
            sent_back = max(0, user_turns - 1)
            sent_back_src = "log_turns"
        else:
            sent_back = None
            sent_back_src = None

        date_tag = dt.datetime.fromtimestamp(first_ts).strftime("%Y%m%d")
        codex_short = sid.replace("-", "")[-8:]
        job_id = f"codex-{codex_short}-{date_tag}"
        mark = marks.get(job_id)
        pr_states = _pr_state_counts(tied_prs)
        jobs.append(
            {
                "job_id": job_id,
                "provider": "codex",
                "session_id": sid,
                "project": pre_proj,
                "project_source": proj_src,
                "title": title,
                "model": top_model,
                "effort": effort,
                "turns": turns,
                "sent_back": sent_back,
                "sent_back_source": sent_back_src,
                "msg_count": len(srecs),
                "length_bucket": _length_bucket(len(srecs)),
                "units": round(total_w, 2),
                "cache_read_share": round((100.0 * cr_w / total_w) if total_w > 0 else 0.0, 1),
                "input_tokens": sum(int(r.get("input") or 0) for r in srecs),
                "cache_read_tokens": sum(int(r.get("cache_read") or 0) for r in srecs),
                "cache_write_tokens": sum(int(r.get("cache_create") or 0) for r in srecs),
                "output_tokens": sum(int(r.get("output") or 0) for r in srecs),
                "top_kind": top_kind,
                "has_subagents": child_count > 0,
                "first_ts": first_ts,
                "last_ts": last_ts,
                "start_time": _iso_utc(first_ts),
                "end_time": _iso_utc(last_ts),
                "active_seconds": active_s,
                "active_time_source": active_src,
                "date": dt.datetime.fromtimestamp(last_ts).strftime("%Y-%m-%d"),
                "finished": (now - last_ts) >= 30 * 60,
                "tied_prs": tied_prs,
                "pr_states": pr_states,
                "pr_count": len(tied_prs),
                "outcome": _derive_outcome_from_prs(mark, tied_prs),
                "words": sess.get("words") or {},
                "mark": mark,
                "unit_label": "weighted M tok",
            }
        )

    # --- Gemini / Antigravity sessions (enriched from read-only T3 statev2.sqlite) ---
    if isinstance(gemini_data, dict):
        for sid, gs in (gemini_data.get("by_session") or {}).items():
            last_ts = float(gs.get("last_ts") or 0.0)
            first_ts = float(gs.get("first_ts") or last_ts)
            if last_ts < period_start:
                continue
            inp = int(gs.get("input") or 0)
            cr = int(gs.get("cache_read") or 0)
            cc = int(gs.get("cache_create") or 0)
            out_tok = int(gs.get("output") or 0)
            if inp + cr + cc + out_tok == 0:
                continue
            t3_info = _find_t3_info(t3_by_native, sid)
            t3_prs = t3_info.get("prs") if t3_info else []
            child_count = int(t3_info.get("child_count") or 0) if t3_info else 0
            pre_proj, proj_src = _resolve_project(
                title=t3_info.get("title") if t3_info else None,
                folder_counts=None,
                tied_prs=t3_prs or [],
                t3_project=t3_info.get("project") if t3_info else None,
                cwd_project=None,
                total_tool_calls=0,
                orch_tool_calls=0,
                child_count=child_count,
                canonical=canonical,
            )
            tied_prs = _merge_tied_prs([], t3_prs, gh_pr_states, is_orchestration=(pre_proj == "Orchestration"))
            title = (
                (t3_info.get("title") if t3_info and t3_info.get("title") else None)
                or f"antigravity-{sid.replace('-', '')[-8:]}"
            )
            effort = t3_info.get("effort") if t3_info else None
            t3_active = t3_info.get("active_seconds") if t3_info else None
            if t3_active is not None:
                active_s = float(t3_active)
                active_src = "t3_runs"
            else:
                active_s = _estimate_active_seconds(gs.get("timestamps") or [])
                active_src = "gap_estimate" if active_s is not None else None
            t3_runs = int(t3_info.get("total_runs") or 0) if t3_info else 0
            turns = t3_runs if t3_runs > 0 else None
            sent_back = max(0, t3_runs - 1) if t3_runs >= 1 else None
            sent_back_src = "t3_runs" if t3_runs >= 1 else None

            date_tag = dt.datetime.fromtimestamp(first_ts).strftime("%Y%m%d")
            ag_short = sid.replace("-", "")[-8:]
            job_id = f"gemini-{ag_short}-{date_tag}"
            mark = marks.get(job_id)
            tot_tok = inp + cr + cc + out_tok
            cr_share = round((100.0 * cr / tot_tok) if tot_tok > 0 else 0.0, 1)
            pr_states = _pr_state_counts(tied_prs)
            ag_model = gs.get("model") or "unknown"
            if ag_model == "unknown" and t3_info and t3_info.get("model"):
                ag_model = t3_info["model"]
            jobs.append(
                {
                    "job_id": job_id,
                    "provider": "antigravity",
                    "session_id": sid,
                    "project": pre_proj,
                    "project_source": proj_src,
                    "title": title,
                    "model": ag_model,
                    "effort": effort,
                    "turns": turns,
                    "sent_back": sent_back,
                    "sent_back_source": sent_back_src,
                    "msg_count": int(gs.get("calls") or 0),
                    "length_bucket": _length_bucket(int(gs.get("calls") or 0)),
                    "units": round((inp + 0.1 * cr + 1.5 * cc + 4.0 * out_tok) / 1e6, 2),
                    "cache_read_share": cr_share,
                    "input_tokens": inp,
                    "cache_read_tokens": cr,
                    "cache_write_tokens": cc,
                    "output_tokens": out_tok,
                    "top_kind": "other",
                    "has_subagents": child_count > 0,
                    "first_ts": first_ts,
                    "last_ts": last_ts,
                    "start_time": _iso_utc(first_ts),
                    "end_time": _iso_utc(last_ts),
                    "active_seconds": active_s,
                    "active_time_source": active_src,
                    "date": dt.datetime.fromtimestamp(last_ts).strftime("%Y-%m-%d"),
                    "finished": (now - last_ts) >= 30 * 60,
                    "tied_prs": tied_prs,
                    "pr_states": pr_states,
                    "pr_count": len(tied_prs),
                    "outcome": _derive_outcome_from_prs(mark, tied_prs),
                    "words": {},
                    "mark": mark,
                    "unit_label": "weighted M tok",
                }
            )

    # Attach peer comparison when >= 8 jobs share the same (provider, project, model).
    peer_groups: dict[tuple[str, str | None, str], list[float]] = collections.defaultdict(list)
    for j in jobs:
        if j.get("project") and j.get("units", 0) > 0:
            peer_groups[(j["provider"], j["project"], j["model"])].append(j["units"])
    for j in jobs:
        vals = peer_groups.get((j["provider"], j.get("project"), j["model"]), [])
        if len(vals) >= 8:
            med = statistics.median(vals)
            j["peer_median"] = round(med, 2)
            j["peer_n"] = len(vals)
            j["peer_ratio"] = round(j["units"] / med, 2) if med > 0 else None
        else:
            j["peer_median"] = None
            j["peer_n"] = len(vals)
            j["peer_ratio"] = None

    jobs.sort(key=lambda j: j["last_ts"], reverse=True)
    return jobs


def analyze_models_effort(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate jobs by (provider, exact model id, effort) using medians.

    Works for any unseen model name automatically.
    """
    groups: dict[tuple[str, str, str | None], list[dict[str, Any]]] = collections.defaultdict(list)
    for j in jobs:
        key = (str(j["provider"]), str(j["model"]), j.get("effort"))
        groups[key].append(j)

    rows = []
    for (prov, model, effort), gjobs in groups.items():
        active_vals = [j["active_seconds"] for j in gjobs if j.get("active_seconds") is not None]
        turn_vals = [j["turns"] for j in gjobs if j.get("turns") is not None]
        inp_vals = [j["input_tokens"] for j in gjobs if j.get("input_tokens") is not None]
        cr_vals = [j["cache_read_tokens"] for j in gjobs if j.get("cache_read_tokens") is not None]
        cc_vals = [j["cache_write_tokens"] for j in gjobs if j.get("cache_write_tokens") is not None]
        out_vals = [j["output_tokens"] for j in gjobs if j.get("output_tokens") is not None]
        rows.append(
            {
                "provider": prov,
                "model": model,
                "effort": effort,
                "jobs": len(gjobs),
                "median_input": int(round(statistics.median(inp_vals))) if inp_vals else None,
                "median_cache_read": int(round(statistics.median(cr_vals))) if cr_vals else None,
                "median_cache_write": int(round(statistics.median(cc_vals))) if cc_vals else None,
                "median_output": int(round(statistics.median(out_vals))) if out_vals else None,
                "median_active_seconds": round(statistics.median(active_vals), 1) if active_vals else None,
                "median_turns": round(statistics.median(turn_vals), 1) if turn_vals else None,
            }
        )
    rows.sort(key=lambda r: (r["jobs"], r["provider"], r["model"]), reverse=True)
    return rows


def exportable_job_record(job: dict[str, Any]) -> dict[str, Any]:
    """Return the clean per-job record stored in data/jobs.jsonl (no prompt text or words)."""
    return {
        "job_id": job["job_id"],
        "provider": job["provider"],
        "model": job["model"],
        "effort": job.get("effort"),
        "project": job.get("project"),
        "project_source": job.get("project_source"),
        "title": job.get("title"),
        "start_time": job.get("start_time"),
        "end_time": job.get("end_time"),
        "active_seconds": job.get("active_seconds"),
        "active_time_source": job.get("active_time_source"),
        "input_tokens": job.get("input_tokens"),
        "cache_read_tokens": job.get("cache_read_tokens"),
        "cache_write_tokens": job.get("cache_write_tokens"),
        "output_tokens": job.get("output_tokens"),
        "turns": job.get("turns"),
        "sent_back": job.get("sent_back"),
        "sent_back_source": job.get("sent_back_source"),
        "pr_states": job.get("pr_states"),
        "outcome": job.get("outcome"),
    }


def analyze_words(
    jobs: list[dict[str, Any]],
    provider: str = "claude",
    exclude_names: set[str] | None = None,
) -> dict[str, Any]:
    """Compare request words against similar jobs (same project, model, length bucket).

    Leaves out project names, file names, numbers, and boilerplate brief words.
    Only keeps words appearing in at least 8 comparable jobs with >= 20% difference.
    Never claims causation.
    """
    candidates = [
        j for j in jobs
        if j["provider"] == provider
        and j.get("project")
        and j.get("project") not in ("Orchestration", "Unknown")
        and j["units"] > 0
        and j.get("words")
    ]
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = collections.defaultdict(list)
    for j in candidates:
        key = (j["project"], j["model"], j["length_bucket"])
        groups[key].append(j)

    comparable: list[tuple[dict[str, Any], float]] = []
    for key, gjobs in groups.items():
        if len(gjobs) < 2:
            continue
        med = statistics.median(j["units"] for j in gjobs)
        if med <= 0:
            continue
        for j in gjobs:
            comparable.append((j, j["units"] / med))

    if len(comparable) < MIN_JOBS_PER_WORD:
        return {
            "enough_data": False,
            "comparable_jobs": len(comparable),
            "total_jobs": len(candidates),
            "min_jobs_rule": MIN_JOBS_PER_WORD,
            "reason": (
                f"Only {len(comparable)} jobs have a similar peer (same project, model, and thread length). "
                f"At least {MIN_JOBS_PER_WORD} are needed before showing word patterns."
            ),
            "higher": [],
            "lower": [],
        }

    # Exclude known project names and their parts (e.g. sample-app -> sample, app).
    banned: set[str] = set(BRIEF_BOILERPLATE_WORDS)
    for raw_name in (exclude_names or set()):
        low = str(raw_name).lower().strip()
        if low:
            banned.add(low)
            for part in low.replace("_", "-").split("-"):
                if len(part) >= 3:
                    banned.add(part)

    word_ratios: dict[str, list[float]] = collections.defaultdict(list)
    word_indices: dict[str, set[int]] = collections.defaultdict(set)
    for idx, (j, ratio) in enumerate(comparable):
        for w in j["words"].keys():
            if w in banned:
                continue
            word_ratios[w].append(ratio)
            word_indices[w].add(idx)

    entries = []
    all_ratios = [r for _, r in comparable]
    for w, ratios in word_ratios.items():
        if len(ratios) < MIN_JOBS_PER_WORD:
            continue
        # Drop words present in >= 65% of comparable jobs (likely fixed brief boilerplate).
        if len(ratios) >= len(comparable) * 0.65:
            continue
        with_set = word_indices[w]
        without_ratios = [r for i, r in enumerate(all_ratios) if i not in with_set]
        if len(without_ratios) < 2:
            continue
        med_with = statistics.median(ratios)
        med_without = statistics.median(without_ratios)
        if med_without <= 0:
            continue
        med_ratio = med_with / med_without
        pct_diff = (med_ratio - 1.0) * 100.0
        if abs(pct_diff) < MIN_WORD_DIFF_PCT:
            continue
        entries.append(
            {
                "word": w,
                "jobs": len(ratios),
                "median_ratio": round(med_ratio, 2),
                "pct_diff": round(pct_diff, 0),
            }
        )

    if len(entries) < 2:
        return {
            "enough_data": False,
            "comparable_jobs": len(comparable),
            "total_jobs": len(candidates),
            "min_jobs_rule": MIN_JOBS_PER_WORD,
            "reason": (
                f"After removing project names, file names, numbers, and boilerplate brief words "
                f"across {len(comparable)} comparable jobs, results are too weak to show "
                f"(fewer than 2 words in {MIN_JOBS_PER_WORD}+ jobs with >= {int(MIN_WORD_DIFF_PCT)}% difference)."
            ),
            "higher": [],
            "lower": [],
        }

    higher = sorted([e for e in entries if e["pct_diff"] > 0], key=lambda e: e["pct_diff"], reverse=True)[:10]
    lower = sorted([e for e in entries if e["pct_diff"] < 0], key=lambda e: e["pct_diff"])[:10]
    return {
        "enough_data": True,
        "comparable_jobs": len(comparable),
        "total_jobs": len(candidates),
        "min_jobs_rule": MIN_JOBS_PER_WORD,
        "reason": "",
        "higher": higher,
        "lower": lower,
    }


def analyze_outcomes(
    claude_period_bd: dict[str, Any],
    codex_period_bd: dict[str, Any],
    merged_prs: dict[str, Any],
    marks: dict[str, Any],
) -> dict[str, Any]:
    claude_proj = {r["key"].lower(): (r["key"], r["value"]) for r in claude_period_bd.get("by_project") or []}
    codex_proj = {r["key"].lower(): (r["key"], r["value"]) for r in codex_period_bd.get("by_project") or []}
    pr_proj = merged_prs.get("by_project") or {}

    all_keys = sorted(set(claude_proj) | set(codex_proj) | set(pr_proj))
    rows = []
    for k in all_keys:
        if k == "unknown" and k not in pr_proj:
            continue
        display = (claude_proj.get(k) or codex_proj.get(k) or (k, 0.0))[0]
        if display == k and k in pr_proj and pr_proj[k]:
            display = pr_proj[k][0]["repo"].split("/")[-1]
        cu = claude_proj.get(k, (display, 0.0))[1]
        xu = codex_proj.get(k, (display, 0.0))[1]
        prs = pr_proj.get(k, [])
        pr_count = len(prs)
        rows.append(
            {
                "project": display,
                "claude_units": round(cu, 2),
                "codex_units": round(xu, 2),
                "merged_prs": pr_count,
                "prs": prs[:10],
                "claude_per_pr": round(cu / pr_count, 2) if pr_count > 0 and cu > 0 else None,
            }
        )
    rows.sort(key=lambda r: (r["claude_units"], r["merged_prs"], r["codex_units"]), reverse=True)

    mark_counts = collections.Counter(
        m.get("verdict") for m in marks.values() if isinstance(m, dict) and m.get("verdict") in ("useful", "not-useful")
    )
    return {
        "gh_status": merged_prs.get("status"),
        "gh_note": merged_prs.get("note"),
        "rows": rows[:20],
        "marks_useful": mark_counts["useful"],
        "marks_not_useful": mark_counts["not-useful"],
    }


def build_snapshot(
    *,
    claude_data: dict[str, Any],
    codex_data: dict[str, Any],
    gemini_data: dict[str, Any],
    merged_prs: dict[str, Any],
    marks: dict[str, Any],
    now: float,
    lookback_days: int,
    t3_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    period_start = now - lookback_days * 24 * HOUR
    now_info = analyze_now(claude_data, codex_data, gemini_data, now)

    claude_win_msgs = now_info["claude"].pop("window_msgs", [])
    claude_period_msgs = [m for m in (claude_data.get("msgs") or []) if m["ts"] >= period_start]
    codex_period_recs = [r for r in (codex_data.get("records") or []) if r["ts"] >= period_start]

    jobs = build_jobs(claude_data, codex_data, gemini_data, t3_meta, period_start, now, merged_prs, marks)

    # Apply resolved project names & titles back onto Claude/Codex message lists so
    # "Where it went" uses the exact same real projects (never scratch ids!).
    job_by_sess = {j["session_id"]: j for j in jobs}

    def _relabel(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        relabeled = []
        for it in items:
            j = job_by_sess.get(it.get("session_id"))
            if j:
                copy = dict(it)
                copy["project"] = j.get("project") or "Unknown"
                copy["title"] = j.get("title") or it.get("title") or "untitled"
                relabeled.append(copy)
            else:
                relabeled.append(it)
        return relabeled

    relabeled_claude_period = _relabel(claude_period_msgs)
    relabeled_codex_period = _relabel(codex_period_recs)
    claude_win_bd = _breakdown_claude(_relabel(claude_win_msgs))
    claude_period_bd = _breakdown_claude(relabeled_claude_period)
    codex_period_bd = _breakdown_codex(relabeled_codex_period)
    gemini_period_bd = _breakdown_gemini(gemini_data)
    rereading = analyze_rereading(
        claude_msgs=relabeled_claude_period,
        codex_recs=relabeled_codex_period,
        gemini_data=gemini_data,
        job_by_sess=job_by_sess,
    )

    models_effort = analyze_models_effort(jobs)
    exclude_names = {str(j["project"]) for j in jobs if j.get("project")} | set((t3_meta or {}).get("project_names") or [])
    words = analyze_words(jobs, provider="claude", exclude_names=exclude_names)
    outcomes = analyze_outcomes(claude_period_bd, codex_period_bd, merged_prs, marks)

    readings = {
        "claude": claude_data.get("readings") or [],
        "codex": codex_data.get("readings") or [],
        "gemini": gemini_data.get("readings") or [],
    }
    logged = _logged_codex_reading(codex_data.get("rate_limits"), codex_steps(codex_data))
    if logged:
        readings["codex"] = readings["codex"] + [logged]

    return {
        "job_costs": job_costs(jobs, readings),
        "warnings": {**usage_warnings(relabeled_claude_period, readings["claude"], now), "days": lookback_days},
        "generated_at": now,
        "generated_text": dt.datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M"),
        "lookback_days": lookback_days,
        "now": now_info,
        "kind_rules": KIND_RULES,
        "where": {
            "claude_window": claude_win_bd,
            "claude_period": claude_period_bd,
            "codex_period": codex_period_bd,
            "gemini_period": gemini_period_bd,
        },
        "models_effort": models_effort,
        "rereading": rereading,
        "outcomes": outcomes,
        "words": words,
        "jobs": jobs,
        "stats": {
            "claude_files_scanned": claude_data.get("files_scanned", 0),
            "claude_files_cached": claude_data.get("files_cached", 0),
            "codex_files_scanned": codex_data.get("files_scanned", 0),
            "codex_files_cached": codex_data.get("files_cached", 0),
            "gemini_rows_30d": gemini_data.get("rows_30d", 0),
            "gemini_dups_skipped": gemini_data.get("dups_skipped", 0),
            "t3_db_available": bool((t3_meta or {}).get("available")),
        },
    }
