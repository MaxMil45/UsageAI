"""Self-contained offline HTML report writer (light & dark, narrow-width friendly)."""

from __future__ import annotations

import html
from pathlib import Path
from typing import Any

from .actions import MIN_CHATS as ACTION_MIN_CHATS, advice as action_advice
from .forecast import _fmt_pct as _fc_pct, _fmt_tok as _fc_tok
from .insights import fmt_share, job_cost_lines, warning_lines
from .overview import overview_html
from .plan import PACE, STOP_AT, UNKNOWN, _fmt_pct, count_text, fast_drop_text, model_range_text
from .repeats import HONESTY_NOTE as REPEAT_HONESTY_NOTE
from .reread import format_what_if_effect

from .cache import atomic_write_text

_CSS = """
:root {
  --bg: #f7f8fa;
  --card: #ffffff;
  --text: #1b222c;
  --muted: #5a6575;
  --border: #dfe4ec;
  --accent: #2563eb;
  --track: #e9edf3;
  --ok: #15803d;
  --warn: #b45309;
  --warn-bg: #fef3c7;
  --danger: #b91c1c;
  --danger-bg: #fee2e2;
  --note-bg: #f1f5f9;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0f141b;
    --card: #171e27;
    --text: #e6ecf3;
    --muted: #98a6b8;
    --border: #2a3444;
    --accent: #60a5fa;
    --track: #263041;
    --ok: #4ade80;
    --warn: #fbbf24;
    --warn-bg: #3b2a08;
    --danger: #f87171;
    --danger-bg: #3f1414;
    --note-bg: #1e2836;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 16px;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.45;
  font-size: 15px;
}
.wrap { max-width: 980px; margin: 0 auto; }
header { margin-bottom: 18px; }
h1 { margin: 0 0 4px; font-size: 1.55rem; }
h2 { margin: 0 0 10px; font-size: 1.15rem; }
h3 { margin: 14px 0 6px; font-size: 0.98rem; color: var(--muted); }
p { margin: 6px 0; }
.sub { color: var(--muted); font-size: 0.9rem; }
section {
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 16px;
  margin-bottom: 14px;
}
.grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
  gap: 12px;
}
.tile {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px;
}
.big { font-size: 1.4rem; font-weight: 700; margin: 4px 0; }
.badge {
  display: inline-block;
  font-size: 0.75rem;
  font-weight: 600;
  padding: 2px 7px;
  border-radius: 99px;
  margin-left: 6px;
  vertical-align: middle;
}
.badge.ok { color: var(--ok); border: 1px solid var(--ok); }
.badge.warn { color: var(--warn); background: var(--warn-bg); border: 1px solid var(--warn); }
.badge.danger { color: var(--danger); background: var(--danger-bg); border: 1px solid var(--danger); }
.badge.neutral { color: var(--muted); border: 1px solid var(--border); }
.bar {
  height: 10px;
  background: var(--track);
  border-radius: 99px;
  overflow: hidden;
  margin: 6px 0;
}
.fill { height: 100%; background: var(--accent); border-radius: 99px; }
.fill.warn { background: var(--warn); }
.fill.danger { background: var(--danger); }
.fill.ok { background: var(--ok); }
.note {
  background: var(--note-bg);
  border-left: 3px solid var(--accent);
  padding: 8px 10px;
  border-radius: 4px;
  font-size: 0.88rem;
  color: var(--text);
  margin: 8px 0;
}
.table-wrap { overflow-x: auto; -webkit-overflow-scrolling: touch; }
table { width: 100%; border-collapse: collapse; font-size: 0.9rem; }
th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--border); vertical-align: top; }
th { color: var(--muted); font-weight: 600; font-size: 0.82rem; white-space: nowrap; }
td.num, th.num { text-align: right; white-space: nowrap; }
.mini-bar {
  display: inline-block;
  width: 64px;
  height: 7px;
  background: var(--track);
  border-radius: 99px;
  overflow: hidden;
  vertical-align: middle;
  margin-left: 6px;
}
.mini-bar > span { display: block; height: 100%; background: var(--accent); }
ul.compact { margin: 6px 0; padding-left: 18px; font-size: 0.88rem; }
code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.85em;
  background: var(--track);
  padding: 1px 4px;
  border-radius: 4px;
}
.path-cell { overflow-wrap: anywhere; min-width: 165px; }
.sample { max-width: 980px; margin: 0 auto 14px; padding: 8px 12px; border-radius: 8px; background: var(--warn-bg); color: var(--warn); font-weight: 600; }
footer { color: var(--muted); font-size: 0.82rem; text-align: center; padding: 8px 0 18px; }
a { color: var(--accent); }
@media (max-width: 520px) {
  body { padding: 10px; font-size: 14px; }
  section { padding: 12px; }
  .mini-bar { display: none; }
  .fc-table { min-width: 680px; }
  .fc-table td:last-child { min-width: 190px; }
}
"""
BASE_CSS = _CSS


def _esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""), quote=True)


def _fmt_toks(n: int) -> str:
    if n >= 1_000_000_000:
        return f"{n / 1e9:.2f}B"
    if n >= 1_000_000:
        return f"{n / 1e6:.1f}M"
    if n >= 1_000:
        return f"{n / 1e3:.0f}k"
    return str(n)


def _badge(level: str) -> str:
    if level == "danger":
        return '<span class="badge danger">80%+ Near limit</span>'
    if level == "warn":
        return '<span class="badge warn">60%+ Heads up</span>'
    if level == "ok":
        return '<span class="badge ok">OK</span>'
    return '<span class="badge neutral">No %</span>'


def _bar(pct: float | None, level: str = "") -> str:
    w = max(0.0, min(100.0, float(pct or 0.0)))
    cls = f"fill {level}" if level in ("ok", "warn", "danger") else "fill"
    return f'<div class="bar"><div class="{cls}" style="width:{w:.1f}%"></div></div>'


def _mini_bar(pct: float) -> str:
    w = max(0.0, min(100.0, float(pct)))
    return f'<span class="mini-bar"><span style="width:{w:.1f}%"></span></span>'


def _render_simple_table(title: str, rows: list[dict[str, Any]], unit_label: str) -> str:
    if not rows:
        return f"<h3>{_esc(title)}</h3><p class='sub'>No data in this range.</p>"
    body = []
    for r in rows:
        body.append(
            f"<tr><td>{_esc(r['key'])}</td>"
            f"<td class='num'>{r['value']:.2f} {_esc(unit_label)}</td>"
            f"<td class='num'>{r['pct']:.0f}%{_mini_bar(r['pct'])}</td></tr>"
        )
    return (
        f"<h3>{_esc(title)}</h3>"
        f"<div class='table-wrap'><table><thead><tr><th>Name</th><th class='num'>Used</th><th class='num'>Share</th></tr></thead>"
        f"<tbody>{''.join(body)}</tbody></table></div>"
    )


