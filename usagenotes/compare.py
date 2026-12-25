"""Fair local model comparison harness (`python -m usagenotes compare`).

- Dry-run is the DEFAULT; real runs require `--run`.
- Uses a fixed set of invented coding tasks under `usagenotes/compare_tasks/`.
- Hidden checks live outside the temporary workspace and run after the model exits.
- Never mixes results across different task-set or CLI versions.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from .analyze import analyze_now
from .cache import atomic_write_text, load_cache
from .compare_report import write_compare_report
from .parsers import load_antigravity_data, load_claude_data, load_codex_data

TASK_SET_VERSION = "1.0.0"
DEFAULT_ROOT = Path(__file__).resolve().parent.parent
TASKS_DIR = Path(__file__).resolve().parent / "compare_tasks"
DEFAULT_REPEATS = 3
DEFAULT_MAX_ALLOWANCE_PCT = 60.0
DEFAULT_TIMEOUT_SECONDS = 900  # 15 minutes
CHECK_TIMEOUT_SECONDS = 30

_REFUSAL_MARKERS = (
    "i cannot fulfill",
    "i can't fulfill",
    "i cannot comply",
    "i can't help with that",
    "unable to complete this request due to",
    "refused the request",
)

# Plain-English description of what each CLI runner can and cannot limit.
CLI_LIMITATIONS: dict[str, str] = {
    "claude": (
        "Uses `--restricted --strict-mcp-config --permission-mode acceptEdits "
        "--permission-prompts none --no-session-persistence --disable-slash-commands`. "
        "By default, code-running tools (Bash/PowerShell) and WebFetch are removed and file tools "
        "are confined to the temp folder (so the model cannot run tests itself; hidden checks run afterwards). "
        "If `--allow-shell` is passed, shell commands are NOT OS-sandboxed to the temp folder by Claude Code. "
        "No built-in subscription-% stop flag exists; the runner checks local logs read-only between runs."
    ),
    "codex": (
        "Uses `codex exec --json --ephemeral --ignore-user-config --ignore-rules "
        "--skip-git-repo-check --no-read-memories --no-subagents --web-search disabled "
        "-s workspace-write -C <temp_dir>`. "
        "Writes are sandboxed to the temp folder, but reads outside the temp folder are not guaranteed "
        "to be blocked on Windows. Auth still uses CODEX_HOME. "
        "No built-in allowance-% stop flag exists; the runner checks local logs read-only between runs."
    ),
    "gemini": (
        "No Gemini/Antigravity CLI binary (`gemini`, `gemini-cli`, `antigravity`, `agy`) was found on this machine. "
        "If one is installed later, supply `--gemini-cmd <binary>`."
    ),
    "fake": (
        "Local fake runner command used for testing the harness without calling any model."
    ),
}


def load_tasks(tasks_dir: Path = TASKS_DIR) -> list[dict[str, Any]]:
    """Load task definitions from `compare_tasks/*/task.json`."""
    tasks: list[dict[str, Any]] = []
    if not tasks_dir.exists():
        return tasks
    for tdir in sorted(tasks_dir.iterdir()):
        meta_path = tdir / "task.json"
        if not tdir.is_dir() or not meta_path.exists():
            continue
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["task_dir"] = tdir
        meta["workspace_dir"] = tdir / "workspace"
        meta["check_script"] = tdir / "checks" / "check.py"
        tasks.append(meta)
    return tasks


def parse_model_spec(raw: str, default_effort: str | None = None) -> dict[str, Any]:
    """Parse `model`, `provider:model`, or `provider:model:effort`.

    Any unseen model name works without changing code.
    """
    s = raw.strip()
    if not s:
        raise ValueError("Empty model name")
    parts = s.split(":")
    known_providers = {"claude", "codex", "gemini", "fake"}
    if parts[0].lower() in known_providers and len(parts) >= 2:
        provider = parts[0].lower()
        model = parts[1].strip()
        effort = parts[2].strip().lower() if len(parts) >= 3 and parts[2].strip() else default_effort
    else:
        model = s
        low = model.lower()
        if any(k in low for k in ("claude", "sonnet", "opus", "haiku", "fable")):
            provider = "claude"
        elif any(k in low for k in ("gpt", "codex", "o1", "o3", "o4", "astra")):
            provider = "codex"
        elif "gemini" in low:
            provider = "gemini"
        else:
            provider = "claude"
        effort = default_effort
    if not model:
        raise ValueError(f"Invalid model spec: {raw!r}")
    return {"provider": provider, "model": model, "effort": effort}


def detect_cli_version(provider: str, *, custom_cmd: str | None = None) -> tuple[bool, str]:
    """Return (available, version_string) without invoking any model."""
    if provider == "fake":
        return bool(custom_cmd), "fake-runner-1.0"
    if provider == "gemini":
        cmd = custom_cmd or shutil.which("gemini") or shutil.which("gemini-cli") or shutil.which("agy")
        if not cmd:
            return False, "not-installed"
        exe = cmd
    elif provider == "claude":
        exe = shutil.which("claude")
    elif provider == "codex":
        exe = shutil.which("codex")
    else:
        return False, "unsupported-provider"

    if not exe:
        return False, "not-installed"
    try:
        res = subprocess.run(
            [exe, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        out = (res.stdout or res.stderr or "").strip().splitlines()
        return True, (out[0][:80] if out else "unknown")
    except (OSError, subprocess.SubprocessError):
        return False, "version-check-failed"


def build_cli_command(
    *,
    provider: str,
    model: str,
    effort: str | None,
    workspace: Path,
    last_msg_path: Path,
    allow_shell: bool = False,
    fake_cmd: str | None = None,
    gemini_cmd: str | None = None,
) -> list[str]:
    """Build the non-interactive CLI invocation for a single task run."""
    if provider == "fake":
        if not fake_cmd:
            raise ValueError("--fake-cmd is required for provider 'fake'")
        # Run fake script using current Python executable if it's a .py file.
        if fake_cmd.lower().endswith(".py"):
            cmd = [sys.executable, fake_cmd]
        else:
            cmd = [fake_cmd]
        cmd.extend(["--model", model, "--workspace", str(workspace)])
        if effort:
            cmd.extend(["--effort", effort])
        return cmd

    if provider == "claude":
        exe = shutil.which("claude") or "claude"
        cmd = [
            exe,
            "-p",
            "--output-format", "json",
            "--model", model,
            "--restricted",
            "--strict-mcp-config",
            "--permission-mode", "acceptEdits",
            "--permission-prompts", "none",
            "--no-session-persistence",
            "--disable-slash-commands",
        ]
        if effort:
            cmd.extend(["--effort", effort])
        if allow_shell:
            cmd.extend(["--tools", "Read,Edit,Write,Glob,Grep,Bash"])
        return cmd

    if provider == "codex":
        exe = shutil.which("codex") or "codex"
        cmd = [
            exe,
            "exec",
            "--json",
            "--ephemeral",
            "--ignore-user-config",
            "--ignore-rules",
            "--skip-git-repo-check",
            "--no-read-memories",
            "--no-subagents",
            "--web-search", "disabled",
            "-s", "workspace-write",
            "-C", str(workspace),
            "-m", model,
            "-o", str(last_msg_path),
        ]
        if effort:
            cmd.extend(["--effort", effort])
        cmd.append("-")  # Read prompt from stdin
        return cmd

    if provider == "gemini":
        exe = gemini_cmd or shutil.which("gemini") or "gemini"
        cmd = [exe, "-p", "--output-format", "json", "-m", model]
        return cmd

    raise ValueError(f"Unsupported provider: {provider}")


def _hash_workspace(workspace: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    if not workspace.exists():
        return hashes
    for path in sorted(workspace.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(workspace).as_posix()
        if rel.startswith("__pycache__/") or "/__pycache__/" in rel or rel.endswith(".pyc"):
            continue
        h = hashlib.sha256()
        h.update(path.read_bytes())
        hashes[rel] = h.hexdigest()
    return hashes


def _diff_workspace(before: dict[str, str], after: dict[str, str]) -> list[str]:
    keys = sorted(set(before) | set(after))
    return [k for k in keys if before.get(k) != after.get(k)]


def _find_unexpected_changes(task: dict[str, Any], changed: list[str]) -> list[str]:
    allowed = {p.replace("\\", "/") for p in (task.get("allowed_files") or [])}
    protected = {p.replace("\\", "/") for p in (task.get("protected_files") or [])}
    bad: list[str] = []
    for f in changed:
        if f in protected:
            bad.append(f)
        elif f not in allowed:
            bad.append(f)
    return sorted(set(bad))


def _looks_like_refusal(text: str) -> bool:
    low = (text or "").lower()
    return any(m in low for m in _REFUSAL_MARKERS)


def _parse_cli_output(provider: str, stdout: str, stderr: str) -> dict[str, Any]:
    """Extract normalized tokens, steps, model id, and refusal flag from CLI output."""
    tokens = {
        "input": 0,
        "cache_read": 0,
        "cache_write": 0,
        "cache_write_5m": 0,
        "cache_write_1h": 0,
        "output": 0,
    }
    steps: int | None = None
    reported_model: str | None = None
    text_blob = ""
    is_refusal = False

    if provider in ("claude", "fake"):
        try:
            obj = json.loads(stdout.strip())
            if isinstance(obj, dict):
                if obj.get("is_refusal") or obj.get("outcome") == "refusal":
                    is_refusal = True
                if obj.get("model"):
                    reported_model = str(obj["model"])
                if obj.get("num_turns") is not None:
                    steps = int(obj["num_turns"])
                elif obj.get("steps") is not None:
                    steps = int(obj["steps"])
                u = obj.get("usage") or {}
                if isinstance(u, dict):
                    tokens["input"] = int(u.get("input_tokens") or u.get("input") or 0)
                    tokens["cache_read"] = int(u.get("cache_read_input_tokens") or u.get("cache_read") or 0)
                    tokens["cache_write"] = int(u.get("cache_creation_input_tokens") or u.get("cache_write") or 0)
                    tokens["output"] = int(u.get("output_tokens") or u.get("output") or 0)
                    cc_d = u.get("cache_creation")
                    if isinstance(cc_d, dict):
                        tokens["cache_write_5m"] = int(cc_d.get("ephemeral_5m_input_tokens") or 0)
                        tokens["cache_write_1h"] = int(cc_d.get("ephemeral_1h_input_tokens") or 0)
                if isinstance(obj.get("result"), str):
                    text_blob = obj["result"]
                if obj.get("stop_reason") == "refusal":
                    is_refusal = True
                if obj.get("subtype") == "error_during_execution" and not text_blob:
                    text_blob = str(obj.get("error") or "")
        except ValueError:
            text_blob = stdout or stderr
    elif provider == "codex":
        turn_count = 0
        for line in (stdout or "").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("type") in ("turn.completed", "turn_completed"):
                turn_count += 1
                u = ev.get("usage") or {}
                if isinstance(u, dict):
                    inp = int(u.get("input_tokens") or 0)
                    cached = int(u.get("cached_input_tokens") or 0)
                    tokens["input"] += max(0, inp - cached)
                    tokens["cache_read"] += cached
                    tokens["output"] += int(u.get("output_tokens") or 0)
            if ev.get("model"):
                reported_model = str(ev["model"])
            msg = ev.get("message") or ev.get("text")
            if isinstance(msg, str):
                text_blob += "\n" + msg
        if turn_count > 0:
            steps = turn_count
    else:
        text_blob = stdout or stderr

    if not is_refusal and _looks_like_refusal(text_blob):
        is_refusal = True

    return {
        "tokens": tokens,
        "steps": steps,
        "reported_model": reported_model,
        "is_refusal": is_refusal,
        "text_preview": text_blob[:240],
    }


def _read_allowance_pct(
    provider: str,
    *,
    data_dir: Path,
    claude_dir: Path,
    codex_dir: Path,
    t3_dir: Path,
    now: float,
    allowance_override: dict[str, float] | None = None,
) -> float | None:
    """Read current allowance % (read-only) for stop-limit checks."""
    if allowance_override is not None:
        return allowance_override.get(provider)
    if provider not in ("claude", "codex"):
        return None
    cache = load_cache(data_dir / "cache.json")
    claude_data = load_claude_data(claude_dir, cache, now, lookback_days=30) if provider == "claude" else {"msgs": [], "hits": []}
    codex_data = load_codex_data(codex_dir, cache, now, lookback_days=30) if provider == "codex" else {"records": [], "rate_limits": None}
    gemini_data = {"available": False}
    info = analyze_now(claude_data, codex_data, gemini_data, now)
    if provider == "claude":
        c = info["claude"]
        if c.get("active") and c.get("pct_high") is not None:
            return float(c["pct_high"])
        return 0.0
    if provider == "codex":
        vals = [float(w["used_pct"]) for w in info["codex"] if w.get("active")]
        return max(vals) if vals else 0.0
    return None


def estimate_expected_use(
    jobs_path: Path,
    specs: list[dict[str, Any]],
    *,
    num_tasks: int,
    repeats: int,
) -> dict[str, Any]:
    """Estimate rough token use from past jobs in `data/jobs.jsonl`."""
    jobs: list[dict[str, Any]] = []
    if jobs_path.exists():
        for line in jobs_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    jobs.append(obj)
            except ValueError:
                continue

    runs_per_model = num_tasks * repeats
    per_model: list[dict[str, Any]] = []
    for sp in specs:
        prov = sp["provider"]
        model = sp["model"]
        exact = [j for j in jobs if j.get("provider") == prov and j.get("model") == model]
        same_prov = [j for j in jobs if j.get("provider") == prov]
        pool = exact if len(exact) >= 3 else (same_prov if same_prov else [])
        basis = f"exact model ({len(exact)} jobs)" if len(exact) >= 3 else (f"provider median ({len(same_prov)} jobs)" if same_prov else "no past jobs")
        if pool:
            med_in = int(round(statistics.median(int(j.get("input_tokens") or 0) for j in pool)))
            med_cr = int(round(statistics.median(int(j.get("cache_read_tokens") or 0) for j in pool)))
            med_cc = int(round(statistics.median(int(j.get("cache_write_tokens") or 0) for j in pool)))
            med_out = int(round(statistics.median(int(j.get("output_tokens") or 0) for j in pool)))
            per_model.append(
                {
                    "provider": prov,
                    "model": model,
                    "effort": sp.get("effort"),
                    "runs": runs_per_model,
                    "basis": basis,
                    "est_per_run": {"input": med_in, "cache_read": med_cr, "cache_write": med_cc, "output": med_out},
                    "est_total": {
                        "input": med_in * runs_per_model,
                        "cache_read": med_cr * runs_per_model,
                        "cache_write": med_cc * runs_per_model,
                        "output": med_out * runs_per_model,
                    },
                }
            )
        else:
            per_model.append(
                {
                    "provider": prov,
                    "model": model,
                    "effort": sp.get("effort"),
                    "runs": runs_per_model,
                    "basis": basis,
                    "est_per_run": None,
                    "est_total": None,
                }
            )
    return {
        "jobs_loaded": len(jobs),
        "runs_per_model": runs_per_model,
        "per_model": per_model,
    }


def _build_run_schedule(
    specs: list[dict[str, Any]],
    tasks: list[dict[str, Any]],
    repeats: int,
    seed: int | None = None,
) -> list[dict[str, Any]]:
    """Build a mixed-order schedule across repeats and tasks."""
    rng = random.Random(seed)
    schedule: list[dict[str, Any]] = []
    for rep in range(1, repeats + 1):
        block: list[dict[str, Any]] = []
        for task in tasks:
            for sp in specs:
                block.append({"repeat": rep, "task": task, "spec": sp})
        rng.shuffle(block)
        schedule.extend(block)
    return schedule


def _run_hidden_check(task: dict[str, Any], workspace: Path, result_file: Path) -> tuple[int, int, str]:
    check_script = Path(task["check_script"])
    if not check_script.exists():
        return 0, 0, "check script missing"
    try:
        res = subprocess.run(
            [sys.executable, str(check_script), str(workspace), str(result_file)],
            capture_output=True,
            text=True,
            timeout=CHECK_TIMEOUT_SECONDS,
            check=False,
        )
        if result_file.exists():
            data = json.loads(result_file.read_text(encoding="utf-8"))
            return int(data.get("passed") or 0), int(data.get("total") or 0), ""
        return 0, 0, (res.stderr or res.stdout or "check produced no output")[:160]
    except subprocess.TimeoutExpired:
        return 0, 0, "check timed out"
    except (OSError, ValueError) as exc:
        return 0, 0, f"check error: {exc}"[:160]


def _run_single_task(
    *,
    run_id: str,
    item: dict[str, Any],
    cli_version: str,
    timeout_seconds: int,
    allow_shell: bool,
    fake_cmd: str | None,
    gemini_cmd: str | None,
    allowance_before: float | None,
) -> dict[str, Any]:
    task = item["task"]
    sp = item["spec"]
    provider = sp["provider"]
    model = sp["model"]
    effort = sp.get("effort")

    with tempfile.TemporaryDirectory(prefix="usagenotes-cmp-") as td:
        td_path = Path(td)
        workspace = td_path / "work"
        shutil.copytree(task["workspace_dir"], workspace)
        last_msg_path = td_path / "last_message.txt"
        check_out_path = td_path / "check_result.json"

        before_hashes = _hash_workspace(workspace)
        cmd = build_cli_command(
            provider=provider,
            model=model,
            effort=effort,
            workspace=workspace,
            last_msg_path=last_msg_path,
            allow_shell=allow_shell,
            fake_cmd=fake_cmd,
            gemini_cmd=gemini_cmd,
        )

        brief = str(task["brief"])
        t0 = time.perf_counter()
        outcome = "ok"
        error = ""
        stdout = ""
        stderr = ""
        try:
            proc = subprocess.run(
                cmd,
                input=brief,
                cwd=str(workspace),
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
            stdout = proc.stdout or ""
            stderr = proc.stderr or ""
            if proc.returncode != 0:
                parsed_err = _parse_cli_output(provider, stdout, stderr)
                if parsed_err["is_refusal"]:
                    outcome = "refusal"
                    error = parsed_err["text_preview"] or "model refused request"
                else:
                    outcome = "crash"
                    error = f"exit code {proc.returncode}: {(stderr or stdout).strip()[:160]}"
        except subprocess.TimeoutExpired:
            outcome = "timeout"
            error = f"timed out after {timeout_seconds}s"
        except OSError as exc:
            outcome = "crash"
            error = f"launch error: {exc}"[:160]

        elapsed = round(time.perf_counter() - t0, 3)
        parsed = _parse_cli_output(provider, stdout, stderr)
        if outcome == "ok" and parsed["is_refusal"]:
            outcome = "refusal"
            error = parsed["text_preview"] or "model refused request"

        after_hashes = _hash_workspace(workspace)
        changed = _diff_workspace(before_hashes, after_hashes)
        unexpected = _find_unexpected_changes(task, changed)

        checks_passed, checks_total, check_err = _run_hidden_check(task, workspace, check_out_path)
        if check_err and not error:
            error = check_err

        if outcome == "ok" and (checks_passed < checks_total or unexpected):
            outcome = "failed_checks"

        return {
            "run_id": run_id,
            "timestamp": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "task_set_version": TASK_SET_VERSION,
            "cli_version": cli_version,
            "provider": provider,
            "model": parsed["reported_model"] or model,
            "effort": effort,
            "task_id": task["id"],
            "repeat": item["repeat"],
            "elapsed_seconds": elapsed,
            "tokens": parsed["tokens"],
            "steps": parsed["steps"],
            "checks_passed": checks_passed,
            "checks_total": checks_total,
            "files_changed": changed,
            "unexpected_files_changed": unexpected,
            "outcome": outcome,
            "error": error[:200],
            "allowance_pct_before": allowance_before,
        }


def _load_existing_results(results_path: Path) -> list[dict[str, Any]]:
    if not results_path.exists():
        return []
    out: list[dict[str, Any]] = []
    for line in results_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        except ValueError:
            continue
    return out


def _append_result(results_path: Path, rec: dict[str, Any]) -> None:
    results_path.parent.mkdir(parents=True, exist_ok=True)
    with open(results_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _fmt_toks_short(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1e6:.2f}M"
    if n >= 1_000:
        return f"{n / 1e3:.0f}k"
    return str(n)


def _print_dry_run_plan(
    *,
    specs: list[dict[str, Any]],
    tasks: list[dict[str, Any]],
    schedule: list[dict[str, Any]],
    repeats: int,
    max_allowance_pct: float,
    est: dict[str, Any],
    cli_versions: dict[str, tuple[bool, str]],
    allow_shell: bool,
) -> None:
    print(f"UsageNotes compare — DRY RUN (nothing started)")
    print(f"Task set version: {TASK_SET_VERSION}  ({len(tasks)} tasks, {repeats} repeats, {len(schedule)} total runs)")
    print(f"Allowance stop limit: {max_allowance_pct:.0f}% (use --run to execute real runs)")
    print("Tasks:")
    for t in tasks:
        print(f"  - {t['id']} [{t['difficulty']}, ~{t['expected_minutes']}m]: {t['title']}")
    print("Models:")
    for m_est in est["per_model"]:
        prov = m_est["provider"]
        avail, ver = cli_versions[prov]
        status = f"installed ({ver})" if avail else f"UNAVAILABLE ({ver})"
        eff = f" effort={m_est['effort']}" if m_est.get("effort") else ""
        if m_est["est_total"]:
            tot = m_est["est_total"]
            use_txt = (
                f"~{_fmt_toks_short(tot['input'])} in, {_fmt_toks_short(tot['cache_read'])} cache read, "
                f"{_fmt_toks_short(tot['cache_write'])} cache write, {_fmt_toks_short(tot['output'])} out "
                f"({m_est['basis']})"
            )
        else:
            use_txt = f"no estimate ({m_est['basis']})"
        print(f"  - {prov}:{m_est['model']}{eff} [{status}] · {m_est['runs']} runs · est. {use_txt}")
    print("CLI permission notes:")
    seen_provs = sorted({sp["provider"] for sp in specs})
    for prov in seen_provs:
        extra = " [shell enabled by --allow-shell]" if (prov == "claude" and allow_shell) else ""
        print(f"  - {prov}{extra}: {CLI_LIMITATIONS.get(prov, 'no details')}")
    print("Mixed run order (first 12):")
    for idx, item in enumerate(schedule[:12], 1):
        print(f"  {idx:2d}. r{item['repeat']} {item['spec']['provider']}:{item['spec']['model']} -> {item['task']['id']}")
    if len(schedule) > 12:
        print(f"  ... ({len(schedule) - 12} more runs)")


def run_compare(
    *,
    models: list[str],
    effort: str | None = None,
    repeats: int = DEFAULT_REPEATS,
    max_allowance_pct: float = DEFAULT_MAX_ALLOWANCE_PCT,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    task_ids: list[str] | None = None,
    seed: int | None = None,
    do_run: bool = False,
    allow_shell: bool = False,
    fake_cmd: str | None = None,
    gemini_cmd: str | None = None,
    data_dir: Path = DEFAULT_ROOT / "data",
    claude_dir: Path | None = None,
    codex_dir: Path | None = None,
    t3_dir: Path | None = None,
    allowance_override: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Plan (dry-run default) or execute a fair model comparison suite."""
    home = Path.home()
    claude_dir = claude_dir or (home / ".claude" / "projects")
    codex_dir = codex_dir or (home / ".codex")
    t3_dir = t3_dir or (home / ".t3" / "userdata")

    all_tasks = load_tasks()
    if task_ids:
        wanted = set(task_ids)
        tasks = [t for t in all_tasks if t["id"] in wanted]
    else:
        tasks = all_tasks
    if not tasks:
        raise ValueError("No matching benchmark tasks found.")

    specs = [parse_model_spec(m, default_effort=effort) for m in models]
    if not specs:
        raise ValueError("Specify at least one model with --models.")

    cli_versions: dict[str, tuple[bool, str]] = {}
    for prov in sorted({sp["provider"] for sp in specs}):
        custom = fake_cmd if prov == "fake" else (gemini_cmd if prov == "gemini" else None)
        cli_versions[prov] = detect_cli_version(prov, custom_cmd=custom)

    schedule = _build_run_schedule(specs, tasks, repeats, seed=seed)
    est = estimate_expected_use(data_dir / "jobs.jsonl", specs, num_tasks=len(tasks), repeats=repeats)

    if not do_run:
        _print_dry_run_plan(
            specs=specs,
            tasks=tasks,
            schedule=schedule,
            repeats=repeats,
            max_allowance_pct=max_allowance_pct,
            est=est,
            cli_versions=cli_versions,
            allow_shell=allow_shell,
        )
        return {
            "mode": "dry_run",
            "task_set_version": TASK_SET_VERSION,
            "total_runs": len(schedule),
            "tasks": [t["id"] for t in tasks],
            "estimate": est,
            "cli_versions": cli_versions,
            "records": [],
            "stopped_reason": None,
        }

    # Verify required CLIs are installed before starting any real run.
    missing = [p for p, (ok, _) in cli_versions.items() if not ok]
    if missing:
        raise RuntimeError(f"Required CLI tool(s) unavailable: {', '.join(missing)}")

    out_dir = data_dir / "compare"
    results_path = out_dir / "results.jsonl"
    run_id = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    new_records: list[dict[str, Any]] = []
    stopped_reason: str | None = None

    for idx, item in enumerate(schedule, 1):
        prov = item["spec"]["provider"]
        allowance = _read_allowance_pct(
            prov,
            data_dir=data_dir,
            claude_dir=claude_dir,
            codex_dir=codex_dir,
            t3_dir=t3_dir,
            now=time.time(),
            allowance_override=allowance_override,
        )
        if allowance is not None and allowance >= max_allowance_pct:
            stopped_reason = (
                f"Stopped before run {idx}/{len(schedule)}: {prov} allowance is "
                f"{allowance:.0f}% (limit {max_allowance_pct:.0f}%)."
            )
            print(stopped_reason)
            break

        _, cli_ver = cli_versions[prov]
        rec = _run_single_task(
            run_id=run_id,
            item=item,
            cli_version=cli_ver,
            timeout_seconds=timeout_seconds,
            allow_shell=allow_shell,
            fake_cmd=fake_cmd,
            gemini_cmd=gemini_cmd,
            allowance_before=allowance,
        )
        _append_result(results_path, rec)
        new_records.append(rec)
        print(
            f"[{idx}/{len(schedule)}] {rec['provider']}:{rec['model']} "
            f"{rec['task_id']} r{rec['repeat']} -> {rec['outcome']} "
            f"({rec['checks_passed']}/{rec['checks_total']}, {rec['elapsed_seconds']:.1f}s)"
        )

    all_records = _load_existing_results(results_path)
    report_path = write_compare_report(out_dir, all_records)
    print(f"Comparison report: {report_path}")
    return {
        "mode": "run",
        "run_id": run_id,
        "task_set_version": TASK_SET_VERSION,
        "total_runs": len(schedule),
        "completed_runs": len(new_records),
        "stopped_reason": stopped_reason,
        "results_path": str(results_path),
        "report_path": str(report_path),
        "records": new_records,
    }


