"""Re-reading cost breakdown, chat-size analysis, and compaction what-if estimates."""

from __future__ import annotations

import collections
import statistics
from typing import Any

# Relative API-equivalent price weights (new input = 1.0x).
# Subscriptions do not bill strictly by these weights; they are an approximation.
COST_RATIOS: dict[str, dict[str, Any]] = {
    "claude": {
        "input": 1.0,
        "cache_read": 0.1,
        "cache_write_5m": 1.25,
        "cache_write_1h": 2.0,
        "cache_write_other": 2.0,
        "output": 5.0,
        "model_weighted": True,
        "note": (
            "Approximate API list-price weights (1x new input, 0.1x cache read, "
            "1.25x 5-minute cache write, 2x 1-hour cache write, 5x output), "
            "weighted by model family (opus 1.0, fable 2.0, sonnet 0.6, haiku 0.2). "
            "This is an approximation of how a subscription counts, not exact billing."
        ),
    },
    "codex": {
        "input": 1.0,
        "cache_read": 0.1,
        "cache_write_5m": 1.25,
        "cache_write_1h": 2.0,
        "cache_write_other": 1.5,
        "output": 4.0,
        "model_weighted": False,
        "note": (
            "Approximate relative price weights (1x new input, 0.1x cache read, "
            "1.5x cache write when logged, 4x output). "
            "This is an approximation of how a subscription counts, not exact billing."
        ),
    },
    "antigravity": {
        "input": 1.0,
        "cache_read": 0.1,
        "cache_write_5m": 1.25,
        "cache_write_1h": 2.0,
        "cache_write_other": 1.5,
        "output": 4.0,
        "model_weighted": False,
        "note": (
            "Approximate relative price weights (1x new input, 0.1x cache read, "
            "1.5x cache write when logged, 4x output). "
            "The Gemini percentage is not saved in the files read here; this is an approximation."
        ),
    },
}

CLAUDE_MODEL_WEIGHT = {"opus": 1.0, "fable": 2.0, "sonnet": 0.6, "haiku": 0.2}

SIZE_BUCKETS: tuple[tuple[str, int, int | None], ...] = (
    ("under 100k", 0, 100_000),
    ("100k to 200k", 100_000, 200_000),
    ("200k to 400k", 200_000, 400_000),
    ("over 400k", 400_000, None),
)

COMPACTION_THRESHOLDS: tuple[int, ...] = (150_000, 200_000, 300_000)

# Optimistic vs conservative summary assumptions to form a range, never a single number.
_COMPACT_LOW = {
    "summary_tokens": 8_000,
    "cold_summary_read": False,  # Read context at cache_read rate when summarizing
}
_COMPACT_HIGH = {
    "summary_tokens": 25_000,
    "cold_summary_read": True,  # Worst case: read context at new_input rate when summarizing
}

WHAT_IF_METHOD_NOTE = (
    "Replays each chat's own context timeline step by step (keeping subagents separate). "
    "Whenever the simulated context passes the threshold (150k, 200k, or 300k) and exceeds "
    "the starting text plus summary size, a compaction triggers: we add the cost of reading "
    "the context to summarize, outputting the summary, and writing the compacted prompt to cache, "
    "then keep the summary tokens in context so every later step pays to re-read them. "
    "The range brackets optimistic (8k summary, warm cache read at 0.1x) to conservative "
    "(25k summary, cold cache read at 1.0x). Assumes shortening causes no extra retries or quality loss."
)


