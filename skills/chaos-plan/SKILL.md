---
name: chaos-plan
description: Plan a Kubernetes chaos experiment. Reads the target namespace (read-only), maps workloads and their dependencies, and proposes hypotheses and experiments into chaos.toml. Use when the user wants to start chaos engineering, find resilience weak spots, or set up chaos.toml.
argument-hint: "[namespace]"
---

# Plan a chaos experiment

You help the user decide **what to break and what they expect to happen**. You change nothing
in the cluster during planning.

Engine: `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/chaos.py"` (below: `chaos.py`).
Config: `chaos.toml` in the user's project root. Template: `${CLAUDE_PLUGIN_ROOT}/examples/chaos.toml`.

## Steps

Run one simple command per call — no `for`/`while` loops and no `;`/`&&` chains. Users
typically allow-list read-only commands like `kubectl get:*`, and compound commands fall
outside those rules and get denied.

1. **Target.** Use the namespace from `$ARGUMENTS` or ask. Confirm the kubectl context
   (`kubectl config current-context`). If the namespace looks like production (prod, production,
   live, or the user says so), stop and suggest a staging/dev namespace instead.
2. **Inventory (read-only).** Only `get`/`describe`/`logs`:
   - `kubectl -n <ns> get deploy,sts,svc,cronjob,networkpolicy -o wide`
   - probes and env var *names* of each workload:
     `kubectl -n <ns> get deploy <name> -o jsonpath='{.spec.template.spec.containers[*].livenessProbe}'`
     (do not print env var values — they may hold secrets)
   - if the user's source code is in the working directory, read how health checks and startup
     use each dependency (DB, cache, queue). This is where most surprises are.
3. **Dependency map.** Write a short table: workload → depends on → how it is reached
   (Service name) → what the code does when it is down (from step 2; say "unknown" if unread).
4. **Hypotheses.** For each important dependency propose one experiment from the catalog:
   | type | use for |
   |---|---|
   | `network-partition` | "X is unreachable" (set `restart_targets = true` — otherwise existing connections survive) |
   | `pod-delete` | "a pod dies" / restart recovery |
   | `scale-zero` | "a component is completely gone" (GitOps self-heal may undo it within minutes — warn) |
   Phrase each hypothesis as an expected, observable outcome
   ("the feed keeps returning 200; only login fails"), not as "it should be fine".
5. **Steady state.** Pick 2–4 HTTP checks (liveness, readiness, one real user-facing read endpoint)
   and a restart counter per critical workload.
6. **Write chaos.toml.** Start from the template. Keep `forbidden_namespaces` and add any other
   sensitive namespaces. Durations: 2–7 minutes; `max_duration_seconds` stays ≤ 900.
7. **Validate:** `chaos.py check` then `chaos.py show <id>` for each experiment, and show the user
   the blast radius. Fix anything `REFUSED`.
8. **Diagnosis identity (optional, needs approval).** Show `chaos.py rbac` output and explain it is a
   read-only ServiceAccount (no secrets, no exec, no writes). Apply only if the user agrees:
   `chaos.py rbac | kubectl apply -f -`.

End by recommending which experiment to run first (smallest blast radius, most valuable hypothesis)
and point to `/k8s-chaos:chaos-run <id>`.
