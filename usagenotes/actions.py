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
from .privacy import is_injected_noise
from .reread import claude_cache_write_weighted_tokens

RULES_VERSION = 4  # raise it when the rules below change, so cached files are read again
GEMINI_RULES_VERSION = 3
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
_SHELL = [(name, re.compile(rule, re.ASCII)) for name, rule in _SHELL_RULES]
_LOOKUPS = {READING, "Git and GitHub"}
_OPEN_ENDED = re.compile(
    r"\bnext\s+(?:step|task|thing)s?\b|\bwhat(?:'s|\s+is|\s+should)?\b.{0,20}\bnext\b|\bcontinue\b|\bcarry on\b"
    r"|\bkeep going\b|\bimprove\b|\bmake it (?:better|the best)\b|\b(?:any|every)thing\b|\bwhatever\b"
    r"|\bit needs\b|\b(?:all (?:the |of the )?|any (?:other )?|make )(?:improvements|fixes|enhancements)\b",
    re.IGNORECASE,
)
SHORT_REQUEST = 600  # characters
OPENINGS = {"open": "short and open-ended", "short": "short and specific", "brief": "a full brief"}


def action_of(name: str, inp: Any) -> str:
    low = name.lower()
    if low in ("bash", "powershell", "run_command"):
        command = str(inp.get("command") or inp.get("CommandLine") or "") if isinstance(inp, dict) else ""
        cmd_low = command.lower()
        if "playwright" in cmd_low or "puppeteer" in cmd_low or "screenshot" in cmd_low:
            return "Browser work"
        if (
            "pytest" in cmd_low
            or "unittest" in cmd_low
            or "vitest" in cmd_low
            or "jest" in cmd_low
            or "eslint" in cmd_low
            or "mypy" in cmd_low
        ):
            return "Tests and checks"
        for label, rule in _SHELL[1:]:
            if rule.search(cmd_low):
                return label
        return "Other commands"
    if low in ("read", "read_file", "grep", "glob"):
        return READING
    if low in ("write", "write_file", "edit", "edit_file", "multiedit", "notebookedit"):
        return "Saving files (the tool's answer)"
    if low in ("websearch", "search_web", "webfetch"):
        return "Web search and pages"
    if low in ("agent", "task", "invoke_subagent", "delegate_task", "mcp_t3-code_delegate_task"):
        return "Subagents (their reports)"
    if "browser" in low or "preview" in low or "chrome" in low:
        return "Browser work"
    if low.startswith("mcp_") or low == "call_mcp_tool":
        return "Connected tools (MCP)"
    return "Other tools"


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