def format_what_if_effect(savings_low_pct: float, savings_high_pct: float, *, decimals: int = 1) -> str:
    """Turn savings percentages (positive = cheaper, negative = costlier) into plain English."""
    lo_sav = round(float(savings_low_pct), decimals)
    hi_sav = round(float(savings_high_pct), decimals)
    if lo_sav == 0.0 and hi_sav == 0.0:
        return "no change"
    # Cost change = -savings: positive cost change means MORE expensive.
    cost_lo = -hi_sav
    cost_hi = -lo_sav
    fmt = f"{{:.{decimals}f}}%"
    if cost_lo >= 0:
        a, b = fmt.format(abs(cost_lo)), fmt.format(abs(cost_hi))
        return f"{a} more" if a == b else f"{a} to {b} more"
    if cost_hi <= 0:
        a, b = fmt.format(abs(cost_hi)), fmt.format(abs(cost_lo))
        return f"{a} less" if a == b else f"{a} to {b} less"
    return f"{fmt.format(abs(cost_lo))} less to {fmt.format(abs(cost_hi))} more"


def claude_weight(model: str) -> float:
    low = (model or "").lower()
    return next((v for name, v in CLAUDE_MODEL_WEIGHT.items() if name in low), 1.0)


def claude_cache_write_weighted_tokens(cc: int, cc_5m: int = 0, cc_1h: int = 0) -> float:
    """Price-weighted Claude cache-write tokens (1.25x 5-min, 2.0x 1-hour, 2.0x unsplit)."""
    if cc <= 0:
        return 0.0
    r = COST_RATIOS["claude"]
    if (cc_5m > 0 or cc_1h > 0) and (cc_5m + cc_1h) <= cc:
        c_other = cc - cc_5m - cc_1h
        return cc_5m * r["cache_write_5m"] + cc_1h * r["cache_write_1h"] + c_other * r["cache_write_other"]
    return cc * r["cache_write_other"]


def step_token_costs(
    *,
    provider: str,
    inp: int,
    cr: int,
    cc: int,
    out: int,
    cc_5m: int = 0,
    cc_1h: int = 0,
    weight: float = 1.0,
) -> dict[str, float]:
    """Return weighted approximate cost components (in million-input-equivalent units)."""
    r = COST_RATIOS[provider]
    has_split = (cc_5m > 0 or cc_1h > 0) and (cc_5m + cc_1h) <= cc
    if has_split:
        c5 = cc_5m
        c1h = cc_1h
        c_other = max(0, cc - c5 - c1h)
    else:
        c5 = 0
        c1h = 0
        c_other = cc
    scale = weight / 1e6
    return {
        "new_input": inp * r["input"] * scale,
        "cache_read": cr * r["cache_read"] * scale,
        "cache_write_5m": c5 * r["cache_write_5m"] * scale,
        "cache_write_1h": c1h * r["cache_write_1h"] * scale,
        "cache_write_other": c_other * r["cache_write_other"] * scale,
        "output": out * r["output"] * scale,
    }


def _bucket_label(ctx_tokens: int) -> str:
    for label, lo, hi in SIZE_BUCKETS:
        if ctx_tokens >= lo and (hi is None or ctx_tokens < hi):
            return label
    return SIZE_BUCKETS[-1][0]


def _step_cost_total(
    r_in: float,
    r_cr: float,
    r_c5: float,
    r_c1h: float,
    r_co: float,
    r_out: float,
    inp: int,
    cr: int,
    cc: int,
    out: int,
    cc_5m: int,
    cc_1h: int,
    scale: float,
) -> float:
    if (cc_5m > 0 or cc_1h > 0) and (cc_5m + cc_1h) <= cc:
        c_other = cc - cc_5m - cc_1h
        return (inp * r_in + cr * r_cr + cc_5m * r_c5 + cc_1h * r_c1h + c_other * r_co + out * r_out) * scale
    return (inp * r_in + cr * r_cr + cc * r_co + out * r_out) * scale


