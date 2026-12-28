"""What each finished job cost, and what to do to use less."""

from __future__ import annotations

import collections
import statistics
from typing import Any

from .readings import codex_weight, units_per_pct
from .reread import claude_cache_write_weighted_tokens, claude_weight

BIG_CHAT = 200_000  # tokens in one chat: time to start a new one
LONG_CHAT = 100_000  # a chat this large is costly to send again after a pause
PAUSE = 60 * 60  # after about this long the cache has run out
IN_USE = 3 * 60 * 60  # a chat quiet for longer is probably finished
ONE_READING_SPREAD = 1.25  # a single reading still gets a range


def _job_units(job: dict[str, Any]) -> float | None:
    """The job's use in the same units the provider's readings are counted in."""
    if job["provider"] == "claude":
        return float(job["units"])
    tokens = [job.get(f"{k}_tokens") or 0 for k in ("input", "cache_read", "cache_write", "output")]
    if job["provider"] == "codex":
        return codex_weight(*tokens)
    if "gemini" not in str(job.get("model")).lower():
        return None  # other models inside Antigravity use another allowance
    inp, cache_read, cache_write, output = tokens
    return inp + 0.1 * cache_read + cache_write + output


def _share_range(units: float | None, ratios: list[float]) -> tuple[float, float] | None:
    if units is None or not ratios:
        return None
    low, high = min(ratios), max(ratios)
    if low == high:
        low, high = low / ONE_READING_SPREAD, high * ONE_READING_SPREAD
    return units / high, units / low


def _result(job: dict[str, Any]) -> tuple[bool, str]:
    mark = job.get("mark") or {}
    if mark.get("verdict") == "useful":
        return True, "marked useful"
    if mark.get("verdict") == "not-useful":
        return False, "marked not useful"
    if (job.get("pr_states") or {}).get("merged"):
        return True, "merged PR"
    if job.get("outcome") in (None, "unknown"):
        return False, "none found"
    return False, f"{job['outcome']} only"


