---
name: chaos-report
description: Write the result report of a Kubernetes chaos run — hypothesis vs. observation, timeline, diagnosis findings, fixes, and a before/after comparison when the same experiment was run twice. Use when the user wants to summarize, document or compare chaos experiments.
argument-hint: "<run-id> [<earlier-run-id>]"
---

# Chaos run report

Inputs, all under `.chaos/runs/<run-id>/`:
- `state.json` — experiment, hypothesis, inject/rollback times, rollback reason
- `observe.log` — steady-state samples (`baseline` / `chaos` / `after`)
- `diagnosis/report.md`, `diagnosis-blind/report.md` — if `/k8s-chaos:chaos-diagnose` ran

If a second run id is given (the same experiment before a fix), compare the two.

## Write `.chaos/runs/<run-id>/report.md`

1. **Experiment** — type, target, duration, environment (context/namespace), date.
2. **Hypothesis → verdict** — held / did not hold / partially, in one sentence.
3. **Timeline (UTC)** — inject, first BAD sample, recovery, rollback (+ reason), end.
   Rollback reasons: `duration` = normal end; `timer` = the observer died and the detached
   backstop undid the fault (say so — the `after` samples are then missing); `abort:<ns>` =
   a protected namespace degraded; `interrupted` / `observer-exit` / `manual` = stopped early.
4. **Steady state** — per check: share of OK samples during `chaos`, longest BAD streak,
   restarts before → after. Compute these from `observe.log`; do not estimate.
5. **Why** — the diagnosis findings that are backed by evidence; mark inferences.
6. **Detection** — did any alert fire? If not, which alert would have caught it and how fast.
7. **Actions** — fixes with an owner-ready description; mark which were already done.
8. **Before / after** (two runs only) — one table, same rows for both runs.
9. **Next experiment** — the hypothesis this result raises.

Keep it factual and short; numbers come from the files. Show the report to the user and ask
whether they want it somewhere else (an issue, a doc, the repo's `docs/`).