def _render_thread_table(title: str, rows: list[dict[str, Any]], unit_label: str) -> str:
    if not rows:
        return f"<h3>{_esc(title)}</h3><p class='sub'>No threads in this range.</p>"
    body = []
    for r in rows:
        body.append(
            f"<tr><td>{_esc(r['title'])}<br><span class='sub'>{_esc(r['project'])}</span></td>"
            f"<td class='num'>{r['value']:.2f} {_esc(unit_label)}</td>"
            f"<td class='num'>{r['pct']:.0f}%{_mini_bar(r['pct'])}</td></tr>"
        )
    return (
        f"<h3>{_esc(title)}</h3>"
        f"<div class='table-wrap'><table><thead><tr><th>Thread</th><th class='num'>Used</th><th class='num'>Share</th></tr></thead>"
        f"<tbody>{''.join(body)}</tbody></table></div>"
    )


def render_html(snapshot: dict[str, Any], notes_stats: dict[str, int] | None = None) -> str:
    now_info = snapshot["now"]
    days = snapshot["lookback_days"]

    # --- Section: Now ---
    tiles: list[str] = []
    for row in now_info.get("allowance", []):
        badge = "<span class='badge neutral'>Rough</span>" if row["rough"] else _badge(row["level"])
        bar = _bar(min(row["used_pct"], 100.0), row["level"]) if row["used_pct"] is not None else ""
        resets = f"<p class='sub'>Resets {_esc(row['resets_text'])}</p>" if row["resets_text"] else ""
        tiles.append(
            f"<div class='tile'><div><strong>{_esc(row['label'])}</strong>{badge}</div>"
            f"<div class='big'>{_esc(row['figure'])}</div>{bar}{resets}"
            f"<p>{_esc(row['pace_text'])}</p>"
            + "".join(f"<p class='sub'>{_esc(line)}</p>" for line in row["detail"])
            + "</div>"
        )

    g = now_info["gemini"]
    if g["available"]:
        t5 = g["tokens_5h"]
        tp = g["tokens_period"]
        cost_txt = f" · ~${g['summary_cost_usd']:.2f} at API list price ({_esc(g['summary_days'])})" if g.get("summary_cost_usd") is not None else ""
        tiles.append(
            f"<div class='tile'>"
            f"<div><strong>Gemini tokens</strong></div>"
            f"<p class='sub'>No percentage was found. T3 Code\'s usage page shows it; you can enter it as a reading.</p>"
            f"<p>Last 5h: <strong>{_fmt_toks(t5.get('input', 0) + t5.get('output', 0))}</strong> in/out, {_fmt_toks(t5.get('cache_read', 0))} cached.</p>"
            f"<p class='sub'>Last {days}d: {_fmt_toks(tp.get('input', 0) + tp.get('output', 0))} in/out, {_fmt_toks(tp.get('cache_read', 0))} cached{cost_txt}.</p>"
            f"</div>"
        )
    else:
        tiles.append(
            "<div class='tile'><div><strong>Gemini / Antigravity</strong>"
            "<span class='badge neutral'>No cache</span></div>"
            "<p class='sub'>T3 Code Gemini usage caches were not found.</p></div>"
        )

    # --- Section: Where it went ---
    cw = snapshot["where"]["claude_window"]
    cp = snapshot["where"]["claude_period"]
    xp = snapshot["where"]["codex_period"]
    gp = snapshot["where"]["gemini_period"]

    rules_html = "".join(
        f"<li><strong>{_esc(name)}:</strong> {_esc(desc)}</li>"
        for name, desc in snapshot["kind_rules"]
    )

    where_win_html = ""
    if cw["total"] > 0:
        where_win_html = (
            "<div class='note'><strong>Current Claude 5-hour window</strong> (estimate)</div>"
            + _render_thread_table("Threads (current window)", cw["by_thread"][:8], "est. units")
            + _render_simple_table("Kind of work (current window)", cw["by_kind"], "est. units")
        )

    has_gemini_cw = any(int(r.get("cache_create") or 0) > 0 for r in (gp.get("by_model") or []))
    gemini_rows = []
    for r in gp.get("by_model") or []:
        cw_cell = f"<td class='num'>{_fmt_toks(int(r.get('cache_create') or 0))}</td>" if has_gemini_cw else ""
        gemini_rows.append(
            f"<tr><td>{_esc(r['model'])}</td>"
            f"<td class='num'>{_fmt_toks(r['input'])}</td>"
            f"<td class='num'>{_fmt_toks(r['cache_read'])}</td>"
            f"{cw_cell}"
            f"<td class='num'>{_fmt_toks(r['output'])}</td>"
            f"<td class='num'>{r['pct']:.0f}%</td></tr>"
        )
    cw_head = "<th class='num'>Cache write</th>" if has_gemini_cw else ""
    gemini_table = (
        "<h3>Gemini / Antigravity models (" + f"{days}d, includes non-Gemini models run inside Antigravity)</h3>"
        f"<div class='table-wrap'><table><thead><tr><th>Model</th><th class='num'>In</th><th class='num'>Cache read</th>{cw_head}<th class='num'>Out</th><th class='num'>Share</th></tr></thead>"
        f"<tbody>{''.join(gemini_rows)}</tbody></table></div>"
        if gemini_rows
        else "<p class='sub'>No Gemini/Antigravity model rows in this range.</p>"
    )

    # --- Section: What came out ---
    oc = snapshot["outcomes"]
    oc_rows = []
    for r in oc["rows"]:
        pr_links = ", ".join(
            f"<a href='{_esc(p['url'])}'>#{p['number']}</a>" if p.get("url") else f"#{p['number']}"
            for p in r["prs"][:6]
        ) or "—"
        oc_rows.append(
            f"<tr><td>{_esc(r['project'])}</td>"
            f"<td class='num'>{r['claude_units']:.2f} est. units</td>"
            f"<td class='num'>{r['codex_units']:.2f} weighted M</td>"
            f"<td class='num'>{r['merged_prs']}</td>"
            f"<td>{pr_links}</td></tr>"
        )
    outcomes_table = (
        "<div class='table-wrap'><table><thead><tr><th>Project</th><th class='num'>Claude (est. units)</th><th class='num'>ChatGPT (weighted M)</th><th class='num'>Merged PRs</th><th>PRs</th></tr></thead>"
        f"<tbody>{''.join(oc_rows)}</tbody></table></div>"
        if oc_rows
        else "<p class='sub'>No project usage or merged PRs in this range.</p>"
    )

    # --- Sections: warnings and job cost ---
    actions = snapshot.get("actions") or {}
    g_actions = snapshot.get("gemini_actions") or {}
    claude_tips = (warning_lines(snapshot["warnings"]) if snapshot.get("warnings") else []) + action_advice(actions)
    gemini_tips = action_advice(g_actions, "Gemini")
    warnings_parts: list[str] = []
    if claude_tips:
        warnings_parts.append("<h3>Claude</h3><ul>" + "".join(f"<li>{_esc(line)}</li>" for line in claude_tips) + "</ul>")
    if gemini_tips:
        warnings_parts.append("<h3>Gemini</h3><ul>" + "".join(f"<li>{_esc(line)}</li>" for line in gemini_tips) + "</ul>")
    warnings_html = (
        "".join(warnings_parts)
        if warnings_parts
        else "<p class='sub'>Nothing to change right now.</p>"
    ) + "<p class='sub'>Claude and Gemini are shown separately and never combined. Extra costs are estimates.</p>"

    def _actions_block(data: dict[str, Any], heading: str, sub: str, share_col: str, provider: str) -> str:
        if not data.get("available"):
            return ""
        if provider != "Claude" and data.get("chats", 0) < ACTION_MIN_CHATS:
            return (
                f"<section><h2>{_esc(heading)}</h2>"
                f"<p class='sub'>{_esc(provider)}: too few chats ({data.get('chats', 0)} in {data['days']} days; "
                f"need at least {ACTION_MIN_CHATS}) to break down actions.</p></section>"
            )
        section_id = "actions" if provider == "Claude" else "gemini-actions"
        a_rows = "".join(
            f"<tr><td>{_esc(r['action'])}</td><td class='num'>{r['share_pct']:.1f}%{_mini_bar(r['share_pct'])}</td>"
            f"<td class='num'>{format(r['times'], ',') if r['times'] else ''}</td>"
            f"<td class='num'>{format(r['tokens_each'], ',') if r['tokens_each'] else ''}</td></tr>"
            for r in data["rows"]
        )
        o_rows = "".join(
            f"<tr><td>{_esc(o['label'])}</td><td class='num'>{o['chats']}</td><td class='num'>{o['median_steps']}</td>"
            f"<td class='num'>{o['median_units']:.2f} est. units</td><td class='num'>{o['share_pct']:.0f}%</td></tr>"
            for o in data["openings"]
        )
        return (
            f"<section id='{section_id}'><h2>{_esc(heading)}</h2>"
            f"<p class='sub'>{_esc(sub)}</p>"
            f"<div class='table-wrap'><table><thead><tr><th>Action</th><th class='num'>{_esc(share_col)}</th><th class='num'>Times</th>"
            f"<th class='num'>Tokens each</th></tr></thead><tbody>{a_rows}</tbody></table></div>"
            + (
                "<h3>How the first request was written</h3><p class='sub'>Open-ended means words such as continue, next step, improve "
                "or everything. The jobs differ too, so this is not proof.</p>"
                "<div class='table-wrap'><table><thead><tr><th>First request</th><th class='num'>Chats</th><th class='num'>Median steps</th>"
                f"<th class='num'>Median cost</th><th class='num'>Share</th></tr></thead><tbody>{o_rows}</tbody></table></div>"
                if o_rows else ""
            )
            + "</section>"
        )

    # --- Section: which actions cost most ---
    actions_html = _actions_block(
        actions,
        "Which actions use the most",
        f"Claude logs only, last {actions.get('days', 30)} days, {actions.get('steps', 0):,} steps. Each share counts the text when it arrived and every time the chat read it again. Estimates.",
        "Share of Claude use",
        "Claude",
    ) + _actions_block(
        g_actions,
        "Which actions use the most (Gemini)",
        f"Antigravity logs only, last {g_actions.get('days', 30)} days, {g_actions.get('chats', 0)} chats, {g_actions.get('steps', 0):,} steps. Separate from Claude; never added together. Each share counts the text when it arrived and every time the chat read it again. Estimates.",
        "Share of Gemini use",
        "Gemini",
    )

    # --- Section: what fits now ---
    plan_parts: list[str] = []
    for p in snapshot.get("plan") or []:
        stop_txt = ""
        p_stop = p.get("stop_at")
        if p_stop is not None and (p.get("saved_stop") or round(float(p_stop), 1) != STOP_AT):
            stop_txt = f" Stops at {_fmt_pct(float(p_stop))}% of a session."
        summary = (
            f"Start nothing here: the {p['limit']} limit is too close."
            if p["room_pct"] <= 0
            else UNKNOWN if p["unknown"]
            else f"Room for about {p['room_pct']:.0f}% of a session"
            + (", held back by the week." if p["limit"] == "week" else ".")
        )
        week_txt = ""
        if p.get("week_left") is not None:
            since_w = p.get("week_since_pct")
            read_w = p.get("week_read_left")
            if since_w is not None and since_w >= 0.5 and read_w is not None:
                week_txt = (
                    f" Week: ~{p['week_left']:.0f}% left "
                    f"(Now shows the unadjusted {100 - read_w:.0f}% used reading; "
                    f"~{since_w:.0f} pts est. used since)"
                )
            else:
                week_txt = f" Week: {p['week_left']:.0f}% left ({100 - p['week_left']:.0f}% used, same as Now)"
            if p.get("week_pace"):
                week_txt += f" — {PACE[p['week_pace']]}."
            else:
                week_txt += "."
        elif p.get("week_pace"):
            week_txt = f" Week: {PACE[p['week_pace']]}."
        block = (
            f"<h3>{_esc(p['label'])}</h3><p>"
            + _esc(summary)
            + _esc(stop_txt)
            + _esc(week_txt)
            + (" Use this one first, its session resets soon." if p["use_first"] else "")
            + "</p>"
        )
        if p.get("note"):
            block += f"<div class='note'><strong>Note:</strong> {_esc(p['note'])}</div>"
        if p.get("fast_drop"):
            block += f"<p class='sub'><strong>Fast drop:</strong> {_esc(fast_drop_text(p['fast_drop']))}</p>"
        if p["models"] and p["room_pct"] > 0:
            block += (
                "<ul class='compact'>"
                + "".join(
                    f"<li>{_esc(m['name'])}: {count_text(m)} ({_esc(model_range_text(m))})</li>"
                    for m in p["models"]
                )
                + "</ul>"
            )
        plan_parts.append(block)
    plan_html = "".join(plan_parts) or "<p class='sub'>No usage reading yet.</p>"

    # --- Section: Forecast ---
    fc = snapshot.get("forecast") or {}
    forecast_html = ""
    if fc:
        fc_rows = []
        for item in fc.get("forecasts") or []:
            if item.get("too_few"):
                continue
            pct_cell = (
                f"~{_fc_pct(item['pct_med'])}<br><span class='sub'>{_fc_pct(item['pct_low'])}–{_fc_pct(item['pct_high'])}</span>"
                if item.get("calibrated") and item.get("pct_med") is not None
                else "<span class='sub'>no % yet</span>"
            )
            raw = item.get("raw") or {}
            raw_cell = (
                f"{_fc_tok(raw.get('median_total'))}<br><span class='sub'>{_fc_tok(raw.get('low_total'))}–{_fc_tok(raw.get('high_total'))}</span>"
                if raw
                else "—"
            )
            fit_txt = (item.get("fit") or {}).get("text") or ""
            jobs_cell = str(int(item["n_past"]))
            if item.get("basis") == "provider_fallback":
                jobs_cell += f"<br><span class='sub'>fallback ({int(item.get('n_model') or 0)} own)</span>"
            fc_rows.append(
                f"<tr><td>{_esc(item['provider_label'])}<br><span class='sub'><code>{_esc(item['model'])}</code></span></td>"
                f"<td class='num'>{pct_cell}</td>"
                f"<td class='num'>{raw_cell}</td>"
                f"<td class='num'>{jobs_cell}</td>"
                f"<td>{_esc(fit_txt)}</td></tr>"
            )
        fc_table = (
            "<div class='table-wrap'><table class='fc-table'><thead><tr>"
            "<th>Model</th><th class='num'>Share of a session<br><span class='sub'>usual / likely range</span></th>"
            "<th class='num'>Tokens (total)<br><span class='sub'>usual / likely range</span></th>"
            "<th class='num'>Past jobs</th><th>Fits now</th>"
            f"</tr></thead><tbody>{''.join(fc_rows)}</tbody></table></div>"
            if fc_rows
            else "<p class='sub'>Not enough finished jobs yet to forecast.</p>"
        )
        eff = fc.get("efficiency") or {}
        eff_rows = []
        for r in eff.get("rows") or []:
            eff_lbl = r.get("effort") or "unspecified"
            if r.get("too_few"):
                eff_rows.append(
                    f"<tr><td>{_esc(r['provider_label'])} / <code>{_esc(r['model'])}</code> ({_esc(eff_lbl)})</td>"
                    f"<td class='num'>{int(r['jobs'])}</td><td colspan='3' class='sub'>too few to judge</td></tr>"
                )
                continue
            tok_s = _fc_tok(r["med_raw_total"]) if r.get("med_raw_total") is not None else "—"
            pct_s = f"~{_fc_pct(r['med_pct'])}" if r.get("med_pct") is not None else "no %"
            rev_s = (
                f"{int(r['clean'])}/{int(r['reviewed'])}" + (" <span class='sub'>(few)</span>" if r.get("review_too_few") else "")
                if r.get("reviewed")
                else "—"
            )
            eff_rows.append(
                f"<tr><td>{_esc(r['provider_label'])} / <code>{_esc(r['model'])}</code> ({_esc(eff_lbl)})</td>"
                f"<td class='num'>{int(r['jobs'])}</td>"
                f"<td class='num'>{_esc(tok_s)}</td>"
                f"<td class='num'>{_esc(pct_s)}</td>"
                f"<td class='num'>{rev_s}</td></tr>"
            )
        eff_notes = []
        for mo in eff.get("model_only_reviews") or []:
            few_r = " (too few to judge)" if mo.get("too_few") else ""
            eff_notes.append(
                f"<p class='sub'>Reviews for {_esc(mo['review_label'])}: effort not recorded, "
                f"{int(mo['clean'])}/{int(mo['reviewed'])} no fault across <code>{_esc(mo['model'])}</code>{_esc(few_r)}.</p>"
            )
        for um in eff.get("unmatched_reviews") or []:
            eff_notes.append(
                f"<p class='sub'>Unmatched reviews for {_esc(um['review_label'])}: "
                f"{int(um['clean'])}/{int(um['reviewed'])} no fault (no unique matching job model).</p>"
            )
        eff_table = (
            "<h3>Past merged/useful jobs</h3>"
            f"<p class='sub'>{_esc(eff.get('note') or '')}</p>"
            "<div class='table-wrap'><table><thead><tr>"
            "<th>Provider / Model (effort)</th><th class='num'>Jobs</th>"
            "<th class='num'>Usual tokens</th><th class='num'>Usual session share</th>"
            "<th class='num'>No-fault reviews</th>"
            f"</tr></thead><tbody>{''.join(eff_rows)}</tbody></table></div>"
            + "".join(eff_notes)
            if eff_rows
            else ""
        )
        tr = fc.get("track_record") or {}
        rec = tr.get("recorded") or {}
        rep = tr.get("replayed") or {}
        damaged_li = (
            f"<li>Warning: {int(rec['damaged_lines'])} unreadable line(s) skipped in <code>forecasts.jsonl</code>.</li>"
            if rec.get("damaged_lines")
            else ""
        )

        def _tr_text(label: str, s: dict[str, Any]) -> str:
            n = int(s.get("n") or 0)
            if not n:
                return f"<li><strong>{_esc(label)}:</strong> no scored forecasts yet.</li>"
            base = ""
            if s.get("baseline_miss_factor") is not None:
                base = (
                    f" vs plain provider median usually within {s['baseline_miss_factor']:.2f}× "
                    f"({s['baseline_in_range_pct']:.0f}% in range)"
                )
            few = " (too few to judge)" if s.get("too_few") else ""
            return (
                f"<li><strong>{_esc(label)}:</strong> {n} jobs, usually within {s['miss_factor']:.2f}×, "
                f"{s['in_range_pct']:.0f}% inside the likely range (8 in 10 past jobs){_esc(base)}{_esc(few)}.</li>"
            )

        forecast_html = (
            "<section id='forecast'>"
            "<h2>Next-job forecast</h2>"
            f"<div class='note'><strong>How this is estimated:</strong> {_esc(fc.get('rule_note') or '')} "
            "What fits now above counts only merged or useful jobs, so job counts and shares can differ here. "
            "Total tokens are mostly cache reads; session share accounts for cache reads counting less.</div>"
            + fc_table
            + eff_table
            + "<h3>Track record</h3><ul class='compact'>"
            + _tr_text("Recorded at the time", rec)
            + damaged_li
            + _tr_text("Looked at afterwards (rebuilt from dated logs)", rep)
            + "</ul></section>"
        )

    jc = snapshot.get("job_costs") or {"rows": [], "with_result": 0, "without_result": 0, "running": 0, "uncalibrated": [],
                                      "by_model": [], "by_project": [], "orchestration": []}

    def cost_table(title: str, first: str, rows: list[dict[str, Any]]) -> str:
        if not rows:
            return ""
        body = "".join(
            f"<tr><td>{_esc(r['provider'])}</td><td>{_esc(r['name'])}</td>"
            f"<td class='num'>{r['jobs']}</td><td class='num'>{_esc(fmt_share(r['low'], r['high']))}</td></tr>"
            for r in rows
        )
        return (
            f"<h3>{_esc(title)}</h3><div class='table-wrap'><table><thead><tr><th>Tool</th><th>{first}</th>"
            f"<th class='num'>Jobs</th><th class='num'>Median cost</th></tr></thead><tbody>{body}</tbody></table></div>"
        )

    job_rows = "".join(
        f"<tr><td>{_esc(r['date'])}</td><td>{_esc(r['title'])}</td><td>{_esc(r['project'] or 'Unknown')}</td>"
        f"<td>{_esc(r['model'])}</td>"
        f"<td>{_esc(r['result'] if r['has_result'] else 'no result: ' + r['result'])}"
        f"{'' if r['finished'] else ' (still running)'}</td>"
        f"<td class='num'>{_esc(fmt_share(*r['share']) if r['share'] else 'no figure')}</td></tr>"
        for r in sorted(jc["rows"], key=lambda r: not r["has_result"])
    )
    costs_html = (
        f"<p>{_esc(job_cost_lines(jc)[0])}</p>"
        "<p class='sub'>A result is a merged PR of the job's own, or a job you marked useful. "
        "Costs are estimated ranges, worked out from your real readings.</p>"
        + (f"<p class='sub'>No figure for {_esc(', '.join(jc['uncalibrated']))}: no reading to calibrate from.</p>" if jc["uncalibrated"] else "")
        + cost_table("Per model", "Model", jc["by_model"])
        + cost_table("Per project", "Project", jc["by_project"])
        + cost_table("Orchestration threads (kept out of the figures above)", "Model", jc["orchestration"])
        + "<h3>Every job</h3><div class='table-wrap'><table><thead><tr><th>Date</th><th>Job</th><th>Project</th>"
        "<th>Model</th><th>Result</th><th class='num'>Cost</th></tr></thead>"
        f"<tbody>{job_rows}</tbody></table></div>"
    )

    # --- Section: Reviews ---
    rv = snapshot.get("reviews") or {"jobs": 0}
    reviews_html = ""
    if rv["jobs"]:
        ask_html = "".join(f"<li>{_esc(a['ask'])} <span class='sub'>({_esc(a['kind'])}: {a['jobs']} changes)</span></li>" for a in rv["ask"])
        model_rows = "".join(
            f"<tr><td>{_esc(m['model'])}</td><td class='num'>{m['jobs']}</td><td class='num'>{m['clean']}</td>"
            f"<td class='num'>{m['late']}</td><td class='num'>{m['undone']}</td><td class='num'>{m['seen']}</td></tr>"
            for m in rv["models"]
        )
        kind_rows = "".join(
            f"<tr><td>{_esc(k['kind'])}</td><td class='num'>{k['jobs']}</td><td>{_esc(k['example'])}</td></tr>" for k in rv["kinds"]
        )
        reviews_html = (
            "<section id='reviews'><h2>What went wrong, and what to ask for next</h2>"
            + (f"<ul class='compact'>{ask_html}</ul>" if ask_html else "<p class='sub'>No kind of fault has come up in two changes yet.</p>")
            + (f"<p>Merged but not yet seen working: {_esc(', '.join(rv['not_seen']))}</p>" if rv["not_seen"] else "")
            + "<p class='sub'>Models got different jobs, so this is not a fair comparison.</p>"
            "<div class='table-wrap'><table><thead><tr><th>Model</th><th class='num'>Changes</th><th class='num'>No fault</th>"
            "<th class='num'>Fault found after merging</th><th class='num'>Undone</th><th class='num'>Seen working</th></tr></thead>"
            f"<tbody>{model_rows}</tbody></table></div>"
            + (
                "<div class='table-wrap'><table><thead><tr><th>Kind of fault</th><th class='num'>Changes</th><th>Latest example</th></tr></thead>"
                f"<tbody>{kind_rows}</tbody></table></div>" if kind_rows else ""
            )
            + "</section>"
        )

    # --- Section: Words ---
    wd = snapshot["words"]
    if wd["enough_data"]:
        def _wrows(items: list[dict[str, Any]]) -> str:
            return "".join(
                f"<tr><td><code>{_esc(i['word'])}</code></td>"
                f"<td class='num'>{i['jobs']}</td>"
                f"<td class='num'>{i['pct_diff']:+.0f}%</td></tr>"
                for i in items
            ) or "<tr><td colspan='3' class='sub'>None</td></tr>"
        words_html = (
            f"<p class='sub'>Compared {wd['comparable_jobs']} Claude jobs with similar peers (same project, model, and thread length bucket). "
            f"Words in fewer than {wd['min_jobs_rule']} jobs are hidden.</p>"
            "<div class='grid'>"
            f"<div><h3>Words appearing with higher usage</h3><table><thead><tr><th>Word</th><th class='num'>Jobs</th><th class='num'>vs peers without</th></tr></thead><tbody>{_wrows(wd['higher'])}</tbody></table></div>"
            f"<div><h3>Words appearing with lower usage</h3><table><thead><tr><th>Word</th><th class='num'>Jobs</th><th class='num'>vs peers without</th></tr></thead><tbody>{_wrows(wd['lower'])}</tbody></table></div>"
            "</div>"
        )
    else:
        words_html = f"<div class='note'><strong>Not enough data yet.</strong> {_esc(wd['reason'])}</div>"

    # --- Section: Re-reading & what-if shortening ---
    rr_all = snapshot.get("rereading") or {}
    rr_blocks: list[str] = []
    prov_titles = (
        ("claude", "Claude"),
        ("codex", "ChatGPT / Codex"),
        ("antigravity", "Gemini / Antigravity"),
    )
    for pkey, plabel in prov_titles:
        rr = rr_all.get(pkey) or {}
        if not rr.get("available"):
            rr_blocks.append(f"<h3>{_esc(plabel)}</h3><p class='sub'>No step-level token logs in this range.</p>")
            continue

        ratio_note = (rr.get("ratios") or {}).get("note") or ""
        share_rows = []
        for s in rr.get("token_shares") or []:
            share_rows.append(
                f"<tr><td>{_esc(s['label'])}</td>"
                f"<td class='num'>{s['ratio']:.2f}x</td>"
                f"<td class='num'>{_fmt_toks(int(s['tokens']))}</td>"
                f"<td class='num'>{s['share_pct']:.1f}%{_mini_bar(s['share_pct'])}</td></tr>"
            )
        share_table = (
            "<div class='table-wrap'><table><thead><tr>"
            "<th>Token type</th><th class='num'>Price weight</th><th class='num'>Tokens</th><th class='num'>Est. cost share</th>"
            f"</tr></thead><tbody>{''.join(share_rows)}</tbody></table></div>"
        )

        size_rows = []
        for b in rr.get("by_chat_size") or []:
            size_rows.append(
                f"<tr><td>{_esc(b['label'])}</td>"
                f"<td class='num'>{int(b['steps']):,}</td>"
                f"<td class='num'>{_fmt_toks(int(b['cache_read_tokens']))}</td>"
                f"<td class='num'>{b['share_pct']:.1f}%{_mini_bar(b['share_pct'])}</td></tr>"
            )
        size_table = (
            "<div class='table-wrap'><table><thead><tr>"
            "<th>Chat size at step</th><th class='num'>Steps</th><th class='num'>Cache read</th><th class='num'>Share of re-reading</th>"
            f"</tr></thead><tbody>{''.join(size_rows)}</tbody></table></div>"
        )

        st_info = rr.get("starting_text") or {}
        st_scope = "main chat" if st_info.get("scope") == "main chats" else "chat"
        st_line = (
            f"<p><strong>Starting text (first step of each {_esc(st_scope)}):</strong> "
            f"median <strong>{_fmt_toks(int(st_info.get('median_tokens') or 0))}</strong> tokens "
            f"(range {_fmt_toks(int(st_info.get('min_tokens') or 0))}–{_fmt_toks(int(st_info.get('max_tokens') or 0))}, "
            f"{int(st_info.get('chats_counted') or 0)} counted) · "
            f"<strong>{float(st_info.get('share_of_rereading_pct') or 0.0):.1f}%</strong> of all re-reading.</p>"
            f"<p class='sub'>{_esc(st_info.get('note') or '')}</p>"
        )

        top_rows = []
        for c in rr.get("top_chats") or []:
            top_rows.append(
                f"<tr><td>{_esc(c['title'])}<br><span class='sub'>{_esc(c['project'])}</span></td>"
                f"<td class='num'>{int(c['steps']):,}</td>"
                f"<td class='num'>{_fmt_toks(int(c['max_size']))}</td>"
                f"<td class='num'>{_fmt_toks(int(c['cache_read_tokens']))}</td>"
                f"<td class='num'>{c['share_of_rereading_pct']:.1f}%</td></tr>"
            )
        top_table = (
            "<div class='table-wrap'><table><thead><tr>"
            "<th>Chat title</th><th class='num'>Steps</th><th class='num'>Largest size</th>"
            "<th class='num'>Cache read</th><th class='num'>Share</th>"
            f"</tr></thead><tbody>{''.join(top_rows)}</tbody></table></div>"
            if top_rows
            else "<p class='sub'>No chats found.</p>"
        )

        wi_rows = []
        for w in rr.get("what_if") or []:
            sav_txt = format_what_if_effect(w["savings_low_pct"], w["savings_high_pct"])
            sum_txt = f"{w['summary_cost_low']:.2f}–{w['summary_cost_high']:.2f}"
            sr_txt = f"{w['summary_reread_low']:.2f}–{w['summary_reread_high']:.2f}"
            cmp_txt = f"{w['compactions_low']}–{w['compactions_high']}"
            wi_rows.append(
                f"<tr><td>{_esc(w['label'])}</td>"
                f"<td class='num'>{w['baseline_cost']:.2f}</td>"
                f"<td class='num'>{w['cost_low']:.2f}–{w['cost_high']:.2f}</td>"
                f"<td class='num'>{_esc(sav_txt)}</td>"
                f"<td class='num'>{_esc(cmp_txt)}</td>"
                f"<td class='num'>{_esc(sum_txt)}</td>"
                f"<td class='num'>{_esc(sr_txt)}</td></tr>"
            )
        wi_table = (
            "<div class='table-wrap'><table><thead><tr>"
            "<th>Shorten at</th><th class='num'>Actual</th><th class='num'>Est. range</th>"
            "<th class='num'>Est. cost effect</th><th class='num'>Summaries</th>"
            "<th class='num'>Make summary</th><th class='num'>Re-read summary</th>"
            f"</tr></thead><tbody>{''.join(wi_rows)}</tbody></table></div>"
        )
        split_note = ""
        if rr.get("has_cache_write") and not rr.get("has_cache_write_split"):
            split_note = " Cache write is not split into 5-minute and 1-hour in this provider's logs."
        elif not rr.get("has_cache_write"):
            split_note = " Cache write tokens are not logged by this provider (shown as 0)."

        rr_blocks.append(
            f"<div class='tile' style='margin-bottom:12px'>"
            f"<h3>{_esc(plabel)} ({int(rr['steps']):,} steps across {int(rr['chats'])} chats · {rr['cache_read_share_pct']:.1f}% of est. cost is cache read)</h3>"
            f"<p class='sub'>{_esc(ratio_note)}{_esc(split_note)}</p>"
            f"<div class='grid'>"
            f"<div><h3>Share of estimated cost by token type</h3>{share_table}</div>"
            f"<div><h3>Re-reading by chat size at that step</h3>{size_table}</div>"
            f"</div>"
            f"{st_line}"
            f"<h3>Top 10 chats with most re-reading</h3>{top_table}"
            f"<h3>What if chats had been shortened? (includes summary cost)</h3>{wi_table}"
            f"</div>"
        )
    wi_method = (rr_all.get("claude") or rr_all.get("codex") or rr_all.get("antigravity") or {}).get("what_if_method") or ""
    rereading_html = (
        f"<div class='note'><strong>How the what-if range is calculated:</strong> {_esc(wi_method)}</div>"
        + "".join(rr_blocks)
    )

    # --- Section: Same file text read again ---
    rep_all = snapshot.get("repeats") or {}
    repeats_section_html = ""
    if rep_all:
        rep_blocks: list[str] = []
        bucket_labels = (
            ("first_time", "First time read"),
            ("same_chat", "Same text again (same chat)"),
            ("earlier_chat", "Same text again (earlier chat)"),
            ("different_part", "Same file, different text or lines"),
        )
        for pkey, plabel, default_tool in (("claude", "Claude", "Read"), ("gemini", "Gemini", "read_file")):
            rep = rep_all.get(pkey) or {}
            if not rep.get("available"):
                rep_blocks.append(
                    f"<div class='tile' style='margin-bottom:12px'>"
                    f"<h3>{_esc(plabel)}</h3>"
                    f"<p class='sub'>No {_esc(rep.get('tool_name') or default_tool)} text-file reads found in this range.</p>"
                    f"</div>"
                )
                continue
            bmap = rep.get("buckets") or {}
            split_rows = []
            for bkey, blabel in bucket_labels:
                b = bmap.get(bkey) or {"reads": 0, "approx_tokens": 0, "share_pct": 0.0}
                split_rows.append(
                    f"<tr><td>{_esc(blabel)}</td>"
                    f"<td class='num'>{int(b['reads']):,}</td>"
                    f"<td class='num'>~{_fmt_toks(int(b['approx_tokens']))}</td>"
                    f"<td class='num'>{float(b['share_pct']):.1f}%{_mini_bar(float(b['share_pct']))}</td></tr>"
                )
            split_table = (
                "<div class='table-wrap'><table><thead><tr>"
                "<th>Read type</th><th class='num'>Reads</th><th class='num'>Approx. tokens</th><th class='num'>Share</th>"
                f"</tr></thead><tbody>{''.join(split_rows)}</tbody></table></div>"
            )

            proj_rows = []
            for p in rep.get("by_project") or []:
                detail_r = f"{int(p['same_text_reads']):,}"
                if p["same_text_reads"] > 0:
                    detail_r += f"<br><span class='sub'>{int(p['same_chat_reads'])} same, {int(p['earlier_chat_reads'])} earlier</span>"
                proj_rows.append(
                    f"<tr><td>{_esc(p['project'])}</td>"
                    f"<td class='num'>{int(p['chats'])}</td>"
                    f"<td class='num'>{float(p['same_text_pct']):.1f}%{_mini_bar(float(p['same_text_pct']))}</td>"
                    f"<td class='num'>{detail_r}</td>"
                    f"<td class='num'>~{_fmt_toks(int(p['same_text_tokens']))}</td></tr>"
                )
            proj_table = (
                "<div class='table-wrap'><table><thead><tr>"
                "<th>Project</th><th class='num'>Chats</th><th class='num'>Same text</th>"
                "<th class='num'>Repeated</th><th class='num'>Approx. tokens</th>"
                f"</tr></thead><tbody>{''.join(proj_rows)}</tbody></table></div>"
                if proj_rows
                else "<p class='sub'>No project rows in this range.</p>"
            )

            file_rows = []
            for f in rep.get("top_files") or []:
                chat_word = "chat" if int(f["chats"]) == 1 else "chats"
                file_rows.append(
                    f"<tr><td class='path-cell'><code>{_esc(f['display_path'])}</code>"
                    f"<br><span class='sub'>{_esc(f['project'])} · {int(f['chats'])} {chat_word}</span></td>"
                    f"<td class='num'>{int(f['same_text_reads']):,}"
                    f"<br><span class='sub'>{int(f['same_chat_reads'])} same, {int(f['earlier_chat_reads'])} earlier</span></td>"
                    f"<td class='num'>~{_fmt_toks(int(f['same_text_tokens']))}</td></tr>"
                )
            files_table = (
                "<div class='table-wrap'><table><thead><tr>"
                "<th>File</th><th class='num'>Repeated</th><th class='num'>Approx. tokens</th>"
                f"</tr></thead><tbody>{''.join(file_rows)}</tbody></table></div>"
                if file_rows
                else "<p class='sub'>No file had the same text read more than once in this range.</p>"
            )

            rep_blocks.append(
                f"<div class='tile' style='margin-bottom:12px'>"
                f"<h3>{_esc(plabel)} ({_esc(rep['tool_name'])} tool · {int(rep['total_reads']):,} reads across "
                f"{int(rep['chats'])} chats · {float(rep['same_text_pct']):.1f}% same text again, "
                f"~{_fmt_toks(int(rep['same_text_tokens']))} approx. tokens)</h3>"
                f"{split_table}"
                f"<h3>By project</h3>{proj_table}"
                f"<h3>Files repeated most</h3>{files_table}"
                f"</div>"
            )
        repeats_section_html = (
            "<section id='repeats'>"
            "<h2>Same file text read again</h2>"
            f"<div class='note'><strong>How to read this:</strong> {_esc(REPEAT_HONESTY_NOTE)}</div>"
            + "".join(rep_blocks)
            + "</section>"
        )

    # --- Section: By model and effort (median) ---
    def _fmt_sec(sec: float | None) -> str:
        if sec is None:
            return "—"
        s = int(round(sec))
        if s < 60:
            return f"{s}s"
        m, rem = divmod(s, 60)
        return f"{m}m {rem}s" if m < 60 else f"{m // 60}h {m % 60}m"

    def _fmt_opt_tok(n: int | None) -> str:
        return _fmt_toks(n) if n is not None else "—"

    me_rows = []
    for r in snapshot.get("models_effort") or []:
        eff = r["effort"] if r.get("effort") else "—"
        turns = f"{r['median_turns']:.0f}" if r.get("median_turns") is not None else "—"
        me_rows.append(
            f"<tr><td>{_esc(r['provider'])}</td>"
            f"<td><code>{_esc(r['model'])}</code></td>"
            f"<td>{_esc(eff)}</td>"
            f"<td class='num'>{r['jobs']}</td>"
            f"<td class='num'>{_fmt_opt_tok(r['median_input'])}</td>"
            f"<td class='num'>{_fmt_opt_tok(r['median_cache_read'])}</td>"
            f"<td class='num'>{_fmt_opt_tok(r['median_cache_write'])}</td>"
            f"<td class='num'>{_fmt_opt_tok(r['median_output'])}</td>"
            f"<td class='num'>{_esc(_fmt_sec(r['median_active_seconds']))}</td>"
            f"<td class='num'>{_esc(turns)}</td></tr>"
        )
    models_effort_table = (
        "<div class='table-wrap'><table><thead><tr>"
        "<th>Provider</th><th>Model</th><th>Effort</th><th class='num'>Jobs</th>"
        "<th class='num'>Median in</th><th class='num'>Median cache read</th>"
        "<th class='num'>Median cache write</th><th class='num'>Median out</th>"
        "<th class='num'>Median active</th><th class='num'>Median turns</th>"
        f"</tr></thead><tbody>{''.join(me_rows)}</tbody></table></div>"
        if me_rows
        else "<p class='sub'>No job records in this range.</p>"
    )

    # --- Section: Recent jobs & notes ---
    job_rows = []
    for j in snapshot["jobs"][:20]:
        mark = j.get("mark")
        mark_txt = f"{mark['verdict']}" if isinstance(mark, dict) and mark.get("verdict") else j.get("outcome", "unknown")
        proj_txt = j.get("project") or "Unknown"
        psrc = j.get("project_source") or ""
        sb = f"{j['sent_back']}" if j.get("sent_back") is not None else "—"
        unit_sym = "est. units" if j["provider"] == "claude" else "weighted M"
        job_rows.append(
            f"<tr><td><code>{_esc(j['job_id'])}</code></td>"
            f"<td>{_esc(j['date'])}</td>"
            f"<td>{_esc(proj_txt)} <span class='sub'>({_esc(psrc)})</span><br>{_esc(j['title'])}</td>"
            f"<td class='num'>{j['units']:.2f} {_esc(unit_sym)}</td>"
            f"<td class='num'>{_esc(sb)}</td>"
            f"<td>{_esc(mark_txt)}</td></tr>"
        )
    ns_line = ""
    if notes_stats:
        ns_line = (
            f" Notes updated: +{notes_stats['added']} new, {notes_stats['updated']} refreshed, "
            f"{notes_stats['kept_edited']} user-edited kept untouched."
        )

    st = snapshot["stats"]
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>UsageNotes</title>
<style>{_CSS}</style>
</head>
<body>
<div class="wrap">
<header>
  <h1>UsageNotes</h1>
  <p class="sub">Local snapshot generated {_esc(snapshot['generated_text'])} · last {days} days · nothing leaves this computer.</p>
