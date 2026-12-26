"""Offline HTML result page for `python -m usagenotes compare`."""

from __future__ import annotations

import collections
import datetime as dt
import html
import statistics
from pathlib import Path
from typing import Any

from .cache import atomic_write_text
from .compare_stats import compare_pair, detectable_lines
from .report import BASE_CSS
from .reread import claude_weight, step_token_costs

WHAT_NOT_MEASURED = (
    "Large real-world repositories and long multi-file refactors",
    "Back-and-forth clarification with a person over several turns",
    "Code taste, naming, and long-term maintainability beyond automated checks",
    "Web or documentation research, IDE features, or MCP integrations",
    "Exact subscription billing (cost per solved task uses approximate API-style ratios)",
    "Prompt-cache warm-up across a full day of real work",
)


def _esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""), quote=True)


def _fmt_toks(n: float | int | None) -> str:
    if n is None:
        return "—"
    v = float(n)
    if v >= 1_000_000:
        return f"{v / 1e6:.2f}M"
    if v >= 1_000:
        return f"{v / 1e3:.1f}k"
    return f"{int(round(v))}"


def _fmt_sec(sec: float | None) -> str:
    if sec is None:
        return "—"
    s = max(0.0, float(sec))
    if s < 60:
        return f"{s:.1f}s"
    m = int(s // 60)
    rem = int(round(s - m * 60))
    return f"{m}m {rem}s" if m < 60 else f"{m // 60}h {m % 60}m"


def _med_range(vals: list[float], fmt) -> str:
    if not vals:
        return "—"
    med = statistics.median(vals)
    lo = min(vals)
    hi = max(vals)
    if len(vals) == 1 or abs(hi - lo) < 1e-9:
        return fmt(med)
    return f"{fmt(med)} ({fmt(lo)}–{fmt(hi)})"


def _estimate_run_cost(rec: dict[str, Any]) -> float:
    prov = str(rec.get("provider") or "claude")
    ratio_key = prov if prov in ("claude", "codex", "antigravity") else "claude"
    toks = rec.get("tokens") or {}
    w = claude_weight(str(rec.get("model") or "")) if ratio_key == "claude" else 1.0
    comps = step_token_costs(
        provider=ratio_key,
        inp=int(toks.get("input") or 0),
        cr=int(toks.get("cache_read") or 0),
        cc=int(toks.get("cache_write") or 0),
        out=int(toks.get("output") or 0),
        cc_5m=int(toks.get("cache_write_5m") or 0),
        cc_1h=int(toks.get("cache_write_1h") or 0),
        weight=w,
    )
    return sum(comps.values())


def _is_solved(rec: dict[str, Any]) -> bool:
    tot = int(rec.get("checks_total") or 0)
    passed = int(rec.get("checks_passed") or 0)
    unexp = rec.get("unexpected_files_changed") or []
    return rec.get("outcome") == "ok" and tot > 0 and passed == tot and not unexp


def _tools_key(rec: dict[str, Any]) -> str:
    tools = rec.get("tools_allowed") or []
    if isinstance(tools, list) and tools:
        return ",".join(sorted(str(t) for t in tools))
    return "unknown"


def summarize_group(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate records for a single (task_set_version, cli_version) group.

    Never mixes runs with different `tools_allowed` into the same row.
    """
    by_key: dict[tuple[str, str, str, str], list[dict[str, Any]]] = collections.defaultdict(list)
    for r in records:
        key = (
            str(r.get("provider") or "unknown"),
            str(r.get("model") or "unknown"),
            str(r.get("effort") or "default"),
            _tools_key(r),
        )
        by_key[key].append(r)

    rows: list[dict[str, Any]] = []
    for (prov, model, effort, tkey), grecs in sorted(by_key.items()):
        checks_passed = sum(
            int(x.get("checks_passed") or 0) if x.get("outcome") in ("ok", "failed_checks") else 0
            for x in grecs
        )
        checks_total = sum(int(x.get("checks_total") or 0) for x in grecs)
        solved = sum(1 for x in grecs if _is_solved(x))
        times = [float(x["elapsed_seconds"]) for x in grecs if x.get("elapsed_seconds") is not None]
        inp_vals = [float((x.get("tokens") or {}).get("input") or 0) for x in grecs]
        cr_vals = [float((x.get("tokens") or {}).get("cache_read") or 0) for x in grecs]
        cc_vals = [float((x.get("tokens") or {}).get("cache_write") or 0) for x in grecs]
        out_vals = [float((x.get("tokens") or {}).get("output") or 0) for x in grecs]
        tot_tok_vals = [i + cr + cc + o for i, cr, cc, o in zip(inp_vals, cr_vals, cc_vals, out_vals)]
        steps_vals = [float(x["steps"]) for x in grecs if x.get("steps") is not None]
        total_cost = sum(_estimate_run_cost(x) for x in grecs)
        cost_per_solved = (total_cost / solved) if solved > 0 else None
        outcomes = collections.Counter(str(x.get("outcome") or "crash") for x in grecs)
        unexp_runs = sum(1 for x in grecs if (x.get("unexpected_files_changed") or []))
        repeats_by_task = collections.Counter(str(x.get("task_id") or "") for x in grecs)
        min_repeats = min(repeats_by_task.values()) if repeats_by_task else 0

        rows.append(
            {
                "provider": prov,
                "model": model,
                "effort": effort,
                "tools_key": tkey,
                "runs": len(grecs),
                "min_repeats_per_task": min_repeats,
                "solved": solved,
                "checks_passed": checks_passed,
                "checks_total": checks_total,
                "time_med_range": _med_range(times, _fmt_sec),
                "tokens_total_med_range": _med_range(tot_tok_vals, _fmt_toks),
                "tokens_in_med_range": _med_range(inp_vals, _fmt_toks),
                "tokens_cr_med_range": _med_range(cr_vals, _fmt_toks),
                "tokens_cc_med_range": _med_range(cc_vals, _fmt_toks),
                "tokens_out_med_range": _med_range(out_vals, _fmt_toks),
                "steps_med_range": _med_range(steps_vals, lambda v: f"{v:.0f}"),
                "total_cost": round(total_cost, 4),
                "cost_per_solved": round(cost_per_solved, 4) if cost_per_solved is not None else None,
                "outcomes": dict(outcomes),
                "unexpected_file_runs": unexp_runs,
            }
        )
    return rows


def _per_task(records: list[dict[str, Any]], row: dict[str, Any]) -> dict[str, tuple[float, float]]:
    """{task_id: (share of this row's runs that solved it, mean tokens of completed runs)}."""
    key = (row["provider"], row["model"], row["effort"], row["tools_key"])
    mine: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for x in records:
        got = (str(x.get("provider") or "unknown"), str(x.get("model") or "unknown"),
               str(x.get("effort") or "default"), _tools_key(x))
        if got == key:
            mine[str(x.get("task_id") or "")].append(x)
    out = {}
    for tid, runs in mine.items():
        tokens = [
            sum(int((x.get("tokens") or {}).get(k) or 0) for k in ("input", "cache_read", "cache_write", "output"))
            for x in runs if x.get("outcome") in ("ok", "failed_checks")
        ]
        out[tid] = (sum(map(_is_solved, runs)) / len(runs), statistics.mean(tokens) if tokens else 0.0)
    return out


def _comparison_html(records: list[dict[str, Any]], rows: list[dict[str, Any]], task_count: int) -> str:
    def name(r: dict[str, Any]) -> str:
        return f"{r['model']} ({r['effort']})"

    lines: list[str] = []
    spreads: list[float] = []
    per = [_per_task(records, r) for r in rows]
    for i, a in enumerate(rows):
        for j in range(i + 1, len(rows)):
            b = rows[j]
            res = compare_pair(per[i], per[j])
            if not res["tasks"]:
                continue
            if res["log_sd"] is not None:
                spreads.append(res["log_sd"])
            if res["pass_differs"]:
                better = a if res["only_a"] > res["only_b"] else b
                passed = f"{name(better)} solved more tasks"
            else:
                passed = "no difference found"
            passed += f" (only the first: {res['only_a']}, only the second: {res['only_b']}, p={res['p_pass']:.2f})"
            ratio = res["token_ratio"]
            if ratio is None:
                used = "too few completed tasks to compare"
            elif res["tokens_differ"]:
                more, times = (a, ratio) if ratio > 1 else (b, 1 / ratio)
                used = f"{name(more)} used about {times:.2f}x the tokens"
            else:
                used = f"no difference found (first/second {ratio:.2f}x)"
            lines.append(
                f"<li><strong>{_esc(name(a))}</strong> and <strong>{_esc(name(b))}</strong>, "
                f"{res['tasks']} shared tasks. Passes: {_esc(passed)}. Tokens: {_esc(used)}.</li>"
            )
    found = "".join(lines) or "<li>Two models with shared tasks are needed for a comparison.</li>"
    limits = "".join(
        f"<p class='sub'>{_esc(line)}</p>"
        for line in detectable_lines(task_count, statistics.median(spreads) if spreads else None)
    )
    return f"<h3>Task by task</h3><ul class='compact'>{found}</ul>{limits}"


def render_compare_html(
    records: list[dict[str, Any]],
    *,
    generated_at: float | None = None,
) -> str:
    """Render an offline HTML comparison report grouped strictly by version."""
    gen_txt = dt.datetime.fromtimestamp(generated_at).strftime("%Y-%m-%d %H:%M") if generated_at else dt.datetime.now().strftime("%Y-%m-%d %H:%M")

    groups: dict[tuple[str, str], list[dict[str, Any]]] = collections.defaultdict(list)
    for r in records:
        key = (
            str(r.get("task_set_version") or "unknown"),
            str(r.get("cli_version") or "unknown"),
        )
        groups[key].append(r)

    group_html: list[str] = []
    if not groups:
        group_html.append("<section><p class='sub'>No comparison runs recorded yet. Dry-run is the default; use <code>python -m usagenotes compare --run --max-runs &lt;N&gt;</code> to run tests.</p></section>")

    if len(groups) > 1:
        group_html.append(
            "<div class='note'><strong>Multiple versions found.</strong> Results from different task-set versions or CLI versions are kept strictly separate below and must not be mixed.</div>"
        )

    for (tsv, cliv), grecs in sorted(groups.items(), reverse=True):
        rows = summarize_group(grecs)
        unc_note = (
            "<strong>Compared task by task.</strong> \"No difference found\" means this set could not "
            "tell the models apart, not that they perform alike."
        )
        if any(r["min_repeats_per_task"] <= 1 for r in rows):
            unc_note += " One run per task: never judge a model from a single task."

        body = []
        for r in rows:
            cps = f"{r['cost_per_solved']:.3f}" if r["cost_per_solved"] is not None else "—"
            oc_txt = ", ".join(f"{k}: {v}" for k, v in sorted(r["outcomes"].items()))
            body.append(
                f"<tr>"
                f"<td>{_esc(r['provider'])}<br><code>{_esc(r['model'])}</code><br><span class='sub'>effort: {_esc(r['effort'])} · tools: {_esc(r['tools_key'])}</span></td>"
                f"<td class='num'>{r['checks_passed']} / {r['checks_total']}<br><span class='sub'>{r['solved']}/{r['runs']} solved</span></td>"
                f"<td class='num'>{_esc(r['time_med_range'])}</td>"
                f"<td class='num'>{_esc(r['tokens_total_med_range'])}<br><span class='sub'>in {_esc(r['tokens_in_med_range'])} · cr {_esc(r['tokens_cr_med_range'])} · out {_esc(r['tokens_out_med_range'])}</span></td>"
                f"<td class='num'>{_esc(r['steps_med_range'])}</td>"
                f"<td class='num'>{_esc(cps)}</td>"
                f"<td class='num'>{r['unexpected_file_runs']}</td>"
                f"<td>{_esc(oc_txt)}</td>"
                f"</tr>"
            )

        # Per-task matrix
        task_ids = sorted({str(x.get("task_id") or "") for x in grecs})
        model_labels = [(r["provider"], r["model"], r["effort"], r["tools_key"]) for r in rows]
        m_headers = "".join(f"<th><code>{_esc(m)}</code><br><span class='sub'>{_esc(p)} · {_esc(e)} · {_esc(tk)}</span></th>" for p, m, e, tk in model_labels)
        t_rows = []
        per_model = [_per_task(grecs, r) for r in rows]
        for tid in task_ids:
            cells = []
            for p, m, e, tk in model_labels:
                matching = [
                    x for x in grecs
                    if x.get("task_id") == tid and x.get("provider") == p and x.get("model") == m and str(x.get("effort") or "default") == e and _tools_key(x) == tk
                ]
                if not matching:
                    cells.append("<td class='sub'>—</td>")
                    continue
                cp = sum(int(x.get("checks_passed") or 0) if x.get("outcome") in ("ok", "failed_checks") else 0 for x in matching)
                ct = sum(int(x.get("checks_total") or 0) for x in matching)
                ocs = collections.Counter(str(x.get("outcome") or "crash") for x in matching)
                non_ok = ", ".join(f"{k}:{v}" for k, v in sorted(ocs.items()) if k not in ("ok", "failed_checks"))
                extra = f"<br><span class='sub'>{_esc(non_ok)}</span>" if non_ok else ""
                cells.append(f"<td>{cp}/{ct} ({len(matching)}r){extra}</td>")
            solved_shares = [p[tid][0] for p in per_model if tid in p]
            flat = ""
            if len(solved_shares) > 1 and (min(solved_shares) == 1.0 or max(solved_shares) == 0.0):
                which = "all passed" if min(solved_shares) == 1.0 else "all failed"
                flat = f"<br><span class='sub'>uninformative: {which}</span>"
            t_rows.append(f"<tr><td><code>{_esc(tid)}</code>{flat}</td>{''.join(cells)}</tr>")

        providers_in_group = sorted({r["provider"] for r in rows})
        tool_sets_in_group = sorted({r["tools_key"] for r in rows})
        tool_note = (
            "<div class='note'><strong>Model vs. tool:</strong> A comparison inside one command-line tool is fair for models. "
            "A comparison across tools compares <em>model plus tool</em> (harness, prompts, and shell rules differ). "
            "Runs with different allowed tools are kept in separate rows.</div>"
        )
        if len(providers_in_group) > 1 or len(tool_sets_in_group) > 1:
            unc_note = unc_note + " This table spans multiple providers or tool sets."

        group_html.append(
            f"<section>"
            f"<h2>Task set <code>{_esc(tsv)}</code> · CLI <code>{_esc(cliv)}</code></h2>"
            f"<div class='note'>{unc_note}</div>"
            f"{tool_note}"
            f"{_comparison_html(grecs, rows, len(task_ids))}"
            f"<div class='table-wrap'><table><thead><tr>"
            f"<th>Model</th><th class='num'>Checks</th><th class='num'>Time (med, range)</th>"
            f"<th class='num'>Tokens (med, range)</th><th class='num'>Steps</th>"
            f"<th class='num'>Est. cost / solved (failed runs included)</th><th class='num'>Bad edits</th><th>Outcomes</th>"
            f"</tr></thead><tbody>{''.join(body)}</tbody></table></div>"
            f"<h3>By task</h3>"
            f"<div class='table-wrap'><table><thead><tr><th>Task</th>{m_headers}</tr></thead>"
            f"<tbody>{''.join(t_rows)}</tbody></table></div>"
            f"</section>"
        )

    not_measured_html = "".join(f"<li>{_esc(item)}</li>" for item in WHAT_NOT_MEASURED)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>UsageNotes — Model comparison</title>
<style>{BASE_CSS}</style>
</head>
<body>
<div class="wrap">
<header>
  <h1>UsageNotes — Model comparison</h1>
  <p class="sub">Local offline results generated {_esc(gen_txt)} · grouped strictly by task-set and CLI version.</p>
</header>
{''.join(group_html)}
<section>
  <h2>What this test does not measure</h2>
  <ul class="compact">{not_measured_html}</ul>
  <p class="sub">Cost per solved task uses approximate API-style token ratios (not exact subscription billing).</p>
</section>
<footer>UsageNotes · fair model test report · read-only local data</footer>
</div>
</body>
</html>
"""


def write_compare_report(out_dir: Path, records: list[dict[str, Any]], generated_at: float | None = None) -> Path:
    report_path = out_dir / "report.html"
    atomic_write_text(report_path, render_compare_html(records, generated_at=generated_at))
    return report_path
