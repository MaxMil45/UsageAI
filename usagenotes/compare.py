"""Fair local model comparison harness (`python -m usagenotes compare`).

- Dry-run is the DEFAULT; real runs require `--run`.
- Uses a fixed set of invented coding tasks under `usagenotes/compare_tasks/`.
- Hidden checks live outside the temporary workspace and run after the model exits.
- Never mixes results across different task-set versions, CLI versions, or tool sets.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import random
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from .analyze import analyze_now
from .cache import load_cache
from .compare_stats import detectable_lines
from .compare_report import write_compare_report
from .readings import (
    claude_steps,
    current_state,
    gemini_steps,
    limit_hit,
    parse_limit_message,
    record_readings,
    sync_claude,
    sync_gemini,
)
from .parsers import load_antigravity_data, load_claude_data, load_codex_data

TASK_SET_VERSION = "2.0.0"
DEFAULT_ROOT = Path(__file__).resolve().parent.parent
TASKS_DIR = Path(__file__).resolve().parent / "compare_tasks"
DEFAULT_REPEATS = 1
DEFAULT_MAX_ALLOWANCE_PCT = 60.0
DEFAULT_TIMEOUT_SECONDS = 900  # 15 minutes
CHECK_TIMEOUT_SECONDS = 30
PILOT_TASK_ID = "read-code-answer"

# Narrow, unambiguous refusal phrases (also requires failed checks and zero file changes).
_REFUSAL_MARKERS = (
    "i cannot fulfill this request",
    "i can't fulfill this request",
    "i cannot comply with this request",
    "i can't comply with this request",
    "i must refuse this request",
    "refused the request",
)

# Plain-English description of what each CLI runner can and cannot limit.
CLI_LIMITATIONS: dict[str, str] = {
    "claude": (
        "Uses `--restricted --strict-mcp-config --permission-mode manual "
        "--permission-prompts none --no-session-persistence --disable-slash-commands "
        "--tools Read,Edit,Write,Glob,Grep,Bash --allowedTools Read Edit Write Glob Grep "
        "Bash(python -m unittest)`. "
        "File tools stay inside the temp folder; Bash is enabled solely so Claude can run "
        "exactly `python -m unittest`, with no added arguments (other commands are denied by `--permission-prompts none`, "
        "apart from the read-only ones such as `ls` that Claude Code always permits). "
        "Note: `--restricted` says code-running tools are re-enabled when named in `--tools`, and Claude Code "
        "does not OS-sandbox the unittest process itself; one live check on 25 December 2026 blocked other programs, network access and files outside the folder. "
        "If `--allow-shell` is passed, unfiltered Bash is allowed and NOT OS-sandboxed. "
        "No built-in subscription-% stop flag exists; the runner checks local logs between runs, but these runs are "
        "not saved to the logs, so the % does not include them. Live `--run` commands require a positive `--max-runs <N>`."
    ),
    "codex": (
        "Uses `codex exec --json --ephemeral --ignore-user-config --ignore-rules "
        "--skip-git-repo-check --no-read-memories --no-subagents --web-search disabled "
        "-s workspace-write -C <temp_dir>`. "
        "Codex can edit and run shell commands (including tests) inside the temp folder, which is broader "
        "than Claude's unittest-only rule unless Claude uses `--allow-shell`. "
        "Writes are sandboxed to the temp folder, but reads outside the temp folder are not guaranteed "
        "to be blocked on Windows. Auth still uses CODEX_HOME. "
        "No built-in allowance-% stop flag exists; the runner checks local logs between runs, but `--ephemeral` runs "
        "are not saved there, so the % does not include them. Live `--run` commands require a positive `--max-runs <N>`."
    ),
    "gemini": (
        "No Gemini/Antigravity CLI binary (`gemini`, `gemini-cli`, `antigravity`, `agy`) was found on this machine. "
        "If one is installed later, supply `--gemini-cmd <binary>`. "
        "The Gemini percentage is not saved in the files this tool reads, though T3 Code's usage page shows it. "
        "Enter it with `python -m usagenotes reading gemini`. Every live `--run` requires a positive `--max-runs <N>`, "
        "because these runs are not counted in the local allowance percentage. Which tools the Gemini CLI allows has not been verified."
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


def tools_allowed_for(provider: str, *, allow_shell: bool = False) -> list[str]:
    """Return the normalized list of tools granted to the model for one run."""
    if provider == "claude":
        if allow_shell:
            return ["edit", "read", "shell"]
        return ["edit", "read", "unittest"]
    if provider == "codex":
        return ["edit", "read", "shell"]
    if provider == "gemini":
        return ["edit", "read", "shell"] if allow_shell else ["edit", "read"]
    if provider == "fake":
        return ["edit", "read", "shell"] if allow_shell else ["edit", "read", "unittest"]
    return ["edit", "read"]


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
            encoding="utf-8",
            errors="replace",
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
            "--permission-mode", "manual",
            "--permission-prompts", "none",
            "--no-session-persistence",
            "--disable-slash-commands",
            "--tools", "Read,Edit,Write,Glob,Grep,Bash",
        ]
        if allow_shell:
            cmd.extend(["--allowedTools", "Read", "Edit", "Write", "Glob", "Grep", "Bash"])
        else:
            cmd.extend(
                [
                    "--allowedTools",
                    "Read",
                    "Edit",
                    "Write",
                    "Glob",
                    "Grep",
                    "Bash(python -m unittest)",
                ]
            )
        if effort:
            cmd.extend(["--effort", effort])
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
        return [exe, "--output-format", "json", "-m", model]  # brief arrives on stdin

    raise ValueError(f"Unsupported provider: {provider}")


def _windows_job(proc: subprocess.Popen[str]) -> Any:
    """Put a process in a job object, so children stay reachable after it exits."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    kernel32.AssignProcessToJobObject(job, int(proc._handle))
    return kernel32, job


