"""Real allowance readings (saved by T3 Code, entered by hand or a logged refusal) and what was used since.

A limit hit is a reading with 0% of the session left. Provider logs are read only;
readings are stored in `data/readings.jsonl`.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import re
import statistics
from pathlib import Path
from typing import Any, Iterable

from .cache import (
    atomic_write_json,
    atomic_write_text,
    get_cached_entry,
    load_cache,
    prune_cache,
    put_cached_entry,
    save_cache,
)

HITS_CACHE_RULES = 1
CLAUDE_UNIT_RULES = 2  # raise it when Claude price weights change, so saved units are counted again
MAX_UNIT_DROP = 2.0 / 1.25  # rule 2 counts a 5-minute cache write 1.25x, before it was 2x

HOUR = 3600
WINDOW = 5 * HOUR  # assumed session length
MIN_LIMIT_WAIT = 10 * 60  # shorter waits are brief capacity throttles, not an allowance limit
SAME_HIT = 10 * 60  # retries of one refusal state nearly the same reset time
LOG_LOOKBACK = 35 * 24 * HOUR
MIN_CALIBRATION_PCT = 5.0  # a smaller share used gives too rough a ratio
AGREE = 3.0  # how far a logged refusal may differ from hand-entered readings

_UNITS = {"d": 24 * HOUR, "h": HOUR, "m": 60, "s": 1}
_PART = r"\d+(?:\.\d+)?\s*(?:days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)(?![a-z])"
_DURATION = rf"(?:{_PART}(?:\s*,?\s*(?:and\s+)?)?)+"
_LIMIT_WORDS = re.compile(
    r"usage limit reached|(?:hit|reached) your (?:usage |session |5-hour )?limit"
    r"|resource_exhausted|exhausted your (?:capacity|quota)",
    re.IGNORECASE,
)
_RESET_IN = re.compile(rf"(?:resets?(?: after| in)|try again in)\s+({_DURATION})", re.IGNORECASE)
_RESET_EPOCH = re.compile(r"usage limit reached\|(\d{10})", re.IGNORECASE)

# Provider -> (T3 Code cache file, its session window, its week window)
_T3_CACHES = {
    "claude": ("claudeAgent.json", "five_hour", "seven_day"),
    "codex": ("codex.json", "primary", "secondary"),
    "gemini": ("antigravity.json", "gemini-5h", "gemini-weekly"),
}
_AUTO = ("t3", "statusline")  # automatic sources that keep one reading per session for calibration
_EXACT = ("manual", *_AUTO)  # sources that state a real percentage

Steps = list[tuple[float, float]]  # (time, weighted token units)


def parse_duration(text: str) -> int | None:
    """Parse `60m`, `1h2m3s` or `2 hours 5 minutes` into seconds."""
    s = (text or "").strip().lower().rstrip(" ,")
    if not re.fullmatch(_DURATION, s):
        return None
    parts = re.findall(r"(\d+(?:\.\d+)?)\s*([dhms])[a-z]*", s)
    return int(sum(float(n) * _UNITS[u] for n, u in parts))


def parse_limit_message(text: str, at: float) -> tuple[bool, int | None]:
    """Return (is_limit_refusal, stated_reset_time) for a provider error message."""
    if not _LIMIT_WORDS.search(text or ""):
        return False, None
    epoch = _RESET_EPOCH.search(text)
    if epoch:
        return True, int(epoch.group(1))
    wait = _RESET_IN.search(text)
    seconds = parse_duration(wait.group(1)) if wait else None
    if seconds is None:
        return True, None
    if seconds < MIN_LIMIT_WAIT:
        return False, None
    return True, int(at + seconds)


def _scan_antigravity_hit_file(path: Path) -> list[list[Any]]:
    found: list[list[Any]] = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if "RESOURCE_EXHAUSTED" not in line:
                continue
            try:
                obj = json.loads(line)
                if obj.get("status") != "ERROR":
                    continue
                stamp = str(obj["created_at"]).replace("Z", "+00:00")
                at = dt.datetime.fromisoformat(stamp).timestamp()
            except (ValueError, KeyError, AttributeError):
                continue
            is_limit, resets_at = parse_limit_message(str(obj.get("error") or ""), at)
            if is_limit and resets_at:
                found.append([at, resets_at])
    return found


def scan_antigravity_hits(gemini_dir: Path, now: float, *, data_dir: Path | None = None) -> list[tuple[float, int]]:
    """Return (hit_time, reset_time) from Antigravity error entries (read-only).

    Only entries the tool itself marked as errors count, not chat text quoting one.
    When `data_dir` is provided, unchanged files are read from `data/gemini_hits_cache.json`.
    """
    found: list[tuple[float, int]] = []
    brain = gemini_dir / "brain"
    if not brain.exists():
        return found
    cache: dict[str, Any] | None = None
    cache_path: Path | None = None
    dirty = False
    live: set[str] = set()
    if data_dir is not None:
        cache_path = data_dir / "gemini_hits_cache.json"
        cache = load_cache(cache_path)
        if cache.get("rules") != HITS_CACHE_RULES:
            cache = {"files": {}, "rules": HITS_CACHE_RULES}
            dirty = True
    cutoff = now - LOG_LOOKBACK
    for path in brain.rglob("*.jsonl"):
        try:
            if path.stat().st_mtime < cutoff:
                continue
            if cache is not None:
                cached, sig = get_cached_entry(cache, path)
                if sig is None:
                    continue
                live.add(sig[0])
                if isinstance(cached, list):
                    for pair in cached:
                        if isinstance(pair, list) and len(pair) == 2:
                            found.append((float(pair[0]), int(pair[1])))
                    continue
                hits = _scan_antigravity_hit_file(path)
                put_cached_entry(cache, sig, hits)  # type: ignore[arg-type]
                dirty = True
            else:
                hits = _scan_antigravity_hit_file(path)
            for pair in hits:
                found.append((float(pair[0]), int(pair[1])))
        except OSError:
            continue
    if cache is not None and cache_path is not None:
        before_len = len(cache["files"])
        prune_cache(cache, live)
        if dirty or len(cache["files"]) != before_len or not cache_path.exists():
            save_cache(cache_path, cache)
    return sorted(found)


def gemini_steps(gemini_data: dict[str, Any]) -> Steps:
    """Gemini models only; cache reads count a tenth."""
    return [
        (s[0], s[3] + s[5] + s[6] + 0.1 * s[4])
        for s in gemini_data.get("steps") or []
        if "gemini" in str(s[2]).lower()
    ]


def claude_steps(claude_data: dict[str, Any]) -> Steps:
    return [(m["ts"], m["units"]) for m in claude_data.get("msgs") or []]


def codex_weight(inp: float, cache_read: float, cache_create: float, output: float) -> float:
    return inp + 0.1 * cache_read + 1.5 * cache_create + 4.0 * output


def codex_steps(codex_data: dict[str, Any]) -> Steps:
    return [
        (r["ts"], codex_weight(r["input"], r["cache_read"], r["cache_create"], r["output"]))
        for r in codex_data.get("records") or []
    ]


def units_per_pct(readings: list[dict[str, Any]]) -> list[float]:
    """Units that made up one percent of a session, from the last 10 usable readings."""
    usable = [
        r for r in sorted(readings, key=lambda r: r["at"])
        if r.get("units")
        and r.get("session_left") is not None
        and 100.0 - r["session_left"] >= MIN_CALIBRATION_PCT
    ]
    ratio = lambda r: float(r["units"]) / (100.0 - r["session_left"])
    stated = [ratio(r) for r in usable if r.get("source") in _EXACT]
    if stated:
        # A logged refusal can be a brief throttle with little use behind it: drop the far-off ones.
        middle = statistics.median(stated)
        usable = [
            r for r in usable
            if r.get("source") in _EXACT or middle / AGREE <= ratio(r) <= middle * AGREE
        ]
    return [ratio(r) for r in usable][-10:]


def _used(steps: Steps, after: float, upto: float) -> float:
    return sum(u for t, u in steps if after < t <= upto)


def _is_valid_reading(obj: Any) -> bool:
    return (
        isinstance(obj, dict)
        and bool(obj.get("provider"))
        and isinstance(obj.get("at"), (int, float))
        and not isinstance(obj.get("at"), bool)
        and math.isfinite(obj["at"])
    )


def _read_readings_raw(path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """Return (valid_readings, preserved_raw_lines).

    Non-empty lines that cannot be parsed or do not match the expected reading
    shape are preserved verbatim so rewrites never silently discard them.
    """
    if not path.exists():
        return [], []
    out: list[dict[str, Any]] = []
    preserved: list[str] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            preserved.append(line)
            continue
        if _is_valid_reading(obj):
            out.append(obj)
        else:
            preserved.append(line)
    return out, preserved


def load_readings(data_dir: Path) -> list[dict[str, Any]]:
    readings, _ = _read_readings_raw(data_dir / "readings.jsonl")
    return readings


def _stamp(raw: Any) -> float | None:
    try:
        return dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def read_t3_reading(t3_dir: Path, provider: str, now: float) -> dict[str, Any] | None:
    """The percentages T3 Code last saved for a provider, or None (read-only).

    Only the figures, reset times and check time are taken from the file.
    """
    name, session_id, week_id = _T3_CACHES[provider]
    try:
        limits = json.loads((t3_dir.parent / "caches" / name).read_text(encoding="utf-8"))["usageLimits"]
        at = _stamp(limits["checkedAt"])
        windows = {w["id"]: w for w in limits["windows"]}
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if at is None or at > now + 60:
        return None
    reading: dict[str, Any] = {"provider": provider, "at": min(at, now), "source": "t3"}
    for key, window_id in (("session", session_id), ("week", week_id)):
        window = windows.get(window_id) or {}
        used = window.get("usedPercent")
        if isinstance(used, bool) or not isinstance(used, (int, float)) or not 0 <= used <= 1000:
            continue
        reset = _stamp(window.get("resetsAt"))
        if reset is not None and reset <= at:
            continue  # the figure belongs to a window that had already ended
        reading[f"{key}_left"] = round(max(0.0, 100.0 - used), 1)
        if reset is not None:
            reading[f"{key}_resets_at"] = int(reset)
    return reading if "session_left" in reading or "week_left" in reading else None


def _replaced_by(old: dict[str, Any], new: dict[str, Any]) -> bool:
    """Keep one automatic reading per session, so frequent runs do not crowd out older sessions."""
    if old.get("source") not in _AUTO or old["provider"] != new["provider"] or old["at"] > new["at"]:
        return False
    if old["at"] == new["at"] or old.get("session_left") == 100:
        return True
    a, b = old.get("session_resets_at"), new.get("session_resets_at")
    return a is not None and b is not None and abs(a - b) < SAME_HIT


def limit_hit(provider: str, at: float, resets_at: float | None, source: str) -> dict[str, Any]:
    return {"provider": provider, "at": at, "source": source, "session_left": 0.0, "session_resets_at": resets_at}


def save_display(data_dir: Path, states: dict, now: float) -> None:
    """Freeze the displayed session figure and its baseline before the next check."""
    shown = {}
    for provider, state in states.items():
        if not state or state["since_pct"] is None or state["session_left"] is None:
            continue
        reset = state["session_resets_at"]
        if reset and reset > now:
            shown[provider] = {
                "shown_at": now, "used": round(min(100, state["used_pct"])),
                "at": state["at"], "session_left": state["session_left"],
                "session_resets_at": reset, "provider": provider,
            }
    atomic_write_json(data_dir / "display.json", shown)


def _last_display(data_dir: Path, provider: str) -> dict | None:
    try:
        saved = json.loads((data_dir / "display.json").read_text(encoding="utf-8")).get(provider)
        if isinstance(saved, dict) and isinstance(saved.get("shown_at"), (int, float)):
            return saved
        return None
    except (OSError, ValueError, AttributeError):
        return None


def _identity(r: dict) -> tuple:
    return (r.get("source"), r["at"], r.get("session_left"), r.get("session_resets_at"),
            r.get("week_left"), r.get("week_resets_at"))


def record_readings(
    data_dir: Path,
    provider: str,
    new: Iterable[dict[str, Any]],
    steps: Steps,
    *,
    existing_readings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Archive distinct checks, returning the original calibration sample only."""
    readings_path = data_dir / "readings.jsonl"
    preserved: list[str] | None = None
    if existing_readings is not None:
        readings = existing_readings
    else:
        readings, preserved = _read_readings_raw(readings_path)
    shown = _last_display(data_dir, provider)
    seen = {_identity(r) for r in readings if r["provider"] == provider}
    changed = False
    for item in new:
        if item["source"] in (*_EXACT, "meter"):
            identity = _identity(item)
            if identity in seen:
                continue
            seen.add(identity)
            before = shown if shown and shown["shown_at"] < item["at"] else None
            readings.append(dict(item, shown=before))
            changed = True
            continue
        key = item.get("session_resets_at") or item["at"]
        if any(
            r["provider"] == provider and r.get("source") != "meter"
            and r.get("session_left") == 0
            and abs((r.get("session_resets_at") or r["at"]) - key) < SAME_HIT
            for r in readings
        ):
            continue
        readings.append(dict(item))
        changed = True
    readings.sort(key=lambda r: r["at"])
    # Keep historical checks out of calibration. The live Codex meter is added by analyze_now.
    active = []
    for r in readings:
        if r["provider"] != provider or r.get("source") == "meter":
            continue
        if r.get("source") in _AUTO:
            active = [old for old in active if not _replaced_by(old, r)]
        active.append(r)
    previous_reset: float | None = None
    for r in active:
        if r.get("session_left") is None:
            continue
        reset = r.get("session_resets_at")
        since = (reset or r["at"]) - WINDOW
        if previous_reset is not None and since < previous_reset <= r["at"]:
            since = previous_reset
        used = _used(steps, since, r["at"])
        saved = float(r.get("units") or 0.0)
        # Logs can lag or age out, so never replace a fuller count with a smaller one. The exception is
        # a count saved with older weights, when the drop is no larger than the new weights explain.
        old_rules = provider == "claude" and r.get("unit_rules") != CLAUDE_UNIT_RULES
        if used > saved or (old_rules and 0 < used and saved <= used * MAX_UNIT_DROP + 0.1):
            r["units"] = round(used, 1)
            if provider == "claude":
                r["unit_rules"] = CLAUDE_UNIT_RULES
            changed = True
        previous_reset = reset or previous_reset
    if readings and (changed or not readings_path.exists()):
        if preserved is None:
            _, preserved = _read_readings_raw(readings_path)
        content = "".join(json.dumps(r) + "\n" for r in readings)
        if preserved:
            content += "".join(line + "\n" for line in preserved)
        atomic_write_text(readings_path, content)
    return active


