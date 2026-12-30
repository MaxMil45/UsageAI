# UsageNotes

See where your Claude, ChatGPT and Gemini coding allowance goes, and what still fits before the limit.
It reads the logs your AI coding tools already keep on your computer and writes one private report.

[![The top of a sample report: how much of each allowance is used, how many usual jobs still fit, and a forecast for the next job](site/report.png)](site/report.png)

*This is a real report made from invented projects. [Open the whole report](https://usagenotes.vercel.app/report.html). The repository is called UsageAI; the tool inside it is UsageNotes.*

## Try it

You need Python 3.10 or newer. There is nothing else to install.

```bash
git clone https://github.com/MaxMil45/UsageAI
cd UsageAI
python -m usagenotes sample --open
```

That opens a sample report made from invented chats, without reading your own logs. For your own report:

```bash
python -m usagenotes --open
```

Claude Code and Codex logs work straight away. To turn token counts into percentages, the tool needs a real reading. Codex already logs its limits and T3 Code users get readings automatically. For Claude Code (v2.1.80 or newer), set up the status line command once:

```bash
python -m usagenotes statusline --setup
```

That only prints a snippet to paste into `~/.claude/settings.json`; it never edits your settings. It records only session and weekly percentages, reset times and the time of the reading. If you already have a status line, it explains how to keep both.

As a fallback (for Gemini without T3 Code, older Claude Code, or a manual check), type in what the usage page shows:

```bash
python -m usagenotes reading claude --session-left 40 --session-resets-in 3h
```

`codex` and `gemini` work the same way.

## What it answers

| Question | Command |
| --- | --- |
| Where did my allowance go: which projects, chats, models and kinds of work? | `python -m usagenotes --open` |
| How many usual jobs still fit, and what would use less? | `python -m usagenotes plan` |
| What will the next job probably cost? | `python -m usagenotes forecast` |
| What should I stop saying in requests, and what should I say instead? | `python -m usagenotes coach --open` (web page) |
| Is this message clear enough to send to an AI agent? | `python -m usagenotes check "Fix the empty input bug in src/app.py"` |
| Which files were read again and again? | `python -m usagenotes repeats` |
| Was a finished job worth it? | `python -m usagenotes mark <job_id> useful` |

There is also a [fair test of models against each other](docs/details.md#fair-model-test-notes-and-limits), which uses real allowance and does nothing until you add `--run`. [Every command and every part of the report](docs/details.md) is described in the details page.

## Privacy

- Your logs are only read, never changed. Sign-in files, tokens and `.env` files are never opened.
- Reports and notes stay in the `data/` folder, which Git ignores.
- Whole prompts are never saved. Emails, links, paths and secrets are removed before words are counted. One exception you choose: the coach page (`coach --open`) quotes up to 100 characters of some of your requests, so a short request appears in full. Add `--no-examples` to leave quotes out.
- The report uses the network for one thing: reading your own pull requests through the GitHub command-line tool, if you have it. `--no-gh` turns that off.

[Exactly which files it reads](docs/details.md#what-it-reads)

## Limits

- Percentages between readings are estimates, and without any reading they can be far off. Use on claude.ai or in the desktop chat app is not in the logs, so it is not counted.
- The breakdown by action (reading, writing, thinking) covers Claude, and Gemini where its logs are found. There is none for ChatGPT/Codex.
- Models get different jobs, so the tables do not show which model is best.
- Tried on Windows 11 with Python 3.13. Mac and Linux should work but have not been tried.

[How each estimate is made](docs/details.md#what-is-an-estimate)

### Check how reading age affects estimates

Run `python -m usagenotes.accuracy` for a local audit. The recorded section groups
estimates by provider and the age of the reading when the estimate appeared.
It compares each display with the next eligible check, so intervening activity
can also affect the error. Groups below ten pairs show counts only. Several
pairs can come from one session and are not independent trials.

## Tests

The tests use invented data only:

```bash
python -m unittest discover -s tests
```

## Background

- [Existing tools and what drives token use](docs/research.md)
- [What others have found about token use](docs/what-others-found.md)

[Project roadmap](ROADMAP.md)
