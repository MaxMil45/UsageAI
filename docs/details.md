# UsageNotes in detail

The [README](../README.md) has the short version. This page holds everything else: each part of the report, each command, and how the estimates are made.

## Every part
- **Now:** One figure per allowance for Claude, ChatGPT/Codex and Gemini/Antigravity: a real reading of the running session plus the estimated use since, with reset time and run-out pace. Without a reading, an estimate marked rough. Warns at 60% and 80%.
- **What fits now (`plan`):** For each provider, how much of the session and week is left, how many usual jobs of each model fit before 90% of a session (or a provider's own saved limit; less what running jobs may still use) followed by the wider job-to-job range from merged/useful jobs (or marked as a calibration range only when older data lacks job shares), whether the week is the tighter limit, which allowance to use first because it resets soon with much unused, any saved provider note, and a fast-drop line when recent readings from the same session rose steeply. Models need 3 finished merged/useful jobs and use in the last 14 days.
- **Next-job forecast (`forecast`):** Optional `--project`, `--model`, `--provider`, `--effort` filters. Leads with estimated share of a session and total tokens (usual and likely range covering 8 in 10 past jobs) from all earlier finished non-Orchestration jobs for the same model (falling back to the provider when fewer than 5 exist), noting how that differs from `plan`'s merged/useful count. Checks whether the job fits before the provider's stop limit now. Lists usual tokens and session share per merged/useful job by provider + model + effort beside matched `reviews.jsonl` fault counts (without naming a best model, since jobs differ). Saves first-seen forecasts for running jobs to `data/forecasts.jsonl` (never rewritten) and reports the track record against the plain provider median, keeping replayed checks labelled "looked at afterwards". In our chronological backtest (split 50/50 earlier/later), splitting by project, effort, or title did not beat the simpler model rule on the later half (title keywords overfit the earlier half and were worse than the plain provider baseline later).
- **Lessons from your requests (`coach`):** Reads the messages you typed in Claude Code chats (not ones an agent, a finished helper or a pull request update sent) and looks for five gaps in each chat's first request: open-ended wording, no finish line, no file or project named, several jobs, long pasted text. For each it shows how many chats had it, how much a typical one used compared with chats without it (only with 5 chats on each side), what to say instead, and two of your own requests with paths and secrets removed. `--no-examples` hides the quotes. The terminal version saves nothing. `--open` writes `data/coach.html` and opens it: your share of clear requests by week, where the tokens went, your five most expensive chats, the habits, and a box that grades a request as you type using the same rules as `check`. `--html` writes it without opening; `--sample` makes one from invented chats, safe to show others. It compares different jobs, so it is not proof. Claude Code logs only.
- **Check a message (`check`):** Before sending a message to an AI agent, checks the opening (plainly calling a good short message specific, and showing your own Claude log comparison for open-ended ones; comparison, not proof), flags common token-wasting gaps (open-ended wording, missing file/folder/project on edit requests with a note for short follow-ups, missing or vague finish lines such as "nicer" or "faster", several separate jobs with a reminder that small related ones are fine together, or a long pasted block), shows one line per provider that has room with only its cheapest suitable model (`use first` when `plan` recommends it; cost only, not quality), and gives a short ready-to-fill draft only when something is missing. The message is never saved, logged, cached, or sent anywhere.
- **Which actions use the most:** Splits Claude use by action (reading files, writing code, thinking, starting text, Git, tests, images and so on), charging each one for the text it added and for every later step that read it again. Also compares chats by how the first request was written (short and specific, open-ended, or a full brief). Claude logs only.
- **Do this to use less:** Advice from those measurements, largest share first. Also flags chats over 200k tokens used in the last 3 hours, long chats taken up again after the cache ran out (how often, estimated extra cost), and the share of use in subagents (Claude logs only).
- **Cost per finished job:** For each job with a merged PR of its own or marked useful, the estimated share of a session as a range, with medians per project and model. Orchestration threads are shown apart; jobs without a result are listed as such.
- **Where it went:** Splits usage by project, thread, model, and kind of work (`building`, `reading`, `testing`, `chat history read again`, `other`). Project names come from a title that names the project (such as `MyApp: fix the menu`), the folders your tool calls actually used, your own PR links, T3 Code metadata, or `cwd` — never from temporary scratch folder ids.
- **By model and effort:** Records one line per job in `data/jobs.jsonl` (provider, exact model id, effort, project, times, active duration, split token counts, turns, follow-ups, outcome) and shows medians by model and effort. New model names work without changing code. Models got different jobs, so the table is not a fair test.
- **Re-reading and shortening:** Shows, for each provider where logs allow it, share of estimated cost by token type (new input, cache read, 5-minute and 1-hour cache write when logged, output) with the exact ratios used; re-reading by chat size at each step (under 100k, 100k to 200k, 200k to 400k, over 400k); median starting text size and its share of re-reading; top 10 chats by re-reading; and a "what if" range for shortening chats at 150k, 200k, and 300k including the cost of making and re-reading summaries.
- **Same file text read again (`repeats`):** Measures how often chats read the exact same file text again, separately for Claude (`Read` tool) and Gemini/Antigravity (`read_file` tool), matched by normalized full path and content hash (never file name alone). Splits reads chronologically into first time read, same text again in the same chat, same text again from an earlier chat, and same file with different text or lines; breaks results down by project and lists the files repeated most (with shortened relative labels, never storing file text or home-directory paths). Notes that a new chat still needs to read the file it is about to edit, so repeated reads are an upper bound rather than wasted tokens you can drive to zero.
- **Fair model test (`compare`):** Runs 20 small coding tasks (invented code, hidden checks kept outside the temp folder) through installed CLI tools. `--dry-run` is the default and prints the smallest difference the set can detect; real runs need `--run` and a positive `--max-runs <N>`, mix model order, default to 1 repeat, also stop at 60% allowance when a reading reaches it, and record refusal/timeout/crash separately. Models are compared task by task, failed runs count in cost per solved task, and task-set and CLI versions are never mixed.
- **What came out:** Lists merged PR counts per project beside usage using read-only `gh` queries on your own repositories. Ties a PR to an individual job only when linked directly to that job or thread (not merely merged in the same project). A merged PR is not the same as value; mark jobs `useful` or `not-useful` from the command line.
- **Reviews (`review`):** Records what was wrong with a finished change, who found it, and whether it was seen working. A kind of fault that comes up in two or more changes becomes a line to ask for in the next brief.
- **Words in requests:** Compares request words against similar jobs (same project, model, and thread length), dropping project names (read at runtime from your data), file names, numbers, and boilerplate words. Hides words in fewer than 8 jobs and hides weak results. Correlations never prove a cause.
- **Notes:** Writes dated plain-English entries for finished jobs in `data/notes.md`. Lessons appear only when backed by specific numbers. Entries you edit are never overwritten.
- **Active time:** Uses T3 Code's completed run durations when available; otherwise sums gaps of 5 minutes or less between steps (longer pauses count as waiting for you).

## What it reads
All reads are strictly read-only:
- Claude Code logs under `~/.claude/projects` (including `subagents/` subfolders, deduplicated by message id)
- ChatGPT/Codex logs under `~/.codex/sessions` and `~/.codex/archived_sessions`
- T3 Code usage caches under `~/.t3/userdata` (`usage-summary-cache-v1.json`, `usage-antigravity-cache-v1.json`)
- T3 Code's `statev2.sqlite` database (opened in read-only SQLite URI mode for thread titles, project names, effort options, run durations, parent/child counts, and linked PRs — never copies, writes, or double-counts tokens)

It never opens sign-in files, tokens, `.env`, credential stores, or `server-owner.sqlite`.

## What is an estimate
- **Claude 5-hour percentage:** Without a reading this is a rough range from token weights against your earlier limit hits, and it can be far off. It leaves out claude.ai web and desktop chats.
- **Cost per action:** The logs give tokens per step, not per action, so each step is split by the length of the text that arrived. The parts add up to the logged use, but a single share can be a few points off. Shares in the advice overlap; do not add them up.
- **Plan:** The week's size is worked out from two readings in the same week; without them, or when jobs vary a lot, the count is wide or left out.
- **Job costs:** Calibrated from your readings; with few readings the ranges are wide or uncertain, Gemini's most of all.
- **Gemini/Antigravity:** Its own logs hold no percentage. Without a reading or a logged limit hit, only token counts (and T3 Code's cached API-equivalent cost estimate) are shown.

## Real readings

With T3 Code installed, each run picks up the session and week percentages T3 Code last saved for Claude, ChatGPT/Codex and Gemini (`~/.t3/caches`). Codex also writes its limits directly into its own session logs, so UsageNotes reads those automatically. Only the percentages, reset times and check time are read, and nothing is asked over the network. The summary shows the age of the reading and how many percentage points are estimated. Distinct checks are kept locally, including checks in the same session. Only the latest automatic check (`t3` or `statusline`) per session feeds calibration.

For Claude Code (v2.1.80 or newer) without T3 Code, run `python -m usagenotes statusline --setup`. It prints a `statusLine` command snippet for `~/.claude/settings.json` with the full path for your computer (and never edits your settings). Claude Code pipes session JSON to that command on standard input (see [Claude Code status line documentation](https://code.claude.com/docs/en/statusline)). UsageNotes reads only `rate_limits.five_hour` and `rate_limits.seven_day` (`used_percentage`, 0–100, and `resets_at`, Unix epoch seconds) — both are absent before the first reply of a session and for plain API-key billing. Every other field (paths, session IDs, costs, model names) is ignored and never saved. It skips writing when nothing changed by at least 0.5 percentage points or a reset time shifted by less than 10 minutes, and never scans logs. Pass `--quiet` to record silently when chaining inside an existing status line script.

The report saves the displayed five-hour estimate locally. The next comparable reading is checked against it and against repeating the previous percentage. The accuracy line uses only figures recorded at the time. A missing prediction stays missing, even if logs arrive later.

For a separate, read-only check of older readings and local logs, run `python -m usagenotes.accuracy`. Add `--counts-only` to inspect coverage first. For a copy, use `--home` for the folder containing the provider directories, `--data-dir` for the readings folder and `--as-of` for the snapshot Unix time.

This replay uses adjacent checks with known resets less than ten minutes apart, before either reset. It skips falling usage, changes in the Claude holiday offer and estimates without calibration. It rebuilds earlier totals from dated events, excluding the target event. Missing or delayed logs and overwritten readings limit what can be reconstructed. Frequent checks in one window are related. A tie at zero can mean most readings barely changed. Weekly figures have no separate estimate in the summary.

Without T3 Code, or for a fresher figure, enter what a provider's usage display shows (every option is optional, but give at least one percentage; a limit hit is `--session-left 0`):

```bash
python -m usagenotes reading gemini --session-left 40 --session-resets-in 3h --week-left 50 --week-resets-in 2d
```

`claude` and `codex` work the same way. Add `--at HH:MM` for a reading taken earlier; relative reset times count from that moment. Readings are kept in `data/readings.jsonl`. The estimate adds only what was used since. For Claude and Gemini, readings calibrate tokens per percent (a session is assumed to last 5 hours), and the stated reset time sets the window. Limit refusals found in Claude or Antigravity logs, or met during a comparison, are recorded the same way.

### Provider notes and fast-drop line

To leave a reminder or set a lower stop limit for one provider in `plan` and `report.html`, use `note` with the same provider names as `reading` (`claude`, `codex`, `gemini`):

```powershell
python -m usagenotes note codex "Runs out fast, use Gemini first" --stop-at 60
python -m usagenotes note          # show saved notes (or add a provider name for one)
python -m usagenotes note codex --clear
```

Notes are stored in `data/provider_notes.json` (gitignored). `--stop-at` accepts 1 to 100; omitting it on an update keeps the saved limit, and omitting the note text keeps the saved note. Notes are flattened to one line (up to 200 characters) and escaped in the HTML report.

In `plan`, a fast-drop line reports only what was measured (never a prediction) when the newest real reading (`manual`, `t3`, `statusline`, or `meter`) is in the current active session, is at most 60 minutes old, and is at least 15 percentage points higher than an earlier real reading from the same session (reset times within 10 minutes, 1 to 60 minutes apart) at a rate of at least 1.0 percentage point per minute. For example: `Fast drop: Went from 43% to 69% in 14 minutes (18:23 to 18:37).` It does not warn on smaller or slower rises, across a session reset, on missing reset times, on old readings, or on a single reading alone.

## Every command

```powershell
# Print the Claude Code status line snippet without changing any settings file
python -m usagenotes statusline --setup

# Run, print a short summary, update notes, and write data/report.html
python -m usagenotes

# What fits in the allowance that is left, what uses the most, and what to ask for (about 2 seconds)
python -m usagenotes plan

# Forecast token use and session % for the next job, past efficiency, and track record
python -m usagenotes forecast
python -m usagenotes forecast --provider claude --model my-model

# Show how often chats read the same file text again (Claude and Gemini separately)
python -m usagenotes repeats
python -m usagenotes repeats --days 30

# What to stop saying and what to say instead, from your own past requests
python -m usagenotes coach

# Check a draft message before sending it (offline; message is never saved)
python -m usagenotes check "In src/app.py, fix the empty input bug. Done when unit tests pass."
python -m usagenotes check --file draft.txt
Get-Content draft.txt -Raw | python -m usagenotes check -

# Also open the report in your browser
python -m usagenotes --open

# Skip GitHub queries (keeps your last saved PR result and its date)
python -m usagenotes --no-gh

# Mark a job as useful or not useful
python -m usagenotes mark <job_id> useful
python -m usagenotes mark <job_id> not-useful --note "short reason"

# Record how good a change was; run it again to add a fault found later
python -m usagenotes review MyRepo#12 --model "Model A" --result merged --seen --fault "edge-case:review:empty list crashed"

# Show the lessons so far
python -m usagenotes review

# Plan a fair model comparison (dry-run is the default; starts nothing)
python -m usagenotes compare --models brand-new-model,other-model

# Run a 1-task pilot first to measure real expected token use
python -m usagenotes compare --models claude:my-model:high --pilot --run --max-runs 1

# Run the comparison (1 repeat, mixed order, hard cap required; also stops at 60% allowance by default)
python -m usagenotes compare --models claude:my-model:high,codex:other-model:medium --run --max-runs 4
```

On Windows, you can also double-click `usagenotes.cmd`.

## Fair model test notes and limits
- **New models:** Pass any model name with `--models`. Use `provider:model[:effort]` to override provider guessing.
- **Claude Code:** Runs with `--restricted --strict-mcp-config --permission-mode manual --permission-prompts none --no-session-persistence --disable-slash-commands --tools Read,Edit,Write,Glob,Grep,Bash --allowedTools Read Edit Write Glob Grep "Bash(python -m unittest)"`. File tools stay inside the temp folder. The only command allowed is exactly `python -m unittest` (plus the read-only ones such as `ls` that Claude Code always permits). The tests it runs are not OS-sandboxed. `--allow-shell` enables unfiltered Bash.
- **Codex:** Runs with `codex exec --json --ephemeral --ignore-user-config --ignore-rules --skip-git-repo-check --no-read-memories --no-subagents --web-search disabled -s workspace-write -C <temp_dir>`. Codex has broader shell access than Claude's default unittest-only rule. Writes stay in the temp folder, but reads outside it are not guaranteed to be blocked on Windows.
- **Gemini:** Supported when a Gemini CLI binary is installed (pass `--gemini-cmd <path>` if needed); not yet tried against a real one.
- **Stop limit:** Comparison runs are not saved to the local Claude, Codex, or Gemini logs that this tool reads, so the 60% check does not see their own use. Every `--run` therefore requires a positive `--max-runs <N>`; a reading that reaches `--max-allowance-pct` (60% by default) still stops early before the cap.
- **Model vs. tool:** Runs with different allowed tools are kept in separate rows. A comparison inside one CLI is fair for models; one across CLIs compares model plus tool.
- **What it does not measure:** Large real repos, multi-turn human feedback, code taste, web/docs research, IDE/MCP workflows, or exact subscription billing. Never judge a model from one run.