def sync_t3(
    data_dir: Path,
    t3_dir: Path,
    provider: str,
    steps: Steps,
    now: float,
    *,
    existing_readings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Store what T3 Code last saw, if anything. Returns this provider's readings."""
    found = read_t3_reading(t3_dir, provider, now)
    return record_readings(data_dir, provider, [found] if found else [], steps, existing_readings=existing_readings)


def sync_gemini(
    data_dir: Path,
    gemini_dir: Path,
    gemini_data: dict[str, Any],
    now: float,
    *,
    existing_readings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    new = [limit_hit("gemini", at, reset, "log") for at, reset in scan_antigravity_hits(gemini_dir, now, data_dir=data_dir)]
    return record_readings(data_dir, "gemini", new, gemini_steps(gemini_data), existing_readings=existing_readings)


def sync_claude(
    data_dir: Path,
    claude_data: dict[str, Any],
    *,
    existing_readings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Store logged Claude hits. The hit time is the last call logged before the reset."""
    steps = claude_steps(claude_data)
    new = []
    for reset in claude_data.get("hits") or []:
        before = [t for t, _ in steps if reset - WINDOW <= t < reset]
        if before:
            new.append(limit_hit("claude", max(before), int(reset), "log"))
    return record_readings(data_dir, "claude", new, steps, existing_readings=existing_readings)


def current_state(readings: list[dict[str, Any]], steps: Steps, now: float) -> dict[str, Any] | None:
    """The newest real reading, plus an estimate of what was used since it.

    `used_pct` estimates the running session and is None when nothing supports one.
    """
    session = [r for r in readings if r.get("session_left") is not None and r["at"] <= now]
    week = [r for r in readings if r.get("week_left") is not None and r["at"] <= now]
    if not session and not week:
        return None
    newest = max(session or week, key=lambda r: r["at"])
    ratios = units_per_pct(session)
    per_pct = statistics.median(ratios) if ratios else None
    out: dict[str, Any] = {
        "at": newest["at"],
        "age_seconds": now - newest["at"],
        "session_left": newest.get("session_left"),
        "session_resets_at": newest.get("session_resets_at"),
        "week_left": None,
        "week_resets_at": None,
        "week_at": None,
        "since_pct": None,
        "used_pct": None,
        "resets_at": None,
    }
    if week:
        last_week = max(week, key=lambda r: r["at"])
        if (last_week.get("week_resets_at") or now + 1) > now:
            out["week_left"] = last_week["week_left"]
            out["week_resets_at"] = last_week.get("week_resets_at")
            out["week_at"] = last_week["at"]
    if not session:
        return out
    end = newest.get("session_resets_at") or newest["at"] + WINDOW
    if end > now:  # still the session that was read
        out["resets_at"] = newest.get("session_resets_at")
        used_before = 100.0 - newest["session_left"]
        since = _used(steps, newest["at"], now)
        if per_pct:
            out["since_pct"] = round(since / per_pct, 1)
            out["used_pct"] = round(used_before + since / per_pct, 1)
        else:
            out["used_pct"] = used_before
        return out
    # That session ended: the next one starts with the first use after it.
    start = None
    for t, _ in sorted(steps):
        if end <= t <= now and (start is None or t >= start + WINDOW):
            start = t
    running = start is not None and start + WINDOW > now
    if running:
        out["resets_at"] = start + WINDOW
    if per_pct:
        since = _used(steps, start - 1, now) if running else 0.0
        out["since_pct"] = out["used_pct"] = round(since / per_pct, 1)
    elif not running:
        out["used_pct"] = 0.0
    return out


def ago(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    return f"{hours}h {minutes % 60}m" if hours < 48 else f"{hours // 24}d"


def _clock(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%a %H:%M")


def describe(state: dict[str, Any]) -> tuple[str, str]:
    """(real reading with its age, estimate of use since then) as plain sentences."""
    parts = []
    if state["session_left"] is not None:
        reset = state["session_resets_at"]
        parts.append(
            f"session {state['session_left']:.0f}% left" + (f", resets {_clock(reset)}" if reset else "")
        )
    if state["week_left"] is not None:
        reset = state["week_resets_at"]
        parts.append(f"week {state['week_left']:.0f}% left" + (f", resets {_clock(reset)}" if reset else ""))
    real = f"Real reading, {ago(state['age_seconds'])} old: {'; '.join(parts) or 'no current figure'}."
    if state["since_pct"] is not None:
        since = f"Estimate: about {state['since_pct']:.0f}% of a session used since then."
    elif state["session_left"] is not None:
        since = "No estimate of use since then: no reading has enough logged use to calibrate from."
    else:
        since = ""
    return real, since