</header>

{overview_html(snapshot)}

<section id="now">
  <h2>Now</h2>
  <div class="grid">{''.join(tiles)}</div>
  <p class="sub">Warnings show at <strong>60%</strong> (heads up) and <strong>80%</strong> (near limit). Estimated units adjust tokens by approximate list price (cache reads count much less than new text or replies), so 1 estimated unit is not 1 token.</p>
</section>

<section id="plan">
  <h2>What fits now</h2>
  {plan_html}
  <p class="sub">Estimates from your readings and past merged or useful jobs.</p>
</section>

{forecast_html}

<section id="advice">
  <h2>Do this to use less</h2>
  {warnings_html}
</section>

<section id="costs">
  <h2>Cost per finished job</h2>
  {costs_html}
</section>

{actions_html}

{reviews_html}

<section id="where">
  <h2>Where it went</h2>
  {where_win_html}
  <div class="grid">
    <div>{_render_simple_table(f'Claude by project ({days}d, est.)', cp['by_project'], 'est. units')}</div>
    <div>{_render_simple_table(f'Claude by model ({days}d, est.)', cp['by_model'], 'est. units')}</div>
  </div>
  {_render_thread_table(f'Claude largest threads ({days}d, est.)', cp['by_thread'], 'est. units')}
  {_render_simple_table(f'Claude kind of work ({days}d, est.)', cp['by_kind'], 'est. units')}
  <div class="note"><strong>How kind of work is labeled:</strong><ul class="compact">{rules_html}</ul></div>
  <div class="grid">
    <div>{_render_simple_table(f'ChatGPT/Codex by project ({days}d, price-weighted M tokens)', xp['by_project'], 'weighted M')}</div>
    <div>{_render_simple_table(f'ChatGPT/Codex by model ({days}d, price-weighted M tokens)', xp['by_model'], 'weighted M')}</div>
  </div>
  {gemini_table}
