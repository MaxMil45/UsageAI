"""What fits in the allowance that is left, and which provider to use first."""

from __future__ import annotations

import datetime as dt
import math
import statistics
from typing import Any

from .actions import action_lines, advice
from .insights import fmt_share
from .readings import _clock, _used, units_per_pct

STOP_AT = 90.0  # percent of a session: leave the rest for finishing and checking
WEEK_KEEP = 5.0  # percent of the week to leave untouched
WEEK = 7 * 86400
MIN_WEEK_CHANGE = 3.0  # a smaller change between two readings says little
MIN_JOBS = 3
RECENT_DAYS = 14
SOON = 90 * 60
UNUSED = 30.0
PROVIDERS = (("claude", "claude", "Claude"), ("codex", "codex", "ChatGPT/Codex"), ("gemini", "antigravity", "Gemini"))


def week_units(readings: list[dict[str, Any]], steps: list[tuple[float, float]]) -> float | None:
    """Units that made up one percent of the week, from two readings far apart in the same week."""
    weeks: dict[int, list[dict[str, Any]]] = {}
    for r in sorted(readings, key=lambda r: r["at"]):
        reset = r.get("week_resets_at")
        if r.get("week_left") is None or not reset:
            continue
        # Hand-entered reset times are rounded, so allow a day.
        key = next((k for k in weeks if abs(k - reset) < 86400), int(reset))
        weeks.setdefault(key, []).append(r)
    found = []
    for group in weeks.values():
        change = group[0]["week_left"] - group[-1]["week_left"]
        units = _used(steps, group[0]["at"], group[-1]["at"])
        if change >= MIN_WEEK_CHANGE and units > 0:
            found.append(units / change)
    return found[-1] if found else None


def _left(row: dict[str, Any], medians: dict[tuple[str, str], dict[str, Any]]) -> tuple[float, float]:
    """What a running job is still likely to use, in percent of a session."""
    usual = medians.get((row["provider"], str(row.get("model"))))
    if not usual or row.get("project") == "Orchestration":
        return 0.0, 0.0
    done = row["share"] or (0.0, 0.0)
    return max(0.0, usual["low"] - done[1]), max(0.0, usual["high"] - done[0])


