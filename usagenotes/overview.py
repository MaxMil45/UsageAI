"""Plain-English 'Where your tokens are going' overview for CLI and HTML report.

Builds a non-overlapping, honestly labelled summary directly from data the
snapshot already computes (rereading, actions, where). Never adds different
providers or overlapping slices together.
"""

from __future__ import annotations

import html
from typing import Any

from .actions import MIN_CHATS as ACTION_MIN_CHATS

_PROVIDERS: tuple[tuple[str, str, str, str], ...] = (
    ("claude", "Claude", "claude_period", "actions"),
    ("codex", "ChatGPT / Codex", "codex_period", ""),
    ("antigravity", "Gemini / Antigravity", "gemini_period", "gemini_actions"),
)


def _esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""), quote=True)


def _fmt_tok(n: int) -> str:
    if n >= 1_000_000_000:
        return f"{n / 1e9:.2f}B"
    if n >= 1_000_000:
        return f"{n / 1e6:.1f}M"
    if n >= 1_000:
        return f"{n / 1e3:.0f}k"
    return str(n)


def _mini_bar(pct: float) -> str:
    w = max(0.0, min(100.0, float(pct)))
    return f'<span class="mini-bar"><span style="width:{w:.1f}%"></span></span>'


def _group_token_shares(rr: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Collapse cache-write subtypes into one clean bucket for quick scanning."""
    by_key: dict[str, dict[str, Any]] = {
        str(s.get("key") or ""): s for s in (rr.get("token_shares") or [])
    }
    raw_new = int((by_key.get("new_input") or {}).get("tokens") or 0)
    raw_cr = int((by_key.get("cache_read") or {}).get("tokens") or 0)
    raw_cw = sum(
        int((by_key.get(k) or {}).get("tokens") or 0)
        for k in ("cache_write_5m", "cache_write_1h", "cache_write_other")
    )
    raw_out = int((by_key.get("output") or {}).get("tokens") or 0)

    sh_new = float((by_key.get("new_input") or {}).get("share_pct") or 0.0)
    sh_cr = float((by_key.get("cache_read") or {}).get("share_pct") or 0.0)
    sh_cw = sum(
        float((by_key.get(k) or {}).get("share_pct") or 0.0)
        for k in ("cache_write_5m", "cache_write_1h", "cache_write_other")
    )
    sh_out = float((by_key.get("output") or {}).get("share_pct") or 0.0)

    items = [
        {"label": "Re-reading old chat history (cache reads)", "tokens": raw_cr, "share_pct": round(sh_cr, 1)},
    ]
    if rr.get("has_cache_write") or raw_cw > 0:
        items.append({"label": "Saving new text for later (cache writes)", "tokens": raw_cw, "share_pct": round(sh_cw, 1)})
    items.append({"label": "Replies and thinking (output)", "tokens": raw_out, "share_pct": round(sh_out, 1)})
    items.append({"label": "Brand-new input (not cached)", "tokens": raw_new, "share_pct": round(sh_new, 1)})
    items.sort(key=lambda item: -item["share_pct"])

    raw_totals = {
        "new_input": raw_new,
        "cache_read": raw_cr,
        "cache_write": raw_cw,
        "output": raw_out,
        "all": raw_new + raw_cr + raw_cw + raw_out,
    }
    return items, raw_totals


def _top_list(rows: list[dict[str, Any]], key_name: str, limit: int = 3) -> list[dict[str, Any]]:
    out = []
    for r in rows[:limit]:
        name = str(r.get(key_name) or "unknown")
        if key_name == "model" and name.lower() == "unknown":
            name = "model not recorded in the log"
        pct = float(r.get("pct") or 0.0)
        if pct > 0:
            out.append({"name": name, "pct": round(pct, 1)})
    return out


def build_overview(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Build structured plain-English overview entries from an existing snapshot."""
    rr_all = snapshot.get("rereading") or {}
    where = snapshot.get("where") or {}
    days = int(snapshot.get("lookback_days") or 30)
    providers: list[dict[str, Any]] = []

    for pkey, label, where_key, actions_key in _PROVIDERS:
        rr = rr_all.get(pkey) or {}
        if not rr.get("available"):
            continue
        token_groups, raw_totals = _group_token_shares(rr)
        st_info = rr.get("starting_text") or {}
        st_med = int(st_info.get("median_tokens") or 0)
        st_of_reread = float(st_info.get("share_of_rereading_pct") or 0.0)
        cr_share = float(rr.get("cache_read_share_pct") or 0.0)
        st_of_total = round((st_of_reread * cr_share) / 100.0, 1)

        # Actions (estimated, separate slice — never add to token_groups).
        top_actions: list[dict[str, Any]] = []
        actions_note = ""
        if actions_key:
            act = snapshot.get(actions_key) or {}
            if act.get("available"):
                if pkey != "claude" and int(act.get("chats") or 0) < ACTION_MIN_CHATS:
                    actions_note = f"Too few chats ({int(act.get('chats') or 0)}; need {ACTION_MIN_CHATS}) to break down actions."
                else:
                    top_actions = [
                        {"name": str(r["action"]), "pct": float(r["share_pct"])}
                        for r in (act.get("rows") or [])[:3]
                        if float(r.get("share_pct") or 0.0) > 0
                    ]
            else:
                actions_note = "No action logs found in this range."
        else:
            actions_note = "Not available from ChatGPT/Codex logs."

        wp = where.get(where_key) or {}
        if pkey == "antigravity":
            top_projects: list[dict[str, Any]] = []
            top_models = _top_list(wp.get("by_model") or [], "model", limit=3)
            model_basis = "token share, measured"
        else:
            top_projects = _top_list(wp.get("by_project") or [], "key", limit=3)
            top_models = _top_list(wp.get("by_model") or [], "key", limit=3)
            model_basis = "share of est. cost"

        # Plain headline: single biggest cost driver from token types.
        biggest = token_groups[0] if token_groups else None
        if biggest and biggest["share_pct"] >= 1:
            headline = f"{biggest['label']} is the biggest estimated share ({biggest['share_pct']:.0f}%)."
        else:
            headline = "Not enough usage to summarize yet."

        providers.append({
            "key": pkey,
            "label": label,
            "days": days,
            "steps": int(rr.get("steps") or 0),
            "chats": int(rr.get("chats") or 0),
            "headline": headline,
            "raw_totals": raw_totals,
            "token_groups": token_groups,
            "starting_text": {
                "median_tokens": st_med,
                "share_of_rereading_pct": round(st_of_reread, 1),
                "share_of_total_est_pct": st_of_total,
                "chats_counted": int(st_info.get("chats_counted") or 0),
                "scope": "main chat" if st_info.get("scope") == "main chats" else "chat",
            },
            "top_actions": top_actions,
            "actions_note": actions_note,
            "top_projects": top_projects,
            "top_models": top_models,
            "model_basis": model_basis,
        })

    return {"days": days, "providers": providers}


def overview_lines(snapshot: dict[str, Any]) -> list[str]:
    """Short plain-English overview lines for the terminal summary."""
    ov = build_overview(snapshot)
    if not ov["providers"]:
        return []
    lines = [
        f"Where your tokens are going (last {ov['days']} days; providers kept separate, slices do not stack):"
    ]
    for p in ov["providers"]:
        rt = p["raw_totals"]
        raw_parts = [f"{_fmt_tok(rt['cache_read'])} cache read", f"{_fmt_tok(rt['output'])} out", f"{_fmt_tok(rt['new_input'])} new in"]
        if rt["cache_write"] > 0:
            raw_parts.insert(1, f"{_fmt_tok(rt['cache_write'])} cache write")
        chat_word = "chat" if p["chats"] == 1 else "chats"
        step_word = "step" if p["steps"] == 1 else "steps"
        lines.append(f"  {p['label']} — {p['chats']} {chat_word}, {p['steps']:,} {step_word} (measured: {', '.join(raw_parts)})")
        tok_txt = ", ".join(f"{g['label'].split(' (')[0].lower()} {g['share_pct']:.0f}%" for g in p["token_groups"])
        lines.append(f"    Cost split (est., adds to ~100%): {tok_txt}")
        st = p["starting_text"]
        if st["median_tokens"] > 0:
            lines.append(
                f"    Starting text (inside re-reading, not extra; est.): ~{_fmt_tok(st['median_tokens'])} tokens/"
                f"{st['scope']}, {st['share_of_rereading_pct']:.0f}% of re-reading (~{st['share_of_total_est_pct']:.0f}% of total)"
            )
        if p["top_actions"]:
            act_txt = ", ".join(f"{a['name']} {a['pct']:.0f}%" for a in p["top_actions"])
            lines.append(f"    Top actions (est., separate view): {act_txt}")
        if p["top_projects"]:
            proj_txt = ", ".join(f"{x['name']} {x['pct']:.0f}%" for x in p["top_projects"])
            lines.append(f"    Top projects (est.): {proj_txt}")
        if p["top_models"]:
            mdl_txt = ", ".join(f"{x['name']} {x['pct']:.0f}%" for x in p["top_models"])
            lines.append(f"    Top models ({p['model_basis']}): {mdl_txt}")
    return lines


def overview_html(snapshot: dict[str, Any]) -> str:
    """Render the plain-English top overview section for report.html."""
    ov = build_overview(snapshot)
    if not ov["providers"]:
        return ""
    blocks: list[str] = []
    for p in ov["providers"]:
        rt = p["raw_totals"]
        raw_parts = [
            f"{_fmt_tok(rt['cache_read'])} cache read",
            f"{_fmt_tok(rt['output'])} output",
            f"{_fmt_tok(rt['new_input'])} new input",
        ]
        if rt["cache_write"] > 0:
            raw_parts.insert(1, f"{_fmt_tok(rt['cache_write'])} cache write")

        tok_rows = "".join(
            f"<tr><td>{_esc(g['label'])}</td>"
            f"<td class='num'>{_fmt_tok(g['tokens'])}</td>"
            f"<td class='num'>{g['share_pct']:.0f}%{_mini_bar(g['share_pct'])}</td></tr>"
            for g in p["token_groups"]
        )
        tok_table = (
            "<div class='table-wrap'><table><thead><tr>"
            "<th>What used it <span class='sub'>(adds to ~100%)</span></th>"
            "<th class='num'>Tokens <span class='sub'>(measured)</span></th>"
            "<th class='num'>Cost share <span class='sub'>(est.)</span></th>"
            f"</tr></thead><tbody>{tok_rows}</tbody></table></div>"
        )

        st = p["starting_text"]
        st_html = ""
        if st["median_tokens"] > 0:
            st_html = (
                f"<p class='sub'><strong>Starting text (est., already inside re-reading above — not extra):</strong> "
                f"each {_esc(st['scope'])} starts with about <strong>~{_fmt_tok(st['median_tokens'])}</strong> tokens "
                f"(median across {st['chats_counted']}). Re-reading that starting text accounts for about "
                f"<strong>{st['share_of_rereading_pct']:.0f}%</strong> of all re-reading "
                f"(~{st['share_of_total_est_pct']:.0f}% of total estimated cost).</p>"
            )

        side_items: list[str] = []
        if p["top_actions"]:
            act_li = "".join(f"<li>{_esc(a['name'])}: {a['pct']:.0f}%</li>" for a in p["top_actions"])
            side_items.append(
                f"<div><h3>Top actions (est., separate view)</h3><ul class='compact'>{act_li}</ul></div>"
            )
        elif p["actions_note"]:
            side_items.append(
                f"<div><h3>Top actions</h3><p class='sub'>{_esc(p['actions_note'])}</p></div>"
            )
        if p["top_projects"]:
            proj_li = "".join(f"<li>{_esc(x['name'])}: {x['pct']:.0f}%</li>" for x in p["top_projects"])
            side_items.append(
                f"<div><h3>Top projects (est. share)</h3><ul class='compact'>{proj_li}</ul></div>"
            )
        if p["top_models"]:
            mdl_li = "".join(f"<li><code>{_esc(x['name'])}</code>: {x['pct']:.0f}%</li>" for x in p["top_models"])
            side_items.append(
                f"<div><h3>Top models ({_esc(p['model_basis'])})</h3><ul class='compact'>{mdl_li}</ul></div>"
            )
        side_html = f"<div class='grid'>{''.join(side_items)}</div>" if side_items else ""

        chat_word = "chat" if p["chats"] == 1 else "chats"
        step_word = "step" if p["steps"] == 1 else "steps"
        blocks.append(
            f"<div class='tile' style='margin-bottom:12px'>"
            f"<div><strong>{_esc(p['label'])}</strong> "
            f"<span class='sub'>{p['chats']} {chat_word} · {p['steps']:,} {step_word} · measured: {_esc(', '.join(raw_parts))}</span></div>"
            f"<p>{_esc(p['headline'])}</p>"
            f"{tok_table}"
            f"{st_html}"
            f"{side_html}"
            f"</div>"
        )

    return (
        "<section id='overview'>"
        "<h2>Where your tokens are going</h2>"
        "<div class='note'><strong>Plain-English guide:</strong> Raw token counts are <strong>measured</strong> from your logs, "
        "but most tokens are <em>re-reading</em> old chat history from cache, which costs much less than new text or replies. "
        "Cost shares are <strong>estimates</strong> using approximate API list-price weights (not exact subscription billing). "
        "Each breakdown (token types, actions, projects, models) slices the <em>same</em> total a different way — "
        "do not add shares from different lists together. Providers are always kept separate.</div>"
        + "".join(blocks)
        + "</section>"
    )
