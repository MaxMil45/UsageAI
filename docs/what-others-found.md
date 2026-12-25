# Token use in AI coding agents: what has been measured

Checked 25 December 2026. **[m]** measured, with a method; **[maker]** a company's own statement; **[o]** opinion, including unconfirmed user reports. Many measurements are single preprints. Numbers in brackets are sources.

## 1. What lowers token use

| Change | Effect and conditions | Cost or limit |
|---|---|---|
| Hide old tool output | About half the cost, five model setups on SWE-bench Verified [m 1] | No clear loss in solve rate |
| Clear between unrelated tasks | Each request re-reads the chat [maker 2] | No controlled measurement found |
| No subagents | Turning them on in Codex cost 3.0x; success went 63.3% to 60.0% [m 3] | No gain detected; they do keep noise out of the main chat [maker 2] |
| No agent teams | Teams use about 7x in plan mode [maker 2] | Multi-agent work helped research; less suited to coding [maker 4] |
| Load tools on demand | 85% less context with a large tool set, accuracy up [maker 5] | Claude Code already does this for MCP tools [maker 2] |
| Trim AGENTS.md / CLAUDE.md | Context files raised cost 20% or more, with no significant success gain [m 6] | May drop useful rules |
| Terse-reply skill | 8.5% fewer output tokens, not the advertised 65% [m 7] | No quality change detected |
| Compress tool output | Often did not lower the bill; sometimes raised it [m 8] | Extra turns |
| Lower effort | $0.12 a run at low, $0.56 at max; one model, mostly easy tasks [m 9] | Hard tasks may fail more |
| Cheaper model for easy steps | Advised [maker 2]; no solid measurement of routing found | Unknown |

Reading less of files has no good direct test. On short tasks, system prompt and tool definitions were about 75% of cost and retrieved files under 1% [m 8]. On long tasks, accumulated context dominates [m 3].

## 2. Wording of requests

- A bare user story instead of a full specification raised spend 30% and turns 16%, with no clear change in success. One model, five tasks [m 9].
- Putting a failing test in the prompt was often cheapest at low effort [m 9].
- Vague requests cause broad scanning [maker 2]; unneeded requirements also cost [m 6]. Precision matters, not length.

## 3. Comparing models fairly

- Count cost per solved task, including failed runs [m 8].
- The dearest of four repeats typically used about twice the tokens of the cheapest [m 10].
- Compare task by task, and do not treat repeats as independent [maker 11; m 12].
- Compare model, tool and effort together; the tool alone can change token use severalfold [m 10].
- Machine resources moved one benchmark 6 points [maker 13]. Public tasks leak and can have faulty tests [maker 14].

**6 tasks x 3 repeats**, the set this tool had when this was written; it now has 20 tasks x 1 repeat (our own estimate; 18 runs a side):
- Pass rate: if one side passes 18/18, the other must pass 13 or fewer to reach p<0.05. Only gaps of roughly 30 points or more show.
- Tokens: paired by task, a difference must be about **1.4x to 1.9x** to be detected reliably. A 10% difference is invisible.

Change the test: use 20 or more tasks before adding repeats; drop tasks everything passes; mix run order to even out caching; start each run clean and record versions and effort; let hidden tests accept any correct answer and keep them unreadable; log each token type; say "no difference detected", not "equal". Command-line runs may drain Claude's 5-hour limit twice as fast as interactive ones [o 15].

## 4. Measuring what came out

- An early-2025 trial found experienced developers 19% slower with AI. A 2026 follow-up suggests a speed-up, but its authors call it unreliable, and self-reports poor [m 16].
- In projects adopting Cursor, the speed gain faded while warnings and complexity stayed up [m 17].
- Churn misleads: at Google most follow-up edits to agent code were further work, not bug fixes [m 18].
- For one person, count finished jobs kept, fixes within a few weeks, and allowance per kept job [o].

## 5. How limits count cached text

