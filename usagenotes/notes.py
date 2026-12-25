"""Dated plain-English job notes that never overwrite entries edited by the user."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .cache import atomic_write_json, atomic_write_text

_BLOCK_RE = re.compile(
    r"(<!-- usagenotes:begin:([A-Za-z0-9._\-]+) -->\n)(.*?)(\n<!-- usagenotes:end:\2 -->)",
    re.DOTALL,
)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _probable_reason(job: dict[str, Any]) -> str:
    cr = job.get("cache_read_share", 0.0)
    turns = job.get("msg_count", 0)
    if job.get("provider") == "antigravity":
        return f"Antigravity/Gemini cache session ({turns} recorded calls; no tool breakdown)"
    if cr >= 50:
        return f"mostly re-reading long chat history ({cr:.0f}% cache reads over {turns} model steps)"
    if job.get("top_kind") == "building":
        return f"active editing/building across {turns} model steps"
    if job.get("top_kind") == "testing":
        return f"running tests or checks across {turns} model steps"
    if job.get("top_kind") == "reading":
        return f"reading and searching files across {turns} model steps"
    if job.get("has_subagents"):
        return f"delegated subagent work ({turns} total steps)"
    return f"general {job.get('top_kind', 'other')} work ({turns} model steps)"


def _lesson(job: dict[str, Any]) -> str:
    cr = job.get("cache_read_share", 0.0)
    pr_count = job.get("pr_count") or 0
    if cr >= 60 and job.get("msg_count", 0) >= 30:
        return "Long thread — start fresh or compact earlier to cut re-read cost."
    if job.get("units", 0) >= 3.0 and pr_count == 0:
        return "Heavy job with no linked merged PR in this period — check whether splitting or pausing earlier helps."
    if pr_count > 0:
        return "Merged PR(s) landed in this project; mark useful/not-useful if it saved real time."
    return "Normal size — keep threads scoped to one task."


def _format_entry_body(job: dict[str, Any]) -> str:
    provider_label = {
        "claude": "Claude",
        "codex": "ChatGPT/Codex",
        "antigravity": "Gemini/Antigravity",
    }.get(job["provider"], job["provider"])
    title = job["title"]
    proj = job.get("project") or "(no project in log)"
    cost = f"{job['units']:.2f} {job['unit_label']}"
    if job["provider"] == "claude":
        cost += " (estimate)"
    if job.get("pr_count") is None:
        came_out = "Outcome unknown (no project or PR link in this log)."
    elif job.get("pr_count", 0) > 0:
        came_out = f"{job['pr_count']} merged PR(s) in {proj} on/after this start date (not proof of value)."
    else:
        came_out = "No merged PR recorded in this project on/after this start date."
    mark = job.get("mark")
    if isinstance(mark, dict) and mark.get("verdict"):
        verdict = mark["verdict"]
        note = mark.get("note") or ""
        mark_line = f"{verdict}" + (f" — {note}" if note else "")
    else:
        mark_line = f"not marked yet (`python -m usagenotes mark {job['job_id']} useful|not-useful`)"
    return "\n".join(
        [
            f"### {job['date']} — {proj}: {title} (`{job['job_id']}`)",
            f"- **Tool / model:** {provider_label} / {job['model']}",
            f"- **Cost:** {cost}",
            f"- **Probable reason:** {_probable_reason(job)}.",
            f"- **What came out:** {came_out}",
            f"- **Your verdict:** {mark_line}",
            f"- **Lesson:** {_lesson(job)}",
        ]
    )


def update_notes(data_dir: Path, jobs: list[dict[str, Any]], max_new: int = 40) -> dict[str, int]:
    """Update `data/notes.md` with finished jobs without overwriting edited entries."""
    notes_path = data_dir / "notes.md"
    state_path = data_dir / "notes_state.json"

    state: dict[str, str] = {}
    if state_path.exists():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state = {str(k): str(v) for k, v in loaded.items()}
        except (OSError, ValueError):
            state = {}

    if notes_path.exists():
        content = notes_path.read_text(encoding="utf-8", errors="replace")
    else:
        content = (
            "# Usage Notes\n\n"
            "Dated plain-English notes for finished AI jobs. Edit any entry you like —\n"
            "UsageNotes detects changes and will not overwrite entries you have edited.\n"
        )

    existing_blocks: dict[str, tuple[int, int, str]] = {}
    for m in _BLOCK_RE.finditer(content):
        job_id = m.group(2)
        existing_blocks[job_id] = (m.start(3), m.end(3), m.group(3))

    finished = [j for j in jobs if j.get("finished") and j.get("provider") in ("claude", "codex")]
    added = 0
    updated = 0
    kept_edited = 0

    replacements: list[tuple[int, int, str]] = []
    appends: list[str] = []
    seen_in_run: set[str] = set()

    for job in finished:
        jid = job["job_id"]
        if jid in seen_in_run:
            continue
        seen_in_run.add(jid)
        new_body = _format_entry_body(job)
        new_hash = _sha256(new_body)

        if jid in existing_blocks:
            start, end, current_body = existing_blocks[jid]
            current_hash = _sha256(current_body)
            recorded_hash = state.get(jid)
            if recorded_hash is None or current_hash != recorded_hash:
                # User edited (or wrote manually) — never overwrite!
                kept_edited += 1
                continue
            # If PR lookup was skipped this run, don't erase a prior PR count line.
            if job.get("pr_count") is None and "merged PR(s)" in current_body:
                continue
            if current_hash != new_hash:
                replacements.append((start, end, new_body))
                state[jid] = new_hash
                updated += 1
        else:
            if added >= max_new:
                continue
            block = (
                f"\n<!-- usagenotes:begin:{jid} -->\n"
                f"{new_body}\n"
                f"<!-- usagenotes:end:{jid} -->\n"
            )
            appends.append(block)
            state[jid] = new_hash
            added += 1

    if replacements or appends:
        # Apply in-place replacements from end to start so offsets stay valid.
        new_content = content
        for start, end, body in sorted(replacements, key=lambda item: item[0], reverse=True):
            new_content = new_content[:start] + body + new_content[end:]
        if appends:
            if not new_content.endswith("\n"):
                new_content += "\n"
            new_content += "".join(appends)
        atomic_write_text(notes_path, new_content)
        atomic_write_json(state_path, state)
    elif not notes_path.exists():
        atomic_write_text(notes_path, content)
        atomic_write_json(state_path, state)

    return {"added": added, "updated": updated, "kept_edited": kept_edited}
