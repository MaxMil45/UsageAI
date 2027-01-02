"""Command-line entry point for UsageNotes (`python -m usagenotes`)."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any

from .accuracy import PROVIDERS, age_detail, codex_checks, recorded_line
from .actions import (
    RULES_VERSION as ACTION_RULES_VERSION,
    _ClaudeStepsReader,
    _gemini_transcripts,
    action_lines,
    advice,
    load_actions,
    load_gemini_actions,
)
from .analyze import build_snapshot, exportable_job_record
from .cache import atomic_write_json, atomic_write_text, get_cached_entry, load_cache, put_cached_entry, save_cache
from .forecast import build_forecast_report, forecast_main, record_forecasts
from .gh_prs import load_merged_prs
from .insights import job_cost_lines, warning_lines
from .notes import update_notes
from .overview import overview_lines
from .parsers import (
    HOUR as PARSER_HOUR,
    KEEP_DAYS_IN_CACHE as PARSER_KEEP_DAYS,
    _ClaudeFileParser,
    list_claude_files,
    load_antigravity_data,
    load_claude_data,
    load_codex_data,
)
from .plan import STOP_AT, _safe_print, build_plan, load_provider_notes, note_main, plan_lines
from .privacy import sanitize_label
from .readings import (
    claude_steps,
    codex_steps,
    gemini_steps,
    load_readings,
    parse_duration,
    save_display,
    record_readings,
    sync_claude,
    sync_gemini,
    sync_t3,
)
from .report import write_report
from .repeats import (
    KEEP_DAYS as REPEAT_KEEP_DAYS,
    RULES_VERSION as REPEAT_RULES_VERSION,
    _ClaudeReadsReader,
    load_repeats,
    repeat_summary_lines,
    repeats_main,
)
from .reread import format_what_if_effect
from .reviews import load_reviews, review_lines, review_main, summarize
from .t3_db import load_t3_metadata

DEFAULT_ROOT = Path(__file__).resolve().parent.parent


def _parse_now(raw: str | None) -> float:
    if not raw:
        return time.time()
    try:
        return float(raw)
    except ValueError:
        return dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()


def _load_marks(data_dir: Path) -> dict[str, Any]:
    path = data_dir / "marks.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_mark(data_dir: Path, job_id: str, verdict: str, note: str | None, now: float) -> None:
    marks = _load_marks(data_dir)
    marks[job_id] = {
        "verdict": verdict,
        "note": sanitize_label(note, fallback="", max_len=140) if note else "",
        "marked_at": dt.datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M"),
    }
    atomic_write_json(data_dir / "marks.json", marks)


def _print_summary(snapshot: dict[str, Any], report_path: Path, notes_stats: dict[str, int] | None, elapsed: float) -> None:
    now_info = snapshot["now"]
    print("UsageNotes summary")
    print("------------------")
    for line in overview_lines(snapshot):
        print(line)
    for row in now_info["allowance"]:
        tag = " [NEAR LIMIT >=80%]" if row["level"] == "danger" else (" [HEADS UP >=60%]" if row["level"] == "warn" else "")
        resets = f", resets {row['resets_text']}" if row["resets_text"] else ""
        print(f"{row['label']}: {row['figure']}{resets}{tag}")
        if row["pace_text"]:
            print(f"  pace: {row['pace_text']}")
        for line in row["detail"]:
            print(f"  {line}")

    for line in warning_lines(snapshot["warnings"]):
        print(f"Do: {line}")
    for line in advice(snapshot["actions"]):
        print(f"Do: {line}")
    for line in action_lines(snapshot["actions"]):
        print(line)
    g_actions = snapshot.get("gemini_actions") or {}
    for line in advice(g_actions, "Gemini"):
        print(f"Do (Gemini): {line}")
    for line in action_lines(g_actions, provider="Gemini"):
        print(line)
    for line in job_cost_lines(snapshot["job_costs"]):
        print(line)

    if snapshot["reviews"]["jobs"]:
        for line in review_lines(snapshot["reviews"]):
            print(line)

    g = now_info["gemini"]
    if g["available"]:
        t5 = g["tokens_5h"]
        tp = g["tokens_period"]
        cw5 = f", {t5.get('cache_create',0):,} cache write" if t5.get("cache_create") else ""
        cwp = f", {tp.get('cache_create',0):,} cache write" if tp.get("cache_create") else ""
        print(
            f"Gemini/Antigravity tokens (5h: {t5.get('input',0)+t5.get('output',0):,} in/out, {t5.get('cache_read',0):,} cached{cw5}; "
            f"{snapshot['lookback_days']}d: {tp.get('input',0)+tp.get('output',0):,} in/out, {tp.get('cache_read',0):,} cached{cwp})"
        )
    else:
        print("Gemini/Antigravity: usage cache not found")

    rr_all = snapshot.get("rereading") or {}
    for pkey, plabel in (("claude", "Claude"), ("codex", "ChatGPT/Codex"), ("antigravity", "Gemini/Antigravity")):
        rr = rr_all.get(pkey) or {}
        if not rr.get("available"):
            continue
        shares_txt = ", ".join(f"{s['label'].lower()} {s['share_pct']:.0f}%" for s in rr.get("token_shares") or [] if s["tokens"] > 0 or s["key"] in ("new_input", "cache_read", "output"))
        st_info = rr.get("starting_text") or {}
        med_k = int(round((st_info.get("median_tokens") or 0) / 1000))
        st_pct = float(st_info.get("share_of_rereading_pct") or 0.0)
        size_txt = ", ".join(f"{b['label']} {b['share_pct']:.0f}%" for b in rr.get("by_chat_size") or [])
        wi_txt = "; ".join(
            f"{w['label']} {format_what_if_effect(w['savings_low_pct'], w['savings_high_pct'], decimals=0)}"
            for w in rr.get("what_if") or []
        )
        print(f"Re-reading ({plabel}, est. price weights only): {shares_txt}")
        print(f"  by chat size: {size_txt}")
        print(f"  starting text: median ~{med_k}k tokens, {st_pct:.0f}% of re-reading")
        if wi_txt:
            print(f"  what-if shortening (incl. summaries): {wi_txt}")

    for line in repeat_summary_lines(snapshot.get("repeats")):
        print(line)

    wd = snapshot["words"]
    if not wd["enough_data"]:
        print(f"Words: not enough comparable data yet ({wd['comparable_jobs']} comparable jobs; min {wd['min_jobs_rule']} per word).")
    else:
        print(f"Words: {len(wd['higher'])} higher / {len(wd['lower'])} lower (min {wd['min_jobs_rule']} jobs; not proof of a cause).")

    if notes_stats is not None:
        print(
            f"Notes: +{notes_stats['added']} new, {notes_stats['updated']} updated, "
            f"{notes_stats['kept_edited']} user-edited kept."
        )
    print(f"Report: {report_path}  ({elapsed:.2f}s)")


def _reading_main(argv: list[str]) -> int:
    """Record what a provider's own usage display shows right now."""
    rp = argparse.ArgumentParser(prog="python -m usagenotes reading")
    rp.add_argument("provider", choices=["claude", "codex", "gemini"])
    for window in ("session", "week"):
        rp.add_argument(f"--{window}-left", type=float, default=None, help="Percent left (0 = limit hit)")
        rp.add_argument(f"--{window}-resets-in", default=None, help="e.g. 45m, 3h or 2d")
    home = Path.home()
    rp.add_argument("--at", default=None, metavar="HH:MM", help="When the reading was taken, if not now (local time)")
    rp.add_argument("--data-dir", type=Path, default=DEFAULT_ROOT / "data")
    rp.add_argument("--claude-dir", type=Path, default=home / ".claude" / "projects")
    rp.add_argument("--codex-dir", type=Path, default=home / ".codex")
    rp.add_argument("--t3-dir", type=Path, default=home / ".t3" / "userdata")
    rp.add_argument("--now", default=None, help=argparse.SUPPRESS)
    args = rp.parse_args(argv)
    now = _parse_now(args.now)

    at = now
    if args.at is not None:
        try:
            clock = dt.datetime.strptime(args.at, "%H:%M")
        except ValueError:
            rp.error("--at must be a time such as 14:05")
        taken = dt.datetime.fromtimestamp(now).replace(hour=clock.hour, minute=clock.minute, second=0, microsecond=0)
        if taken.timestamp() > now:
            taken -= dt.timedelta(days=1)  # a later clock time means yesterday
        at = taken.timestamp()

    reading: dict[str, Any] = {"provider": args.provider, "at": at, "source": "manual"}
    for window in ("session", "week"):
        left = getattr(args, f"{window}_left")
        if left is not None:
            if not 0 <= left <= 100:
                rp.error(f"--{window}-left must be between 0 and 100")
            reading[f"{window}_left"] = left
        raw = getattr(args, f"{window}_resets_in")
        if raw is not None:
            wait = parse_duration(raw)
            if wait is None:
                rp.error(f"--{window}-resets-in must be a duration such as 45m, 3h or 2d")
            reading[f"{window}_resets_at"] = int(at + wait)
    if "session_left" not in reading and "week_left" not in reading:
        rp.error("give --session-left or --week-left")

    steps: list[tuple[float, float]] = []
    if args.provider == "claude":
        args.data_dir.mkdir(parents=True, exist_ok=True)
        cache = load_cache(args.data_dir / "cache.json")
        steps = claude_steps(load_claude_data(args.claude_dir, cache, now, lookback_days=30))
    elif args.provider == "codex":
        args.data_dir.mkdir(parents=True, exist_ok=True)
        cache = load_cache(args.data_dir / "cache.json")
        steps = codex_steps(load_codex_data(args.codex_dir, cache, now, lookback_days=30))
    elif args.provider == "gemini":
        steps = gemini_steps(load_antigravity_data(args.t3_dir, now))
    record_readings(args.data_dir, args.provider, [reading], steps)
    print(f"Recorded a {args.provider} reading.")
    return 0