def _simulate_compaction_stream(
    steps: list[dict[str, Any]],
    *,
    provider: str,
    threshold: int,
    summary_tokens: int,
    cold_summary_read: bool,
) -> dict[str, float]:
    """Replay one context window stream under compaction threshold T."""
    r = COST_RATIOS[provider]
    if not steps:
        return {"sim_cost": 0.0, "summary_cost": 0.0, "summary_reread": 0.0, "compactions": 0.0}

    r_in = float(r["input"])
    r_cr = float(r["cache_read"])
    r_c5 = float(r["cache_write_5m"])
    r_c1h = float(r["cache_write_1h"])
    r_co = float(r["cache_write_other"])
    r_out = float(r["output"])
    read_rate = r_in if cold_summary_read else r_cr

    # First real (ctx > 0) step determines the starting context floor.
    base_ctx = 0
    for s in steps:
        c = s["ctx"]
        if c > 0:
            base_ctx = c
            break
    if base_ctx <= 0:
        return {"sim_cost": 0.0, "summary_cost": 0.0, "summary_reread": 0.0, "compactions": 0.0}
    # Dominant cache-write rate for this stream (1h if >= 50% of writes were 1h).
    tot_5m = sum(s["cc_5m"] for s in steps)
    tot_1h = sum(s["cc_1h"] for s in steps)
    if tot_1h > 0 and tot_1h >= tot_5m:
        write_ratio = r_c1h
    elif tot_5m > 0:
        write_ratio = r_c5
    else:
        write_ratio = r_co

    saved = 0
    active_summary = 0
    prev_raw_ctx = base_ctx
    sim_cost = 0.0
    summary_cost = 0.0
    summary_reread = 0.0
    compactions = 0
    new_ctx = base_ctx + summary_tokens
    can_compact = new_ctx < threshold

    for i, s in enumerate(steps):
        raw_ctx = s["ctx"]
        inp = s["input"]
        cr = s["cache_read"]
        cc = s["cache_create"]
        cc_5m = s["cc_5m"]
        cc_1h = s["cc_1h"]
        out = s["output"]
        scale = s["weight"] / 1e6

        # Ignore zero-context synthetic/placeholder rows when tracking compaction state.
        if raw_ctx <= 0:
            sim_cost += _step_cost_total(r_in, r_cr, r_c5, r_c1h, r_co, r_out, inp, cr, cc, out, cc_5m, cc_1h, scale)
            continue

        # If the log itself already compacted (sharp drop > 30% and > 50k tokens),
        # reset simulated savings so we do not double-count compaction.
        if i > 0 and prev_raw_ctx > 0 and raw_ctx < prev_raw_ctx * 0.7 and (prev_raw_ctx - raw_ctx) > 50_000:
            saved = 0
            active_summary = 0
            if raw_ctx < base_ctx:
                base_ctx = raw_ctx
                new_ctx = base_ctx + summary_tokens
                can_compact = new_ctx < threshold
        prev_raw_ctx = raw_ctx

        min_floor = base_ctx + active_summary
        if raw_ctx < min_floor:
            min_floor = raw_ctx
        sim_ctx = raw_ctx - saved
        if sim_ctx < min_floor:
            sim_ctx = min_floor

        if i > 0 and sim_ctx > threshold and can_compact:
            # Trigger compaction before this step (strictly reduces context below threshold).
            c_make = (sim_ctx * read_rate + summary_tokens * r_out + new_ctx * write_ratio) * scale
            summary_cost += c_make
            sim_cost += c_make
            compactions += 1
            saved = raw_ctx - new_ctx if raw_ctx > new_ctx else 0
            active_summary = summary_tokens
            sim_ctx = new_ctx

        # Apply saved reduction to cache_read first (old history), then cache_create.
        removed = raw_ctx - sim_ctx if raw_ctx > sim_ctx else 0
        rem_from_cr = cr if cr < removed else removed
        sim_cr = cr - rem_from_cr
        rem_left = removed - rem_from_cr
        rem_from_cc = cc if cc < rem_left else rem_left
        sim_cc = cc - rem_from_cc

        # Adjust 5m/1h proportionally if split exists.
        if cc > 0 and (cc_5m + cc_1h) > 0:
            frac = sim_cc / cc
            sim_5m = int(round(cc_5m * frac))
            sim_1h = sim_cc - sim_5m if sim_cc > sim_5m else 0
        else:
            sim_5m = 0
            sim_1h = 0

        sim_cost += _step_cost_total(r_in, r_cr, r_c5, r_c1h, r_co, r_out, inp, sim_cr, sim_cc, out, sim_5m, sim_1h, scale)

        if active_summary > 0:
            rr_toks = sim_cr if sim_cr < active_summary else active_summary
            summary_reread += rr_toks * r_cr * scale

    return {
        "sim_cost": sim_cost,
        "summary_cost": summary_cost,
        "summary_reread": summary_reread,
        "compactions": float(compactions),
    }


