"""What was wrong with finished changes, who found it, and what the next brief should ask for."""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

from .cache import atomic_write_text
from .privacy import sanitize_label

# Each kind of fault, and what a brief can ask for to prevent it.
KINDS = {
    "behaviour": "Try the change by hand and list what could go wrong before handing it over.",
    "edge-case": "Name the unusual cases (empty, missing, very many, interrupted) and test each one.",
    "platform": "Say which systems the tests run on, and keep paths and missing tools in mind.",
    "wording": "Check that every message says only what is true, and is easy to understand.",
    "data": "Prove that data already saved still opens and nothing is lost.",
    "security": "List what comes from outside and show where it is checked.",
    "build": "Build the release too, not only the tests.",
    "report": "Say plainly what was not checked.",
}
FOUND = ("review", "tests", "after-merge")
RESULTS = ("open", "merged", "dropped", "undone")
REPEATED = 2  # One case is an accident, not a pattern.
ENOUGH = 5  # Fewer jobs than this say little about a model.

_REF = re.compile(r"[A-Za-z0-9._-]+#[1-9][0-9]*")


def load_reviews(data_dir: Path) -> list[dict[str, Any]]:
    """One record per change. Lines that cannot be read are skipped."""
    try:
        lines = (data_dir / "reviews.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("ref") and row.get("model") and isinstance(row.get("faults"), list):
            out.append(row)
    return out


def save_review(
    data_dir: Path,
    ref: str,
    now: float,
    model: str | None = None,
    result: str | None = None,
    seen: bool | None = None,
    faults: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Add a review, or add to the one already there: faults are kept, the rest is replaced when given."""
    path = data_dir / "reviews.jsonl"
    rows = load_reviews(data_dir)
    if path.exists() and len(rows) != sum(1 for x in path.read_text(encoding="utf-8").splitlines() if x.strip()):
        raise ValueError("data/reviews.jsonl has a line that cannot be read. Fix it first, so that nothing is lost.")
    row = next((r for r in rows if r["ref"].lower() == ref.lower()), None)
    if row is None:
        if not model:
            raise ValueError("--model is needed for the first review of a change")
        row = {"ref": ref, "model": "", "result": "open", "seen": False, "faults": []}
        rows.append(row)
    if model:
        row["model"] = sanitize_label(model, fallback="unknown", max_len=40)
    if result:
        row["result"] = result
    if seen is not None:
        row["seen"] = seen
    for fault in faults or []:
        clean = {**fault, "note": sanitize_label(fault["note"], fallback="", max_len=140)}
        if clean not in row["faults"]:
            row["faults"].append(clean)
    row["at"] = dt.datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    atomic_write_text(path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    return row


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    models: dict[str, dict[str, Any]] = {}
    kinds: dict[str, dict[str, Any]] = {}
    for row in rows:
        m = models.setdefault(
            row["model"], {"model": row["model"], "jobs": 0, "clean": 0, "late": 0, "undone": 0, "seen": 0}
        )
        m["jobs"] += 1
        m["clean"] += not row["faults"] and row.get("result") not in ("dropped", "undone")
        m["late"] += any(f.get("found") == "after-merge" for f in row["faults"])
        m["undone"] += row.get("result") == "undone"
        m["seen"] += bool(row.get("seen"))
        # Count changes, not faults: one bad change must not look like a pattern.
        for kind in {f.get("kind") for f in row["faults"]} & set(KINDS):
            k = kinds.setdefault(kind, {"kind": kind, "jobs": 0, "example": ""})
            k["jobs"] += 1
            k["example"] = [f.get("note") or "" for f in row["faults"] if f.get("kind") == kind][-1] or k["example"]
    ranked = sorted(kinds.values(), key=lambda k: (-k["jobs"], k["kind"]))
    return {
        "jobs": len(rows),
        "models": sorted(models.values(), key=lambda m: (-m["jobs"], m["model"])),
        "kinds": ranked,
        "ask": [{"kind": k["kind"], "jobs": k["jobs"], "ask": KINDS[k["kind"]]} for k in ranked if k["jobs"] >= REPEATED],
        "not_seen": [r["ref"] for r in rows if r.get("result") == "merged" and not r.get("seen")],
    }


def review_lines(s: dict[str, Any]) -> list[str]:
    if not s["jobs"]:
        return ["No reviews yet. Add one with: python -m usagenotes review REPO#NUMBER --model NAME"]
    out = [f"Reviewed changes: {s['jobs']}. Models got different jobs, so this is not a fair comparison."]
    for m in s["models"]:
        few = " (too few to judge)" if m["jobs"] < ENOUGH else ""
        out.append(
            f"  {m['model']}: {m['clean']} of {m['jobs']} had no fault, {m['late']} had one found after merging, "
            f"{m['undone']} undone, {m['seen']} seen working{few}"
        )
    if s["ask"]:
        out.append("Ask for this in the next brief:")
        out += [f"  {a['ask']} ({a['kind']}: {a['jobs']} changes)" for a in s["ask"]]
    if s["not_seen"]:
        out.append(f"Merged but not yet seen working: {', '.join(s['not_seen'])}")
    return out


def _fault(raw: str) -> dict[str, str]:
    kind, _, rest = raw.partition(":")
    found, _, note = rest.partition(":")
    if kind not in KINDS or found not in FOUND or not note.strip():
        raise argparse.ArgumentTypeError(
            f"write it as KIND:FOUND:NOTE, with KIND one of {', '.join(KINDS)} and FOUND one of {', '.join(FOUND)}"
        )
    return {"kind": kind, "found": found, "note": note.strip()}


def review_main(argv: list[str], data_dir: Path, now: float) -> int:
    rp = argparse.ArgumentParser(
        prog="python -m usagenotes review", description="Record how good a change was. Without a change, show the lessons."
    )
    rp.add_argument("ref", nargs="?", help="The change, such as MyRepo#12")
    rp.add_argument("--model", default=None, help="Who made it")
    rp.add_argument("--result", choices=RESULTS, default=None)
    rp.add_argument("--fault", type=_fault, action="append", default=[], metavar="KIND:FOUND:NOTE",
                    help=f"KIND: {', '.join(KINDS)}. FOUND: {', '.join(FOUND)}. Can be given more than once")
    rp.add_argument("--seen", action=argparse.BooleanOptionalAction, default=None, help="Seen working in the real app")
    rp.add_argument("--data-dir", type=Path, default=data_dir)
    args = rp.parse_args(argv)
    if args.ref is None:
        if args.model or args.result or args.fault or args.seen is not None:
            rp.error("say which change, such as MyRepo#12")
        print("\n".join(review_lines(summarize(load_reviews(args.data_dir)))))
        return 0
    if not _REF.fullmatch(args.ref):
        rp.error("write the change as REPO#NUMBER, such as MyRepo#12")
    args.data_dir.mkdir(parents=True, exist_ok=True)
    try:
        row = save_review(args.data_dir, args.ref, now, args.model, args.result, args.seen, args.fault)
    except ValueError as e:
        rp.error(str(e))
    print(f"Saved {row['ref']}: {row['result']}, {len(row['faults'])} fault(s), {'seen' if row['seen'] else 'not seen'} working.")
    return 0
