# Usage Monitor Research

Short review of existing tools, what they leave out, and what drives token use.
No personal names, project names, or local file contents were sent in any search.

## Existing Tools

### ccusage (`ryoppippi/ccusage`)
- **Confirmed:** Reads local JSONL logs from Claude Code and several other coding CLIs (including Codex and Gemini CLI) without uploading data. Reports daily, weekly, monthly, session, and Claude 5-hour billing-block views (`blocks`, `--active`, `--live`), tracks cache creation and cache read tokens separately, supports `--instances` for grouping by project directory, `--json` for scripting, and `--offline` (`-O`) to use cached pricing with no network access or telemetry. Cost numbers are estimated API-equivalent dollars, not subscription bills.
  Sources: [ccusage.com](https://ccusage.com), [github.com/ryoppippi/ccusage](https://github.com/ryoppippi/ccusage)
- **What it leaves out:** Does not track ChatGPT's real `used_percent` / `resets_at` subscription window from Codex logs, does not read T3 Code's Antigravity cache, does not compare usage against merged PRs or user usefulness marks, does not analyze request wording, and does not keep editable plain-English job notes.

### claude-monitor / ccmonitor (`Claude Code Usage Monitor`)
- **Confirmed:** Python/Rich CLI monitor focused on Claude Code. Tracks official limits when wired to `--statusline`, falls back to local estimation otherwise, forecasts time to limit with warning states, and keeps a local history beyond Claude Code's 30-day transcript pruning.
  Source: [github.com/Maciek-roboblog/Claude-Code-Usage-Monitor](https://github.com/Maciek-roboblog/Claude-Code-Usage-Monitor)
- **What it leaves out:** Focused on Claude Code rather than combining Claude, ChatGPT/Codex, and Gemini/Antigravity in one view; no PR outcome pairing, keyword correlation, or job notes.

### Tokscale
- **Confirmed:** Rust-based multi-agent TUI covering Claude Code, Codex CLI, Cursor, Gemini CLI, and others. Separates input, output, cache read/write, and reasoning tokens, with LiteLLM pricing cached locally and contribution-style views.
  Source: [github.com/junhoyeo/tokscale](https://github.com/junhoyeo/tokscale)
- **What it leaves out:** Strong for raw token/cost breakdowns, but not built for real-time 5-hour allowance pacing across mixed plans, PR outcome comparison, keyword comparison, or plain-English job notes.

### T3 Code Usage Page
- **Confirmed:** Built-in cross-provider page (`mod+u`) reading local logs for Claude Code, Codex, Antigravity, and other configured providers. Shows API-equivalent cost, token breakdowns, cache savings, model views, and retains history locally (92 days by default via `usageHistoryRetentionDays`) in `<t3-home>/userdata/`.
  Source: [T3 Code docs / repo](https://github.com/pingdotgg/t3code)
- **Inferred:** When T3 Code is installed, its `usage-summary-cache-v1.json` and `usage-antigravity-cache-v1.json` files are the cleanest local source for Gemini/Antigravity token counts.
- **What it leaves out:** Does not turn Claude's past limit hits into an estimated 5-hour percentage, does not expose a Gemini percentage (it is not saved in the files read here, though T3 Code's usage page shows it), does not classify turns into building/reading/testing/re-reading history, and does not pair usage with merged PRs, usefulness marks, request words, or editable job notes.

## Can We Use an Existing Tool Offline?
- **Confirmed:** `ccusage blocks --offline --json` can safely read Claude/Codex JSONL logs and calculate API-equivalent pricing offline if Node/Bun and a cached package are already present.
- **Decision for this project:** Do not install or download any new npm/pip package. Python's standard library already reads all three local sources directly, matches `usage.py`'s tested allowance logic, streams large local Claude logs with low memory, and builds the missing parts (pacing, kind-of-work split, PR pairing, word comparison, editable notes, and a single offline HTML report). `ccusage` can still be revisited later if exact API-equivalent dollar pricing tables are ever wanted.

## What Drives Token Use

### Confirmed from official docs and pricing guides
- **Conversation re-sending:** Each turn re-sends prior system instructions, project instructions (`CLAUDE.md`), tool schemas, file reads, and conversation history. Longer threads multiply cost per turn.
  Sources: [Anthropic docs](https://docs.anthropic.com), [condense.chat](https://condense.chat)
- **Prompt caching multipliers:**
  - 5-minute cache write: **1.25x** base input price.
  - 1-hour cache write: **2.0x** base input price.
  - Cache read (hit): typically **0.1x** base input price (some newer tiers report **0.05x** or **0.025x**).
  - Uncached input: **1.0x**. Output: unchanged.
  - Break-even: 5-minute cache pays off on the second read; 1-hour cache pays off on the third read.
  Source: [claude.com pricing docs](https://claude.com)
- **Cache invalidation and expiry:** Prefix changes (editing root instructions, changing tool definitions, or switching models mid-thread) invalidate the cached prefix and trigger expensive re-writes. Stepping away past the cache TTL turns a warm read into a cold rewrite.
- **Subagents and compaction:** Subagents keep noisy exploration/search logs out of the main thread's context window. `/compact` and `/clear` shrink or reset carried history between tasks; bloated `CLAUDE.md` files and excess MCP servers raise the baseline cost of every single turn.
  Source: [Claude Code docs](https://claude.com)
- **Codex CLI rate limits:** ChatGPT Plus and Business plans enforce a 5-hour window plus a weekly window, exposed as percentages (`used_percent`) and `resets_at` timestamps; total token weight (context, tool output, reasoning) drives consumption, not message count alone.
  Source: [OpenAI Codex docs](https://openai.com)
- **Rate limits vs API cost:** Heavy cache reads are cheap in API dollars, yet still count toward throughput/window limits.
  Source: [claude.com rate limits docs](https://claude.com)

### Inferred (not directly measured in public sources)
- Exact internal weights Anthropic uses to turn input, cache write, cache read, and output tokens into a 5-hour subscription percentage are **not** public; using list-price ratios (as `usage.py` does) against past `rejected` limit hits is an informed approximation.
- Long coordinator-style threads accumulate large repeated history reads; splitting finished work into fresh threads or compacting regularly is likely to save more than tweaking wording in short prompts.