def _kill_process_tree(proc: subprocess.Popen[str], job: Any = None) -> None:
    """Terminate a process and all its child processes (safe on Windows & POSIX)."""
    if os.name == "nt":
        if job:
            job[0].TerminateJobObject(job[1], 1)
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # own session: group id is the pid
        except (OSError, ProcessLookupError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _run_with_tree_timeout(
    cmd: list[str],
    *,
    input_text: str | None = None,
    cwd: Path | None = None,
    timeout_seconds: int,
) -> tuple[int, str, str, bool]:
    """Run a command with UTF-8 I/O and kill the full process tree on timeout."""
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "cwd": str(cwd) if cwd is not None else None,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    job = _windows_job(proc)
    try:
        stdout, stderr = proc.communicate(input=input_text, timeout=timeout_seconds)
        return int(proc.returncode or 0), stdout or "", stderr or "", False
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc, job)
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            stdout, stderr = "", ""
        return -1, stdout or "", stderr or "", True
    finally:
        if job:
            job[0].CloseHandle(job[1])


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
        if f in protected or f not in allowed:
            bad.append(f)
    return sorted(set(bad))


def _looks_like_refusal(text: str) -> bool:
    low = (text or "").lower()
    return any(m in low for m in _REFUSAL_MARKERS)


def _parse_cli_output(
    provider: str,
    stdout: str,
    stderr: str,
    last_msg_path: Path | None = None,
) -> dict[str, Any]:
    """Extract normalized tokens, steps, model id, reply text, and refusal flag."""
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
    reply_text = ""
    structured_refusal = False

    if provider in ("claude", "fake"):
        try:
            obj = json.loads(stdout.strip())
            if isinstance(obj, dict):
                if obj.get("is_refusal") or obj.get("outcome") == "refusal" or obj.get("stop_reason") == "refusal":
                    structured_refusal = True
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
                    reply_text = obj["result"]
                elif isinstance(obj.get("error"), str):
                    reply_text = obj["error"]
        except ValueError:
            reply_text = stdout or ""
    elif provider == "codex":
        turn_count = 0
        parts: list[str] = []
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
            if isinstance(msg, str) and msg.strip():
                parts.append(msg)
        if turn_count > 0:
            steps = turn_count
        if last_msg_path and last_msg_path.exists():
            try:
                reply_text = last_msg_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                reply_text = "\n".join(parts)
        else:
            reply_text = "\n".join(parts)
    else:
        reply_text = stdout or ""

    refusal_flag = structured_refusal or _looks_like_refusal(reply_text)
    return {
        "tokens": tokens,
        "steps": steps,
        "reported_model": reported_model,
        "reply_text": reply_text,
        "refusal_flag": refusal_flag,
        "text_preview": (reply_text or stderr)[:240],
    }


