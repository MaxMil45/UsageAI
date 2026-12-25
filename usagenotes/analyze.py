"""Analysis logic: allowance pacing, breakdowns, PR pairing, word comparisons, and jobs."""

from __future__ import annotations

import collections
import datetime as dt
import statistics
from typing import Any

from .classify import KIND_RULES, KINDS

HOUR = 3600
MIN_JOBS_PER_WORD = 8
MIN_ELAPSED_FOR_PACE = 300  # 5 minutes
ACTIVE_GAP_CAP_SECONDS = 300  # Gaps > 5 min are treated as waiting for the user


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

    return {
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
    period_start: float,
    now: float,
    merged_prs: dict[str, Any],
    marks: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build finished & active job records for notes, marks, model comparisons, and word comparisons."""
    jobs: list[dict[str, Any]] = []
    by_proj_prs = merged_prs.get("by_project") or {}

    # Claude jobs grouped by session id within period.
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
        active_s = _estimate_active_seconds(timestamps)
        model_counts = collections.Counter(m["model"] for m in smsgs)
        top_model = model_counts.most_common(1)[0][0]
        effort = _top_effort([m.get("effort") for m in smsgs])
        kind_u = collections.Counter()
        for m in smsgs:
            u = m["units"]
            ucr = min(u, m["units_cr"])
            kind_u["chat history read again"] += ucr
            kind_u[m["kind"]] += max(0.0, u - ucr)
        top_kind = kind_u.most_common(1)[0][0]
        sess = claude_sessions.get(sid) or {}
        proj = sess.get("project") or smsgs[0].get("project") or "unknown"
        title = sess.get("title") or smsgs[0].get("title") or sid[:8]
        user_turns = int(sess.get("user_turns") or 0)
        date_tag = dt.datetime.fromtimestamp(first_ts).strftime("%Y%m%d")
        job_id = f"claude-{sid[:8]}-{date_tag}"
        finished = (now - last_ts) >= 30 * 60
        proj_prs = by_proj_prs.get(proj.lower(), [])
        pr_count = (
            len(
                [p for p in proj_prs if p.get("merged_at", "")[:10] >= dt.datetime.fromtimestamp(first_ts, dt.timezone.utc).strftime("%Y-%m-%d")]
            )
            if merged_prs.get("status") == "ok"
            else None
        )
        mark = marks.get(job_id)
        jobs.append(
            {
                "job_id": job_id,
                "provider": "claude",
                "session_id": sid,
                "project": proj,
                "title": title,
                "model": top_model,
                "effort": effort,
                "turns": user_turns if user_turns > 0 else None,
                "msg_count": len(smsgs),
                "length_bucket": _length_bucket(len(smsgs)),
                "units": round(total_u, 2),
                "cache_read_share": round((100.0 * cr_u / total_u) if total_u > 0 else 0.0, 1),
                "input_tokens": sum(int(m.get("input") or 0) for m in smsgs),
                "cache_read_tokens": sum(int(m.get("cache_read") or 0) for m in smsgs),
                "cache_write_tokens": sum(int(m.get("cache_create") or 0) for m in smsgs),
                "output_tokens": sum(int(m.get("output") or 0) for m in smsgs),
                "top_kind": top_kind,
                "has_subagents": bool(sess.get("has_subagents")),
                "first_ts": first_ts,
                "last_ts": last_ts,
                "start_time": _iso_utc(first_ts),
                "end_time": _iso_utc(last_ts),
                "active_seconds": active_s,
                "date": dt.datetime.fromtimestamp(last_ts).strftime("%Y-%m-%d"),
                "finished": finished,
                "pr_count": pr_count,
                "outcome": _derive_outcome(mark, pr_count or 0),
                "words": sess.get("words") or {},
                "mark": mark,
                "unit_label": "est. units",
            }
        )

    # Codex jobs (summary entries for notes, marks, and model comparisons).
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
        active_s = _estimate_active_seconds(timestamps)
        top_model = collections.Counter(r["model"] for r in srecs).most_common(1)[0][0]
        effort = _top_effort([r.get("effort") for r in srecs])
        kind_w = collections.Counter()
        for r in srecs:
            w = (r["input"] + 0.1 * r["cache_read"] + 1.5 * r["cache_create"] + 4.0 * r["output"]) / 1e6
            wcr = (0.1 * r["cache_read"]) / 1e6
            kind_w["chat history read again"] += wcr
            kind_w[r["kind"]] += max(0.0, w - wcr)
        top_kind = kind_w.most_common(1)[0][0]
        sess = codex_sessions.get(sid) or {}
        proj = sess.get("project") or srecs[0].get("project") or "unknown"
        title = sess.get("title") or srecs[0].get("title") or sid[:8]
        user_turns = int(sess.get("user_turns") or 0)
        date_tag = dt.datetime.fromtimestamp(first_ts).strftime("%Y%m%d")
        codex_short = sid.replace("-", "")[-8:]
        job_id = f"codex-{codex_short}-{date_tag}"
        finished = (now - last_ts) >= 30 * 60
        proj_prs = by_proj_prs.get(proj.lower(), [])
        pr_count = (
            len(
                [p for p in proj_prs if p.get("merged_at", "")[:10] >= dt.datetime.fromtimestamp(first_ts, dt.timezone.utc).strftime("%Y-%m-%d")]
            )
            if merged_prs.get("status") == "ok"
            else None
        )
        mark = marks.get(job_id)
        jobs.append(
            {
                "job_id": job_id,
                "provider": "codex",
                "session_id": sid,
                "project": proj,
                "title": title,
                "model": top_model,
                "effort": effort,
                "turns": user_turns if user_turns > 0 else None,
                "msg_count": len(srecs),
                "length_bucket": _length_bucket(len(srecs)),
                "units": round(total_w, 2),
                "cache_read_share": round((100.0 * cr_w / total_w) if total_w > 0 else 0.0, 1),
                "input_tokens": sum(int(r.get("input") or 0) for r in srecs),
                "cache_read_tokens": sum(int(r.get("cache_read") or 0) for r in srecs),
                "cache_write_tokens": sum(int(r.get("cache_create") or 0) for r in srecs),
                "output_tokens": sum(int(r.get("output") or 0) for r in srecs),
                "top_kind": top_kind,
                "has_subagents": False,
                "first_ts": first_ts,
                "last_ts": last_ts,
                "start_time": _iso_utc(first_ts),
                "end_time": _iso_utc(last_ts),
                "active_seconds": active_s,
                "date": dt.datetime.fromtimestamp(last_ts).strftime("%Y-%m-%d"),
                "finished": finished,
                "pr_count": pr_count,
                "outcome": _derive_outcome(mark, pr_count or 0),
                "words": sess.get("words") or {},
                "mark": mark,
                "unit_label": "weighted M tok",
            }
        )

    # Gemini / Antigravity sessions (leave missing fields empty: effort, project, turns, PR outcome).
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
            date_tag = dt.datetime.fromtimestamp(first_ts).strftime("%Y%m%d")
            ag_short = sid.replace("-", "")[-8:]
            job_id = f"gemini-{ag_short}-{date_tag}"
            mark = marks.get(job_id)
            tot_tok = inp + cr + cc + out_tok
            cr_share = round((100.0 * cr / tot_tok) if tot_tok > 0 else 0.0, 1)
            jobs.append(
                {
                    "job_id": job_id,
                    "provider": "antigravity",
                    "session_id": sid,
                    "project": None,
                    "title": f"antigravity-{sid[:8]}",
                    "model": gs.get("model") or "unknown",
                    "effort": None,
                    "turns": None,
                    "msg_count": int(gs.get("calls") or 0),
                    "length_bucket": _length_bucket(int(gs.get("calls") or 0)),
                    "units": round((inp + 0.1 * cr + 1.5 * cc + 4.0 * out_tok) / 1e6, 2),
                    "cache_read_share": cr_share,
                    "input_tokens": inp,
                    "cache_read_tokens": cr,
                    "cache_write_tokens": cc,
                    "output_tokens": out_tok,
                    "top_kind": "other",
                    "has_subagents": False,
                    "first_ts": first_ts,
                    "last_ts": last_ts,
                    "start_time": _iso_utc(first_ts),
                    "end_time": _iso_utc(last_ts),
                    "active_seconds": _estimate_active_seconds(gs.get("timestamps") or []),
                    "date": dt.datetime.fromtimestamp(last_ts).strftime("%Y-%m-%d"),
                    "finished": (now - last_ts) >= 30 * 60,
                    "pr_count": None,
                    "outcome": _derive_outcome(mark, 0),
                    "words": {},
                    "mark": mark,
                    "unit_label": "weighted M tok",
                }
            )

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
        "start_time": job.get("start_time"),
        "end_time": job.get("end_time"),
        "active_seconds": job.get("active_seconds"),
        "input_tokens": job.get("input_tokens"),
        "cache_read_tokens": job.get("cache_read_tokens"),
        "cache_write_tokens": job.get("cache_write_tokens"),
        "output_tokens": job.get("output_tokens"),
        "turns": job.get("turns"),
        "outcome": job.get("outcome"),
    }


def analyze_words(jobs: list[dict[str, Any]], provider: str = "claude") -> dict[str, Any]:
    """Compare request words against similar jobs (same project, model, length bucket).

    Only keeps words appearing in at least 8 comparable jobs. Never claims causation.
    """
    candidates = [j for j in jobs if j["provider"] == provider and j["units"] > 0 and j.get("words")]
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = collections.defaultdict(list)
    for j in candidates:
        key = (j["project"], j["model"], j["length_bucket"])
        groups[key].append(j)

    # Only compare jobs that have at least one peer in the same (project, model, length_bucket).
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

    word_ratios: dict[str, list[float]] = collections.defaultdict(list)
    word_indices: dict[str, set[int]] = collections.defaultdict(set)
    for idx, (j, ratio) in enumerate(comparable):
        for w in j["words"].keys():
            word_ratios[w].append(ratio)
            word_indices[w].add(idx)

    entries = []
    all_ratios = [r for _, r in comparable]
    for w, ratios in word_ratios.items():
        if len(ratios) < MIN_JOBS_PER_WORD:
            continue
        # Compare jobs WITH the word against peers WITHOUT the word (need >= 2 without).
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
        entries.append(
            {
                "word": w,
                "jobs": len(ratios),
                "median_ratio": round(med_ratio, 2),
                "pct_diff": round(pct_diff, 0),
            }
        )

    if not entries:
        return {
            "enough_data": False,
            "comparable_jobs": len(comparable),
            "total_jobs": len(candidates),
            "min_jobs_rule": MIN_JOBS_PER_WORD,
            "reason": (
                f"Found {len(comparable)} comparable jobs, but no single word appeared in "
                f"{MIN_JOBS_PER_WORD} or more of them (excluding words in almost every job)."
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
) -> dict[str, Any]:
    period_start = now - lookback_days * 24 * HOUR
    now_info = analyze_now(claude_data, codex_data, gemini_data, now)

    claude_win_msgs = now_info["claude"].pop("window_msgs", [])
    claude_period_msgs = [m for m in (claude_data.get("msgs") or []) if m["ts"] >= period_start]
    codex_period_recs = [r for r in (codex_data.get("records") or []) if r["ts"] >= period_start]

    claude_win_bd = _breakdown_claude(claude_win_msgs)
    claude_period_bd = _breakdown_claude(claude_period_msgs)
    codex_period_bd = _breakdown_codex(codex_period_recs)
    gemini_period_bd = _breakdown_gemini(gemini_data)

    jobs = build_jobs(claude_data, codex_data, gemini_data, period_start, now, merged_prs, marks)
    models_effort = analyze_models_effort(jobs)
    words = analyze_words(jobs, provider="claude")
    outcomes = analyze_outcomes(claude_period_bd, codex_period_bd, merged_prs, marks)

    return {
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
        },
    }
