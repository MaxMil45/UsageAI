"""Which actions use the most of Claude, counting the re-reading they cause later.

Text that enters a chat is paid for once when it arrives and again with every later step.
Each step's cost is split over the text that was new in it and the text it read again, so
the shares add up to the logged use. Claude logs only; no prompt or file text is kept.
"""

from __future__ import annotations

import collections
import datetime as dt
import json
import re
import statistics
from pathlib import Path
from typing import Any

from .cache import get_cached_entry, load_cache, prune_cache, put_cached_entry, save_cache
from .parsers import _claude_model_weight, _parse_iso_ts

RULES_VERSION = 1  # raise it when the rules below change, so cached files are read again
KEEP_DAYS = 95
PAUSE = 60 * 60  # the longest a chat stays cached
DROP = 0.7  # a chat this much smaller than one step earlier was shortened
IMAGE_TOKENS = 1500
CHARS_PER_TOKEN = 2.5  # used until a chat's own results show its ratio
MIN_CHATS = 8  # fewer opening requests of one kind are not compared
BIG_START = 40_000
MIN_STEPS = 200  # fewer steps give no advice

THINKING = "Thinking (not shown in the chat)"
WRITING = "Writing code, files and commands"
REPLIES = "Replies and notes"
START = "Starting text (instructions, tools, skills) or a chat summary"
READING = "Reading and searching files"
IMAGES = "Images and screenshots looked at"
MESSAGES = "Your messages"
NOTICES = "Other added text (notices, tool lists)"

_SHELL_RULES = (
    ("Browser work", r"playwright|puppeteer|screenshot"),
    ("Tests and checks", r"pytest|unittest|cargo\s+(?:test|clippy|nextest)|(?:npm|pnpm|yarn|bun)(?:\s+run)?\s+test"
     r"|vitest|jest|\btsc\b|eslint|\bruff\b|mypy|\blint\b"),
    ("Builds and installs", r"cargo\s+(?:build|run)|run\s+build|vite\s+build|npm\s+(?:ci|install)|pip\s+install|\bdocker\b"),
    ("Git and GitHub", r"\bg(?:it|h)\s"),
    (READING, r"\b(?:cat|sed\s+-n|head|tail|get-content|grep|rg|select-string|ls|find|get-childitem|wc)\b"),
)
_SHELL = [(name, re.compile(rule, re.IGNORECASE)) for name, rule in _SHELL_RULES]
_LOOKUPS = {READING, "Git and GitHub"}
_OPEN_ENDED = re.compile(
    r"\bnext\s+(?:step|task|thing)s?\b|\bwhat(?:'s|\s+is|\s+should)?\b.{0,20}\bnext\b|\bcontinue\b|\bcarry on\b"
    r"|\bkeep going\b|\bimprove\b|\bmake it (?:better|the best)\b|\b(?:any|every)thing\b|\bwhatever\b",
    re.IGNORECASE,
)
SHORT_REQUEST = 600  # characters
OPENINGS = {"open": "short and open-ended", "short": "short and specific", "brief": "a full brief"}


def action_of(name: str, inp: Any) -> str:
    low = name.lower()
    if low in ("bash", "powershell"):
        command = str(inp.get("command") or "") if isinstance(inp, dict) else ""
        return next((label for label, rule in _SHELL if rule.search(command)), "Other commands")
    if low in ("read", "grep", "glob"):
        return READING
    if low in ("write", "edit", "multiedit", "notebookedit"):
        return "Saving files (the tool's answer)"
    if low in ("websearch", "webfetch"):
        return "Web search and pages"
    if low in ("agent", "task"):
        return "Subagents (their reports)"
    if "browser" in low or "preview" in low or "chrome" in low:
        return "Browser work"
    return "Connected tools (MCP)" if low.startswith("mcp__") else "Other tools"


def opening_of(text: str) -> str:
    if len(text) >= SHORT_REQUEST:
        return "brief"
    return "open" if _OPEN_ENDED.search(text) else "short"


def _result_size(content: Any) -> tuple[int, int]:
    if isinstance(content, str):
        return len(content), 0
    chars = images = 0
    for block in content if isinstance(content, list) else []:
        if isinstance(block, dict):
            if block.get("type") == "image":
                images += 1
            else:
                chars += len(str(block.get("text") or block.get("content") or ""))
    return chars, images


def _number(usage: dict[str, Any], key: str) -> int:
    value = usage.get(key)
    return int(value) if isinstance(value, (int, float)) else 0