</section>

<section id="rereading">
  <h2>Re-reading &amp; what-if shortening</h2>
  {rereading_html}
</section>

{repeats_section_html}

<section id="models">
  <h2>By model and effort (medians)</h2>
  <div class="note"><strong>Models got different jobs, so this is not a fair test.</strong> New model names work automatically with no code change. Empty cells mean the log does not record that field. Active time uses T3 Code's completed run times when available, otherwise sums gaps of 5 minutes or less between steps (source stored per job in <code>data/jobs.jsonl</code>).</div>
  {models_effort_table}
</section>

<section id="outcomes">
  <h2>What came out</h2>
  <div class="note"><strong>A merged PR is not the same as value.</strong> Use <code>python -m usagenotes mark &lt;job_id&gt; useful</code> or <code>not-useful</code> to record what actually helped.</div>
  <p class="sub">{_esc(oc['gh_note'])} Marked so far: {oc['marks_useful']} useful, {oc['marks_not_useful']} not useful.</p>
  {outcomes_table}
</section>

<section id="words">
  <h2>Words in requests</h2>
  <div class="note"><strong>This does not prove a cause.</strong> Words only appear alongside usage; project size, task difficulty, and thread length matter more.</div>
  {words_html}
</section>

<section id="notes">
  <h2>Notes &amp; recent jobs</h2>
  <p class="sub">Plain-English entries are saved in <code>data/notes.md</code>.{_esc(ns_line)} Edited entries are never overwritten.</p>
  <div class="table-wrap">
    <table>
      <thead><tr><th>Job ID</th><th>Date</th><th>Project (source) / Thread</th><th class="num">Cost</th><th class="num">Sent back</th><th>Outcome</th></tr></thead>
      <tbody>{''.join(job_rows) if job_rows else '<tr><td colspan="6" class="sub">No jobs yet.</td></tr>'}</tbody>
    </table>
  </div>
</section>

<footer>
  UsageNotes · local read-only run · Claude files: {st['claude_files_scanned']} read / {st['claude_files_cached']} cached ·
  Codex files: {st['codex_files_scanned']} read / {st['codex_files_cached']} cached ·
  Gemini rows: {st['gemini_rows_30d']} ({st['gemini_dups_skipped']} duplicate rows skipped)
</footer>
</div>
</body>
</html>
"""


def write_report(data_dir: Path, snapshot: dict[str, Any], notes_stats: dict[str, int] | None = None) -> Path:
    report_path = data_dir / "report.html"
    atomic_write_text(report_path, render_html(snapshot, notes_stats))
    return report_path