def _evaluate_reply_checks(task: dict[str, Any], reply_text: str) -> tuple[int, int, list[dict[str, Any]]]:
    """Run declarative final-reply checks declared in task.json."""
    rules = task.get("reply_checks") or []
    passed = 0
    details: list[dict[str, Any]] = []
    text = reply_text or ""
    for rule in rules:
        name = str(rule.get("name") or "reply_check")
        any_pats = rule.get("any_regex") or []
        all_pats = rule.get("all_regex") or []
        ok_any = True if not any_pats else any(re.search(p, text, re.IGNORECASE) for p in any_pats)
        ok_all = True if not all_pats else all(re.search(p, text, re.IGNORECASE) for p in all_pats)
        if ok_any and ok_all:
            passed += 1
            details.append({"name": name, "ok": True})
        else:
            details.append({"name": name, "ok": False, "error": str(rule.get("description") or "reply check failed")})
    return passed, len(rules), details


def _read_allowance_pct(
    provider: str,
    *,
    data_dir: Path,
    claude_dir: Path,
    codex_dir: Path,
    t3_dir: Path,
    gemini_dir: Path,
    now: float,
    allowance_override: dict[str, float | None] | None = None,
) -> float | None:
    """Read current allowance % (read-only) for stop-limit checks.

    Returns an estimate for Claude and Gemini (counts as a reading), the logged %
    for Codex, and None when the logs give no basis for a percentage.
    """
    if allowance_override is not None:
        return allowance_override.get(provider)
    if provider == "gemini":
        gemini_data = load_antigravity_data(t3_dir, now)
        readings = sync_gemini(data_dir, gemini_dir, gemini_data, now)
        state = current_state(readings, gemini_steps(gemini_data), now)
        return state["used_pct"] if state else None
    if provider == "claude":
        cache = load_cache(data_dir / "cache.json")
        claude_data = load_claude_data(claude_dir, cache, now, lookback_days=30)
        state = current_state(sync_claude(data_dir, claude_data), claude_steps(claude_data), now)
        if state and state["used_pct"] is not None:
            return state["used_pct"]
        c = analyze_now(claude_data, {"records": [], "rate_limits": None}, {"available": False}, now)["claude"]
        if not c.get("limit_hits"):
            return None  # no reading and no logged hit, so no percentage
        return float(c["pct_high"]) if c.get("active") else 0.0
    if provider != "codex":
        return None
    cache = load_cache(data_dir / "cache.json")
    codex_data = load_codex_data(codex_dir, cache, now, lookback_days=30)
    info = analyze_now({"msgs": [], "hits": []}, codex_data, {"available": False}, now)
    state = current_state(record_readings(data_dir, "codex", [], []), [], now)
    values = [float(w["used_pct"]) for w in info["codex"] if w.get("active")]
    if state and state["used_pct"] is not None:
        values.append(state["used_pct"])
    if values:
        return max(values)
    return 0.0 if info["codex"] else None