def analyze_rereading_provider(
    provider: str,
    steps: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compute Part A re-reading metrics for one provider from normalized step dicts.

    Each step dict has keys: ts, session_id, is_subagent, title, project, model,
    input, cache_read, cache_create, output, cc_5m, cc_1h.
    """
    r = COST_RATIOS[provider]
    if not steps:
        return {
            "available": False,
            "provider": provider,
            "steps": 0,
            "chats": 0,
            "total_cost": 0.0,
            "ratios": r,
            "token_shares": [],
            "has_cache_write_split": False,
            "has_cache_write": False,
            "by_chat_size": [],
            "starting_text": None,
            "top_chats": [],
            "what_if": [],
            "what_if_method": WHAT_IF_METHOD_NOTE,
        }

    # Normalize & compute per-step context size and weight.
    norm_steps: list[dict[str, Any]] = []
    for s in steps:
        inp = int(s.get("input") or 0)
        cr = int(s.get("cache_read") or 0)
        cc = int(s.get("cache_create") or 0)
        out = int(s.get("output") or 0)
        cc_5m = int(s.get("cc_5m") or 0)
        cc_1h = int(s.get("cc_1h") or 0)
        w = claude_weight(str(s.get("model") or "")) if r["model_weighted"] else 1.0
        norm_steps.append(
            {
                "ts": float(s.get("ts") or 0.0),
                "session_id": str(s.get("session_id") or "unknown"),
                "stream_id": str(s.get("stream_id") or s.get("session_id") or "unknown"),
                "is_subagent": bool(s.get("is_subagent", False)),
                "title": str(s.get("title") or "untitled"),
                "project": str(s.get("project") or "Unknown"),
                "model": str(s.get("model") or "unknown"),
                "input": inp,
                "cache_read": cr,
                "cache_create": cc,
                "output": out,
                "cc_5m": cc_5m,
                "cc_1h": cc_1h,
                "ctx": inp + cr + cc,
                "weight": w,
            }
        )

    bucket_data: dict[str, dict[str, float]] = {
        label: {"steps": 0.0, "cache_read_tokens": 0.0, "cache_read_cost": 0.0}
        for label, _, _ in SIZE_BUCKETS
    }
    chat_agg: dict[str, dict[str, Any]] = {}
    streams: dict[tuple[str, bool, str], list[dict[str, Any]]] = collections.defaultdict(list)

    r_in = float(r["input"])
    r_cr = float(r["cache_read"])
    r_c5 = float(r["cache_write_5m"])
    r_c1h = float(r["cache_write_1h"])
    r_co = float(r["cache_write_other"])
    r_out = float(r["output"])

    tot_new = tot_cr = tot_c5 = tot_c1h = tot_co = tot_out = 0
    cost_new = cost_cr = cost_c5 = cost_c1h = cost_co = cost_out = 0.0
    total_cost = 0.0
    total_cr_cost = 0.0
    saw_split = False
    saw_cc = False

    for s in norm_steps:
        inp, cr, cc, out = s["input"], s["cache_read"], s["cache_create"], s["output"]
        cc_5m, cc_1h = s["cc_5m"], s["cc_1h"]
        if cc > 0:
            saw_cc = True
        has_split = (cc_5m > 0 or cc_1h > 0) and (cc_5m + cc_1h) <= cc
        if has_split:
            saw_split = True
            c5 = cc_5m
            c1h = cc_1h
            c_other = cc - c5 - c1h
        else:
            c5 = 0
            c1h = 0
            c_other = cc

        scale = s["weight"] / 1e6
        c_new = inp * r_in * scale
        c_cr = cr * r_cr * scale
        c_c5 = c5 * r_c5 * scale
        c_c1h = c1h * r_c1h * scale
        c_co = c_other * r_co * scale
        c_out = out * r_out * scale
        total_cost += c_new + c_cr + c_c5 + c_c1h + c_co + c_out
        total_cr_cost += c_cr

        tot_new += inp
        tot_cr += cr
        tot_c5 += c5
        tot_c1h += c1h
        tot_co += c_other
        tot_out += out

        cost_new += c_new
        cost_cr += c_cr
        cost_c5 += c_c5
        cost_c1h += c_c1h
        cost_co += c_co
        cost_out += c_out

        ctx = s["ctx"]
        if ctx < 100_000:
            blabel = "under 100k"
        elif ctx < 200_000:
            blabel = "100k to 200k"
        elif ctx < 400_000:
            blabel = "200k to 400k"
        else:
            blabel = "over 400k"
        bd = bucket_data[blabel]
        bd["steps"] += 1
        bd["cache_read_tokens"] += cr
        bd["cache_read_cost"] += c_cr

        sid = s["session_id"]
        ca = chat_agg.get(sid)
        if ca is None:
            ca = {
                "session_id": sid,
                "title": s["title"],
                "project": s["project"],
                "steps": 0,
                "max_size": 0,
                "cache_read_tokens": 0,
                "cache_read_cost": 0.0,
            }
            chat_agg[sid] = ca
        ca["steps"] += 1
        if ctx > ca["max_size"]:
            ca["max_size"] = ctx
        ca["cache_read_tokens"] += cr
        ca["cache_read_cost"] += c_cr
        if not s["is_subagent"] and s["title"] and s["title"] != sid[:8]:
            ca["title"] = s["title"]
        if s["project"] and s["project"] != "Unknown":
            ca["project"] = s["project"]

        streams[(sid, s["is_subagent"], s["stream_id"])].append(s)

    tok_totals = {
        "new_input": tot_new,
        "cache_read": tot_cr,
        "cache_write_5m": tot_c5,
        "cache_write_1h": tot_c1h,
        "cache_write_other": tot_co,
        "output": tot_out,
    }
    cost_totals = {
        "new_input": cost_new,
        "cache_read": cost_cr,
        "cache_write_5m": cost_c5,
        "cache_write_1h": cost_c1h,
        "cache_write_other": cost_co,
        "output": cost_out,
    }

    # Sort each context stream chronologically.
    for st in streams.values():
        st.sort(key=lambda x: x["ts"])

    # Token cost shares.
    token_order: list[tuple[str, str, float]] = [
        ("new_input", "New input", float(r["input"])),
        ("cache_read", "Cache read", float(r["cache_read"])),
    ]
    if saw_split:
        token_order.append(("cache_write_5m", "Cache write (5-min)", float(r["cache_write_5m"])))
        token_order.append(("cache_write_1h", "Cache write (1-hour)", float(r["cache_write_1h"])))
        if tok_totals["cache_write_other"] > 0:
            token_order.append(("cache_write_other", "Cache write (unsplit)", float(r["cache_write_other"])))
    else:
        token_order.append(("cache_write_other", "Cache write (not split)" if saw_cc else "Cache write", float(r["cache_write_other"])))
    token_order.append(("output", "Output", float(r["output"])))

    token_shares = [
        {
            "key": key,
            "label": label,
            "ratio": ratio,
            "tokens": int(tok_totals[key]),
            "cost": round(cost_totals[key], 4),
            "share_pct": round((100.0 * cost_totals[key] / total_cost) if total_cost > 0 else 0.0, 1),
        }
        for key, label, ratio in token_order
    ]

    # Re-reading by chat size at that step.
    by_chat_size = []
    for label, _, _ in SIZE_BUCKETS:
        bd = bucket_data[label]
        by_chat_size.append(
            {
                "label": label,
                "steps": int(bd["steps"]),
                "cache_read_tokens": int(bd["cache_read_tokens"]),
                "cache_read_cost": round(bd["cache_read_cost"], 4),
                "share_pct": round((100.0 * bd["cache_read_cost"] / total_cr_cost) if total_cr_cost > 0 else 0.0, 1),
            }
        )

    # Starting text size (first step of each chat) and its share of all re-reading.
    main_first_sizes: list[int] = []
    all_first_sizes: list[int] = []
    starting_reread_cost = 0.0
    for (_, is_sub, _), st in streams.items():
        if not st:
            continue
        nz_idx = next((idx for idx, item in enumerate(st) if int(item["ctx"]) > 0), None)
        if nz_idx is None:
            continue
        start_sz = int(st[nz_idx]["ctx"])
        all_first_sizes.append(start_sz)
        if not is_sub:
            main_first_sizes.append(start_sz)
        for s in st[nz_idx + 1 :]:
            if s["cache_read"] > 0:
                rr = min(s["cache_read"], start_sz)
                starting_reread_cost += rr * float(r["cache_read"]) * (s["weight"] / 1e6)

    basis_sizes = main_first_sizes if main_first_sizes else all_first_sizes
    scope_label = "main chats" if main_first_sizes and len(main_first_sizes) != len(all_first_sizes) else "chats"
    starting_text = {
        "median_tokens": int(round(statistics.median(basis_sizes))) if basis_sizes else 0,
        "min_tokens": min(basis_sizes) if basis_sizes else 0,
        "max_tokens": max(basis_sizes) if basis_sizes else 0,
        "chats_counted": len(basis_sizes),
        "scope": scope_label,
        "reread_cost": round(starting_reread_cost, 4),
        "share_of_rereading_pct": round(
            (100.0 * starting_reread_cost / total_cr_cost) if total_cr_cost > 0 else 0.0, 1
        ),
        "note": (
            "First step prompt size (input + cache read + cache write) of each chat; "
            "counts up to that size of every later cache read as starting text read again "
            "(already inside cache read, not extra)."
            + (" Share includes subagents' starting text." if scope_label == "main chats" else "")
        ),
    }

    # Top 10 chats with most re-reading.
    sorted_chats = sorted(chat_agg.values(), key=lambda c: c["cache_read_cost"], reverse=True)[:10]
    top_chats = [
        {
            "session_id": c["session_id"],
            "title": c["title"],
            "project": c["project"],
            "steps": int(c["steps"]),
            "max_size": int(c["max_size"]),
            "cache_read_tokens": int(c["cache_read_tokens"]),
            "cache_read_cost": round(c["cache_read_cost"], 4),
            "share_of_rereading_pct": round(
                (100.0 * c["cache_read_cost"] / total_cr_cost) if total_cr_cost > 0 else 0.0, 1
            ),
        }
        for c in sorted_chats
    ]

    # What-if compaction estimates at 150k, 200k, 300k (range, not one number).
    what_if: list[dict[str, Any]] = []
    for thresh in COMPACTION_THRESHOLDS:
        opt_tot = {"sim_cost": 0.0, "summary_cost": 0.0, "summary_reread": 0.0, "compactions": 0.0}
        con_tot = {"sim_cost": 0.0, "summary_cost": 0.0, "summary_reread": 0.0, "compactions": 0.0}
        for st in streams.values():
            res_opt = _simulate_compaction_stream(
                st,
                provider=provider,
                threshold=thresh,
                summary_tokens=_COMPACT_LOW["summary_tokens"],
                cold_summary_read=_COMPACT_LOW["cold_summary_read"],
            )
            res_con = _simulate_compaction_stream(
                st,
                provider=provider,
                threshold=thresh,
                summary_tokens=_COMPACT_HIGH["summary_tokens"],
                cold_summary_read=_COMPACT_HIGH["cold_summary_read"],
            )
            for k in opt_tot:
                opt_tot[k] += res_opt[k]
                con_tot[k] += res_con[k]

        low_cost = min(opt_tot["sim_cost"], con_tot["sim_cost"])
        high_cost = max(opt_tot["sim_cost"], con_tot["sim_cost"])
        if total_cost > 0:
            sav_low = round(100.0 * (total_cost - high_cost) / total_cost, 1)
            sav_high = round(100.0 * (total_cost - low_cost) / total_cost, 1)
        else:
            sav_low = 0.0
            sav_high = 0.0

        what_if.append(
            {
                "threshold": thresh,
                "label": f"{thresh // 1000}k",
                "baseline_cost": round(total_cost, 4),
                "cost_low": round(low_cost, 4),
                "cost_high": round(high_cost, 4),
                "savings_low_pct": sav_low,
                "savings_high_pct": sav_high,
                "compactions_low": int(min(opt_tot["compactions"], con_tot["compactions"])),
                "compactions_high": int(max(opt_tot["compactions"], con_tot["compactions"])),
                "summary_cost_low": round(min(opt_tot["summary_cost"], con_tot["summary_cost"]), 4),
                "summary_cost_high": round(max(opt_tot["summary_cost"], con_tot["summary_cost"]), 4),
                "summary_reread_low": round(min(opt_tot["summary_reread"], con_tot["summary_reread"]), 4),
                "summary_reread_high": round(max(opt_tot["summary_reread"], con_tot["summary_reread"]), 4),
            }
        )

    return {
        "available": True,
        "provider": provider,
        "steps": len(norm_steps),
        "chats": len(chat_agg),
        "context_windows": len(streams),
        "total_cost": round(total_cost, 4),
        "total_cache_read_cost": round(total_cr_cost, 4),
        "cache_read_share_pct": round((100.0 * total_cr_cost / total_cost) if total_cost > 0 else 0.0, 1),
        "ratios": r,
        "token_shares": token_shares,
        "has_cache_write_split": saw_split,
        "has_cache_write": saw_cc,
        "by_chat_size": by_chat_size,
        "starting_text": starting_text,
        "top_chats": top_chats,
        "what_if": what_if,
        "what_if_method": WHAT_IF_METHOD_NOTE,
    }


def analyze_rereading(
    *,
    claude_msgs: list[dict[str, Any]],
    codex_recs: list[dict[str, Any]],
    gemini_data: dict[str, Any],
    job_by_sess: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Run Part A re-reading analysis for all three providers."""
    gemini_steps: list[dict[str, Any]] = []
    for row in gemini_data.get("steps") or []:
        if not isinstance(row, (list, tuple)) or len(row) < 7:
            continue
        ts_s, sid, model, inp, cr, cc, out_tok = row[:7]
        j = job_by_sess.get(str(sid))
        title = (j.get("title") if j else None) or f"antigravity-{str(sid).replace('-', '')[-8:]}"
        proj = (j.get("project") if j else None) or "Unknown"
        gemini_steps.append(
            {
                "ts": ts_s,
                "session_id": sid,
                "is_subagent": False,
                "title": title,
                "project": proj,
                "model": model,
                "input": inp,
                "cache_read": cr,
                "cache_create": cc,
                "output": out_tok,
                "cc_5m": 0,
                "cc_1h": 0,
            }
        )

    return {
        "claude": analyze_rereading_provider("claude", claude_msgs),
        "codex": analyze_rereading_provider("codex", codex_recs),
        "antigravity": analyze_rereading_provider("antigravity", gemini_steps),
    }
