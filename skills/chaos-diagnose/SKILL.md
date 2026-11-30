---
name: chaos-diagnose
description: Have a read-only agent investigate a Kubernetes incident or a chaos run — it uses a short-lived read-only ServiceAccount token, kubectl get/describe/logs, Prometheus queries and optionally the source code, and writes a root-cause report. Use after a chaos run, during a real incident in the configured namespace, or to test the agent blind.
argument-hint: "[run-id] [--blind] [--symptom \"...\"]"
---

# Diagnose with a read-only agent

Engine: `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/chaos.py"` (below: `chaos.py`).

The engine starts a separate headless Claude (`claude -p`) that can only run read-only
`kubectl` with a token of the ServiceAccount in `[diagnosis].service_account`. The token lives
only in that process's environment for the configured TTL and is never written to disk.
Secrets, exec and writes are denied by RBAC; files like `.env`, `*secret*`, keys are denied
even inside `source_dirs`.

## Prerequisites
- The ServiceAccount exists. If `chaos.py diagnose` fails with a token error, show the user
  `chaos.py rbac` and ask before applying it (`chaos.py rbac | kubectl apply -f -`).
- `[observability].prometheus` is set in `chaos.toml`.
- Optional: `[diagnosis].source_dirs` — the agent's most common mistake without source access
  is guessing *how* the app reacts to a failure. Suggest adding the app's source directory.

## Modes
| command | the agent is told | use for |
|---|---|---|
| `chaos.py diagnose <run-id>` | what was injected, the hypothesis, the observer log | explain impact and why the system behaved that way |
| `chaos.py diagnose <run-id> --blind` | only "users reported problems" + the time window | evaluate the agent / game-day practice |
| `chaos.py diagnose --symptom "..."` | the symptom text | a real incident (no run) |

## Steps
1. Pick the mode from `$ARGUMENTS` (default: the latest run from `chaos.py status`, non-blind).
2. Run it in the background; it takes 1–5 minutes. It prints the report path, turns, duration,
   cost and any permission denials.
3. Read the report and present it. Then add your own check:
   - compare the agent's claims with `observe.log` and `state.json`
   - in blind mode, score it: root cause found? recovery mechanism right? any wrong claims?
   - flag claims marked as guesses that matter for the decision
4. Never run the agent's recommended actions yourself without the user's explicit approval —
   they are proposals.
