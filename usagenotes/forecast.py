"""Job token forecast, past-work efficiency, and forecast track record.

Rule chosen by pre-registered chronological backtest (split 50/50 per provider
into earlier selection and later holdout):
- Predict using the same (provider, model) finished non-Orchestration jobs
  when at least 5 exist; otherwise fall back to all finished non-Orchestration
  jobs for that provider.
- Report median ("should be") and 10th-90th percentile ("could be").
- Project, effort, shrinkage, and title-keyword rules were tested and did not
  beat the simpler model rule on the later holdout half (title keywords
  overfit the earlier half and were worse than the plain provider baseline on
  the later half).
"""

from __future__ import annotations

import argparse
import bisect
import collections
import datetime as dt
import json
import math
import re
import statistics
from pathlib import Path
from typing import Any

from .cache import atomic_write_text
from .readings import codex_weight, units_per_pct
from .reread import claude_weight

FORECASTS_FILE = "forecasts.jsonl"
MIN_GROUP = 5  # minimum finished jobs for a model forecast or efficiency row
MIN_TRACK_RECORD = 10  # fewer scored forecasts than this say little
FINISHED_GAP_SECONDS = 30 * 60  # matches analyze.py
RULE_NAME = "model"
RULE_NOTE = (
    "Uses all earlier finished jobs for the same model (not only merged/useful ones; "
    "falls back to all models for that provider when fewer than 5 exist). "
    "The likely range covers 8 in 10 past jobs, leaving out the smallest and largest tenth. "
    "Splitting by project, effort, or title did not beat this simpler rule on later jobs in backtesting."
)

# Canonical mapping between job["provider"] and reading/plan provider keys.
JOB_TO_CLI_PROVIDER = {
    "claude": "claude",
    "codex": "codex",
    "antigravity": "gemini",
}
CLI_TO_JOB_PROVIDER = {
    "claude": "claude",
    "codex": "codex",
    "gemini": "antigravity",
    "antigravity": "antigravity",
}
PROVIDER_LABELS = {
    "claude": "Claude",
    "codex": "ChatGPT/Codex",
    "antigravity": "Gemini/Antigravity",
}
UNIT_LABELS = {
    "claude": "est. units (Claude model-weighted million tokens)",
    "codex": "price-weighted million tokens (Codex weights)",
    "antigravity": "price-weighted million tokens (Gemini weights)",
}
# readings.py stores Claude units in M-weighted units, but Codex and Gemini in unscaled weighted tokens.
READING_SCALE = {
    "claude": 1.0,
    "codex": 1e6,
    "antigravity": 1e6,
}

_EFFORT_WORDS = ("xhigh", "minimal", "medium", "high", "low", "max")
_EFFORT_RE = re.compile(r"\b(" + "|".join(_EFFORT_WORDS) + r")\b", re.I)


def _quantile_sorted(s: list[float], p: float) -> float:
    """Linear-interpolated quantile for a non-empty already-sorted list."""
    idx = (len(s) - 1) * p
    lo = int(idx)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (idx - lo)


def quantile(vals: list[float], p: float) -> float:
    """Linear-interpolated quantile for a non-empty list of finite numbers."""
    return _quantile_sorted(sorted(vals), p)


def _parse_ts(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw) if math.isfinite(raw) else None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _num(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) and f >= 0 else None
    return None


def job_weighted_units(job: dict[str, Any]) -> float | None:
    """Return weighted M-units matching UsageNotes' own provider weights, or None."""
    prov = str(job.get("provider") or "")
    if prov == "claude":
        raw_u = _num(job.get("units"))
        if raw_u is not None and raw_u > 0:
            return raw_u
    inp = _num(job.get("input_tokens"))
    cr = _num(job.get("cache_read_tokens"))
    cc = _num(job.get("cache_write_tokens"))
    out = _num(job.get("output_tokens"))
    if all(v is None for v in (inp, cr, cc, out)):
        return None
    inp, cr, cc, out = inp or 0.0, cr or 0.0, cc or 0.0, out or 0.0
    if prov == "claude":
        val = (inp + 0.1 * cr + 2.0 * cc + 5.0 * out) * claude_weight(str(job.get("model") or "")) / 1e6
    elif prov == "codex":
        val = codex_weight(inp, cr, cc, out) / 1e6
    elif prov == "antigravity":
        if "gemini" not in str(job.get("model") or "").lower():
            return None
        val = (inp + 0.1 * cr + cc + out) / 1e6
    else:
        return None
    return val if val > 0 else None


def job_raw_tokens(job: dict[str, Any]) -> dict[str, int] | None:
    """Raw token counts (input, cache_read, cache_write, output, total), or None if all missing."""
    inp = _num(job.get("input_tokens"))
    cr = _num(job.get("cache_read_tokens"))
    cc = _num(job.get("cache_write_tokens"))
    out = _num(job.get("output_tokens"))
    if all(v is None for v in (inp, cr, cc, out)):
        return None
    i_v = int(round(inp or 0.0))
    cr_v = int(round(cr or 0.0))
    cc_v = int(round(cc or 0.0))
    o_v = int(round(out or 0.0))
    tot = i_v + cr_v + cc_v + o_v
    if tot <= 0:
        return None
    return {"input": i_v, "cache_read": cr_v, "cache_write": cc_v, "output": o_v, "total": tot}