class _ClaudeStepsReader:
    """Streaming accumulator for Claude action steps."""

    def __init__(self, is_subagent: bool = False) -> None:
        self.is_subagent = is_subagent
        self.steps: list[dict[str, Any]] = []
        self.index: dict[str, int] = {}
        self.tools: dict[str, str] = {}
        self.seen: set[str] = set()
        self.arrived: list[tuple[str, int, int]] = []  # (action, characters, images)
        self.opening: str | None = None

    @staticmethod
    def wants_bytes(raw: bytes) -> bool:
        return b'"message"' in raw

    def feed(self, obj: dict[str, Any]) -> None:
        msg = obj.get("message")
        if not isinstance(msg, dict):
            return
        uid = obj.get("uuid")
        if uid:
            if uid in self.seen:
                return
            self.seen.add(uid)
        content = msg.get("content")
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if obj.get("type") == "user":
            if isinstance(content, str):
                blocks = [{"type": "text", "text": content}]
            for block in blocks:
                if block.get("type") == "tool_result":
                    chars, images = _result_size(block.get("content"))
                    self.arrived.append((self.tools.get(str(block.get("tool_use_id")), "Other tools"), chars, images))
                elif block.get("type") == "image":
                    self.arrived.append((IMAGES, 0, 1))
                else:
                    text = str(block.get("text") or "")
                    self.arrived.append((MESSAGES, len(text), 0))
                    if self.opening is None and text.strip() and not obj.get("isMeta") and not is_injected_noise(text):
                        self.opening = opening_of(text)
            return
        usage, mid = msg.get("usage"), msg.get("id")
        if obj.get("type") != "assistant" or not isinstance(usage, dict) or not mid:
            return
        if mid not in self.index:
            ts = _parse_iso_ts(obj.get("timestamp"))
            new, written, again = (
                _number(usage, k)
                for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
            )
            if ts is None or new + written + again <= 0:
                return
            cc_detail = usage.get("cache_creation")
            c5 = _number(cc_detail, "ephemeral_5m_input_tokens") if isinstance(cc_detail, dict) else 0
            c1h = _number(cc_detail, "ephemeral_1h_input_tokens") if isinstance(cc_detail, dict) else 0
            write_cost = claude_cache_write_weighted_tokens(written, c5, c1h)
            write_mult = (write_cost / written) if written > 0 else 2.0
            self.index[mid] = len(self.steps)
            self.steps.append({
                "ts": ts,
                "size": new + written + again,
                "sent_new": new + written,
                "input_cost": new + write_cost + 0.1 * again,
                "new_mult": write_mult,
                "again_cost": 0.1 * again,
                "out": 0,
                "weight": _claude_model_weight(str(msg.get("model"))),
                "arrived": self.arrived,
                "calls": [],
                "reply_chars": 0,
                "command_chars": 0,
            })
            self.arrived = []
        step = self.steps[self.index[mid]]
        step["out"] = max(step["out"], _number(usage, "output_tokens"))
        for block in blocks:
            if block.get("type") == "text":
                step["reply_chars"] += len(str(block.get("text") or ""))
            elif block.get("type") == "tool_use":
                inp = block.get("input")
                label = action_of(str(block.get("name") or ""), inp)
                self.tools[str(block.get("id"))] = label
                step["calls"].append(label)
                step["command_chars"] += len(json.dumps(inp, ensure_ascii=False))

    def finish(self) -> dict[str, Any]:
        return summarize_steps(self.steps, self.opening, self.is_subagent)


def _read_steps(path: Path) -> tuple[list[dict[str, Any]], str | None]:
    """One entry per model call, with the text that arrived before it (as character counts)."""
    reader = _ClaudeStepsReader()
    with open(path, "rb") as fh:
        for raw in fh:
            if not reader.wants_bytes(raw):
                continue
            try:
                obj = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if isinstance(obj, dict):
                reader.feed(obj)
    return reader.steps, reader.opening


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


def _count_images(media: Any) -> int:
    if not isinstance(media, list):
        return 0
    return sum(
        1 for item in media
        if isinstance(item, dict) and str(item.get("mime_type") or "").lower().startswith("image/")
    )


def _read_gemini_steps(path: Path) -> tuple[list[dict[str, Any]], str | None]:
    """One entry per Gemini/Antigravity model call, from transcript_full.jsonl (or transcript.jsonl)."""
    steps: list[dict[str, Any]] = []
    pending: list[str] = []
    arrived: list[tuple[str, int, int]] = []
    opening: str | None = None
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            kind = obj.get("type")
            if kind == "USER_INPUT":
                text = str(obj.get("content") or "")
                arrived.append((MESSAGES, len(text), _count_images(obj.get("media"))))
                if opening is None and text.strip() and not is_injected_noise(text):
                    opening = opening_of(text)
            elif kind == "SYSTEM_MESSAGE":
                arrived.append((NOTICES, len(str(obj.get("content") or "")), 0))
            elif kind == "GENERIC":
                label = pending.pop(0) if pending else "Other tools"
                arrived.append((label, len(str(obj.get("content") or "")), _count_images(obj.get("media"))))
            elif kind in ("PLANNER_RESPONSE", "CHECKPOINT"):
                pending = []
                tool_calls = obj.get("tool_calls") if kind == "PLANNER_RESPONSE" else None
                calls: list[str] = []
                cmd_chars = 0
                for tc in tool_calls if isinstance(tool_calls, list) else []:
                    if not isinstance(tc, dict):
                        continue
                    inp = tc.get("args")
                    label = action_of(str(tc.get("name") or ""), inp)
                    pending.append(label)
                    calls.append(label)
                    if inp is not None:
                        cmd_chars += len(json.dumps(inp, ensure_ascii=False))
                ts = _parse_iso_ts(obj.get("created_at"))
                new, again = _number(obj, "input_tokens"), _number(obj, "cache_read_tokens")
                if ts is None or new + again <= 0:
                    continue
                steps.append({
                    "ts": ts,
                    "size": new + again,
                    "sent_new": new,
                    "input_cost": new + 0.1 * again,
                    "again_cost": 0.1 * again,
                    "out": _number(obj, "output_tokens"),
                    "weight": 1.0,
                    "arrived": arrived,
                    "calls": calls,
                    "reply_chars": len(str(obj.get("content") or "")),
                    "command_chars": cmd_chars,
                })
                arrived = []
    return steps, opening