def _warm_claude_caches(
    claude_dir: Path,
    claude_files: list[tuple[Path, float]],
    parser_cache: dict[str, Any],
    data_dir: Path,
    now: float,
    lookback_days: int,
    *,
    include_repeats: bool,
) -> set[str]:
    """Parse any Claude log missing from 2+ caches in a single file pass.

    Returns cache keys freshly parsed for `parser_cache` so file-scan stats stay accurate.
    """
    pre_scanned: set[str] = set()
    if not claude_files:
        return pre_scanned
    act_path = data_dir / "actions_cache.json"
    act_cache = load_cache(act_path)
    if act_cache.get("rules") != ACTION_RULES_VERSION:
        act_cache = {"files": {}, "rules": ACTION_RULES_VERSION}
    rep_path = data_dir / "claude_repeats_cache.json"
    rep_cache: dict[str, Any] | None = None
    if include_repeats:
        rep_cache = load_cache(rep_path)
        if rep_cache.get("rules") != REPEAT_RULES_VERSION:
            rep_cache = {"files": {}, "rules": REPEAT_RULES_VERSION}

    parser_scan_cutoff = now - max(lookback_days, 30) * 24 * PARSER_HOUR
    parser_keep_cutoff = now - PARSER_KEEP_DAYS * 24 * PARSER_HOUR
    act_cutoff = now - REPEAT_KEEP_DAYS * 86400
    act_dirty = False
    rep_dirty = False

    for fpath, mtime in claude_files:
        if mtime < act_cutoff and mtime < parser_scan_cutoff:
            continue
        p_sig = a_sig = r_sig = None
        need_p = need_a = need_r = False
        if mtime >= parser_scan_cutoff:
            p_data, p_sig = get_cached_entry(parser_cache, fpath)
            if p_sig is not None and not (p_data is not None and p_data.get("provider") == "claude"):
                need_p = True
        if mtime >= act_cutoff:
            a_data, a_sig = get_cached_entry(act_cache, fpath)
            if a_sig is not None and a_data is None:
                need_a = True
            if rep_cache is not None:
                r_data, r_sig = get_cached_entry(rep_cache, fpath)
                if r_sig is not None and r_data is None:
                    need_r = True
        if int(need_p) + int(need_a) + int(need_r) < 2:
            continue
        try:
            is_sub = "subagents" in fpath.relative_to(claude_dir).parts
        except ValueError:
            is_sub = False
        p_acc = _ClaudeFileParser(fpath, claude_dir, parser_keep_cutoff) if need_p else None
        a_acc = _ClaudeStepsReader(is_sub) if need_a else None
        r_acc = _ClaudeReadsReader(fpath, claude_dir) if need_r else None
        try:
            with open(fpath, "rb") as fh:
                for raw in fh:
                    if not raw:
                        continue
                    has_msg = b'"message"' in raw
                    # Each reader picks its own rows, so one shared pass gives what separate passes give.
                    want_p = p_acc is not None and p_acc.wants_bytes(raw)
                    want_a = a_acc is not None and a_acc.wants_bytes(raw)
                    want_r = r_acc is not None and r_acc.wants_bytes(raw)
                    if not (want_p or want_a or want_r):
                        continue
                    try:
                        obj = json.loads(raw.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if want_p and p_acc is not None:
                        msg_obj = obj.get("message") if has_msg else None
                        has_usage = isinstance(msg_obj, dict) and ("usage" in msg_obj)
                        has_rl = b'"rate_limit_info"' in raw and b'"five_hour"' in raw
                        p_acc.feed(obj, has_rl=has_rl, has_usage=has_usage)
                    if want_a and a_acc is not None:
                        a_acc.feed(obj)
                    if want_r and r_acc is not None:
                        r_acc.feed(obj)
        except OSError:
            continue
        if p_acc is not None and p_sig is not None:
            put_cached_entry(parser_cache, p_sig, p_acc.finish())
            pre_scanned.add(p_sig[0])
        if a_acc is not None and a_sig is not None:
            put_cached_entry(act_cache, a_sig, a_acc.finish())
            act_dirty = True
        if r_acc is not None and r_sig is not None and rep_cache is not None:
            put_cached_entry(rep_cache, r_sig, r_acc.finish())
            rep_dirty = True

    if act_dirty:
        save_cache(act_path, act_cache)
    if rep_dirty and rep_cache is not None:
        save_cache(rep_path, rep_cache)
    return pre_scanned


def load_snapshot(
    args: argparse.Namespace,
    now: float,
    *,
    gh_enabled: bool = True,
    stop_at: float = STOP_AT,
    cap_stop: bool = False,
    include_reviews: bool = True,
    include_repeats: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load local logs, cached PRs, readings, actions, and plan into one snapshot."""
    args.data_dir.mkdir(parents=True, exist_ok=True)
    cache_path = args.data_dir / "cache.json"
    cache_existed = cache_path.exists()
    cache = load_cache(cache_path)
    cache_len_before = len(cache["files"])

    claude_files = list_claude_files(args.claude_dir)
    gemini_transcripts = _gemini_transcripts(args.gemini_dir, args.t3_dir)
    pre_scanned = _warm_claude_caches(
        args.claude_dir,
        claude_files,
        cache,
        args.data_dir,
        now,
        args.days,
        include_repeats=include_repeats,
    )

    claude_data = load_claude_data(
        args.claude_dir, cache, now, lookback_days=args.days, claude_files=claude_files, pre_scanned_keys=pre_scanned
    )
    codex_data = load_codex_data(args.codex_dir, cache, now, lookback_days=args.days)
    gemini_data = load_antigravity_data(args.t3_dir, now, lookback_days=args.days)
    t3_meta = load_t3_metadata(args.t3_dir)
    if (
        not cache_existed
        or pre_scanned
        or claude_data.get("files_scanned", 0) > 0
        or codex_data.get("files_scanned", 0) > 0
        or len(cache["files"]) != cache_len_before
    ):
        save_cache(cache_path, cache)
    archive = load_readings(args.data_dir)
    checks = [r for r in codex_checks(codex_data) if r["at"] <= now]
    if checks:
        record_readings(args.data_dir, "codex", checks, codex_steps(codex_data), existing_readings=archive)
    sync_claude(args.data_dir, claude_data, existing_readings=archive)
    sync_gemini(args.data_dir, args.gemini_dir, gemini_data, now, existing_readings=archive)
    for provider, data, steps_of in (
        ("claude", claude_data, claude_steps),
        ("codex", codex_data, codex_steps),
        ("gemini", gemini_data, gemini_steps),
    ):
        data["readings"] = sync_t3(args.data_dir, args.t3_dir, provider, steps_of(data), now, existing_readings=archive)

    merged_prs = load_merged_prs(
        data_dir=args.data_dir,
        since_ts=now - args.days * 86400,
        known_repos=set(claude_data.get("pr_repos") or []),
        enabled=gh_enabled,
        now=now,
    )
    marks = _load_marks(args.data_dir)
    snapshot = build_snapshot(
        claude_data=claude_data,
        codex_data=codex_data,
        gemini_data=gemini_data,
        merged_prs=merged_prs,
        marks=marks,
        now=now,
        lookback_days=args.days,
        t3_meta=t3_meta,
    )
    sessions = [row for row in snapshot["now"]["allowance"] if row["label"].endswith("5 hours")]
    for provider, row in zip(PROVIDERS, sessions):
        row["detail"].append(recorded_line(archive, provider, now))
        detail = age_detail(archive, provider, now, snapshot["now"]["readings"].get(provider))
        if detail:
            row["detail"].append(detail)
    if include_reviews:
        snapshot["reviews"] = summarize(load_reviews(args.data_dir))
    snapshot["actions"] = load_actions(args.claude_dir, args.data_dir, now, args.days, claude_files=claude_files)
    snapshot["gemini_actions"] = load_gemini_actions(
        args.gemini_dir, args.t3_dir, args.data_dir, now, args.days, transcripts=gemini_transcripts
    )
    if include_repeats:
        session_projects = {
            str(j["session_id"]): str(j["project"])
            for j in snapshot["jobs"]
            if j.get("session_id") and j.get("project")
        }
        snapshot["repeats"] = load_repeats(
            claude_dir=args.claude_dir,
            gemini_dir=args.gemini_dir,
            t3_dir=args.t3_dir,
            data_dir=args.data_dir,
            now=now,
            lookback_days=args.days,
            session_projects=session_projects,
            t3_meta=t3_meta,
            claude_files=claude_files,
            transcripts=gemini_transcripts,
        )
    provider_notes = load_provider_notes(args.data_dir)
    readings_by_prov = {
        "claude": claude_data["readings"],
        "codex": codex_data["readings"],
        "gemini": gemini_data["readings"],
    }
    snapshot["plan"] = build_plan(
        snapshot,
        {
            "claude": (claude_data["readings"], claude_steps(claude_data)),
            "codex": (codex_data["readings"], codex_steps(codex_data)),
            "gemini": (gemini_data["readings"], gemini_steps(gemini_data)),
        },
        now,
        stop_at,
        provider_notes=provider_notes,
        history={key: [r for r in archive if r.get("provider") == key] for key in PROVIDERS},
        cap_stop=cap_stop,
    )
    snapshot["_readings_by_prov"] = readings_by_prov
    return snapshot, merged_prs


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    # Support `python -m usagenotes sample` (invented logs only).
    if argv and argv[0] == "sample":
        from .sample import sample_main
        return sample_main(argv[1:], main, _reading_main, DEFAULT_ROOT / "data")

    # Support `python -m usagenotes compare ...` (dry-run by default).
    if argv and argv[0] == "compare":
        from .compare import compare_main
        return compare_main(argv[1:])

    # Support `python -m usagenotes mark <job_id> useful|not-useful [--note "..."]`.
    if argv and argv[0] == "mark":
        mp = argparse.ArgumentParser(prog="python -m usagenotes mark")
        mp.add_argument("job_id")
        mp.add_argument("verdict", choices=["useful", "not-useful"])
        mp.add_argument("--note", default="")
        mp.add_argument("--data-dir", type=Path, default=DEFAULT_ROOT / "data")
        mp.add_argument("--now", default=None)
        margs = mp.parse_args(argv[1:])
        margs.data_dir.mkdir(parents=True, exist_ok=True)
        _save_mark(margs.data_dir, margs.job_id, margs.verdict, margs.note, _parse_now(margs.now))
        print(f"Marked {margs.job_id} as {margs.verdict}.")
        return 0

    # `python -m usagenotes reading gemini --session-left 40 --session-resets-in 3h`
    if argv and argv[0] == "reading":
        return _reading_main(argv[1:])

    # `python -m usagenotes statusline` records Claude Code status line rate limits.
    if argv and argv[0] == "statusline":
        from .statusline import main as statusline_main
        return statusline_main(argv[1:])

    # `python -m usagenotes note codex "Runs out fast" --stop-at 60`
    if argv and argv[0] == "note":
        return note_main(argv[1:], DEFAULT_ROOT / "data")

    # `python -m usagenotes review MyRepo#12 --model NAME --fault wording:review:"unclear"`
    if argv and argv[0] == "review":
        return review_main(argv[1:], DEFAULT_ROOT / "data", time.time())

    # `python -m usagenotes check "message"` checks a draft before sending it.
    if argv and argv[0] == "check":
        from .check import check_main
        return check_main(argv[1:], DEFAULT_ROOT / "data")

    # `python -m usagenotes coach` turns your own past requests into what to say instead.
    if argv and argv[0] == "coach":
        from .coach import coach_main
        return coach_main(argv[1:])

    # `python -m usagenotes forecast` predicts next-job token use, efficiency, and track record.
    if argv and argv[0] == "forecast":
        return forecast_main(argv[1:], DEFAULT_ROOT / "data")

    # `python -m usagenotes repeats` shows how often chats read the same file text again.
    if argv and argv[0] == "repeats":
        return repeats_main(argv[1:], DEFAULT_ROOT / "data")

    # `python -m usagenotes plan` shows what fits in the allowance that is left.
    plan_only = bool(argv) and argv[0] == "plan"
    if plan_only:
        argv = argv[1:]

    parser = argparse.ArgumentParser(
        prog="python -m usagenotes plan" if plan_only else "python -m usagenotes",
        description="Local AI allowance & token usage monitor (read-only, private).",
    )
    parser.add_argument("--days", type=int, default=30, help="Lookback window in days (default: 30)")
    parser.add_argument("--no-gh", action="store_true", help="Skip read-only GitHub PR lookup via `gh`")
    parser.add_argument("--no-notes", action="store_true", help="Skip updating data/notes.md")
    parser.add_argument("--open", action="store_true", help="Open data/report.html in your browser")
    parser.add_argument("--json", action="store_true", help="Print JSON summary instead of plain text")
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_ROOT / "data")
    home = Path.home()
    parser.add_argument("--claude-dir", type=Path, default=home / ".claude" / "projects")
    parser.add_argument("--codex-dir", type=Path, default=home / ".codex")
    parser.add_argument("--t3-dir", type=Path, default=home / ".t3" / "userdata")
    parser.add_argument("--gemini-dir", type=Path, default=home / ".gemini" / "antigravity")
    parser.add_argument("--now", default=None, help=argparse.SUPPRESS)
    if plan_only:
        parser.add_argument("--stop-at", type=float, default=None, metavar="PERCENT",
                            help=f"Plan up to this much of a session (default: {STOP_AT:.0f}, or each provider's saved limit)")
    args = parser.parse_args(argv)
    if plan_only:
        if args.stop_at is not None and (not math.isfinite(args.stop_at) or not 0 < args.stop_at <= 100):
            parser.error("--stop-at must be above 0 and at most 100")
        args.no_gh = args.no_notes = True  # quick, and only the saved PR results

    t0 = time.perf_counter()
    now = _parse_now(args.now)
    explicit_stop = plan_only and args.stop_at is not None
    effective_stop = args.stop_at if explicit_stop else STOP_AT
    has_repeats_cache = (
        (args.data_dir / "claude_repeats_cache.json").exists()
        or (args.data_dir / "gemini_repeats_cache.json").exists()
    )
    snapshot, merged_prs = load_snapshot(
        args,
        now,
        gh_enabled=not args.no_gh,
        stop_at=effective_stop,
        cap_stop=explicit_stop,
        include_repeats=(not plan_only) or has_repeats_cache,
    )

    # Write per-job records (data/jobs.jsonl) for future model comparisons.
    jobs_lines = [json.dumps(exportable_job_record(j), ensure_ascii=False) for j in snapshot["jobs"]]
    atomic_write_text(args.data_dir / "jobs.jsonl", ("\n".join(jobs_lines) + "\n") if jobs_lines else "")

    readings_by_prov = snapshot.pop("_readings_by_prov", {})
    record_forecasts(args.data_dir, snapshot["jobs"], readings_by_prov, now)
    reviews_raw = load_reviews(args.data_dir)
    snapshot["forecast"] = build_forecast_report(
        snapshot["jobs"],
        readings_by_prov,
        snapshot["plan"],
        reviews_raw,
        args.data_dir,
        now,
    )

    notes_stats = (
        None
        if args.no_notes
        else update_notes(args.data_dir, snapshot["jobs"], gh_status=str(merged_prs.get("status") or "ok"))
    )
    report_path = write_report(args.data_dir, snapshot, notes_stats)
    save_display(args.data_dir, snapshot["now"]["readings"], now if args.now else time.time())
    elapsed = time.perf_counter() - t0

    if args.json:
        # Omit word dicts from raw JSON dump to keep output compact.
        compact = dict(snapshot)
        compact["jobs"] = [{k: v for k, v in j.items() if k != "words"} for j in snapshot["jobs"]]
        print(json.dumps(compact, indent=2))
    elif plan_only:
        _safe_print("\n".join(plan_lines(snapshot, effective_stop)))
    else:
        _print_summary(snapshot, report_path, notes_stats, elapsed)

    if args.open:
        webbrowser.open(report_path.resolve().as_uri())

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
