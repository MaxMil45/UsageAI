"""What fits in the allowance that is left, and which provider to use first."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import statistics
import sys
from pathlib import Path
from typing import Any

from .actions import action_lines, advice
from .cache import atomic_write_json
from .insights import fmt_share
from .readings import SAME_HIT, _EXACT, _clock, _used, units_per_pct

STOP_AT = 90.0  # percent of a session: leave the rest for finishing and checking
WEEK_KEEP = 5.0  # percent of the week to leave untouched
WEEK = 7 * 86400
MIN_WEEK_CHANGE = 3.0  # a smaller change between two readings says little
MIN_JOBS = 3
RECENT_DAYS = 14
SOON = 90 * 60
UNUSED = 30.0
PROVIDERS = (("claude", "claude", "Claude"), ("codex", "codex", "ChatGPT/Codex"), ("gemini", "antigravity", "Gemini"))
NOTE_PROVIDERS = tuple(key for key, _, _ in PROVIDERS)
PROVIDER_LABELS = {key: label for key, _, label in PROVIDERS}
PROVIDER_NOTES_FILE = "provider_notes.json"
MAX_NOTE_LEN = 200
MIN_NOTE_STOP = 1.0
MAX_NOTE_STOP = 100.0
FAST_DROP_MIN_RISE = 15.0  # percentage points
FAST_DROP_MIN_RATE = 1.0  # percentage points per minute (3x even 5h pace)
FAST_DROP_MAX_AGE = 60 * 60  # latest reading must be within the last 60 minutes
FAST_DROP_MAX_SPAN = 60 * 60  # readings at most 60 minutes apart
FAST_DROP_MIN_SPAN = 60  # ignore sub-minute bursts
_REAL_SOURCES = (*_EXACT, "meter")


def _fmt_pct(value: float) -> str:
    rounded = round(float(value), 1)
    return f"{rounded:.0f}" if rounded == int(rounded) else f"{rounded:.1f}"


def _hhmm(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%H:%M")


def _clean_note(raw: str) -> tuple[str, bool]:
    """Flatten whitespace, drop control chars, and cap length. Quotes and HTML stay literal."""
    chars = [" " if ch in "\r\n\t" else ch for ch in raw if ch in "\r\n\t" or not (ord(ch) < 32 or 127 <= ord(ch) <= 159)]
    text = " ".join("".join(chars).split())
    if len(text) > MAX_NOTE_LEN:
        return text[: MAX_NOTE_LEN - 3].rstrip() + "...", True
    return text, False


def _valid_stop_at(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    if not math.isfinite(val) or not MIN_NOTE_STOP <= val <= MAX_NOTE_STOP:
        return None
    return round(val, 1)


def _read_notes_raw(data_dir: Path) -> tuple[dict[str, Any], bool]:
    """Return (raw_dict, damaged). A missing file is not damaged."""
    path = data_dir / PROVIDER_NOTES_FILE
    if not path.exists():
        return {}, False
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, True
    if not isinstance(raw, dict):
        return {}, True
    return raw, False


def load_provider_notes(data_dir: Path) -> dict[str, dict[str, Any]]:
    """Load saved per-provider notes and optional stop limits; ignore missing or damaged data."""
    raw, _ = _read_notes_raw(data_dir)
    out: dict[str, dict[str, Any]] = {}
    for key in NOTE_PROVIDERS:
        entry = raw.get(key)
        if not isinstance(entry, dict):
            continue
        note_raw = entry.get("note")
        note = _clean_note(note_raw)[0] if isinstance(note_raw, str) else ""
        stop = _valid_stop_at(entry.get("stop_at"))
        if note or stop is not None:
            out[key] = {"note": note, "stop_at": stop}
    return out


def save_provider_note(
    data_dir: Path,
    provider: str,
    text: str | None = None,
    stop_at: float | None = None,
) -> tuple[dict[str, Any], bool]:
    """Save a note and/or stop limit for one provider, keeping omitted fields."""
    if provider not in NOTE_PROVIDERS:
        raise ValueError(f"unknown provider {provider!r}; use {', '.join(NOTE_PROVIDERS)}")
    _, damaged = _read_notes_raw(data_dir)
    if damaged:
        raise ValueError(f"data/{PROVIDER_NOTES_FILE} cannot be read. Fix or delete it first, so that nothing is lost.")
    notes = load_provider_notes(data_dir)
    current = dict(notes.get(provider) or {"note": "", "stop_at": None})
    truncated = False
    if text is not None:
        cleaned, truncated = _clean_note(text)
        if not cleaned:
            raise ValueError("note text cannot be empty; use --clear to remove a note")
        current["note"] = cleaned
    if stop_at is not None:
        checked = _valid_stop_at(stop_at)
        if checked is None:
            raise ValueError(f"--stop-at must be a number from {MIN_NOTE_STOP:.0f} to {MAX_NOTE_STOP:.0f}")
        current["stop_at"] = checked
    if not current["note"] and current["stop_at"] is None:
        raise ValueError("give note text or --stop-at")
    notes[provider] = current
    data_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(data_dir / PROVIDER_NOTES_FILE, notes)
    return current, truncated


def clear_provider_note(data_dir: Path, provider: str) -> bool:
    """Remove the saved note and stop limit for one provider. Returns True if one existed."""
    if provider not in NOTE_PROVIDERS:
        raise ValueError(f"unknown provider {provider!r}; use {', '.join(NOTE_PROVIDERS)}")
    _, damaged = _read_notes_raw(data_dir)
    if damaged:
        raise ValueError(f"data/{PROVIDER_NOTES_FILE} cannot be read. Fix or delete it first, so that nothing is lost.")
    notes = load_provider_notes(data_dir)
    if provider not in notes:
        return False
    del notes[provider]
    atomic_write_json(data_dir / PROVIDER_NOTES_FILE, notes)
    return True


def note_lines(notes: dict[str, dict[str, Any]], provider: str | None = None) -> list[str]:
    """Plain-text lines listing saved provider notes."""
    if provider is not None:
        entry = notes.get(provider)
        if not entry:
            return [f"No note saved for {PROVIDER_LABELS[provider]} ({provider})."]
        keys = (provider,)
    else:
        keys = tuple(k for k in NOTE_PROVIDERS if k in notes)
        if not keys:
            return ['No provider notes saved. Add one with: python -m usagenotes note codex "short note" --stop-at 60']
    out = []
    for key in keys:
        entry = notes[key]
        parts = []
        if entry.get("note"):
            parts.append(entry["note"])
        if entry.get("stop_at") is not None:
            limit_txt = f"stops at {_fmt_pct(entry['stop_at'])}%"
            parts.append(f"({limit_txt})" if entry.get("note") else limit_txt)
        out.append(f"{PROVIDER_LABELS[key]} ({key}): {' '.join(parts)}")
    return out


def _parse_stop_at(raw: str) -> float:
    try:
        val = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number from 1 to 100")
    checked = _valid_stop_at(val)
    if checked is None:
        raise argparse.ArgumentTypeError("must be a number from 1 to 100")
    return checked


def _safe_print(text: str) -> None:
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    sys.stdout.write(text.encode(encoding, errors="replace").decode(encoding) + "\n")


def note_main(argv: list[str], data_dir: Path) -> int:
    """Entry point for `python -m usagenotes note`."""
    np = argparse.ArgumentParser(
        prog="python -m usagenotes note",
        description="Save a short note and optional lower stop limit per provider.",
    )
    np.add_argument("provider", nargs="?", choices=list(NOTE_PROVIDERS),
                    help="claude, codex (ChatGPT/Codex), or gemini")
    np.add_argument("text", nargs="?", default=None, help="Short note shown under this provider in plan")
    np.add_argument("--stop-at", type=_parse_stop_at, default=None, metavar="PERCENT",
                    help="Stop planning this provider at PERCENT of a session (1 to 100)")
    np.add_argument("--clear", action="store_true", help="Remove the saved note and limit for this provider")
    np.add_argument("--data-dir", type=Path, default=data_dir)
    args = np.parse_args(argv)
    if args.provider is None:
        if args.clear or args.text is not None or args.stop_at is not None:
            np.error(f"say which provider: {', '.join(NOTE_PROVIDERS)}")
        _safe_print("\n".join(note_lines(load_provider_notes(args.data_dir))))
        return 0
    if args.clear:
        if args.text is not None or args.stop_at is not None:
            np.error("do not combine --clear with note text or --stop-at")
        try:
            removed = clear_provider_note(args.data_dir, args.provider)
        except ValueError as e:
            np.error(str(e))
        label = f"{PROVIDER_LABELS[args.provider]} ({args.provider})"
        _safe_print(f"Cleared note for {label}." if removed else f"No note saved for {label}.")
        return 0
    if args.text is None and args.stop_at is None:
        _safe_print("\n".join(note_lines(load_provider_notes(args.data_dir), args.provider)))
        return 0
    try:
        entry, truncated = save_provider_note(args.data_dir, args.provider, args.text, args.stop_at)
    except ValueError as e:
        np.error(str(e))
    suffix = f" (shortened to {MAX_NOTE_LEN} characters)" if truncated else ""
    parts = []
    if entry.get("note"):
        parts.append(entry["note"])
    if entry.get("stop_at") is not None:
        parts.append(f"stops at {_fmt_pct(entry['stop_at'])}%")
    _safe_print(f"Saved note for {PROVIDER_LABELS[args.provider]} ({args.provider}): {'; '.join(parts)}.{suffix}")
    return 0


def find_fast_drop(readings: list[dict[str, Any]], now: float) -> dict[str, Any] | None:
    """Report the steepest recent measured rise in the active session, or None (never predicts)."""
    real: list[dict[str, Any]] = []
    seen: set[tuple[float, float, float]] = set()
    for r in readings:
        if not isinstance(r, dict) or r.get("source") not in _REAL_SOURCES:
            continue
        at, left, reset = r.get("at"), r.get("session_left"), r.get("session_resets_at")
        if isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at) or at > now:
            continue
        if isinstance(left, bool) or not isinstance(left, (int, float)) or not math.isfinite(left) or not 0 <= left <= 100:
            continue
        if isinstance(reset, bool) or not isinstance(reset, (int, float)) or not math.isfinite(reset):
            continue
        key = (float(at), float(left), float(reset))
        if key in seen:
            continue
        seen.add(key)
        real.append({"at": key[0], "used": 100.0 - key[1], "reset": key[2]})
    if len(real) < 2:
        return None
    real.sort(key=lambda x: x["at"])
    latest = real[-1]
    if now - latest["at"] > FAST_DROP_MAX_AGE or latest["reset"] <= now:
        return None
    best: tuple[float, float, float, dict[str, Any]] | None = None
    for earlier in real[:-1]:
        span = latest["at"] - earlier["at"]
        if span < FAST_DROP_MIN_SPAN or span > FAST_DROP_MAX_SPAN:
            continue
        if abs(earlier["reset"] - latest["reset"]) >= SAME_HIT or min(earlier["reset"], latest["reset"]) <= latest["at"]:
            continue
        rise = round(latest["used"] - earlier["used"], 6)
        if rise < FAST_DROP_MIN_RISE:
            continue
        rate = rise / (span / 60.0)
        if rate + 1e-9 < FAST_DROP_MIN_RATE:
            continue
        score = (rate, rise, -span)
        if best is None or score > best[:3]:
            best = (*score, earlier)
    if best is None:
        return None
    earlier = best[3]
    return {
        "from_pct": round(earlier["used"], 1),
        "to_pct": round(latest["used"], 1),
        "rise_pct": round(latest["used"] - earlier["used"], 1),
        "minutes": max(1, round((latest["at"] - earlier["at"]) / 60.0)),
        "from_at": earlier["at"],
        "to_at": latest["at"],
    }


def fast_drop_text(drop: dict[str, Any]) -> str:
    mins = int(drop["minutes"])
    unit = "minute" if mins == 1 else "minutes"
    return (
        f"Went from {_fmt_pct(drop['from_pct'])}% to {_fmt_pct(drop['to_pct'])}% "
        f"in {mins} {unit} ({_hhmm(drop['from_at'])} to {_hhmm(drop['to_at'])})."
    )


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


def _quantile(vals: list[float], p: float) -> float:
    s = sorted(vals)
    idx = (len(s) - 1) * p
    lo = int(idx)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (idx - lo)


def _model_spread(m: dict[str, Any], shares: list[float]) -> tuple[float, float, float | None, bool]:
    """Return (low, high, median, has_job_spread) for one model in plan.

    Uses p10..p90 of finished non-Orchestration result jobs when available so
    the range shows how much jobs really differ. Falls back to the median-job
    calibration range when older snapshot data lacks individual job shares.
    """
    pos = [s for s in shares if s > 0]
    if len(pos) >= MIN_JOBS:
        p10 = _quantile(pos, 0.1)
        med = _quantile(pos, 0.5)
        p90 = _quantile(pos, 0.9)
        if p10 > 0 and p90 >= p10:
            return p10, p90, med, True
    return float(m["low"]), float(m["high"]), None, False


def model_range_text(m: dict[str, Any]) -> str:
    """Honest plain-English description of the range backing `count_text(m)`."""
    if m.get("has_job_spread") and m.get("median") is not None:
        return (
            f"usual {_fmt_pct(float(m['median']))}%, "
            f"most jobs {fmt_share(m['low'], m['high'])}, from {m['jobs']} merged/useful jobs"
        )
    return f"usual job {fmt_share(m['low'], m['high'])}, calibration range only, from {m['jobs']} merged/useful jobs"


def build_plan(
    snapshot: dict[str, Any],
    data: dict[str, tuple[list[dict[str, Any]], list[tuple[float, float]]]],
    now: float,
    stop_at: float = STOP_AT,
    *,
    provider_notes: dict[str, dict[str, Any]] | None = None,
    history: dict[str, list[dict[str, Any]]] | None = None,
    cap_stop: bool = False,
) -> list[dict[str, Any]]:
    """One entry per provider with a reading. `data` holds its readings and logged steps."""
    costs = snapshot["job_costs"]
    medians = {(r["provider"], r["name"]): r for r in costs["by_model"] if r["jobs"] >= MIN_JOBS}
    since = dt.datetime.fromtimestamp(now - RECENT_DAYS * 86400).strftime("%Y-%m-%d")
    recent = {(r["provider"], str(r["model"])) for r in costs["rows"] if str(r.get("date") or "") >= since}
    raw_jobs = snapshot.get("jobs") or []
    result_ids = {str(r.get("job_id") or "") for r in costs["rows"] if r.get("has_result") and r.get("job_id")}
    job_shares_fallback: dict[tuple[str, str], list[float]] = {}
    for r in costs["rows"]:
        if (
            r.get("finished")
            and r.get("has_result")
            and r.get("project") != "Orchestration"
            and r.get("share")
        ):
            mid = 0.5 * (float(r["share"][0]) + float(r["share"][1]))
            job_shares_fallback.setdefault((str(r["provider"]), str(r.get("model"))), []).append(mid)
    from .forecast import READING_SCALE, job_weighted_units
    out = []
    for key, job_key, label in PROVIDERS:
        state = snapshot["now"]["readings"].get(key)
        if not state or state["used_pct"] is None:
            continue
        readings, steps = data[key]
        all_readings = history[key] if history is not None and key in history else readings
        saved = (provider_notes or {}).get(key) or {}
        note_text = saved.get("note") or ""
        saved_stop = _valid_stop_at(saved.get("stop_at"))
        if saved_stop is not None:
            eff_stop = min(stop_at, saved_stop) if cap_stop else saved_stop
        else:
            eff_stop = stop_at
        used, week_left, week_reset = state["used_pct"], state["week_left"], state["week_resets_at"]
        per_session, per_week = units_per_pct(readings), week_units(readings, steps)
        med_ratio = statistics.median(per_session) if per_session else None
        prov_job_shares: dict[tuple[str, str], list[float]] = {}
        if raw_jobs and med_ratio and med_ratio > 0:
            scale = READING_SCALE.get(job_key, 1.0)
            for j in raw_jobs:
                if (
                    str(j.get("provider") or "") != job_key
                    or not j.get("finished")
                    or j.get("project") == "Orchestration"
                    or (result_ids and str(j.get("job_id") or "") not in result_ids)
                ):
                    continue
                if not result_ids:
                    mark = j.get("mark") or {}
                    merged = (j.get("pr_states") or {}).get("merged") or 0
                    if not (merged > 0 or (isinstance(mark, dict) and mark.get("verdict") == "useful")):
                        continue
                u = job_weighted_units(j)
                if u is not None:
                    prov_job_shares.setdefault((job_key, str(j.get("model"))), []).append((u * scale) / med_ratio)
        room, limit = max(0.0, eff_stop - used), "session"
        week_read_left = week_left
        week_since_pct = None
        session_of_week = None
        if per_week:
            if week_left is not None:
                week_since_pct = _used(steps, state["week_at"], now) / per_week
                week_left = max(0.0, week_left - week_since_pct)
            if med_ratio:
                session_of_week = 100.0 * med_ratio / per_week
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
        if raw_jobs and med_ratio and med_ratio > 0:
            scale = READING_SCALE.get(job_key, 1.0)
            busy_low = 0.0
            busy_high = 0.0
            for j in raw_jobs:
                if str(j.get("provider") or "") != job_key or j.get("finished") or j.get("project") == "Orchestration":
                    continue
                vals = prov_job_shares.get((job_key, str(j.get("model"))), [])
                if len(vals) < MIN_JOBS:
                    continue
                p10_pct = _quantile(vals, 0.1)
                med_pct = _quantile(vals, 0.5)
                u_done = job_weighted_units(j) or 0.0
                done_pct = (u_done * scale) / med_ratio
                busy_low += max(0.0, p10_pct - done_pct)
                busy_high += max(0.0, med_pct - done_pct)
            busy = (busy_low, busy_high)
        else:
            running = [_left(r, medians) for r in costs["rows"] if r["provider"] == job_key and not r["finished"]]
            busy = (sum(r[0] for r in running), sum(r[1] for r in running))
        # A short week whose cost per job is unknown gives no honest count.
        unknown = pace == "tight" and not session_of_week
        models = []
        for (provider, name), m in medians.items():
            if not unknown and provider == job_key and (provider, name) in recent and m["low"] > 0:
                shares_list = prov_job_shares.get((provider, name)) or job_shares_fallback.get((provider, name), [])
                rng_low, rng_high, med_share, has_spread = _model_spread(m, shares_list)
                few = math.floor(max(0.0, room - busy[1]) / rng_high)
                many = math.floor(max(0.0, room - busy[0]) / rng_low)
                usual = (
                    math.floor(max(0.0, room - busy[1]) / med_share)
                    if (has_spread and med_share is not None and med_share > 0)
                    else None
                )
                models.append({
                    "name": name,
                    "few": few,
                    "many": many,
                    "usual": usual,
                    "low": rng_low,
                    "high": rng_high,
                    "median": med_share,
                    "has_job_spread": has_spread,
                    "jobs": m["jobs"],
                })
        resets = state["resets_at"]
        out.append({
            "provider": key,
            "label": label,
            "used_pct": round(used, 1),
            "resets_at": resets,
            "read_minutes": int(state["age_seconds"] // 60),
            "week_left": None if week_left is None else round(week_left, 1),
            "week_read_left": None if week_read_left is None else round(week_read_left, 1),
            "week_since_pct": None if week_since_pct is None else round(week_since_pct, 1),
            "week_read_minutes": None if state.get("week_at") is None else int(max(0.0, now - state["week_at"]) // 60),
            "week_resets_at": week_reset,
            "week_pace": pace,
            "sessions_left": round(week_left / session_of_week, 1) if session_of_week and week_left is not None else None,
            "room_pct": round(room, 1),
            "limit": limit,
            "stop_at": round(eff_stop, 1),
            "saved_stop": saved_stop is not None,
            "note": note_text,
            "fast_drop": find_fast_drop(all_readings, now),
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
        return f"room for {m['few']} more job{'' if m['few'] == 1 else 's'}"
    usual = m.get("usual")
    if usual is not None:
        if usual == 0:
            return f"no room for a usual job (only small ones, up to {m['many']})"
        return f"room for about {usual} usual job{'' if usual == 1 else 's'} (range {m['few']} to {m['many']})"
    n = f"{m['few']} to {m['many']}" if m["few"] else f"up to {m['many']}"
    return f"room for {n} more job{'' if m['many'] == 1 else 's'}"


PACE = {
    "tight": "going faster than the week allows",
    "plenty": "more than enough for the time left",
    "even": "about right for the time left",
}

UNKNOWN = "Small jobs only: the week is short, and what a job takes of it is not known yet."


def _plan_header(plan: list[dict[str, Any]], stop_at: float) -> str:
    base = round(float(stop_at), 1)
    stops = {round(float(p.get("stop_at", base)), 1) for p in plan}
    if not stops or stops == {base}:
        return f"What fits now (estimates; stops at {_fmt_pct(base)}% of a session)"
    if len(stops) == 1:
        only = next(iter(stops))
        return f"What fits now (estimates; stops at {_fmt_pct(only)}% of a session)"
    if base in stops:
        return f"What fits now (estimates; stops at {_fmt_pct(base)}% of a session unless noted below)"
    return "What fits now (estimates; stop limit noted under each provider)"


def plan_lines(snapshot: dict[str, Any], stop_at: float = STOP_AT) -> list[str]:
    plan = snapshot["plan"]
    out = [_plan_header(plan, stop_at)]
    if not plan:
        out.append("  No usage reading yet. T3 Code's are picked up by themselves; or add one with: python -m usagenotes reading")
    for p in plan:
        reset = f" (resets {_clock(p['resets_at'])})" if p["resets_at"] else ""
        line = f"{p['label']}: {p['used_pct']:.0f}% of this session used{reset}"
        if p["week_left"] is not None:
            since_w = p.get("week_since_pct")
            read_w = p.get("week_read_left")
            if since_w is not None and since_w >= 0.5 and read_w is not None:
                line += (
                    f"; week ~{p['week_left']:.0f}% left "
                    f"({100 - read_w:.0f}% used at reading, ~{since_w:.0f} pts est. used since)"
                )
            else:
                line += f"; week {p['week_left']:.0f}% left"
            if p["week_resets_at"]:
                line += f" (resets {_clock(p['week_resets_at'])})"
        out.append(f"{line}; read {p['read_minutes']}m ago")
        if p.get("note"):
            out.append(f"  Note: {p['note']}")
        p_stop = p.get("stop_at")
        if p_stop is not None and (p.get("saved_stop") or round(float(p_stop), 1) != round(float(stop_at), 1)):
            out.append(f"  Stops at {_fmt_pct(float(p_stop))}% of this session.")
        if p.get("fast_drop"):
            out.append(f"  Fast drop: {fast_drop_text(p['fast_drop'])}")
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
            out.append(f"  {m['name']}: {count_text(m)} ({model_range_text(m)})")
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