def compare_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m usagenotes compare",
        description="Run (or dry-run) a fair coding-task comparison across models.",
    )
    parser.add_argument(
        "--models",
        default="",
        help="Comma-separated model names (e.g. claude-model-a,gpt-model-b or provider:model:effort)",
    )
    parser.add_argument("--effort", default=None, help="Default effort level for models that support it")
    parser.add_argument("--tasks", default="", help="Optional comma-separated subset of task ids")
    parser.add_argument("--repeats", type=int, default=DEFAULT_REPEATS, help="Repeats per task per model (default: 3)")
    parser.add_argument("--max-allowance-pct", type=float, default=DEFAULT_MAX_ALLOWANCE_PCT, help="Stop when allowance reaches this %% (default: 60)")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS, help="Per-run timeout in seconds (default: 900)")
    parser.add_argument("--seed", type=int, default=None, help="Optional shuffle seed for reproducible run order")
    parser.add_argument("--dry-run", action="store_true", help="Print plan without running models (this is the default)")
    parser.add_argument("--run", action="store_true", help="Actually execute the model runs (without this, only dry-run runs)")
    parser.add_argument("--allow-shell", action="store_true", help="Allow Claude Code shell tools (NOT OS-sandboxed to temp folder)")
    parser.add_argument("--fake-cmd", default=None, help="Fake command/script used for testing the harness without real models")
    parser.add_argument("--gemini-cmd", default=None, help="Optional path to a Gemini CLI binary if installed")
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_ROOT / "data")
    args = parser.parse_args(argv)

    models = [m.strip() for m in args.models.split(",") if m.strip()]
    if not models:
        print("Pass --models <model1,model2,...> (dry-run is the default; add --run to execute).", file=sys.stderr)
        return 2
    task_ids = [t.strip() for t in args.tasks.split(",") if t.strip()] or None
    do_run = bool(args.run and not args.dry_run)

    try:
        run_compare(
            models=models,
            effort=args.effort,
            repeats=max(1, args.repeats),
            max_allowance_pct=args.max_allowance_pct,
            timeout_seconds=max(1, args.timeout),
            task_ids=task_ids,
            seed=args.seed,
            do_run=do_run,
            allow_shell=args.allow_shell,
            fake_cmd=args.fake_cmd,
            gemini_cmd=args.gemini_cmd,
            data_dir=args.data_dir,
        )
        return 0
    except (ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