def summarize_steps(
    steps: list[dict[str, Any]],
    opening: str | None,
    is_subagent: bool = False,
    *,
    new_mult: float = 2.0,
    out_mult: float = 5.0,
) -> dict[str, Any]:
    """Costs per day and action in the units used elsewhere (weighted million input tokens)."""
    per_token = _chars_per_token(steps)
    n = len(steps)
    fresh = [i == 0 or s["size"] < DROP * steps[i - 1]["size"] for i, s in enumerate(steps)]
    added, new_cost, again_price = [0.0] * n, [0.0] * n, [0.0] * n
    for i, step in enumerate(steps):
        added[i] = float(step["size"] if fresh[i] else max(0, step["size"] - steps[i - 1]["size"]))
        old = step["size"] - added[i]
        step_mult = float(step.get("new_mult", new_mult))
        new_cost[i] = min(step["input_cost"], step_mult * added[i]) if old > 0 else step["input_cost"]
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
        cost = (step["input_cost"] + out_mult * step["out"]) * weight
        d["total"] += cost
        d["steps"] += 1
        band = str(min(4, step["size"] // 100_000))
        pair = d["sizes"].setdefault(band, [0, 0.0])
        pair[0] += 1
        pair[1] += cost
        for label in step["calls"]:
            add("count", label, 1)
        for label, tokens in _written(step, per_token).items():
            add("cost", label, out_mult * tokens * weight)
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
                step_mult = float(step.get("new_mult", new_mult))
                d["lost"] += 1
                d["lost_cost"] += (step_mult - 0.1) * again * weight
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
            "units": sum((s["input_cost"] + out_mult * s["out"]) * s["weight"] for s in steps) / 1e6,
            "ts": steps[0]["ts"],
        }
    return {"days": days, "chat": chat}


def summarize_file(path: Path, is_subagent: bool) -> dict[str, Any]:
    """Costs per day and action in the units used elsewhere (weighted million input tokens)."""
    steps, opening = _read_steps(path)
    return summarize_steps(steps, opening, is_subagent)


def summarize_gemini_file(path: Path) -> dict[str, Any]:
    """Costs per day and action for one Gemini/Antigravity transcript."""
    steps, opening = _read_gemini_steps(path)
    return summarize_steps(steps, opening, new_mult=1.0, out_mult=4.0)


def _gemini_transcripts(gemini_dir: Path, t3_dir: Path) -> list[Path]:
    """Locate Antigravity transcript_full.jsonl (or transcript.jsonl) files, deduped by chat id."""
    roots: list[Path] = []
    if (gemini_dir / "brain").exists():
        roots.append(gemini_dir / "brain")
    prov = t3_dir / "providers" / "antigravity"
    if prov.exists():
        try:
            roots.extend(p / "antigravity-acp" / "brain" for p in prov.iterdir() if (p / "antigravity-acp" / "brain").exists())
        except OSError:
            pass
    best: dict[str, tuple[bool, float, Path]] = {}
    for root in roots:
        for name, is_full in (("transcript_full.jsonl", True), ("transcript.jsonl", False)):
            try:
                found = sorted(root.glob(f"*/.system_generated/logs/{name}"))
            except OSError:
                continue
            for path in found:
                cid = path.parents[2].name
                try:
                    mtime = path.stat().st_mtime
                except OSError:
                    continue
                prev = best.get(cid)
                if prev is None or (is_full, mtime) > (prev[0], prev[1]):
                    best[cid] = (is_full, mtime, path)
    return [entry[2] for _, entry in sorted(best.items())]


def load_gemini_actions(
    gemini_dir: Path,
    t3_dir: Path,
    data_dir: Path,
    now: float,
    lookback_days: int = 30,
    *,
    transcripts: list[Path] | None = None,
) -> dict[str, Any]:
    """Summaries of recent Gemini/Antigravity transcripts, cached in `data/gemini_actions_cache.json`."""
    cache_path = data_dir / "gemini_actions_cache.json"
    cache = load_cache(cache_path)
    dirty = False
    if cache.get("rules") != GEMINI_RULES_VERSION:
        cache = {"files": {}, "rules": GEMINI_RULES_VERSION}
        dirty = True
    before_len = len(cache["files"])
    live: set[str] = set()
    files = []
    paths = transcripts if transcripts is not None else _gemini_transcripts(gemini_dir, t3_dir)
    for path in paths:
        try:
            if path.stat().st_mtime < now - KEEP_DAYS * 86400:
                continue
            data, sig = get_cached_entry(cache, path)
            if sig is None:
                continue
            if data is None:
                data = summarize_gemini_file(path)
                put_cached_entry(cache, sig, data)
                dirty = True
        except OSError:
            continue
        live.add(sig[0])
        files.append(data)
    prune_cache(cache, live)
    if dirty or len(cache["files"]) != before_len or not cache_path.exists():
        save_cache(cache_path, cache)
    return combine(files, now, lookback_days)


def load_actions(
    claude_dir: Path,
    data_dir: Path,
    now: float,
    lookback_days: int = 30,
    *,
    claude_files: list[tuple[Path, float]] | None = None,
) -> dict[str, Any]:
    """Summaries of every recent Claude log. Unchanged files come from `data/actions_cache.json`."""
    cache_path = data_dir / "actions_cache.json"
    cache = load_cache(cache_path)
    dirty = False
    if cache.get("rules") != RULES_VERSION:
        cache = {"files": {}, "rules": RULES_VERSION}
        dirty = True
    before_len = len(cache["files"])
    live: set[str] = set()
    files = []
    if claude_files is None:
        from .parsers import list_claude_files
        claude_files = list_claude_files(claude_dir)
    cutoff = now - KEEP_DAYS * 86400
    for path, mtime in claude_files:
        try:
            if mtime < cutoff:
                continue
            data, sig = get_cached_entry(cache, path)
            if sig is None:
                continue
            if data is None:
                data = summarize_file(path, "subagents" in path.relative_to(claude_dir).parts)
                put_cached_entry(cache, sig, data)
                dirty = True
        except OSError:
            continue
        live.add(sig[0])
        files.append(data)
    prune_cache(cache, live)
    if dirty or len(cache["files"]) != before_len or not cache_path.exists():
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
    active_chats = 0
    for data in files:
        had_steps = False
        for day, d in data["days"].items():
            if day < since:
                continue
            if d["steps"] > 0:
                had_steps = True
            cost.update(d["cost"])
            count.update(d["count"])
            tokens.update(d["tokens"])
            starts += d["starts"]
            for key in ("total", "steps", "lookups", "lookup_cost", "lost", "lost_cost"):
                sums[key] += d[key]
            for band, (n, c) in d["sizes"].items():
                sizes[band][0] += n
                sizes[band][1] += c
        if had_steps:
            active_chats += 1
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
        "chats": active_chats,
        "rows": rows,
        "start_tokens": int(statistics.median(starts)) if starts else 0,
        "lookups": int(sums["lookups"]),
        "lookup_share_pct": share(sums["lookup_cost"]),
        "cache_lost": int(sums["lost"]),
        "cache_lost_share_pct": share(sums["lost_cost"]),
        "step_cost_by_size": {k: round(v / step_cost[0], 1) for k, v in sorted(step_cost.items())} if step_cost.get(0) else {},
        "openings": openings,
    }


