"""Dated plain-English job notes that never overwrite entries edited by the user.

Only writes a lesson when the numbers back something specific; skips filler.
"""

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
    steps = job.get("msg_count", 0)
    if job.get("provider") == "antigravity":
        return f"Antigravity/Gemini cache session ({steps} recorded calls; no tool breakdown)"
    if cr >= 50:
        return f"{cr:.0f}% of the cost was old chat read again across {steps} model steps"
    if job.get("top_kind") == "building":
        return f"active editing/building across {steps} model steps"
    if job.get("top_kind") == "testing":
        return f"running tests or checks across {steps} model steps"
    if job.get("top_kind") == "reading":
        return f"reading and searching files across {steps} model steps"
    if job.get("has_subagents"):
        return f"delegated subagent work ({steps} total steps)"
    return f"general {job.get('top_kind', 'other')} work ({steps} model steps)"


def _peer_comparison_line(job: dict[str, Any]) -> str | None:
    n = int(job.get("peer_n") or 0)
    med = job.get("peer_median")
    ratio = job.get("peer_ratio")
    proj = job.get("project")
    if not proj or n < 8 or med is None or ratio is None:
        return None
    if ratio >= 1.15:
        word = f"{ratio:.1f}x the usual"
    elif ratio <= 0.85:
        word = f"{ratio:.1f}x the usual (lighter than average)"
    else:
        word = "about the same as the usual"
    return f"{word} {proj} / {job['model']} job (median {med:.2f} {job['unit_label']}, {n} jobs)."


def _specific_lesson(job: dict[str, Any]) -> str | None:
    """Return a lesson ONLY when backed by a specific number; otherwise None."""
    cr = float(job.get("cache_read_share") or 0.0)
    steps = int(job.get("msg_count") or 0)
    sent_back = job.get("sent_back")
    ratio = job.get("peer_ratio")
    peer_n = int(job.get("peer_n") or 0)
    med = job.get("peer_median")
    tied_prs = job.get("tied_prs") or []

    if cr >= 50 and steps >= 15:
        return f"{cr:.0f}% of the cost was old chat read again over {steps} steps — compact or start fresh earlier."
    if peer_n >= 8 and ratio is not None and ratio >= 1.6 and med is not None:
        return f"Cost was {ratio:.1f}x the usual {job['project']} / {job['model']} job (median {med:.2f}, {peer_n} jobs)."
    if sent_back is not None and sent_back >= 3:
        return f"Needed {sent_back} follow-up runs after the first result."
    if job.get("units", 0) >= 3.0 and not tied_prs and job.get("project") != "Orchestration":
        return f"Used {job['units']:.2f} {job['unit_label']} with no PR tied to this job."
    return None


def _format_outcome(job: dict[str, Any]) -> str:
    tied = job.get("tied_prs") or []
    if not tied:
        return "No PR tied to this job."
    ps = job.get("pr_states") or {}
    parts = []
    for k in ("merged", "open", "closed", "unknown"):
        if ps.get(k, 0) > 0:
            parts.append(f"{ps[k]} {k}")
    refs = ", ".join(f"{p['repo']}#{p['number']}" for p in tied[:5])
    return f"Tied PR(s): {', '.join(parts)} ({refs})."


def _format_entry_body(job: dict[str, Any]) -> str:
    provider_label = {
        "claude": "Claude",
        "codex": "ChatGPT/Codex",
        "antigravity": "Gemini/Antigravity",
    }.get(job["provider"], job["provider"])
    title = job["title"]
    proj = job.get("project") or "Unknown"
    cost = f"{job['units']:.2f} {job['unit_label']}"
    if job["provider"] == "claude":
        cost += " (estimate)"
    mark = job.get("mark")
    if isinstance(mark, dict) and mark.get("verdict"):
        verdict = mark["verdict"]
        note = mark.get("note") or ""
        mark_line = f"{verdict}" + (f" — {note}" if note else "")
    else:
        mark_line = f"not marked yet (`python -m usagenotes mark {job['job_id']} useful|not-useful`)"

    lines = [
        f"### {job['date']} — {proj}: {title} (`{job['job_id']}`)",
        f"- **Tool / model:** {provider_label} / {job['model']}",
        f"- **Cost:** {cost}",
        f"- **Probable reason:** {_probable_reason(job)}.",
        f"- **What came out:** {_format_outcome(job)}",
    ]
    peer_line = _peer_comparison_line(job)
    if peer_line:
        lines.append(f"- **Compared with peers:** {peer_line}")
    if job.get("sent_back") is not None and job["sent_back"] > 0:
        lines.append(f"- **Sent back:** {job['sent_back']} follow-up(s).")
    lines.append(f"- **Your verdict:** {mark_line}")
    lesson = _specific_lesson(job)
    if lesson:
        lines.append(f"- **Lesson:** {lesson}")
    return "\n".join(lines)


def update_notes(
    data_dir: Path,
    jobs: list[dict[str, Any]],
    max_new: int = 40,
    gh_status: str = "ok",
) -> dict[str, int]:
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
                kept_edited += 1
                continue
            # Never erase known PR outcomes when GitHub wasn't available.
            if gh_status in ("disabled", "unavailable") and "Tied PR(s):" in current_body and "No PR tied" in new_body:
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