def _is_finished(job: dict[str, Any], now: float | None = None) -> bool:
    if isinstance(job.get("finished"), bool):
        return bool(job["finished"])
    end_ts = _parse_ts(job.get("end_time"))
    if end_ts is None:
        end_ts = _parse_ts(job.get("last_ts"))
    if end_ts is None:
        return False
    if now is None:
        return True
    return (now - end_ts) >= FINISHED_GAP_SECONDS


def _job_end_ts(job: dict[str, Any]) -> float | None:
    return _parse_ts(job.get("end_time")) if job.get("end_time") is not None else _parse_ts(job.get("last_ts"))


def _job_start_ts(job: dict[str, Any]) -> float | None:
    return _parse_ts(job.get("start_time")) if job.get("start_time") is not None else _parse_ts(job.get("first_ts"))


def _is_orchestration(job: dict[str, Any]) -> bool:
    return str(job.get("project") or "") == "Orchestration"


def _is_merged_or_useful(job: dict[str, Any]) -> bool:
    mark = job.get("mark") or {}
    if isinstance(mark, dict) and mark.get("verdict") == "useful":
        return True
    if isinstance(mark, dict) and mark.get("verdict") == "not-useful":
        return False
    pr_states = job.get("pr_states") or {}
    if isinstance(pr_states, dict) and (pr_states.get("merged") or 0) > 0:
        return True
    return str(job.get("outcome") or "").lower() in ("merged pr", "useful")


