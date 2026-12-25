"""Read-only GitHub PR lookup using the local `gh` CLI.

Never loses previously fetched GitHub data when run with `--no-gh` or offline.
Tracks PR states (merged, open, closed) both per project and per repo#number.
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from .cache import atomic_write_json

GH_CACHE_TTL_SECONDS = 600  # 10 minutes


def _run_gh(args: list[str], timeout: int = 12) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False, ""
    if proc.returncode != 0:
        return False, ""
    return True, proc.stdout


def _fmt_date(ts: float | None) -> str:
    if not ts:
        return "unknown date"
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _load_saved_cache(cache_path: Path) -> dict[str, Any] | None:
    if not cache_path.exists():
        return None
    try:
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(cached, dict) and isinstance(cached.get("by_project"), dict):
        cached.setdefault("pr_states", {})
        return cached
    return None


def load_merged_prs(
    *,
    data_dir: Path,
    since_ts: float,
    known_repos: set[str],
    enabled: bool = True,
    now: float | None = None,
) -> dict[str, Any]:
    """Return merged PRs per project and PR states per repo#number (read-only).

    When `--no-gh` is passed or `gh` fails, returns the last saved cache with
    its date instead of wiping previous results.
    """
    now = now if now is not None else time.time()
    since_day = dt.datetime.fromtimestamp(since_ts, dt.timezone.utc).strftime("%Y-%m-%d")
    cache_path = data_dir / "gh_cache.json"
    saved = _load_saved_cache(cache_path)

    if not enabled:
        if saved is not None:
            saved_date = _fmt_date(float(saved.get("fetched_at") or 0))
            out = dict(saved)
            out["status"] = "cached_offline"
            out["note"] = (
                f"Skipped live GitHub check (--no-gh). Keeping last saved result from {saved_date} "
                f"(since {saved.get('since_day', since_day)})."
            )
            return out
        return {
            "status": "disabled",
            "note": "Skipped (--no-gh); no earlier GitHub result saved yet.",
            "by_project": {},
            "pr_states": {},
            "checked_repos": 0,
            "fetched_at": None,
        }

    # Serve fresh cache without hitting GitHub again.
    if (
        saved is not None
        and saved.get("since_day") == since_day
        and "pr_states" in saved
        and now - float(saved.get("fetched_at") or 0) < GH_CACHE_TTL_SECONDS
    ):
        saved_date = _fmt_date(float(saved.get("fetched_at") or 0))
        out = dict(saved)
        out["status"] = "ok"
        out["note"] = (
            f"Checked {saved.get('checked_repos', 0)} of your repositories via read-only `gh` "
            f"(cached {saved_date}, since {since_day})."
        )
        return out

    def _fallback(reason: str) -> dict[str, Any]:
        if saved is not None:
            saved_date = _fmt_date(float(saved.get("fetched_at") or 0))
            out = dict(saved)
            out["status"] = "cached_offline"
            out["note"] = f"{reason} Keeping last saved result from {saved_date}."
            return out
        return {
            "status": "unavailable",
            "note": f"{reason} No earlier GitHub result saved yet.",
            "by_project": {},
            "pr_states": {},
            "checked_repos": 0,
            "fetched_at": None,
        }

    if shutil.which("gh") is None:
        return _fallback("`gh` command not found.")

    ok, login_out = _run_gh(["api", "user", "--jq", ".login"], timeout=10)
    owner = login_out.strip() if ok else ""
    if not owner:
        return _fallback("Could not read your GitHub login with `gh`.")

    repos: set[str] = {
        r for r in known_repos if r.lower().startswith(owner.lower() + "/")
    }
    ok, repo_out = _run_gh(
        ["repo", "list", owner, "--limit", "50", "--json", "nameWithOwner,pushedAt"],
        timeout=15,
    )
    if ok and repo_out.strip():
        try:
            items = json.loads(repo_out)
            if isinstance(items, list):
                for item in items:
                    name = item.get("nameWithOwner")
                    pushed = item.get("pushedAt") or ""
                    if name and pushed[:10] >= since_day:
                        repos.add(name)
        except ValueError:
            pass

    by_project: dict[str, list[dict[str, Any]]] = {}
    pr_states: dict[str, dict[str, Any]] = {}
    checked = 0
    for repo in sorted(repos)[:25]:
        checked += 1
        ok, pr_out = _run_gh(
            [
                "pr", "list", "-R", repo,
                "--state", "all",
                "--search", f"updated:>={since_day}",
                "--limit", "100",
                "--json", "number,state,mergedAt,url,updatedAt",
            ],
            timeout=15,
        )
        if not ok or not pr_out.strip():
            continue
        try:
            prs = json.loads(pr_out)
        except ValueError:
            continue
        if not isinstance(prs, list):
            continue
        proj = repo.split("/")[-1].lower()
        for pr in prs:
            if not isinstance(pr, dict) or "number" not in pr:
                continue
            num = int(pr["number"])
            raw_state = str(pr.get("state") or "").strip().lower()
            merged_at = str(pr.get("mergedAt") or "")
            if merged_at:
                raw_state = "merged"
            elif raw_state not in ("merged", "open", "closed"):
                raw_state = "unknown"
            url = str(pr.get("url") or f"https://github.com/{repo}/pull/{num}")
            pr_states[f"{repo.lower()}#{num}"] = {
                "repo": repo,
                "number": num,
                "state": raw_state,
                "merged_at": merged_at,
                "url": url,
            }
            if raw_state == "merged" and merged_at[:10] >= since_day:
                by_project.setdefault(proj, []).append(
                    {
                        "repo": repo,
                        "number": num,
                        "merged_at": merged_at,
                        "url": url,
                    }
                )

    for bucket in by_project.values():
        bucket.sort(key=lambda item: item.get("merged_at", ""), reverse=True)

    result = {
        "status": "ok",
        "note": f"Checked {checked} of your repositories via read-only `gh` ({_fmt_date(now)}, since {since_day}).",
        "since_day": since_day,
        "by_project": by_project,
        "pr_states": pr_states,
        "checked_repos": checked,
        "fetched_at": now,
    }
    try:
        atomic_write_json(cache_path, result)
    except OSError:
        pass
    return result