def build_plan(
    snapshot: dict[str, Any],
    data: dict[str, tuple[list[dict[str, Any]], list[tuple[float, float]]]],
    now: float,
    stop_at: float = STOP_AT,
) -> list[dict[str, Any]]:
    """One entry per provider with a reading. `data` holds its readings and logged steps."""
    costs = snapshot["job_costs"]
    medians = {(r["provider"], r["name"]): r for r in costs["by_model"] if r["jobs"] >= MIN_JOBS}
    since = dt.datetime.fromtimestamp(now - RECENT_DAYS * 86400).strftime("%Y-%m-%d")
    recent = {(r["provider"], str(r["model"])) for r in costs["rows"] if str(r.get("date") or "") >= since}
    out = []
    for key, job_key, label in PROVIDERS:
        state = snapshot["now"]["readings"].get(key)
        if not state or state["used_pct"] is None:
            continue
        readings, steps = data[key]
        used, week_left, week_reset = state["used_pct"], state["week_left"], state["week_resets_at"]
        per_session, per_week = units_per_pct(readings), week_units(readings, steps)
        room, limit = max(0.0, stop_at - used), "session"
        session_of_week = None
        if per_week:
            if week_left is not None:
                week_left = max(0.0, week_left - _used(steps, state["week_at"], now) / per_week)
            if per_session:
                session_of_week = 100.0 * statistics.median(per_session) / per_week
        if week_left is not None:
            # Without a known ratio only an almost empty week can be judged.
            week_room = max(0.0, week_left - WEEK_KEEP)
            if session_of_week:
                week_room = 100.0 * week_room / session_of_week
            if week_room < room and (session_of_week or week_room == 0):
                room, limit = week_room, "week"
        pace = None
        if week_left is not None and week_reset and week_reset > now:
            time_left = 100.0 * min(1.0, (week_reset - now) / WEEK)
            pace = "tight" if week_left < 0.75 * time_left else "plenty" if week_left > 1.5 * time_left else "even"
        running = [_left(r, medians) for r in costs["rows"] if r["provider"] == job_key and not r["finished"]]
        busy = (sum(r[0] for r in running), sum(r[1] for r in running))
        # A short week whose cost per job is unknown gives no honest count.
        unknown = pace == "tight" and not session_of_week
        models = []
        for (provider, name), m in medians.items():
            if not unknown and provider == job_key and (provider, name) in recent and m["low"] > 0:
                few = math.floor(max(0.0, room - busy[1]) / m["high"])
                many = math.floor(max(0.0, room - busy[0]) / m["low"])
                models.append({"name": name, "few": few, "many": many, "low": m["low"], "high": m["high"], "jobs": m["jobs"]})
        resets = state["resets_at"]
        out.append({
            "provider": key,
            "label": label,
            "used_pct": round(used, 1),
            "resets_at": resets,
            "read_minutes": int(state["age_seconds"] // 60),
            "week_left": None if week_left is None else round(week_left, 1),
            "week_resets_at": week_reset,
            "week_pace": pace,
            "sessions_left": round(week_left / session_of_week, 1) if session_of_week and week_left is not None else None,
            "room_pct": round(room, 1),
            "limit": limit,
            "unknown": unknown,
            "busy": busy,
            "use_first": bool(
                resets and 0 < resets - now <= SOON and 100.0 - used >= UNUSED and room > 0
                and pace != "tight" and (week_left is None or week_left > WEEK_KEEP)
            ),
            "models": sorted(models, key=lambda m: m["high"]),
        })
    return out


def count_text(m: dict[str, Any]) -> str:
    if not m["many"]:
        return "no room for a usual job"
    if m["few"] == m["many"]:
        n = str(m["few"])
    else:
        n = f"{m['few']} to {m['many']}" if m["few"] else f"up to {m['many']}"
    return f"room for {n} more job{'' if m['many'] == 1 else 's'}"


PACE = {
    "tight": "going faster than the week allows",
    "plenty": "more than enough for the time left",
    "even": "about right for the time left",
}

UNKNOWN = "Small jobs only: the week is short, and what a job takes of it is not known yet."


def plan_lines(snapshot: dict[str, Any], stop_at: float = STOP_AT) -> list[str]:
    plan = snapshot["plan"]
    out = [f"What fits now (estimates; stops at {stop_at:.0f}% of a session)"]
    if not plan:
        out.append("  No usage reading yet. T3 Code's are picked up by themselves; or add one with: python -m usagenotes reading")
    for p in plan:
        reset = f" (resets {_clock(p['resets_at'])})" if p["resets_at"] else ""
        line = f"{p['label']}: {p['used_pct']:.0f}% of this session used{reset}"
        if p["week_left"] is not None:
            line += f"; week {p['week_left']:.0f}% left"
            if p["week_resets_at"]:
                line += f" (resets {_clock(p['week_resets_at'])})"
        out.append(f"{line}; read {p['read_minutes']}m ago")
        if p["week_pace"]:
            sessions = f", about {p['sessions_left']:.1f} full sessions" if p["sessions_left"] is not None else ""
            out.append(f"  Week: {PACE[p['week_pace']]}{sessions}.")
        if p["use_first"]:
            out.append(f"  Use this first: {100 - p['used_pct']:.0f}% of the session is unused and goes at {_clock(p['resets_at'])}.")
        if p["room_pct"] <= 0:
            out.append(f"  Start nothing here: the {p['limit']} limit is too close.")
            continue
        if p["unknown"]:
            out.append(f"  {UNKNOWN}")
        if p["busy"][1] >= 1:
            out.append(f"  Running jobs may still take {fmt_share(*p['busy'])}.")
        for m in p["models"]:
            out.append(f"  {m['name']}: {count_text(m)} ({fmt_share(m['low'], m['high'])} each, from {m['jobs']} jobs)")
        if p["limit"] == "week":
            out.append("  The week is the tighter limit here, not the session.")
    actions = snapshot["actions"]
    out += action_lines(actions, 5)
    tips = advice(actions)[:5]
    if tips:
        out.append("Do this to use less:")
        out += [f"  {t}" for t in tips]
    g_actions = snapshot.get("gemini_actions") or {}
    out += action_lines(g_actions, 5, "Gemini")
    g_tips = advice(g_actions, "Gemini")[:5]
    if g_tips:
        out.append("Do this to use less of Gemini:")
        out += [f"  {t}" for t in g_tips]
    asks = snapshot["reviews"]["ask"]
    if asks:
        out.append("Ask for this in the next brief:")
        out += [f"  {a['ask']}" for a in asks]
    return out
