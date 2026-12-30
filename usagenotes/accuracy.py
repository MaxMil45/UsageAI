"""Offline five-hour allowance audit. No cache writes or provider requests."""

from __future__ import annotations

import argparse
import datetime as dt
import statistics
import time
from collections import Counter
from pathlib import Path

from .parsers import load_antigravity_data, load_claude_data, load_codex_data
from .readings import (SAME_HIT, WINDOW, _AUTO, _EXACT, _replaced_by, _used, claude_steps,
                       codex_steps, current_state, gemini_steps, load_readings)

PROVIDERS = ("claude", "codex", "gemini")
OFFER_EDGES = tuple(dt.datetime.fromisoformat(day + "T00:00:00+00:00").timestamp()
                    for day in ("2026-12-25", "2027-01-04"))


def codex_checks(data):
    return [dict(provider="codex", source="meter", at=at, session_left=max(0, 100 - used),
                 session_resets_at=reset) for at, used, reset in data.get("checks", [])]


def exclusion(a, b):
    end, other = a.get("session_resets_at"), b.get("session_resets_at")
    if a["at"] >= b["at"]:
        return "ambiguous time"
    if not end or not other:
        return "missing reset"
    if min(end, other) <= b["at"] or abs(end - other) >= SAME_HIT:
        return "different or expired reset"
    if b["session_left"] > a["session_left"]:
        return "usage fell"
    if a["provider"] == "claude" and any(a["at"] < t <= b["at"] for t in OFFER_EDGES):
        return "offer changed"
    return None


def replay(rows, steps):
    """Rebuild old calibration inputs in event order, ignoring mutable saved totals."""
    history, hits, checks = [], [], []
    seen = set()
    excluded = Counter()
    for r in sorted(rows, key=lambda x: x["at"]):
        if r.get("session_left") is None:
            excluded["no session"] += 1
            continue
        if r["source"] not in (*_EXACT, "meter"):
            hits.append(r)
            continue
        key = r["at"], r["session_left"], r.get("session_resets_at")
        if key in seen:
            excluded["duplicate"] += 1
            continue
        seen.add(key)
        checks.append(r)

    pairs = []
    previous = None
    for target in checks:
        at = target["at"]
        if previous:
            reason = exclusion(previous, target)
            if not reason:
                # A refusal can be inferred from the last call. Only use completed windows.
                known = history + [r for r in hits if r["at"] < at and
                                   (r.get("session_resets_at") or float("inf")) <= at]
                prior = []
                last_reset = None
                for r in sorted(known, key=lambda x: x["at"]):
                    end = r.get("session_resets_at")
                    start = (end or r["at"]) - WINDOW
                    if last_reset and start < last_reset <= r["at"]:
                        start = last_reset
                    units = _used(steps, start, r["at"])
                    prior.append(dict(r, units=units if r["source"] == "meter" else round(units, 1)))
                    last_reset = end or last_reset
                state = current_state(prior, [(t, u) for t, u in steps if t < at], at)
                if state["since_pct"] is None:
                    reason = "no calibration"
                else:
                    pairs.append((previous, target, round(min(100, state["used_pct"]))))
            if reason:
                excluded[reason] += 1
        if target["source"] in _AUTO:
            history = [r for r in history if not _replaced_by(r, target)]
        if target["source"] == "meter":
            history = [r for r in history if r["source"] != "meter"]
        history.append(target)
        previous = target
    return pairs, excluded, len(checks), len(hits)


def counts(result):
    pairs, excluded, checks, hits = result
    windows = []
    for reset in sorted(b["session_resets_at"] for _, b, _ in pairs):
        if not windows or reset - windows[-1][0] >= SAME_HIT:
            windows.append([reset, 0])
        windows[-1][1] += 1
    sizes = ", ".join(str(n) for _, n in windows) or "none"
    reasons = ", ".join(f"{k} {v}" for k, v in sorted(excluded.items())) or "none"
    return (f"checks {checks}, refusals set aside {hits}, pairs {len(pairs)}, "
            f"windows {len(windows)} (pairs per window {sizes}). Exclusions: {reasons}")


def score(pairs):
    if not pairs:
        return "not enough readings to check yet"
    errors = [abs(predicted - (100 - b["session_left"])) for _, b, predicted in pairs]
    repeats = [abs(a["session_left"] - b["session_left"]) for a, b, _ in pairs]
    ours, baseline = round(statistics.median(errors), 2), round(statistics.median(repeats), 2)
    verdict = "higher error" if ours > baseline else "lower error" if ours < baseline else "tie"
    caution = ", too few pairs to judge" if len(pairs) < 10 else ""
    noun = "pair" if len(pairs) == 1 else "pairs"
    return (f"{len(pairs)} {noun}, median absolute error {ours:.2f} vs repeating the last reading "
            f"{baseline:.2f} percentage points ({verdict}{caution})")