def _read_steps(path: Path) -> tuple[list[dict[str, Any]], str | None]:
    """One entry per model call, with the text that arrived before it (as character counts)."""
    steps: list[dict[str, Any]] = []
    index: dict[str, int] = {}
    tools: dict[str, str] = {}
    seen: set[str] = set()
    arrived: list[tuple[str, int, int]] = []  # (action, characters, images)
    opening: str | None = None
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if '"message"' not in line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            msg = obj.get("message") if isinstance(obj, dict) else None
            if not isinstance(msg, dict):
                continue
            uid = obj.get("uuid")
            if uid:
                if uid in seen:
                    continue
                seen.add(uid)
            content = msg.get("content")
            blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
            if obj.get("type") == "user":
                if isinstance(content, str):
                    blocks = [{"type": "text", "text": content}]
                for block in blocks:
                    if block.get("type") == "tool_result":
                        chars, images = _result_size(block.get("content"))
                        arrived.append((tools.get(str(block.get("tool_use_id")), "Other tools"), chars, images))
                    elif block.get("type") == "image":
                        arrived.append((IMAGES, 0, 1))
                    else:
                        text = str(block.get("text") or "")
                        arrived.append((MESSAGES, len(text), 0))
                        if opening is None and text.strip() and not obj.get("isMeta"):
                            opening = opening_of(text)
                continue
            usage, mid = msg.get("usage"), msg.get("id")
            if obj.get("type") != "assistant" or not isinstance(usage, dict) or not mid:
                continue
            if mid not in index:
                ts = _parse_iso_ts(obj.get("timestamp"))
                new, written, again = (
                    _number(usage, k)
                    for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
                )
                if ts is None or new + written + again <= 0:
                    continue
                index[mid] = len(steps)
                steps.append({
                    "ts": ts,
                    "size": new + written + again,
                    "sent_new": new + written,
                    "input_cost": new + 2.0 * written + 0.1 * again,
                    "again_cost": 0.1 * again,
                    "out": 0,
                    "weight": _claude_model_weight(str(msg.get("model"))),
                    "arrived": arrived,
                    "calls": [],
                    "reply_chars": 0,
                    "command_chars": 0,
                })
                arrived = []
            step = steps[index[mid]]
            step["out"] = max(step["out"], _number(usage, "output_tokens"))
            for block in blocks:
                if block.get("type") == "text":
                    step["reply_chars"] += len(str(block.get("text") or ""))
                elif block.get("type") == "tool_use":
                    inp = block.get("input")
                    label = action_of(str(block.get("name") or ""), inp)
                    tools[str(block.get("id"))] = label
                    step["calls"].append(label)
                    step["command_chars"] += len(json.dumps(inp, ensure_ascii=False))
    return steps, opening


def _chars_per_token(steps: list[dict[str, Any]]) -> float:
    """From steps where long tool results explain nearly all of the growth."""
    ratios = []
    for before, step in zip(steps, steps[1:]):
        chars = sum(c for _, c, _ in step["arrived"])
        growth = step["size"] - before["size"] - before["out"]
        if chars >= 4000 and growth > 5 * before["out"] and not any(i for _, _, i in step["arrived"]):
            ratios.append(chars / growth)
    return min(5.0, max(1.5, statistics.median(ratios))) if len(ratios) >= 3 else CHARS_PER_TOKEN


def _written(step: dict[str, Any], per_token: float) -> dict[str, float]:
    """The model's output tokens, split by what they were. What is not visible is thinking."""
    out = float(step["out"])
    visible = {REPLIES: step["reply_chars"] / per_token, WRITING: step["command_chars"] / per_token}
    total = sum(visible.values())
    if total > out:
        visible = {k: v * out / total for k, v in visible.items()}
    visible[THINKING] = max(0.0, out - sum(visible.values()))
    return visible


