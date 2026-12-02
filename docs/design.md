# Design

## Goal

Let anyone run a small, safe chaos engineering loop on their own Kubernetes cluster
from Claude Code:

```
plan ──► run (inject → observe → auto-rollback) ──► diagnose (read-only agent) ──► report
```

The plugin was extracted from a real loop on a homelab k3s cluster (see
`examples/case-study-redis-partition.md`): one experiment found that losing Redis
crash-looped the whole API, the fix was verified by re-running the same experiment.

## Principles

1. **Safety is enforced by code and RBAC, not by the prompt.**
   - `scripts/chaos.py` reads `chaos.toml` itself and refuses forbidden namespaces,
     unknown experiment types and durations over the cap — whatever Claude passes.
   - Diagnosis runs with a short-lived token of a read-only ServiceAccount
     (`rbac/reader.yaml`), so even a wrong command cannot change the cluster.
   - The token lives only in an environment variable, never on disk.
2. **Every injection has a rollback that runs without Claude.**
   A detached timer is armed *before* the cluster changes, and injection records
   what it will change in a run-state file before changing it; when the timer fires
   (or `chaos.py rollback` is called, or the observer aborts) the change is undone.
   Inject and rollback take the same file lock: a rollback that comes first makes
   inject refuse, one that comes during inject waits and then undoes it. A crashed
   Claude session cannot leave a fault behind.
   A live observer rolls back exactly at `duration_seconds` from its own thread (even
   mid-sample), so `rollback_reason = duration`; the detached timer fires 5 s later as
   the backstop (capped at `max_duration_seconds`), so `timer` means the observer died.
3. **Human approval before any fault.** `run` prints the blast radius and asks.
   `--yes` exists only for CI-like automation the user opts into.
4. **Facts vs. guesses.** The diagnosis report separates observed evidence from
   inference and lists what it could not verify.
5. **Zero install dependencies** beyond `kubectl`, `curl` and Python 3.11+
   (stdlib only — `tomllib` reads the config).

## Components

| Path | Role |
|---|---|
| `skills/chaos-plan` | Read the target namespace (read-only), map dependencies, propose hypotheses and experiments into `chaos.toml` |
| `skills/chaos-run` | Validate config, show blast radius, get approval, inject, observe steady state, roll back |
| `skills/chaos-diagnose` | Run `chaos.py diagnose`: mint a read-only token and start a headless `claude -p` investigator |
| `skills/chaos-report` | Compare hypothesis vs. observation (and an earlier run), write the report |
| `prompts/diagnoser.md` | Investigator system prompt and report format |
| `scripts/chaos.py` | Guards, inject, rollback, observe, run-state |
| `rbac/reader.yaml` | Read-only ServiceAccount + Roles (namespace + Prometheus proxy) |

## Experiment catalog (v0.1)

| type | What it does | Rollback |
|---|---|---|
| `pod-delete` | Delete pods matching a selector | Controller recreates them (verified by waiting for Ready) |
| `network-partition` | NetworkPolicy denying ingress to pods matching a selector; optionally restarts them so existing connections (conntrack) are cut | Delete the NetworkPolicy |
| `scale-zero` | Scale a Deployment/StatefulSet to 0 | Scale back to the recorded replica count |

Known caveat: GitOps controllers with self-heal (e.g. Argo CD) revert `scale-zero`
within minutes. `network-partition` creates a resource outside Git, so it is not
reverted — which is exactly why the rollback timer exists.

## Why the diagnosis agent is a separate headless process

A plugin subagent would share the user's session: its Bash calls do not keep environment
variables between calls (so the token would have to touch disk) and its tool permissions are
the session's. `chaos.py diagnose` instead starts `claude -p` with
`--restricted --tools Bash[,Read,Grep,Glob] --permission-mode dontAsk`, an allow-list of
read-only commands (`bin/kc get|describe|logs|top`, `bin/promq`), a deny-list of secret-looking
files, `--max-turns`, and the token only in that process's environment. Its working directory
holds a kubeconfig with the cluster endpoint and CA but no credentials.

## Run state

`.chaos/runs/<run-id>/` in the user's project:

- `state.json` — experiment, what was changed (for rollback), timestamps, status
- `observe.log` — steady-state samples (one line per interval)
- `diagnosis.md`, `report.md` — written by the later steps

## Out of scope for v0.1

Node-level faults (CPU/memory stress, node network), Chaos Mesh/Litmus integration,
multi-cluster, automatic remediation (the agent only proposes actions).