def recorded_pairs(rows, provider, now):
    """Score only the first check after a display, with the same preceding reading."""
    checks = sorted((r for r in rows if r["provider"] == provider and r["at"] <= now
                     and r.get("source") in (*_EXACT, "meter")
                     and r.get("session_left") is not None), key=lambda r: r["at"])
    pairs = []
    for prior, target in zip(checks, checks[1:]):
        shown = target.get("shown")
        if (shown and prior["at"] == shown["at"] and prior["session_left"] == shown["session_left"]
                and prior["at"] <= shown["shown_at"] < target["at"] and not exclusion(shown, target)):
            pairs.append((shown, target, shown["used"]))
    return pairs


def recorded_line(rows, provider, now):
    pairs = recorded_pairs(rows, provider, now)
    return "Accuracy (recorded at the time): " + score(pairs)


def age_group(seconds):
    if seconds < 900:
        return "under 15 min"
    if seconds < 3600:
        return "15 to under 60 min"
    return "60 min or more"


def age_detail(rows, provider, now, state):
    """Only show evidence matching a current five-hour reading."""
    if not state or state.get("session_left") is None:
        return None
    if (state.get("session_resets_at") or state["at"] + 5 * 3600) <= now:
        return None
    age = now - state["at"]
    if age < 0:
        return None
    label = age_group(age)
    groups = recorded_groups(rows, provider, now)
    pairs = groups[label]
    warning = " Refresh the reading before planning a long job." if age >= 3600 else ""
    if len(pairs) < 10:
        return (f"Readings {label} old: insufficient evidence ({len(pairs)}/10 checks)."
                f"{warning}")
    errors = sorted(abs(predicted - (100 - b["session_left"])) for _, b, predicted in pairs)
    p90 = errors[(9 * len(errors) - 1) // 10]
    resets = sorted(b["session_resets_at"] for _, b, _ in pairs)
    windows = []
    for reset in resets:
        if not windows or reset - windows[-1] >= SAME_HIT:
            windows.append(reset)
    sample = ("All checks came from one session window." if len(windows) == 1
              else f"Checks span {len(windows)} session windows.")
    return (f"Past estimates with readings {label} old: {score(pairs)}. "
            f"90% of historical errors were at most {p90:.2f} percentage points. {sample} "
            f"Compared with the next check, including intervening use.{warning}")


def recorded_groups(rows, provider, now):
    """Group by age at display, never by the later verification time."""
    groups = {"under 15 min": [], "15 to under 60 min": [], "60 min or more": []}
    for pair in recorded_pairs(rows, provider, now):
        shown = pair[0]
        age = shown["shown_at"] - shown["at"]
        groups[age_group(age)].append(pair)
    return groups


def age_summaries(rows, provider, now):
    groups = recorded_groups(rows, provider, now)
    return {label: score(pairs) if len(pairs) >= 10 else f"{len(pairs)} of 10 pairs, insufficient evidence"
            for label, pairs in groups.items()}


def recorded_by_age(rows, provider, now):
    for label, summary in age_summaries(rows, provider, now).items():
        yield f"{label}: {summary}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(__file__).resolve().parents[1] / "data")
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument("--counts-only", action="store_true")
    parser.add_argument("--as-of", type=float, help="Unix time of the log snapshot")
    args = parser.parse_args()
    rows = load_readings(args.data_dir)
    now = args.as_of or time.time()
    cache = {"files": {}}
    codex = load_codex_data(args.home / ".codex", cache, now)
    archived = {(r["at"], r.get("session_left"), r.get("session_resets_at"))
                for r in rows if r.get("source") == "meter"}
    rows.extend(r for r in codex_checks(codex)
                if (r["at"], r["session_left"], r["session_resets_at"]) not in archived)
    steps = {
        "claude": claude_steps(load_claude_data(args.home / ".claude/projects", cache, now)),
        "codex": codex_steps(codex),
        "gemini": gemini_steps(load_antigravity_data(args.home / ".t3/userdata", now)),
    }
    print("Five-hour sessions (looked at afterwards)")
    results = {}
    for provider in PROVIDERS:
        result = replay([r for r in rows if r["provider"] == provider and r["at"] <= now], steps[provider])
        results[provider] = result
        print(provider, counts(result))
    if not args.counts_only:
        for provider, result in results.items():
            print(provider, score(result[0]))
        print("Recorded estimates by reading age when displayed (compared with the next check)")
        for provider in PROVIDERS:
            for line in recorded_by_age(rows, provider, now):
                print(provider, line)
        print("Checks within a window are related. Frequent updates can favour repeating the last reading.")


if __name__ == "__main__":
    main()