def summarize_file(path: Path, is_subagent: bool) -> dict[str, Any]:
    """Costs per day and action in the units used elsewhere (weighted million input tokens)."""
    steps, opening = _read_steps(path)
    per_token = _chars_per_token(steps)
    n = len(steps)
    fresh = [i == 0 or s["size"] < DROP * steps[i - 1]["size"] for i, s in enumerate(steps)]
    added, new_cost, again_price = [0.0] * n, [0.0] * n, [0.0] * n
    for i, step in enumerate(steps):
        added[i] = float(step["size"] if fresh[i] else max(0, step["size"] - steps[i - 1]["size"]))
        old = step["size"] - added[i]
        new_cost[i] = min(step["input_cost"], 2.0 * added[i]) if old > 0 else step["input_cost"]
        again_price[i] = (step["input_cost"] - new_cost[i]) / old if old > 0 else 0.0
    later = [0.0] * (n + 1)  # what one token present at step i costs from step i on
    for i in range(n - 1, -1, -1):
        later[i] = again_price[i] * steps[i]["weight"]
        if i + 1 < n and not fresh[i + 1]:
            later[i] += later[i + 1]

    days: dict[str, dict[str, Any]] = {}
    for i, step in enumerate(steps):
        day = dt.datetime.fromtimestamp(step["ts"]).strftime("%Y-%m-%d")
        d = days.setdefault(day, {
            "total": 0.0, "steps": 0, "cost": {}, "count": {}, "tokens": {}, "sizes": {},
            "lookups": 0, "lookup_cost": 0.0, "lost": 0, "lost_cost": 0.0, "starts": [],
        })

        def add(kind: str, key: str, value: float) -> None:
            d[kind][key] = d[kind].get(key, 0) + value

        weight = step["weight"]
        cost = (step["input_cost"] + 5.0 * step["out"]) * weight
        d["total"] += cost
        d["steps"] += 1
        band = str(min(4, step["size"] // 100_000))
        pair = d["sizes"].setdefault(band, [0, 0.0])
        pair[0] += 1
        pair[1] += cost
        for label in step["calls"]:
            add("count", label, 1)
        for label, tokens in _written(step, per_token).items():
            add("cost", label, 5.0 * tokens * weight)
            add("tokens", label, tokens)

        if fresh[i]:
            items = [(START, added[i])]
            d["starts"].append(int(added[i]))
        else:
            items = []
            for label, chars, images in step["arrived"]:
                items.append((label, chars / per_token))
                items.append((IMAGES, float(images * IMAGE_TOKENS)))
            items += _written(steps[i - 1], per_token).items()
            guess = sum(t for _, t in items)
            if added[i] > guess:
                items.append((NOTICES, added[i] - guess))
            before = steps[i - 1]
            if before["calls"] and step["calls"] and set(before["calls"] + step["calls"]) <= _LOOKUPS:
                d["lookups"] += 1
                d["lookup_cost"] += step["again_cost"] * weight
            again = step["sent_new"] - added[i]
            if again > step["size"] / 2 and step["ts"] - before["ts"] < PAUSE:
                d["lost"] += 1
                d["lost_cost"] += 1.9 * again * weight
        guess = sum(t for _, t in items)
        carried = later[i + 1] if i + 1 < n and not fresh[i + 1] else 0.0
        for label, tokens in items:
            if tokens <= 0:
                continue
            share = tokens / guess
            add("cost", label, new_cost[i] * weight * share + added[i] * share * carried)
            if label not in (THINKING, WRITING, REPLIES):
                add("tokens", label, added[i] * share)
    chat = None
    if steps and opening and not is_subagent:
        chat = {
            "opening": opening,
            "steps": n,
            "units": sum((s["input_cost"] + 5.0 * s["out"]) * s["weight"] for s in steps) / 1e6,
            "ts": steps[0]["ts"],
        }
    return {"days": days, "chat": chat}


def load_actions(claude_dir: Path, data_dir: Path, now: float, lookback_days: int = 30) -> dict[str, Any]:
    """Summaries of every recent Claude log. Unchanged files come from `data/actions_cache.json`."""
    cache_path = data_dir / "actions_cache.json"
    cache = load_cache(cache_path)
    if cache.get("rules") != RULES_VERSION:
        cache = {"files": {}, "rules": RULES_VERSION}
    live: set[str] = set()
    files = []
    for path in sorted(claude_dir.rglob("*.jsonl")) if claude_dir.exists() else []:
        try:
            if path.stat().st_mtime < now - KEEP_DAYS * 86400:
                continue
            data, sig = get_cached_entry(cache, path)
            if sig is None:
                continue
            if data is None:
                data = summarize_file(path, "subagents" in path.relative_to(claude_dir).parts)
                put_cached_entry(cache, sig, data)
        except OSError:
            continue
        live.add(sig[0])
        files.append(data)
    prune_cache(cache, live)
    save_cache(cache_path, cache)
    return combine(files, now, lookback_days)


def combine(files: list[dict[str, Any]], now: float, lookback_days: int = 30) -> dict[str, Any]:
    since = dt.datetime.fromtimestamp(now - lookback_days * 86400).strftime("%Y-%m-%d")
    cost: collections.Counter[str] = collections.Counter()
    count: collections.Counter[str] = collections.Counter()
    tokens: collections.Counter[str] = collections.Counter()
    sizes: dict[str, list[float]] = collections.defaultdict(lambda: [0, 0.0])
    sums: collections.Counter[str] = collections.Counter()
    starts: list[int] = []
    chats: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for data in files:
        for day, d in data["days"].items():
            if day < since:
                continue
            cost.update(d["cost"])
            count.update(d["count"])
            tokens.update(d["tokens"])
            starts += d["starts"]
            for key in ("total", "steps", "lookups", "lookup_cost", "lost", "lost_cost"):
                sums[key] += d[key]
            for band, (n, c) in d["sizes"].items():
                sizes[band][0] += n
                sizes[band][1] += c
        chat = data["chat"]
        if chat and chat["ts"] >= now - lookback_days * 86400:
            chats[chat["opening"]].append(chat)
    total = float(sums["total"])
    share = lambda x: round(100.0 * x / total, 1) if total else 0.0
    rows = [
        {
            "action": label,
            "share_pct": share(c),
            "times": int(count[label]),
            "tokens_each": int(tokens[label] / count[label]) if count[label] else None,
        }
        for label, c in cost.most_common()
        if share(c) >= 0.1
    ]
    step_cost = {int(b): c / n for b, (n, c) in sizes.items() if n >= 20}
    all_units = sum(c["units"] for group in chats.values() for c in group)
    openings = [
        {
            "opening": key,
            "label": OPENINGS[key],
            "chats": len(group),
            "median_units": statistics.median(c["units"] for c in group),
            "median_steps": int(statistics.median(c["steps"] for c in group)),
            "share_pct": round(100.0 * sum(c["units"] for c in group) / all_units, 1) if all_units else 0.0,
        }
        for key, group in sorted(chats.items())
        if len(group) >= MIN_CHATS
    ]
    return {
        "available": total > 0,
        "days": lookback_days,
        "steps": int(sums["steps"]),
        "rows": rows,
        "start_tokens": int(statistics.median(starts)) if starts else 0,
        "lookups": int(sums["lookups"]),
        "lookup_share_pct": share(sums["lookup_cost"]),
        "cache_lost": int(sums["lost"]),
        "cache_lost_share_pct": share(sums["lost_cost"]),
        "step_cost_by_size": {k: round(v / step_cost[0], 1) for k, v in sorted(step_cost.items())} if step_cost.get(0) else {},
        "openings": openings,
    }


def advice(a: dict[str, Any]) -> list[str]:
    """What to do differently, largest measured share first. Shares overlap, so never add them up."""
    if not a.get("available") or a["steps"] < MIN_STEPS:
        return []
    by = {r["action"]: r["share_pct"] for r in a["rows"]}
    found: list[tuple[float, str]] = []
    if by.get(START, 0) >= 5 and a["start_tokens"] >= BIG_START:
        found.append((by[START], (
            f"Trim what every chat starts with: about {a['start_tokens'] / 1000:.0f}k tokens before any work, "
            f"{by[START]:.0f}% of Claude use with re-reading. Turn off skills, plugins and connectors you do not use."
        )))
    if by.get(THINKING, 0) >= 10:
        found.append((by[THINKING], (
            f"Match the effort level to the job: thinking is about {by[THINKING]:.0f}% of Claude use. "
            "Keep high effort for hard problems."
        )))
    if by.get(READING, 0) >= 5:
        found.append((by[READING], (
            f"Name the files and lines to look at: reading and searching is about {by[READING]:.0f}% of Claude use. "
            "Keep short project notes so it is not searched again."
        )))
    if a["lookup_share_pct"] >= 3:
        found.append((a["lookup_share_pct"], (
            f"Ask for lookups to be combined into one step: {a['lookups']:,} came straight after another lookup, "
            f"and re-reading the chat for them was {a['lookup_share_pct']:.0f}% of Claude use (the most you could save)."
        )))
    big = {k: v for k, v in a["step_cost_by_size"].items() if k >= 2}
    if big:
        size, times = max(big.items())
        found.append((4.0, (
            f"Finish or hand over before a chat grows long: a step in a chat over {size}00k tokens cost "
            f"{times:.1f} times one under 100k."
        )))
    if a["cache_lost_share_pct"] >= 1:
        found.append((a["cache_lost_share_pct"], (
            f"Avoid changing model, effort or tools halfway through a chat, which can make it load anew: "
            f"{a['cache_lost']} steps did so without a long pause, about {a['cache_lost_share_pct']:.0f}% of Claude use."
        )))
    kinds = {o["opening"]: o for o in a["openings"]}
    if "open" in kinds and "short" in kinds:
        o, s = kinds["open"], kinds["short"]
        if o["median_units"] >= 1.5 * s["median_units"]:
            found.append((o["share_pct"] / 2, (
                f"Say what to do and when to stop: chats opened with words like \"continue\", \"next step\" or "
                f"\"improve\" used {o['median_units'] / s['median_units']:.1f} times as much as short specific ones "
                f"({o['chats']} and {s['chats']} chats). They may also have done more, so this is not proof."
            )))
    return [line for _, line in sorted(found, key=lambda f: -f[0])]


def action_lines(a: dict[str, Any], limit: int = 6) -> list[str]:
    if not a.get("available"):
        return []
    out = [f"What used the most of Claude in {a['days']} days, with the re-reading it caused (estimate):"]
    for r in a["rows"][:limit]:
        each = f", {r['times']:,} times, about {r['tokens_each']:,} tokens each" if r["tokens_each"] else ""
        out.append(f"  {r['share_pct']:.0f}%  {r['action']}{each}")
    return out