def _eligible_history(
    jobs: list[dict[str, Any]],
    provider: str,
    *,
    before_ts: float | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Finished non-Orchestration jobs for one provider with usable units.

    When before_ts is given, strictly require end_time < before_ts so
    overlapping or later jobs are never used.
    """
    out = []
    for j in jobs:
        if str(j.get("provider") or "") != provider:
            continue
        if _is_orchestration(j):
            continue
        if not _is_finished(j, now):
            continue
        if before_ts is not None:
            end_ts = _job_end_ts(j)
            if end_ts is None or end_ts >= before_ts:
                continue
        u = job_weighted_units(j)
        if u is None:
            continue
        out.append({"job": j, "units": u, "raw": job_raw_tokens(j)})
    return out


def _distribution(items: list[dict[str, Any]]) -> dict[str, Any]:
    units = [it["units"] for it in items]
    raw_items = [it["raw"] for it in items if it["raw"] is not None]
    raw_info: dict[str, Any] | None = None
    if raw_items:
        totals = [float(r["total"]) for r in raw_items]
        raw_info = {
            "n": len(raw_items),
            "median_total": int(round(quantile(totals, 0.5))),
            "low_total": int(round(quantile(totals, 0.1))),
            "high_total": int(round(quantile(totals, 0.9))),
            "median_input": int(round(quantile([float(r["input"]) for r in raw_items], 0.5))),
            "median_cache_read": int(round(quantile([float(r["cache_read"]) for r in raw_items], 0.5))),
            "median_cache_write": int(round(quantile([float(r["cache_write"]) for r in raw_items], 0.5))),
            "median_output": int(round(quantile([float(r["output"]) for r in raw_items], 0.5))),
        }
    return {
        "n": len(items),
        "med_units": quantile(units, 0.5),
        "low_units": quantile(units, 0.1),
        "high_units": quantile(units, 0.9),
        "raw": raw_info,
    }


def _to_session_pct(units: float, provider: str, per_pct: float | None) -> float | None:
    if per_pct is None or per_pct <= 0:
        return None
    return round((units * READING_SCALE[provider]) / per_pct, 1)


def _fmt_tok(n: int | float | None) -> str:
    if n is None:
        return "none"
    val = float(n)
    if val >= 1_000_000_000:
        return f"{val / 1e9:.2f}B"
    if val >= 1_000_000:
        return f"{val / 1e6:.1f}M"
    if val >= 1_000:
        return f"{val / 1e3:.0f}k"
    return f"{val:.0f}"


def _fmt_pct(val: float | None) -> str:
    if val is None:
        return "no %"
    return f"{val:.1f}%" if val < 10 else f"{val:.0f}%"


def _fit_assessment(
    provider: str,
    pct_med: float | None,
    pct_high: float | None,
    plan_entry: dict[str, Any] | None,
) -> dict[str, Any]:
    if not plan_entry:
        return {"status": "unknown", "text": "No usage reading yet; cannot tell if it fits.", "room_pct": None}
    room_pct = float(plan_entry.get("room_pct") or 0.0)
    limit = str(plan_entry.get("limit") or "session")
    stop_at = plan_entry.get("stop_at")
    busy = plan_entry.get("busy") or (0.0, 0.0)
    busy_high = float(busy[1]) if len(busy) >= 2 else 0.0
    available = max(0.0, room_pct - busy_high)
    note = plan_entry.get("note") or ""
    stop_txt = f"stop at {_fmt_pct(float(stop_at))}" if stop_at is not None else "stop limit"
    if room_pct <= 0:
        return {
            "status": "stop",
            "text": f"Limit already reached ({limit} room 0%; {stop_txt}).",
            "room_pct": 0.0,
            "available_pct": 0.0,
            "limit": limit,
            "stop_at": stop_at,
            "note": note,
            "week_pace": plan_entry.get("week_pace"),
        }
    if plan_entry.get("unknown"):
        return {
            "status": "unknown",
            "text": "Week is short and its size is not known yet; small jobs only.",
            "room_pct": round(room_pct, 1),
            "available_pct": round(available, 1),
            "limit": limit,
            "stop_at": stop_at,
            "note": note,
            "week_pace": plan_entry.get("week_pace"),
        }
    if pct_med is None or pct_high is None:
        return {
            "status": "unknown",
            "text": f"{_fmt_pct(room_pct)} room left ({limit}, {stop_txt}); no session % calibration for this model yet.",
            "room_pct": round(room_pct, 1),
            "available_pct": round(available, 1),
            "limit": limit,
            "stop_at": stop_at,
            "note": note,
            "week_pace": plan_entry.get("week_pace"),
        }
    busy_note = f" after {_fmt_pct(busy_high)} reserved for running jobs" if busy_high >= 1.0 else ""
    if pct_high <= available:
        status = "fits_likely"
        text = f"Likely fits: even the high end ({_fmt_pct(pct_high)}) fits in {_fmt_pct(available)} room{busy_note}."
    elif pct_med <= available:
        status = "fits_typical"
        text = f"Usual job fits ({_fmt_pct(pct_med)} in {_fmt_pct(available)} room{busy_note}), high end ({_fmt_pct(pct_high)}) may not."
    else:
        status = "tight"
        text = f"Probably does not fit: usual job is ~{_fmt_pct(pct_med)}, room is {_fmt_pct(available)}{busy_note}."
    if limit == "week":
        text += " The week is the tighter limit."
    return {
        "status": status,
        "text": text,
        "room_pct": round(room_pct, 1),
        "available_pct": round(available, 1),
        "limit": limit,
        "stop_at": stop_at,
        "note": note,
        "week_pace": plan_entry.get("week_pace"),
    }


def forecast_for_model(
    jobs: list[dict[str, Any]],
    provider: str,
    model: str | None,
    *,
    readings: list[dict[str, Any]] | None = None,
    plan_entry: dict[str, Any] | None = None,
    before_ts: float | None = None,
    now: float | None = None,
    project_filter: str | None = None,
    effort_filter: str | None = None,
) -> dict[str, Any] | None:
    """Compute a forecast for one (provider, model), falling back to provider if < 5 jobs."""
    prov_hist = _eligible_history(jobs, provider, before_ts=before_ts, now=now)
    if not prov_hist:
        return None
    model_norm = (model or "").strip().lower()
    model_hist = [
        it for it in prov_hist
        if model_norm and str(it["job"].get("model") or "").strip().lower() == model_norm
    ]
    if model_norm and len(model_hist) >= MIN_GROUP:
        chosen = model_hist
        basis = "model"
        basis_text = f"{len(model_hist)} earlier finished jobs for this model (all finished jobs, not only merged/useful ones)"
    elif len(prov_hist) >= MIN_GROUP:
        chosen = prov_hist
        basis = "provider_fallback"
        if model_norm:
            basis_text = (
                f"fell back to all {PROVIDER_LABELS.get(provider, provider)} models "
                f"({len(prov_hist)} finished jobs; only {len(model_hist)} for {model})"
            )
        else:
            basis_text = f"all {PROVIDER_LABELS.get(provider, provider)} models ({len(prov_hist)} finished jobs)"
    else:
        chosen = prov_hist
        basis = "too_few"
        basis_text = f"only {len(prov_hist)} finished job{'s' if len(prov_hist) != 1 else ''} so far (need {MIN_GROUP})"

    dist = _distribution(chosen)
    prov_dist = _distribution(prov_hist)
    ratios = units_per_pct(readings or [])
    per_pct = statistics.median(ratios) if ratios else None
    pct_med = _to_session_pct(dist["med_units"], provider, per_pct)
    pct_low = _to_session_pct(dist["low_units"], provider, per_pct)
    pct_high = _to_session_pct(dist["high_units"], provider, per_pct)

    proj_count = None
    if project_filter:
        pf = project_filter.strip().lower()
        proj_count = sum(1 for it in chosen if str(it["job"].get("project") or "").strip().lower() == pf)
    effort_count = None
    if effort_filter:
        ef = effort_filter.strip().lower()
        effort_count = sum(1 for it in chosen if str(it["job"].get("effort") or "").strip().lower() == ef)

    fit = _fit_assessment(provider, pct_med, pct_high, plan_entry)
    return {
        "provider": provider,
        "provider_label": PROVIDER_LABELS.get(provider, provider),
        "model": model or "(all models)",
        "basis": basis,
        "basis_text": basis_text,
        "n_past": dist["n"],
        "n_model": len(model_hist),
        "n_provider": len(prov_hist),
        "too_few": basis == "too_few",
        "unit_label": UNIT_LABELS.get(provider, "weighted M tok"),
        "med_units": round(dist["med_units"], 3),
        "low_units": round(dist["low_units"], 3),
        "high_units": round(dist["high_units"], 3),
        "baseline_med_units": round(prov_dist["med_units"], 3),
        "baseline_low_units": round(prov_dist["low_units"], 3),
        "baseline_high_units": round(prov_dist["high_units"], 3),
        "raw": dist["raw"],
        "calibrated": per_pct is not None,
        "calibration_readings": len(ratios),
        "pct_med": pct_med,
        "pct_low": pct_low,
        "pct_high": pct_high,
        "fit": fit,
        "project_matches_in_group": proj_count,
        "effort_matches_in_group": effort_count,
    }


def _norm_tokens(text: str) -> set[str]:
    cleaned = re.sub(r"(\d)\.(\d)", r"\1 \2", (text or "").lower())
    return set(re.findall(r"[a-z0-9]+", cleaned))


def _parse_review_model(raw: str) -> tuple[set[str], str | None]:
    match = _EFFORT_RE.search(raw or "")
    effort = match.group(1).lower() if match else None
    tokens = _norm_tokens(raw)
    if effort:
        tokens.discard(effort)
    return tokens, effort


def _match_reviews_to_models(
    reviews: list[dict[str, Any]],
    job_models: list[tuple[str, str, str | None]],
) -> tuple[dict[tuple[str, str, str | None], list[dict[str, Any]]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Honestly match reviews.jsonl rows to job (provider, model, effort) rows.

    Returns (exact_matches, model_only_notes, unmatched_notes).
    """
    unique_pm = sorted({(p, m) for p, m, _ in job_models})
    efforts_by_pm: dict[tuple[str, str], set[str | None]] = collections.defaultdict(set)
    for p, m, e in job_models:
        efforts_by_pm[(p, m)].add(e)

    pm_tokens = {pm: _norm_tokens(pm[1]) for pm in unique_pm}
    exact: dict[tuple[str, str, str | None], list[dict[str, Any]]] = collections.defaultdict(list)
    by_model_only: dict[tuple[str, str, str], list[dict[str, Any]]] = collections.defaultdict(list)
    unmatched: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)

    for rev in reviews:
        rmodel = str(rev.get("model") or "").strip()
        if not rmodel:
            continue
        rtoks, reff = _parse_review_model(rmodel)
        if not rtoks:
            unmatched[rmodel].append(rev)
            continue
        candidates = [pm for pm, mtoks in pm_tokens.items() if rtoks.issubset(mtoks)]
        if len(candidates) != 1:
            unmatched[rmodel].append(rev)
            continue
        pm = candidates[0]
        effs = efforts_by_pm[pm]
        if reff is not None:
            key = (pm[0], pm[1], reff)
            exact[key].append(rev)
        elif len(effs) == 1:
            only_eff = next(iter(effs))
            exact[(pm[0], pm[1], only_eff)].append(rev)
        else:
            by_model_only[(pm[0], pm[1], rmodel)].append(rev)

    def _rev_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
        clean = sum(
            1 for r in rows
            if not (r.get("faults") or []) and r.get("result") not in ("dropped", "undone")
        )
        return {"reviewed": len(rows), "clean": clean, "too_few": len(rows) < MIN_GROUP}

    model_only_notes = [
        {"provider": p, "model": m, "review_label": lbl, **_rev_stats(rows)}
        for (p, m, lbl), rows in sorted(by_model_only.items())
    ]
    unmatched_notes = [
        {"review_label": lbl, **_rev_stats(rows)}
        for lbl, rows in sorted(unmatched.items())
    ]
    return exact, model_only_notes, unmatched_notes