def advice(a: dict[str, Any], provider: str = "Claude") -> list[str]:
    """What to do differently, largest measured share first. Shares overlap, so never add them up."""
    if not a.get("available") or a["steps"] < MIN_STEPS or a.get("chats", MIN_CHATS) < MIN_CHATS:
        return []
    by = {r["action"]: r["share_pct"] for r in a["rows"]}
    found: list[tuple[float, str]] = []
    if by.get(START, 0) >= 5 and a["start_tokens"] >= BIG_START:
        found.append((by[START], (
            f"Trim what every chat starts with: about {a['start_tokens'] / 1000:.0f}k tokens before any work, "
            f"{by[START]:.0f}% of {provider} use with re-reading. Turn off skills, plugins and connectors you do not use."
        )))
    if by.get(THINKING, 0) >= 10:
        found.append((by[THINKING], (
            f"Match the effort level to the job: thinking is about {by[THINKING]:.0f}% of {provider} use. "
            "Keep high effort for hard problems."
        )))
    if by.get(READING, 0) >= 5:
        found.append((by[READING], (
            f"Name the files and lines to look at: reading and searching is about {by[READING]:.0f}% of {provider} use. "
            "Keep short project notes so it is not searched again."
        )))
    if a["lookup_share_pct"] >= 3:
        found.append((a["lookup_share_pct"], (
            f"Ask for lookups to be combined into one step: {a['lookups']:,} came straight after another lookup, "
            f"and re-reading the chat for them was {a['lookup_share_pct']:.0f}% of {provider} use (the most you could save)."
        )))
    big = {k: v for k, v in a["step_cost_by_size"].items() if k >= 2}
    if big:
        size, times = max(big.items())
        found.append((4.0, (
            f"Finish or hand over before a chat grows long: a step in a chat over {size}00k tokens cost "
            f"{times:.1f} times one under 100k."
        )))
    if a["cache_lost_share_pct"] >= 1:
        if provider == "Claude":
            msg = (
                f"Avoid changing model, effort or tools halfway through a chat, which can make it load anew: "
                f"{a['cache_lost']} steps did so without a long pause, about {a['cache_lost_share_pct']:.0f}% of Claude use."
            )
        else:
            msg = (
                f"Some chats reloaded without a long pause: {a['cache_lost']} steps did so within an hour, "
                f"about {a['cache_lost_share_pct']:.0f}% of {provider} use. "
                "Avoid changing model, effort or tools mid-chat; short pauses can also miss the cache."
            )
        found.append((a["cache_lost_share_pct"], msg))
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


def action_lines(a: dict[str, Any], limit: int = 6, provider: str = "Claude") -> list[str]:
    if not a.get("available"):
        return []
    if provider != "Claude" and a.get("chats", 0) < MIN_CHATS:
        return [f"{provider}: too few chats ({a.get('chats', 0)} in {a['days']} days; need at least {MIN_CHATS}) to break down actions."]
    if provider == "Claude":
        header = f"What used the most of Claude in {a['days']} days, with the re-reading it caused (estimate):"
    else:
        header = f"What used the most of {provider} (Antigravity logs) in {a['days']} days, with the re-reading it caused (estimate, {a['chats']} chats):"
    out = [header]
    for r in a["rows"][:limit]:
        each = f", {r['times']:,} times, about {r['tokens_each']:,} tokens each" if r["tokens_each"] else ""
        out.append(f"  {r['share_pct']:.0f}%  {r['action']}{each}")
    return out
