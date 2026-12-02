---
name: chaos-run
description: Run one chaos experiment from chaos.toml on Kubernetes — show the blast radius, get explicit approval, inject the fault with an automatic rollback timer, observe steady state, and summarize. Use when the user asks to run, start or execute a chaos experiment.
argument-hint: "<experiment-id>"
---

# Run a chaos experiment

Engine: `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/chaos.py"` (below: `chaos.py`), run from the
directory that holds `chaos.toml` (or pass `--config <path>`).

The engine enforces the safety rules in `chaos.toml` (forbidden namespaces, duration cap,
one active run at a time). Never edit `chaos.toml` to get around a `REFUSED` message — explain
it to the user instead.

## Steps

Run one simple command per call (no loops or `;`/`&&` chains) so the user's allow-list rules apply.

1. `chaos.py check` — stop on any error.
2. `chaos.py status` — if a run is still `injected`, ask whether to roll it back
   (`chaos.py rollback <run-id>`) before anything else.
3. `chaos.py show <experiment-id>` and present to the user, in plain words:
   - cluster context and namespace
   - exactly which pods / workload will be affected (for `network-partition`, also the two
     short-lived probe pods it creates to verify the policy is enforced)
   - duration and that rollback is automatic (a detached timer — it fires even if this
     session dies), plus the hypothesis
4. **Ask for explicit approval.** Do not continue on silence or on an earlier approval for a
   different experiment.
5. Start it in the background (it blocks for duration + ~2 min):
   `chaos.py run <experiment-id> --yes`
   Each output line is one steady-state sample: `baseline` → `chaos` → `after`, with `OK`/`BAD`.
   `ERR` means no HTTP response even through a fresh tunnel.
6. While it runs, do not run other cluster-changing commands. If the user says stop:
   `chaos.py rollback <run-id>`.
7. When it finishes, read `.chaos/runs/<run-id>/observe.log` and `state.json` and summarize:
   - timeline (inject, first BAD sample, recovery, rollback)
   - hypothesis **held / did not hold / partially**, with the sample lines that show it
   - surprises (restarts, unexpected BAD checks, abort)
   - `network-partition`: `state.json` → `probe.verdict`. `enforced` = the cut was real.
     `inconclusive` = say plainly the result is unverified and why (`before_detail`).
     If the run failed with `not-enforced`, the CNI ignores NetworkPolicy: nothing was
     tested — suggest a CNI that enforces it instead of drawing conclusions.
8. Offer next steps: `/k8s-chaos:chaos-diagnose <run-id>` to have the read-only agent explain
   why, then `/k8s-chaos:chaos-report <run-id>`.

## If something goes wrong
- `chaos.py status` lists every run and its state.
- `chaos.py rollback <run-id>` is idempotent and safe to repeat.
- Resources created by the engine carry the label `k8s-chaos/run-id`:
  `kubectl -n <ns> get networkpolicy,pods -l k8s-chaos/run-id`.