**Makers say**
- Claude: 5-hour and weekly limits; length, model and effort matter [maker 19]. Re-read history still draws usage, at the cached rate; after the cache expires it is all processed again [maker 2]. The main chat's cache lasts an hour on a subscription, subagents' five minutes [maker 20]. No formula is published.
- Codex: credit prices put cached input often at 5% to 10% of fresh [maker 21]. It does not say plan limits use these weights.
- Gemini (Antigravity): five-hour refresh with a weekly limit on AI Pro; quota follows work done [maker 22]. Nothing on cached text.

**Users report**
- Two fits of Claude's meter put a cache read near 1/40 of fresh input, and a cache write at about 1.25x to 1.3x [o 15, 23].
- Another analysis reportedly found that list prices fit as well (mentioned in 23, not checked) [o].
- The calculation has changed without notice [o 15].

## Five changes, best first

| Change | Expected gain | Cost | How sure |
|---|---|---|---|
| 1. New chat per unrelated task; tool flags large or cold chats | Large on long chats | Handoff notes | Direction high, size low |
| 2. No subagent fan-out by default; tool shows its share | Up to two thirds on runs that would cost 3x | Fuller main chat | Medium |
| 3. Lower effort for routine work; raise after failure | Possibly severalfold against max | Retries | Medium-low |
| 4. State goal and "done" check; keep loaded files and tools small | About 20-30% where it applies | A minute a request | Medium-low |
| 5. Tool reports allowance per kept job, as ranges, tuned to real meter readings | Prevents false savings | Moderate work | Medium |

**Largest doubt:** subscription weights are unpublished and change, and most savings above were measured in dollars or tokens, not allowance.

## Sources

1. The Complexity Trap, Oct 2025. https://arxiv.org/abs/2508.21433
2. Claude Code docs, costs (read 25 Dec 2026). https://code.claude.com/docs/en/costs
3. HarnessTax, Dec 2026. https://arxiv.org/abs/2612.05657
4. Anthropic, multi-agent research system, Jun 2025. https://www.anthropic.com/engineering/multi-agent-research-system
5. Anthropic, advanced tool use. https://www.anthropic.com/engineering/advanced-tool-use
6. Evaluating AGENTS.md, Feb 2026. https://arxiv.org/abs/2602.11988
7. JetBrains, terse-reply test, Jul 2026. https://blog.jetbrains.com/ai/2026/07/speak-to-ai-agents-like-cavemen-tosave-tokens/
8. Token Reduction Is Not Cost Reduction, Jul 2026. https://arxiv.org/abs/2607.12161
9. Task specifications and token spend, Aug 2026. https://arxiv.org/abs/2608.25399
10. How Do AI Agents Spend Your Money?, Apr 2026. https://arxiv.org/abs/2604.22750
11. Anthropic, statistics for model evals, Nov 2024. https://www.anthropic.com/research/statistical-approach-to-model-evals
12. Harness or Model?, Sep 2026. https://arxiv.org/abs/2609.11987
13. Anthropic, infrastructure noise, Feb 2026. https://www.anthropic.com/engineering/infrastructure-noise
14. OpenAI, on SWE-bench Verified, Feb 2026. https://openai.com/index/why-we-no-longer-evaluate-swe-bench-verified/
15. How Claude Code usage is counted, Sep 2026. https://zenn.dev/tksfjt1024/articles/25c0ab111c277c?locale=en
16. METR, uplift update, Feb 2026. https://metr.org/blog/2026-02-24-uplift-update/
17. Speed at the Cost of Quality, Jan 2026. https://arxiv.org/abs/2511.04427
18. Google, code churn and coding agents. https://research.google/pubs/code-churn-and-coding-agents-how-much-why-and-by-whom/
19. Claude Help, usage and length limits. https://support.claude.com/en/articles/11647753-how-do-usage-and-length-limits-work
20. Claude Code docs, prompt caching. https://code.claude.com/docs/en/prompt-caching
21. OpenAI, Codex pricing. https://developers.openai.com/codex/pricing
22. Google, Antigravity plans. https://antigravity.google/docs/plans
23. Claude usage limit fit, Nov 2026. https://www.ironin.it/blog/claude-usage-limit-token-costs.html
