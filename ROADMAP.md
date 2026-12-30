# UsageAI roadmap

## Readiness review · 30 December 2026

**8/10** across core usefulness (3/3), reliability evidence (2.5/3), ease of use (1.5/2) and release readiness (1/2).

UsageNotes already replays past forecasts. A single accuracy figure can hide how much estimates drift when readings get old.

- [ ] Extend `usagenotes/accuracy.py` to group past forecasts by provider and age of the last reading. Show sample size and median absolute error in percentage points for each group.
- [ ] Use synthetic logs with a reset, stale readings and missing chat activity. Verify that future readings never enter a prediction and show insufficient evidence for sparse groups. Surface the relevant error range beside the forecast.

## What would earn 10/10

A user can judge how much confidence to place in the next usage estimate.

- [ ] **Core usefulness (3 points)** — Use the age of the source reading when the estimate was displayed. Keep recorded predictions separate from retrospective replay and label provider, session window and units.
- [ ] **Reliability evidence (3 points)** — Group displayed estimates by age below 15 minutes, 15 to under 60 minutes and at least an hour. Compare with repeating the last reading. Show sample size and withhold conclusions below ten pairs.
- [ ] **Ease of use (2 points)** — Explain stale readings beside the estimate and show how to refresh them. Distinguish missing activity from zero usage. Verify reports from invented logs never contain raw prompts or credential examples.
- [ ] **Release readiness (2 points)** — Run sample reports on clean Windows, macOS and Linux profiles with no real provider directories. Document tested Python versions, missing-provider behaviour and an upgrade check using old reading formats.

Local progress (30 December 2026) - The offline accuracy command now groups recorded estimates by provider and reading age. All 212 tests passed, including synthetic boundary and future-reading checks. The report also shows comparable historical errors for the current reading age and suggests refreshing older readings. Cross-platform validation remains open.

Reassess from 8/10 against the four categories above. Keep credit for existing evidence. For each completed check, record the build, environment, expected and observed result, and a link to the test or anonymised notes. Reserve full marks for demonstrated results with no unresolved critical failures in the supported workflow.

## Critical review · 30 December 2026

`usagenotes sample --open` already exists, and run-out time is already computed (`analyze.py:317`); measured reading-age buckets (`<15m`, `15–60m`, `>=60m`) already hide results below 10 checks.

- **ADD (`partial`):** Surface run-out time and reading age directly in the existing status line (keeping the tool zero-extra-install rather than adding a tray app).
- **CUT:** Suppress noisy percentages in the overall accuracy line below `n=10`, and don't build fancier forecasting models until they beat the repeat-last-reading baseline on live recorded predictions.
- **Real-world run:** Run synthetic sample reports on clean Windows, macOS, and Linux profiles, then compare predictions against future session outcomes.