def _medians(jobs: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = collections.defaultdict(list)
    for j in jobs:
        if j["share"]:
            groups[(j["provider"], str(j.get(key) or "Unknown"))].append(j)
    rows = [
        {
            "provider": provider,
            "name": name,
            "jobs": len(items),
            "low": statistics.median(j["share"][0] for j in items),
            "high": statistics.median(j["share"][1] for j in items),
        }
        for (provider, name), items in groups.items()
    ]
    return sorted(rows, key=lambda r: (-r["jobs"], r["provider"], r["name"]))


def job_costs(jobs: list[dict[str, Any]], readings: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Each job's estimated share of a session, with medians over jobs that had a result."""
    provider_key = {"claude": "claude", "codex": "codex", "antigravity": "gemini"}
    ratios = {p: units_per_pct(readings.get(k) or []) for p, k in provider_key.items()}
    rows = []
    for job in jobs:
        has_result, result = _result(job)
        rows.append({
            "job_id": job["job_id"],
            "provider": job["provider"],
            "project": job.get("project"),
            "model": job.get("model"),
            "title": job.get("title"),
            "date": job.get("date"),
            "finished": job.get("finished"),
            "has_result": has_result,
            "result": result,
            "share": _share_range(_job_units(job), ratios[job["provider"]]),
        })
    done = [r for r in rows if r["finished"] and r["has_result"]]
    work = [r for r in done if r["project"] != "Orchestration"]
    lead = [r for r in done if r["project"] == "Orchestration"]
    return {
        "rows": rows,
        "by_project": _medians(work, "project"),
        "by_model": _medians(work, "model"),
        "orchestration": _medians(lead, "model"),
        "with_result": len(done),
        "without_result": sum(1 for r in rows if r["finished"] and not r["has_result"]),
        "running": sum(1 for r in rows if not r["finished"]),
        "uncalibrated": sorted({r["provider"] for r in rows if not ratios[r["provider"]]}),
    }


def fmt_share(low: float, high: float) -> str:
    def one(x: float) -> str:
        return f"{x:.1f}" if x < 10 else f"{x:.0f}"

    if low <= 0 < high:
        return f"up to {one(high)}% of a session"
    return f"{one(low)}-{one(high)}% of a session"


def job_cost_lines(costs: dict[str, Any]) -> list[str]:
    out = [
        f"Finished jobs: {costs['with_result']} with a result, {costs['without_result']} without, "
        f"{costs['running']} still running."
    ]
    for title, rows in (
        ("Median cost per model", costs["by_model"]),
        ("Median cost per project", costs["by_project"][:8]),
        ("Orchestration threads (not in the figures above)", costs["orchestration"]),
    ):
        if rows:
            out.append(f"{title}:")
            out += [
                f"  {r['provider']} {r['name']}: {fmt_share(r['low'], r['high'])} (jobs: {r['jobs']})"
                for r in rows
            ]
    if costs["uncalibrated"]:
        out.append(f"  no percentage for {', '.join(costs['uncalibrated'])}: no reading to calibrate from.")
    return out


def usage_warnings(msgs: list[dict[str, Any]], readings: list[dict[str, Any]], now: float) -> dict[str, Any]:
    """Big chats still in use, cold restarts of long chats, and the subagent share (Claude logs)."""
    chats: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    total = sub = 0.0
    for m in msgs:
        total += m["units"]
        if m.get("is_subagent"):
            sub += m["units"]
        else:
            chats[m.get("stream_id") or m["session_id"]].append(m)

    def size(m: dict[str, Any]) -> int:
        return int((m.get("input") or 0) + (m.get("cache_read") or 0) + (m.get("cache_create") or 0))

    big = []
    restarts = 0
    extra = 0.0
    for steps in chats.values():
        steps.sort(key=lambda m: m["ts"])
        last = steps[-1]
        if size(last) > BIG_CHAT and now - last["ts"] <= IN_USE:
            big.append({"title": last.get("title"), "project": last.get("project"), "tokens": size(last)})
        for before, after in zip(steps, steps[1:]):
            held = size(before)
            sent_again = min(held, (after.get("input") or 0) + (after.get("cache_create") or 0))
            if after["ts"] - before["ts"] >= PAUSE and held >= LONG_CHAT and sent_again > held / 2:
                restarts += 1
                # A cache write counts 1.25x (5-min) or 2.0x (1-hour/unsplit) vs 0.1x cache read.
                cc = int(after.get("cache_create") or 0)
                c5 = int(after.get("cc_5m") or 0)
                c1h = int(after.get("cc_1h") or 0)
                write_mult = (claude_cache_write_weighted_tokens(cc, c5, c1h) / cc) if cc > 0 else 2.0
                extra += (write_mult - 0.1) * sent_again * claude_weight(after.get("model")) / 1e6
    ratios = units_per_pct(readings)
    return {
        "big_chats": sorted(big, key=lambda b: -b["tokens"]),
        "restarts": restarts,
        "restart_extra_units": round(extra, 2),
        "restart_extra_share": _share_range(extra, ratios) if restarts else None,
        "restart_share_of_use": round(100.0 * extra / total, 1) if total else 0.0,
        "subagent_share": round(100.0 * sub / total, 1) if total else 0.0,
    }


def warning_lines(w: dict[str, Any]) -> list[str]:
    out = []
    for chat in w["big_chats"][:5]:
        out.append(
            f"Start a new chat for \"{chat['title'] or 'untitled'}\": it holds {chat['tokens'] / 1000:.0f}k tokens "
            "and sends them all with every step. Ask it for short notes first."
        )
    if w["restarts"]:
        cost = f"about {w['restart_share_of_use']:.0f}% of Claude use"
        if w["restart_extra_share"]:
            cost += f", {fmt_share(*w['restart_extra_share'])} in total"
        out.append(
            f"After an hour's pause, start fresh instead of taking up a long chat: done {w['restarts']} "
            f"time(s){' in ' + str(w['days']) + ' days' if w.get('days') else ''}, each processed the whole chat anew (estimated extra cost {cost})."
        )
    if w["subagent_share"] >= 1:
        out.append(
            f"Subagents made up {w['subagent_share']:.0f}% of Claude use. Ask for them only when the work "
            "really splits into separate parts."
        )
    return out