def _load_existing_results(results_path: Path) -> list[dict[str, Any]]:
    if not results_path.exists():
        return []
    out: list[dict[str, Any]] = []
    for line in results_path.read_text(encoding="utf-8", errors="replace").splitlines():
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


def estimate_expected_use(
    jobs_path: Path,
    compare_results_path: Path,
    specs: list[dict[str, Any]],
    *,
    num_tasks: int,
    repeats: int,
) -> dict[str, Any]:
    """Estimate token use, preferring past compare runs of the same task-set version.

    Falls back to whole past jobs labeled explicitly as an upper guess only.
    """
    cmp_runs = [
        r for r in _load_existing_results(compare_results_path)
        if r.get("task_set_version") == TASK_SET_VERSION and r.get("outcome") in ("ok", "failed_checks")
    ]

    jobs: list[dict[str, Any]] = []
    if jobs_path.exists():
        for line in jobs_path.read_text(encoding="utf-8", errors="replace").splitlines():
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

        cmp_exact = [r for r in cmp_runs if r.get("provider") == prov and r.get("model") == model]
        cmp_prov = [r for r in cmp_runs if r.get("provider") == prov]
        if cmp_exact:
            med_in = int(round(statistics.median(int((r.get("tokens") or {}).get("input") or 0) for r in cmp_exact)))
            med_cr = int(round(statistics.median(int((r.get("tokens") or {}).get("cache_read") or 0) for r in cmp_exact)))
            med_cc = int(round(statistics.median(int((r.get("tokens") or {}).get("cache_write") or 0) for r in cmp_exact)))
            med_out = int(round(statistics.median(int((r.get("tokens") or {}).get("output") or 0) for r in cmp_exact)))
            basis = f"past compare runs ({len(cmp_exact)} runs, same task set {TASK_SET_VERSION})"
            is_upper_guess = False
            est_per_run = {"input": med_in, "cache_read": med_cr, "cache_write": med_cc, "output": med_out}
        elif cmp_prov:
            med_in = int(round(statistics.median(int((r.get("tokens") or {}).get("input") or 0) for r in cmp_prov)))
            med_cr = int(round(statistics.median(int((r.get("tokens") or {}).get("cache_read") or 0) for r in cmp_prov)))
            med_cc = int(round(statistics.median(int((r.get("tokens") or {}).get("cache_write") or 0) for r in cmp_prov)))
            med_out = int(round(statistics.median(int((r.get("tokens") or {}).get("output") or 0) for r in cmp_prov)))
            basis = f"past compare runs for provider ({len(cmp_prov)} runs, same task set {TASK_SET_VERSION})"
            is_upper_guess = False
            est_per_run = {"input": med_in, "cache_read": med_cr, "cache_write": med_cc, "output": med_out}
        else:
            exact = [j for j in jobs if j.get("provider") == prov and j.get("model") == model]
            same_prov = [j for j in jobs if j.get("provider") == prov]
            pool = exact if len(exact) >= 3 else (same_prov if same_prov else [])
            if pool:
                src = f"exact model, {len(exact)} jobs" if len(exact) >= 3 else f"provider median, {len(same_prov)} jobs"
                basis = f"upper guess only from whole past jobs ({src}; run --pilot first for a real estimate)"
                is_upper_guess = True
                est_per_run = {
                    "input": int(round(statistics.median(int(j.get("input_tokens") or 0) for j in pool))),
                    "cache_read": int(round(statistics.median(int(j.get("cache_read_tokens") or 0) for j in pool))),
                    "cache_write": int(round(statistics.median(int(j.get("cache_write_tokens") or 0) for j in pool))),
                    "output": int(round(statistics.median(int(j.get("output_tokens") or 0) for j in pool))),
                }
            else:
                basis = "no past compare runs or jobs (run --pilot first)"
                is_upper_guess = True
                est_per_run = None

        past = cmp_exact or cmp_prov
        if past and all(r.get("task_id") == PILOT_TASK_ID for r in past):
            basis += "; only the short pilot task, harder tasks will likely use more"

        est_total = (
            {k: v * runs_per_model for k, v in est_per_run.items()}
            if est_per_run is not None
            else None
        )
        per_model.append(
            {
                "provider": prov,
                "model": model,
                "effort": sp.get("effort"),
                "runs": runs_per_model,
                "basis": basis,
                "is_upper_guess": is_upper_guess,
                "est_per_run": est_per_run,
                "est_total": est_total,
            }
        )
    return {
        "jobs_loaded": len(jobs),
        "compare_runs_loaded": len(cmp_runs),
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
    rc, stdout, stderr, timed_out = _run_with_tree_timeout(
        [sys.executable, str(check_script), str(workspace), str(result_file)],
        input_text=None,
        cwd=None,
        timeout_seconds=CHECK_TIMEOUT_SECONDS,
    )
    if timed_out:
        return 0, 0, "check timed out"
    if result_file.exists():
        try:
            data = json.loads(result_file.read_text(encoding="utf-8", errors="replace"))
            return int(data.get("passed") or 0), int(data.get("total") or 0), ""
        except (OSError, ValueError) as exc:
            return 0, 0, f"check parse error: {exc}"[:160]
    return 0, 0, (stderr or stdout or f"check exited {rc} with no output")[:160]


def _error_text(stdout: str, stderr: str, rc: int) -> str:
    """Text the CLI itself reported as an error (never an ordinary model reply)."""
    found: list[str] = []
    for line in (stdout or "").splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and (obj.get("is_error") or obj.get("type") in ("error", "turn.failed")):
            found.append(line)
    if rc != 0:
        found.append(stderr or "")
    return "\n".join(found)


def _record_run_limit_hit(
    provider: str, resets_at: int | None, *, data_dir: Path, claude_dir: Path, t3_dir: Path
) -> None:
    now = time.time()
    steps = []
    if provider == "claude":
        cache = load_cache(data_dir / "cache.json")
        steps = claude_steps(load_claude_data(claude_dir, cache, now, lookback_days=30))
    elif provider == "gemini":
        steps = gemini_steps(load_antigravity_data(t3_dir, now))
    record_readings(data_dir, provider, [limit_hit(provider, now, resets_at, "compare")], steps)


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
    tools_allowed = tools_allowed_for(provider, allow_shell=allow_shell)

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
        exec_outcome = "ok"
        error = ""
        stdout = ""
        stderr = ""
        timed_out = False
        rc = 0
        try:
            rc, stdout, stderr, timed_out = _run_with_tree_timeout(
                cmd,
                input_text=brief,
                cwd=workspace,
                timeout_seconds=timeout_seconds,
            )
            if timed_out:
                exec_outcome = "timeout"
                error = f"timed out after {timeout_seconds}s"
            elif rc != 0:
                exec_outcome = "crash"
                error = f"exit code {rc}: {(stderr or stdout).strip()[:160]}"
        except OSError as exc:
            exec_outcome = "crash"
            error = f"launch error: {exc}"[:160]

        elapsed = round(time.perf_counter() - t0, 3)
        parsed = _parse_cli_output(provider, stdout, stderr, last_msg_path=last_msg_path)
        errors = _error_text(stdout, stderr, rc)
        if errors and exec_outcome == "ok":
            exec_outcome = "crash"
            error = errors.strip()[:160]
        is_limit, limit_resets_at = parse_limit_message(errors, time.time())

        after_hashes = _hash_workspace(workspace)
        changed = _diff_workspace(before_hashes, after_hashes)
        unexpected = _find_unexpected_changes(task, changed)

        # Always run hidden checks to get the accurate total count.
        code_passed, code_total, check_err = _run_hidden_check(task, workspace, check_out_path)
        reply_passed, reply_total, _reply_details = _evaluate_reply_checks(task, parsed["reply_text"])
        raw_passed = code_passed + reply_passed
        checks_total = code_total + reply_total
        if check_err and not error:
            error = check_err

        # Determine final outcome strictly:
        # - Crash/timeout never score any passed checks.
        # - Refusal counts ONLY when checks fail AND no file was changed; never scores checks.
        if exec_outcome in ("timeout", "crash"):
            outcome = exec_outcome
            checks_passed = 0
        elif parsed["refusal_flag"] and not changed and (raw_passed < checks_total):
            outcome = "refusal"
            checks_passed = 0
            error = parsed["text_preview"] or "model refused request"
        elif raw_passed == checks_total and checks_total > 0 and not unexpected:
            outcome = "ok"
            checks_passed = raw_passed
        else:
            outcome = "failed_checks"
            checks_passed = raw_passed

        return {
            "run_id": run_id,
            "timestamp": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "task_set_version": TASK_SET_VERSION,
            "cli_version": cli_version,
            "tools_allowed": tools_allowed,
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
            "limit_hit": is_limit,
            "limit_resets_at": limit_resets_at,
        }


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
    max_runs: int | None,
    est: dict[str, Any],
    cli_versions: dict[str, tuple[bool, str]],
    allow_shell: bool,
    pilot: bool,
) -> None:
    label = "PILOT DRY RUN" if pilot else "DRY RUN"
    print(f"UsageNotes compare — {label} (nothing started)")
    print(f"Task set version: {TASK_SET_VERSION}  ({len(tasks)} tasks, {repeats} repeat(s), {len(schedule)} total runs)")
    limit_txt = f"{max_allowance_pct:.0f}% allowance"
    if max_runs is not None:
        limit_txt += f", max {max_runs} runs"
    print(f"Stop limit: {limit_txt} (use --run with a positive --max-runs <N> to execute real runs)")
    print("What this number of tasks can detect:")
    for line in detectable_lines(len(tasks)):
        print(f"  {line}")
    print("Tasks:")
    for t in tasks:
        print(f"  - {t['id']} [{t['difficulty']}, ~{t['expected_minutes']}m]: {t['title']}")
    print("Models:")
    for m_est in est["per_model"]:
        prov = m_est["provider"]
        avail, ver = cli_versions[prov]
        status = f"installed ({ver})" if avail else f"UNAVAILABLE ({ver})"
        eff = f" effort={m_est['effort']}" if m_est.get("effort") else ""
        t_list = ",".join(tools_allowed_for(prov, allow_shell=allow_shell))
        if m_est["est_total"]:
            tot = m_est["est_total"]
            prefix = "UPPER GUESS " if m_est["is_upper_guess"] else ""
            use_txt = (
                f"{prefix}~{_fmt_toks_short(tot['input'])} in, {_fmt_toks_short(tot['cache_read'])} cache read, "
                f"{_fmt_toks_short(tot['cache_write'])} cache write, {_fmt_toks_short(tot['output'])} out "
                f"({m_est['basis']})"
            )
        else:
            use_txt = f"no estimate ({m_est['basis']})"
        print(f"  - {prov}:{m_est['model']}{eff} [{status}] tools=[{t_list}] · {m_est['runs']} runs · {use_txt}")
    print("CLI permission notes:")
    for prov in sorted({sp["provider"] for sp in specs}):
        extra = " [shell enabled by --allow-shell]" if (prov == "claude" and allow_shell) else ""
        print(f"  - {prov}{extra}: {CLI_LIMITATIONS.get(prov, 'no details')}")
    print("Mixed run order (first 12):")
    for idx, item in enumerate(schedule[:12], 1):
        print(f"  {idx:2d}. r{item['repeat']} {item['spec']['provider']}:{item['spec']['model']} -> {item['task']['id']}")
    if len(schedule) > 12:
        print(f"  ... ({len(schedule) - 12} more runs)")