def build_efficiency(
    jobs: list[dict[str, Any]],
    readings_by_prov: dict[str, list[dict[str, Any]]],
    reviews: list[dict[str, Any]],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Median use per merged/useful job by (provider, model, effort), beside matched reviews."""
    ratios = {
        prov: units_per_pct(readings_by_prov.get(cli_key) or [])
        for prov, cli_key in JOB_TO_CLI_PROVIDER.items()
    }
    per_pct = {p: (statistics.median(r) if r else None) for p, r in ratios.items()}

    groups: dict[tuple[str, str, str | None], list[dict[str, Any]]] = collections.defaultdict(list)
    for j in jobs:
        if _is_orchestration(j) or not _is_finished(j, now) or not _is_merged_or_useful(j):
            continue
        u = job_weighted_units(j)
        if u is None:
            continue
        prov = str(j.get("provider") or "")
        model = str(j.get("model") or "unknown")
        eff_raw = j.get("effort")
        eff = str(eff_raw).strip().lower() if eff_raw else None
        groups[(prov, model, eff)].append({"units": u, "raw": job_raw_tokens(j)})

    exact_revs, model_only_revs, unmatched_revs = _match_reviews_to_models(reviews, list(groups.keys()))

    rows = []
    for (prov, model, eff), items in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0][0], kv[0][1], kv[0][2] or "")):
        dist = _distribution(items)
        rev_rows = exact_revs.get((prov, model, eff)) or []
        rev_clean = sum(
            1 for r in rev_rows
            if not (r.get("faults") or []) and r.get("result") not in ("dropped", "undone")
        )
        rows.append({
            "provider": prov,
            "provider_label": PROVIDER_LABELS.get(prov, prov),
            "model": model,
            "effort": eff,
            "jobs": dist["n"],
            "too_few": dist["n"] < MIN_GROUP,
            "unit_label": UNIT_LABELS.get(prov, "weighted M tok"),
            "med_units": round(dist["med_units"], 3),
            "low_units": round(dist["low_units"], 3),
            "high_units": round(dist["high_units"], 3),
            "med_raw_total": dist["raw"]["median_total"] if dist["raw"] else None,
            "med_pct": _to_session_pct(dist["med_units"], prov, per_pct.get(prov)),
            "low_pct": _to_session_pct(dist["low_units"], prov, per_pct.get(prov)),
            "high_pct": _to_session_pct(dist["high_units"], prov, per_pct.get(prov)),
            "reviewed": len(rev_rows),
            "clean": rev_clean,
            "review_too_few": len(rev_rows) < MIN_GROUP,
        })

    return {
        "min_jobs": MIN_GROUP,
        "rows": rows,
        "model_only_reviews": model_only_revs,
        "unmatched_reviews": unmatched_revs,
        "note": (
            "Models got different jobs, so this does not name a best model. "
            "Total tokens are mostly cache reads; share of a session (where calibrated) "
            "is an estimate from your readings."
        ),
    }


def _read_forecasts_raw(path: Path) -> tuple[list[dict[str, Any]], int, list[str]]:
    """Return (valid_records, damaged_count, raw_nonempty_lines)."""
    if not path.exists():
        return [], 0, []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return [], 0, []
    valid: list[dict[str, Any]] = []
    raw_lines: list[str] = []
    damaged = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        raw_lines.append(line)
        try:
            obj = json.loads(line)
        except ValueError:
            damaged += 1
            continue
        if (
            isinstance(obj, dict)
            and obj.get("job_id")
            and obj.get("provider")
            and _num(obj.get("pred_units")) is not None
            and _num(obj.get("pred_units")) > 0
            and _num(obj.get("low_units")) is not None
            and _num(obj.get("high_units")) is not None
        ):
            valid.append(obj)
        else:
            damaged += 1
    return valid, damaged, raw_lines


def load_forecasts(data_dir: Path) -> tuple[list[dict[str, Any]], int]:
    """Load saved forecasts from data/forecasts.jsonl, skipping damaged lines."""
    valid, damaged, _ = _read_forecasts_raw(data_dir / FORECASTS_FILE)
    return valid, damaged


def record_forecasts(
    data_dir: Path,
    jobs: list[dict[str, Any]],
    readings_by_prov: dict[str, list[dict[str, Any]]],
    now: float,
) -> int:
    """Append first-seen forecasts for currently running jobs, never rewriting older lines.

    Existing valid or damaged lines are preserved verbatim so nothing is lost.
    """
    path = data_dir / FORECASTS_FILE
    existing, _, raw_lines = _read_forecasts_raw(path)
    seen_ids = {str(r["job_id"]) for r in existing}
    to_add: list[dict[str, Any]] = []

    for j in jobs:
        if _is_orchestration(j):
            continue
        if _is_finished(j, now):
            continue  # do not pretend finished jobs were recorded at the time
        jid = str(j.get("job_id") or "")
        if not jid or jid in seen_ids:
            continue
        start_ts = _job_start_ts(j)
        if start_ts is None:
            continue
        prov = str(j.get("provider") or "")
        cli_key = JOB_TO_CLI_PROVIDER.get(prov)
        if not cli_key:
            continue
        fc = forecast_for_model(
            jobs,
            prov,
            j.get("model"),
            readings=readings_by_prov.get(cli_key) or [],
            before_ts=start_ts,
            now=now,
        )
        if not fc or fc["too_few"]:
            continue
        raw = fc.get("raw") or {}
        rec = {
            "job_id": jid,
            "provider": prov,
            "model": j.get("model"),
            "project": j.get("project"),
            "effort": j.get("effort"),
            "job_start_time": dt.datetime.fromtimestamp(start_ts, tz=dt.timezone.utc).isoformat(),
            "recorded_at": dt.datetime.fromtimestamp(now, tz=dt.timezone.utc).isoformat(),
            "rule": RULE_NAME,
            "basis": fc["basis"],
            "n_past": fc["n_past"],
            "unit_label": fc["unit_label"],
            "pred_units": fc["med_units"],
            "low_units": fc["low_units"],
            "high_units": fc["high_units"],
            "baseline_units": fc["baseline_med_units"],
            "baseline_low_units": fc["baseline_low_units"],
            "baseline_high_units": fc["baseline_high_units"],
            "pred_raw_tokens": raw.get("median_total"),
            "low_raw_tokens": raw.get("low_total"),
            "high_raw_tokens": raw.get("high_total"),
            "pred_pct": fc["pct_med"],
            "low_pct": fc["pct_low"],
            "high_pct": fc["pct_high"],
        }
        to_add.append(rec)
        seen_ids.add(jid)

    if not to_add:
        return 0
    data_dir.mkdir(parents=True, exist_ok=True)
    new_lines = raw_lines + [json.dumps(r, ensure_ascii=False) for r in to_add]
    atomic_write_text(path, "\n".join(new_lines) + "\n")
    return len(to_add)


def score_records(records: list[dict[str, Any]], actual_by_id: dict[str, float]) -> dict[str, Any]:
    """Score forecast records against finished actual units and against plain provider baseline."""
    errs: list[float] = []
    base_errs: list[float] = []
    hits = 0
    base_hits = 0
    widths: list[float] = []
    for r in records:
        actual = actual_by_id.get(str(r.get("job_id") or ""))
        if actual is None or actual <= 0:
            continue
        pred = _num(r.get("pred_units"))
        lo = _num(r.get("low_units"))
        hi = _num(r.get("high_units"))
        if not pred or lo is None or hi is None:
            continue
        errs.append(abs(math.log(actual / pred)))
        if lo <= actual <= hi:
            hits += 1
        if lo > 0:
            widths.append(hi / lo)
        b_pred = _num(r.get("baseline_units"))
        b_lo = _num(r.get("baseline_low_units"))
        b_hi = _num(r.get("baseline_high_units"))
        if b_pred and b_lo is not None and b_hi is not None:
            base_errs.append(abs(math.log(actual / b_pred)))
            if b_lo <= actual <= b_hi:
                base_hits += 1
    n = len(errs)
    if n == 0:
        return {"n": 0, "too_few": True}
    miss = math.exp(statistics.median(errs))
    in_range = 100.0 * hits / n
    base_miss = math.exp(statistics.median(base_errs)) if base_errs else None
    base_in_range = (100.0 * base_hits / len(base_errs)) if base_errs else None
    return {
        "n": n,
        "too_few": n < MIN_TRACK_RECORD,
        "miss_factor": round(miss, 2),
        "in_range_pct": round(in_range, 1),
        "median_width": round(statistics.median(widths), 1) if widths else None,
        "baseline_miss_factor": round(base_miss, 2) if base_miss is not None else None,
        "baseline_in_range_pct": round(base_in_range, 1) if base_in_range is not None else None,
    }


def replay_track_record(jobs: list[dict[str, Any]], *, now: float | None = None) -> dict[str, Any]:
    """Rebuild strictly causal forecasts from dated logs (always labelled 'looked at afterwards')."""
    eligible: list[dict[str, Any]] = []
    for j in jobs:
        if _is_orchestration(j) or not _is_finished(j, now):
            continue
        st = _job_start_ts(j)
        en = _job_end_ts(j)
        u = job_weighted_units(j)
        if st is None or en is None or u is None or en < st:
            continue
        eligible.append({"job": j, "st": st, "en": en, "u": u})
    eligible.sort(key=lambda x: x["st"])

    by_prov: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for item in eligible:
        by_prov[str(item["job"].get("provider") or "")].append(item)

    replayed: list[dict[str, Any]] = []
    actual_by_id: dict[str, float] = {}
    for prov, items in by_prov.items():
        by_end = sorted(items, key=lambda x: x["en"])
        end_idx = 0
        end_len = len(by_end)
        prov_vals: list[float] = []
        model_vals_map: dict[str, list[float]] = collections.defaultdict(list)
        for item in items:
            st = item["st"]
            while end_idx < end_len and by_end[end_idx]["en"] < st:
                past_item = by_end[end_idx]
                u_val = past_item["u"]
                bisect.insort(prov_vals, u_val)
                bisect.insort(model_vals_map[str(past_item["job"].get("model") or "")], u_val)
                end_idx += 1
            if len(prov_vals) < MIN_GROUP:
                continue
            model = str(item["job"].get("model") or "")
            m_vals = model_vals_map.get(model)
            chosen = m_vals if m_vals is not None and len(m_vals) >= MIN_GROUP else prov_vals
            jid = str(item["job"].get("job_id") or "")
            if not jid:
                continue
            actual_by_id[jid] = item["u"]
            replayed.append({
                "job_id": jid,
                "provider": prov,
                "pred_units": _quantile_sorted(chosen, 0.5),
                "low_units": _quantile_sorted(chosen, 0.1),
                "high_units": _quantile_sorted(chosen, 0.9),
                "baseline_units": _quantile_sorted(prov_vals, 0.5),
                "baseline_low_units": _quantile_sorted(prov_vals, 0.1),
                "baseline_high_units": _quantile_sorted(prov_vals, 0.9),
            })
    scored = score_records(replayed, actual_by_id)
    scored["by_provider"] = {
        prov: score_records([r for r in replayed if r["provider"] == prov], actual_by_id)
        for prov in sorted(by_prov)
    }
    return scored


def build_forecast_report(
    jobs: list[dict[str, Any]],
    readings_by_prov: dict[str, list[dict[str, Any]]],
    plan: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
    data_dir: Path,
    now: float,
    *,
    provider: str | None = None,
    model: str | None = None,
    project: str | None = None,
    effort: str | None = None,
) -> dict[str, Any]:
    """Assemble forecasts, efficiency table, and track record into one dict."""
    plan_by_job_prov = {
        CLI_TO_JOB_PROVIDER[p["provider"]]: p
        for p in plan
        if p.get("provider") in CLI_TO_JOB_PROVIDER
    }
    prov_filter = CLI_TO_JOB_PROVIDER.get(provider.strip().lower()) if provider else None
    model_filter = model.strip() if model else None
    project_filter = project.strip() if project else None
    effort_filter = effort.strip().lower() if effort else None

    orch_count = sum(1 for j in jobs if _is_orchestration(j))
    finished_work = [j for j in jobs if not _is_orchestration(j) and _is_finished(j, now) and job_weighted_units(j) is not None]

    warnings: list[str] = []
    if provider and not prov_filter:
        warnings.append(f"Unknown provider {provider!r}; use claude, codex, or gemini.")

    # Determine which (provider, model) pairs to forecast.
    candidates = finished_work
    if prov_filter:
        candidates = [j for j in candidates if j.get("provider") == prov_filter]
    if project_filter:
        pf = project_filter.lower()
        proj_hits = [j for j in candidates if str(j.get("project") or "").strip().lower() == pf]
        if proj_hits:
            candidates = proj_hits
            warnings.append(
                f"Showing models seen in project {project_filter!r}; each forecast still uses "
                "all finished jobs for that model (model + project did not beat model alone in backtesting)."
            )
        else:
            warnings.append(f"No past finished jobs matched project {project_filter!r}.")
            if not model_filter and not prov_filter:
                candidates = []
    if effort_filter:
        eff_hits = [j for j in candidates if str(j.get("effort") or "").strip().lower() == effort_filter]
        if eff_hits:
            candidates = eff_hits
            warnings.append(
                f"Showing models seen at effort {effort_filter!r}; each forecast still uses "
                "all finished jobs for that model (splitting by effort did not beat model alone in backtesting)."
            )
        else:
            warnings.append(f"No past finished jobs matched effort {effort_filter!r}.")
            if not model_filter and not prov_filter:
                candidates = []
    if model_filter:
        mf = model_filter.lower()
        exact_m = [j for j in candidates if str(j.get("model") or "").strip().lower() == mf]
        partial_m = exact_m or [j for j in candidates if mf in str(j.get("model") or "").strip().lower()]
        if partial_m:
            candidates = partial_m
        elif prov_filter:
            # Unknown/brand-new model with known provider: fall back to provider history!
            candidates = [{"provider": prov_filter, "model": model_filter}]
        else:
            warnings.append(f"No past finished jobs matched model {model_filter!r}. Pass --provider to fall back to that provider's history.")
            candidates = []

    pairs = sorted({(str(j["provider"]), str(j.get("model") or "unknown")) for j in candidates})
    forecasts: list[dict[str, Any]] = []
    for prov, mdl in pairs:
        cli_key = JOB_TO_CLI_PROVIDER.get(prov)
        if not cli_key:
            continue
        fc = forecast_for_model(
            jobs,
            prov,
            mdl,
            readings=readings_by_prov.get(cli_key) or [],
            plan_entry=plan_by_job_prov.get(prov),
            now=now,
            project_filter=project_filter,
            effort_filter=effort_filter,
        )
        if fc:
            forecasts.append(fc)

    # Sort by provider then most jobs first.
    forecasts.sort(key=lambda f: (f["provider"], -f["n_model"], -f["n_past"], f["model"]))

    # Track record: recorded at the time vs looked at afterwards.
    saved, damaged = load_forecasts(data_dir)
    actual_by_id = {
        str(j["job_id"]): u
        for j in finished_work
        if j.get("job_id") and (u := job_weighted_units(j)) is not None
    }
    recorded = score_records(saved, actual_by_id)
    recorded["saved_total"] = len(saved)
    recorded["damaged_lines"] = damaged
    replayed = replay_track_record(jobs, now=now)

    efficiency = build_efficiency(jobs, readings_by_prov, reviews, now=now)
    return {
        "rule": RULE_NAME,
        "rule_note": RULE_NOTE,
        "min_jobs": MIN_GROUP,
        "orchestration_excluded": orch_count,
        "warnings": warnings,
        "forecasts": forecasts,
        "efficiency": efficiency,
        "track_record": {
            "recorded": recorded,
            "replayed": replayed,
        },
    }


def _track_line(label: str, s: dict[str, Any]) -> str:
    n = int(s.get("n") or 0)
    if n == 0:
        return f"  {label}: no scored forecasts yet."
    caution = " (too few to judge)" if s.get("too_few") else ""
    base = ""
    if s.get("baseline_miss_factor") is not None:
        base = (
            f" vs plain provider median usually within {s['baseline_miss_factor']:.2f} times"
            f" ({s['baseline_in_range_pct']:.0f}% inside its range)"
        )
    return (
        f"  {label}: {n} jobs, usually within {s['miss_factor']:.2f} times, "
        f"{s['in_range_pct']:.0f}% inside the likely range (8 in 10 past jobs){base}{caution}."
    )


def forecast_lines(data: dict[str, Any]) -> list[str]:
    out = [
        "Forecast for the next job (estimates; session share accounts for cache reads counting less than new text)",
        f"  Rule: {data['rule_note']}",
    ]
    if data.get("orchestration_excluded"):
        out.append(f"  Orchestration threads kept separate: {data['orchestration_excluded']}.")
    for w in data.get("warnings") or []:
        out.append(f"  Note: {w}")

    fcs = data.get("forecasts") or []
    if not fcs:
        out.append("  No matching past finished jobs to forecast from yet.")
    else:
        for f in fcs:
            out.append(f"{f['provider_label']} — {f['model']}:")
            if f["too_few"]:
                out.append(f"  Too few finished jobs to forecast ({f['basis_text']}).")
                continue
            if f["calibrated"] and f["pct_med"] is not None:
                out.append(
                    f"  Share of a session (est.): usually ~{_fmt_pct(f['pct_med'])}, "
                    f"likely range {_fmt_pct(f['pct_low'])} to {_fmt_pct(f['pct_high'])}"
                )
            else:
                out.append("  Share of a session: no reading to calibrate from yet")
            raw = f.get("raw")
            if raw:
                out.append(
                    f"  Tokens (all types summed): usually {_fmt_tok(raw['median_total'])}, "
                    f"likely range {_fmt_tok(raw['low_total'])}-{_fmt_tok(raw['high_total'])} "
                    f"(typical split: {_fmt_tok(raw['median_input'])} in, "
                    f"{_fmt_tok(raw['median_cache_read'])} cache read, "
                    f"{_fmt_tok(raw['median_cache_write'])} cache write, "
                    f"{_fmt_tok(raw['median_output'])} out)"
                )
            out.append(f"  Based on: {f['basis_text']}.")
            fit = f.get("fit") or {}
            if fit.get("text"):
                out.append(f"  Fits now: {fit['text']}")
            if fit.get("note"):
                out.append(f"  Provider note: {fit['note']}")

    # Efficiency section.
    eff = data.get("efficiency") or {}
    rows = eff.get("rows") or []
    out.append("Efficiency from past merged/useful jobs:")
    out.append(f"  {eff.get('note', '')}")
    if not rows:
        out.append("  No finished merged or useful jobs yet.")
    else:
        for r in rows:
            eff_lbl = r["effort"] or "unspecified"
            if r["too_few"]:
                out.append(f"  {r['provider_label']} / {r['model']} ({eff_lbl}): {r['jobs']} jobs — too few to judge.")
                continue
            tok_s = f"{_fmt_tok(r['med_raw_total'])} tokens" if r.get("med_raw_total") is not None else "no token count"
            pct_s = f"~{_fmt_pct(r['med_pct'])} of a session (est.)" if r["med_pct"] is not None else "no session % yet"
            rev_s = ""
            if r["reviewed"] > 0:
                few_r = " (too few to judge)" if r["review_too_few"] else ""
                rev_s = f"; reviews: {r['clean']}/{r['reviewed']} no fault{few_r}"
            out.append(
                f"  {r['provider_label']} / {r['model']} ({eff_lbl}): {r['jobs']} jobs, "
                f"usually {tok_s}, {pct_s}{rev_s}"
            )
        for mo in eff.get("model_only_reviews") or []:
            few_r = " (too few to judge)" if mo["too_few"] else ""
            out.append(
                f"  Note on reviews for {mo['review_label']}: effort not recorded in reviews, "
                f"{mo['clean']}/{mo['reviewed']} no fault across {mo['model']}{few_r}."
            )
        for um in eff.get("unmatched_reviews") or []:
            out.append(
                f"  Unmatched reviews for {um['review_label']}: {um['clean']}/{um['reviewed']} no fault "
                "(no unique matching job model id)."
            )

    # Track record section.
    tr = data.get("track_record") or {}
    rec = tr.get("recorded") or {}
    rep = tr.get("replayed") or {}
    out.append("Track record:")
    out.append(_track_line("Recorded at the time", rec))
    if rec.get("damaged_lines"):
        out.append(f"  Warning: {rec['damaged_lines']} unreadable line(s) skipped in {FORECASTS_FILE}.")
    out.append(_track_line("Looked at afterwards (rebuilt from dated logs)", rep))
    return out


def forecast_main(argv: list[str], default_data_dir: Path) -> int:
    """Entry point for `python -m usagenotes forecast`."""
    from .__main__ import _parse_now, load_snapshot
    from .plan import _safe_print

    fp = argparse.ArgumentParser(
        prog="python -m usagenotes forecast",
        description="Predict token use for the next job, show past efficiency, and check forecast accuracy.",
    )
    fp.add_argument("--project", default=None, help="Filter to models seen on this project")
    fp.add_argument("--model", default=None, help="Filter to a model name (exact or substring)")
    fp.add_argument("--provider", default=None, help="Filter to claude, codex, or gemini")
    fp.add_argument("--effort", default=None, help="Filter to models seen at this effort level")
    fp.add_argument("--days", type=int, default=30, help="Lookback window in days (default: 30)")
    fp.add_argument("--json", action="store_true", help="Print JSON output")
    fp.add_argument("--data-dir", type=Path, default=default_data_dir)
    home = Path.home()
    fp.add_argument("--claude-dir", type=Path, default=home / ".claude" / "projects")
    fp.add_argument("--codex-dir", type=Path, default=home / ".codex")
    fp.add_argument("--t3-dir", type=Path, default=home / ".t3" / "userdata")
    fp.add_argument("--gemini-dir", type=Path, default=home / ".gemini" / "antigravity")
    fp.add_argument("--now", default=None, help=argparse.SUPPRESS)
    args = fp.parse_args(argv)
    now = _parse_now(args.now)

    snapshot, _ = load_snapshot(args, now, gh_enabled=False, include_reviews=True)
    readings_by_prov = snapshot.get("_readings_by_prov") or {}
    from .reviews import load_reviews

    reviews = load_reviews(args.data_dir)
    record_forecasts(args.data_dir, snapshot["jobs"], readings_by_prov, now)
    fc = build_forecast_report(
        snapshot["jobs"],
        readings_by_prov,
        snapshot["plan"],
        reviews,
        args.data_dir,
        now,
        provider=args.provider,
        model=args.model,
        project=args.project,
        effort=args.effort,
    )
    if args.json:
        print(json.dumps(fc, indent=2))
    else:
        _safe_print("\n".join(forecast_lines(fc)))
    return 0
