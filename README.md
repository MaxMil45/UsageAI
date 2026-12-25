# UsageNotes

A small, private command-line tool that reads your local AI coding logs and writes one offline HTML report plus editable plain-English job notes. Built with Python's standard library only.

## What it does
- **Now:** Shows ChatGPT/Codex 5-hour and weekly percentages, reset times, and run-out pace; a Claude 5-hour estimate; and Gemini/Antigravity token totals (no percentage is saved locally). Warns at 60% and 80%.
- **Where it went:** Splits usage by project, thread, model, and kind of work (`building`, `reading`, `testing`, `chat history read again`, `other`). Project names come from the folders your tool calls actually used, your own PR links, T3 Code metadata, or `cwd` — never from temporary scratch folder ids.
- **By model and effort:** Records one line per job in `data/jobs.jsonl` (provider, exact model id, effort, project, times, active duration, split token counts, turns, follow-ups, outcome) and shows medians by model and effort. New model names work without changing code. Models got different jobs, so the table is not a fair test.
- **Re-reading and shortening:** Shows, for each provider where logs allow it, share of estimated cost by token type (new input, cache read, 5-minute and 1-hour cache write when logged, output) with the exact ratios used; re-reading by chat size at each step (under 100k, 100k to 200k, 200k to 400k, over 400k); median starting text size and its share of re-reading; top 10 chats by re-reading; and a "what if" range for shortening chats at 150k, 200k, and 300k including the cost of making and re-reading summaries.
- **Fair model test (`compare`):** Runs a fixed set of 6 small coding tasks (invented code, hidden checks kept outside the temp folder) through installed CLI tools. `--dry-run` is the default; real runs need `--run`, mix model order, default to 3 repeats, stop at 60% allowance, record refusal/timeout/crash separately, and keep different task-set and CLI versions separate.
- **What came out:** Lists merged PR counts per project beside usage using read-only `gh` queries on your own repositories. Ties a PR to an individual job only when linked directly to that job or thread (not merely merged in the same project). A merged PR is not the same as value; mark jobs `useful` or `not-useful` from the command line.
- **Words in requests:** Compares request words against similar jobs (same project, model, and thread length), dropping project names (read at runtime from your data), file names, numbers, and boilerplate words. Hides words in fewer than 8 jobs and hides weak results. Correlations never prove a cause.
- **Notes:** Writes dated plain-English entries for finished jobs in `data/notes.md`. Lessons appear only when backed by specific numbers. Entries you edit are never overwritten.

## What it reads
All reads are strictly read-only:
- Claude Code logs under `~/.claude/projects` (including `subagents/` subfolders, deduplicated by message id)
- ChatGPT/Codex logs under `~/.codex/sessions` and `~/.codex/archived_sessions`
- T3 Code usage caches under `~/.t3/userdata` (`usage-summary-cache-v1.json`, `usage-antigravity-cache-v1.json`)
- T3 Code's `statev2.sqlite` database (opened in read-only SQLite URI mode for thread titles, project names, effort options, run durations, parent/child counts, and linked PRs — never copies, writes, or double-counts tokens)

It never opens sign-in files, tokens, `.env`, credential stores, or `server-owner.sqlite`.

## Privacy and network use
- Everything stays on your computer in `data/` (gitignored): cache, notes, job records, marks, and `report.html`.
- Whole prompts are never stored; secrets, emails, URLs, file paths, UUIDs, and long numbers are stripped before counting words.
- Nothing is sent anywhere except optional **read-only** GitHub queries through your local `gh` CLI (`--no-gh` turns that off and keeps your last saved GitHub result with its date).

## What is an estimate
- **Claude 5-hour percentage:** A guess based on token weights compared against your own earlier 5-hour limit hits found in your local logs (no limits are hardcoded in this tool). It leaves out claude.ai web and desktop chats.
- **Gemini/Antigravity:** No percentage allowance exists locally; only token counts (and T3 Code's API-equivalent cost estimate, when cached) are shown.
- **Active time:** Uses T3 Code's completed run durations when available; otherwise sums gaps of 5 minutes or less between steps (longer pauses count as waiting for you).

## How to run
Requires Python 3.10+ (standard library only; no `pip install` needed).

```powershell
# Run, print a short summary, update notes, and write data/report.html
python -m usagenotes

# Also open the report in your browser
python -m usagenotes --open

# Skip GitHub queries (keeps your last saved PR result and its date)
python -m usagenotes --no-gh

# Mark a job as useful or not useful
python -m usagenotes mark <job_id> useful
python -m usagenotes mark <job_id> not-useful --note "short reason"

# Plan a fair model comparison (dry-run is the default; starts nothing)
python -m usagenotes compare --models brand-new-model,other-model

# Run the comparison (repeats=3, mixed order, stops at 60% allowance by default)
python -m usagenotes compare --models claude:my-model:high,codex:other-model:medium --run
```

On Windows, you can also double-click `usagenotes.cmd`.

## Fair model test notes and limits
- **New models:** Pass any model name with `--models`. Use `provider:model[:effort]` to override provider guessing.
- **Claude Code:** Runs with `--restricted --strict-mcp-config --permission-mode acceptEdits --permission-prompts none --no-session-persistence --disable-slash-commands`. By default, shell/code-running tools and web fetch are removed and file tools stay inside the temp folder. Passing `--allow-shell` enables shell tools, which Claude Code does not OS-sandbox to the temp folder.
- **Codex:** Runs with `codex exec --json --ephemeral --ignore-user-config --ignore-rules --skip-git-repo-check --no-read-memories --no-subagents --web-search disabled -s workspace-write -C <temp_dir>`. Writes stay in the temp folder, but reads outside it are not guaranteed to be blocked on Windows.
- **Gemini:** Supported when a Gemini CLI binary is installed (pass `--gemini-cmd <path>` if needed).
- **What it does not measure:** Large real repos, multi-turn human feedback, code taste, web/docs research, IDE/MCP workflows, or exact subscription billing. Never judge a model from one run.

## Run the tests
Tests use invented data only:

```powershell
python -m unittest discover -s tests -v
```

## Systems tried on
- Windows 11 with Python 3.13.5 and optional GitHub CLI (`gh`).
- Uses `Path.home()` and standard library paths so it is not tied to one user account, though `usagenotes.cmd` is Windows-only.

See `docs/research.md` for background notes on existing tools and token cost drivers.