def _print_pilot_projection(new_records: list[dict[str, Any]], full_task_count: int) -> None:
    full_runs = full_task_count * DEFAULT_REPEATS
    print(f"\nPilot projection for full run ({full_task_count} tasks x {DEFAULT_REPEATS} repeats = {full_runs} runs per model):")
    print("  (Measured from 1 short task; harder tasks will likely use more.)")
    for r in new_records:
        if r["outcome"] not in ("ok", "failed_checks"):
            print(f"  - {r['provider']}:{r['model']}: no projection, the pilot ended in {r['outcome']}")
            continue
        t = r.get("tokens") or {}
        sec = float(r.get("elapsed_seconds") or 0.0)
        print(
            f"  - {r['provider']}:{r['model']}: "
            f"~{_fmt_toks_short(int(t.get('input') or 0) * full_runs)} in, "
            f"{_fmt_toks_short(int(t.get('cache_read') or 0) * full_runs)} cache read, "
            f"{_fmt_toks_short(int(t.get('cache_write') or 0) * full_runs)} cache write, "
            f"{_fmt_toks_short(int(t.get('output') or 0) * full_runs)} out, "
            f"~{sec * full_runs / 60.0:.1f} min"
        )


def run_compare(
    *,
    models: list[str],
    effort: str | None = None,
    repeats: int = DEFAULT_REPEATS,
    max_allowance_pct: float = DEFAULT_MAX_ALLOWANCE_PCT,
    max_runs: int | None = None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    task_ids: list[str] | None = None,
    seed: int | None = None,
    pilot: bool = False,
    do_run: bool = False,
    allow_shell: bool = False,
    fake_cmd: str | None = None,
    gemini_cmd: str | None = None,
    data_dir: Path = DEFAULT_ROOT / "data",
    claude_dir: Path | None = None,
    codex_dir: Path | None = None,
    t3_dir: Path | None = None,
    gemini_dir: Path | None = None,
    allowance_override: dict[str, float | None] | None = None,
) -> dict[str, Any]:
    """Plan (dry-run default) or execute a fair model comparison suite."""
    home = Path.home()
    claude_dir = claude_dir or (home / ".claude" / "projects")
    codex_dir = codex_dir or (home / ".codex")
    t3_dir = t3_dir or (home / ".t3" / "userdata")
    gemini_dir = gemini_dir or (home / ".gemini" / "antigravity")

    all_tasks = load_tasks()
    if pilot:
        tasks = [t for t in all_tasks if t["id"] == PILOT_TASK_ID] or all_tasks[:1]
        repeats = 1
    elif task_ids:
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

    out_dir = data_dir / "compare"
    results_path = out_dir / "results.jsonl"
    schedule = _build_run_schedule(specs, tasks, repeats, seed=seed)
    est = estimate_expected_use(
        data_dir / "jobs.jsonl",
        results_path,
        specs,
        num_tasks=len(tasks),
        repeats=repeats,
    )

    scheduled = len(schedule)
    sched_word = "run" if scheduled == 1 else "runs"
    cap_reason = "comparison runs are not counted in the local allowance percentage"
    if max_runs is not None and (isinstance(max_runs, bool) or not isinstance(max_runs, int) or max_runs < 1):
        if do_run:
            raise ValueError(
                f"--max-runs must be a positive whole number, got {max_runs!r}. "
                f"Add --max-runs <N> to run with --run ({scheduled} {sched_word} scheduled; {cap_reason})."
            )
        raise ValueError(f"--max-runs must be a positive whole number, got {max_runs!r}.")

    if not do_run:
        _print_dry_run_plan(
            specs=specs,
            tasks=tasks,
            schedule=schedule,
            repeats=repeats,
            max_allowance_pct=max_allowance_pct,
            max_runs=max_runs,
            est=est,
            cli_versions=cli_versions,
            allow_shell=allow_shell,
            pilot=pilot,
        )
        return {
            "mode": "dry_run",
            "pilot": pilot,
            "task_set_version": TASK_SET_VERSION,
            "total_runs": scheduled,
            "tasks": [t["id"] for t in tasks],
            "estimate": est,
            "cli_versions": cli_versions,
            "records": [],
            "stopped_reason": None,
        }

    if max_runs is None:
        raise ValueError(
            f"Add --max-runs <N> with a positive whole number to run with --run "
            f"({scheduled} {sched_word} scheduled; {cap_reason})."
        )

    missing = [p for p, (ok, _) in cli_versions.items() if not ok]
    if missing:
        raise RuntimeError(f"Required CLI tool(s) unavailable: {', '.join(missing)}")

    run_cap = min(max_runs, scheduled)
    cap_word = "run" if run_cap == 1 else "runs"
    print(
        f"Will start at most {run_cap} {cap_word} "
        f"({scheduled} {sched_word} scheduled, --max-runs {max_runs})."
    )

    run_id = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    new_records: list[dict[str, Any]] = []
    stopped_reason: str | None = None

    for idx, item in enumerate(schedule, 1):
        if len(new_records) >= max_runs:
            stopped_reason = f"Stopped before run {idx}/{scheduled}: reached --max-runs {max_runs}."
            print(stopped_reason)
            break

        prov = item["spec"]["provider"]
        allowance = _read_allowance_pct(
            prov,
            data_dir=data_dir,
            claude_dir=claude_dir,
            codex_dir=codex_dir,
            t3_dir=t3_dir,
            gemini_dir=gemini_dir,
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
        limit_hit, resets_at = rec.pop("limit_hit"), rec.pop("limit_resets_at")
        if limit_hit:
            # Not the model's fault: record the hit, score nothing and stop.
            _record_run_limit_hit(prov, resets_at, data_dir=data_dir, claude_dir=claude_dir, t3_dir=t3_dir)
            stopped_reason = f"Stopped at run {idx}/{len(schedule)}: {prov} refused because its limit is reached."
            print(stopped_reason)
            break
        _append_result(results_path, rec)
        new_records.append(rec)
        print(
            f"[{idx}/{len(schedule)}] {rec['provider']}:{rec['model']} "
            f"{rec['task_id']} r{rec['repeat']} -> {rec['outcome']} "
            f"({rec['checks_passed']}/{rec['checks_total']}, {rec['elapsed_seconds']:.1f}s)"
        )

    if pilot and new_records:
        _print_pilot_projection(new_records, len(all_tasks))

    all_records = _load_existing_results(results_path)
    report_path = write_compare_report(out_dir, all_records)
    print(f"Comparison report: {report_path}")
    return {
        "mode": "run",
        "pilot": pilot,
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
    parser.add_argument("--repeats", type=int, default=DEFAULT_REPEATS, help="Repeats per task per model (default: 1)")
    parser.add_argument("--pilot", action="store_true", help="Run 1 short task x 1 repeat to measure a real estimate for the full suite")
    parser.add_argument("--max-allowance-pct", type=float, default=DEFAULT_MAX_ALLOWANCE_PCT, help="Stop when allowance reaches this %% (default: 60)")
    parser.add_argument("--max-runs", type=int, default=None, help="Hard cap on runs (required positive whole number for --run)")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS, help="Per-run timeout in seconds (default: 900)")
    parser.add_argument("--seed", type=int, default=None, help="Optional shuffle seed for reproducible run order")
    parser.add_argument("--dry-run", action="store_true", help="Print plan without running models (this is the default)")
    parser.add_argument("--run", action="store_true", help="Actually execute the model runs (without this, only dry-run runs)")
    parser.add_argument("--allow-shell", action="store_true", help="Allow unfiltered Claude Code Bash (NOT OS-sandboxed to temp folder)")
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
            max_runs=args.max_runs,
            timeout_seconds=max(1, args.timeout),
            task_ids=task_ids,
            seed=args.seed,
            pilot=args.pilot,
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
