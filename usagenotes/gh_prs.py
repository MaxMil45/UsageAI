"""Read-only GitHub merged PR lookup using the local `gh` CLI."""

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


def load_merged_prs(
    *,
    data_dir: Path,
    since_ts: float,
    known_repos: set[str],
    enabled: bool = True,
    now: float | None = None,
) -> dict[str, Any]:
    """Return merged PRs per project from the user's own GitHub repos (read-only).

    Result dict:
      {
        "status": "ok" | "disabled" | "unavailable",
        "note": str,
        "by_project": {project_lower: [{"repo": str, "number": int, "merged_at": str, "url": str}]},
        "checked_repos": int,
        "fetched_at": float,
      }
    """
    now = now if now is not None else time.time()
    since_day = dt.datetime.fromtimestamp(since_ts, dt.timezone.utc).strftime("%Y-%m-%d")
    cache_path = data_dir / "gh_cache.json"

    if not enabled:
        return {
            "status": "disabled",
            "note": "Skipped (--no-gh).",
            "by_project": {},
            "checked_repos": 0,
            "fetched_at": now,
        }

    # Check short-lived cache first.
    if cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if (
                isinstance(cached, dict)
                and cached.get("since_day") == since_day
                and now - float(cached.get("fetched_at", 0)) < GH_CACHE_TTL_SECONDS
                and isinstance(cached.get("by_project"), dict)
            ):
                return cached
        except (OSError, ValueError):
            pass

    if shutil.which("gh") is None:
        return {
            "status": "unavailable",
            "note": "`gh` command not found; merged PRs were not checked.",
            "by_project": {},
            "checked_repos": 0,
            "fetched_at": now,
        }

    ok, login_out = _run_gh(["api", "user", "--jq", ".login"], timeout=10)
    owner = login_out.strip() if ok else ""
    if not owner:
        return {
            "status": "unavailable",
            "note": "Could not read your GitHub login with `gh`; merged PRs were not checked.",
            "by_project": {},
            "checked_repos": 0,
            "fetched_at": now,
        }

    # Only query repositories owned by the user.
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
    checked = 0
    for repo in sorted(repos)[:25]:
        checked += 1
        ok, pr_out = _run_gh(
            [
                "pr", "list", "-R", repo,
                "--state", "merged",
                "--search", f"merged:>={since_day}",
                "--limit", "50",
                "--json", "number,mergedAt,url",
            ],
            timeout=15,
        )
        if not ok or not pr_out.strip():
            continue
        try:
            prs = json.loads(pr_out)
        except ValueError:
            continue
        if not isinstance(prs, list) or not prs:
            continue
        proj = repo.split("/")[-1].lower()
        bucket = by_project.setdefault(proj, [])
        for pr in prs:
            if not isinstance(pr, dict) or "number" not in pr:
                continue
            bucket.append(
                {
                    "repo": repo,
                    "number": int(pr["number"]),
                    "merged_at": str(pr.get("mergedAt") or ""),
                    "url": str(pr.get("url") or ""),
                }
            )

    for bucket in by_project.values():
        bucket.sort(key=lambda item: item.get("merged_at", ""), reverse=True)

    result = {
        "status": "ok",
        "note": f"Checked {checked} of your repositories via read-only `gh` since {since_day}.",
        "since_day": since_day,
        "by_project": by_project,
        "checked_repos": checked,
        "fetched_at": now,
    }
    try:
        atomic_write_json(cache_path, result)
    except OSError:
        pass
    return result
