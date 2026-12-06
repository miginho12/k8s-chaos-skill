# k8s-chaos — chaos engineering skills for Claude Code

Run a small, **safe** chaos engineering loop on your own Kubernetes namespace from Claude Code:

```
/k8s-chaos:chaos-plan      map dependencies, write hypotheses into chaos.toml   (read-only)
/k8s-chaos:chaos-run       blast radius → your approval → inject → observe → auto-rollback
/k8s-chaos:chaos-diagnose  a separate read-only agent explains what broke and why
/k8s-chaos:chaos-report    hypothesis vs. result, timeline, before/after comparison
```

[한국어 README](README.ko.md) ·
[![test](https://github.com/miginho12/k8s-chaos-skill/actions/workflows/e2e.yml/badge.svg)](https://github.com/miginho12/k8s-chaos-skill/actions/workflows/e2e.yml)

## Status: experimental (v0.1)

Small and deliberately narrow — a way to start chaos experiments safely on a dev namespace,
not a replacement for Chaos Mesh or Litmus. What has actually been verified:

| What | How | Where |
|---|---|---|
| Safety guards (forbidden namespaces, duration cap, `--yes`, selector/flag injection) | unit tests | CI, every PR |
| Inject/rollback ordering and races (timer armed first, shared lock, on-time rollback) | unit tests, kubectl mocked | CI, every PR |
| `pod-delete`, `network-partition`, `scale-zero`: inject → observe → rollback on time | e2e | kind 0.33 (k8s 1.37, kindnet), x86_64 **and** arm64, every PR |
| Rollback by the detached timer after `kill -9` of the observer | e2e | same |
| `network-partition` enforcement probe — `enforced` path | e2e | kindnet |
| `network-partition` enforcement probe — `not-enforced` path (rolled back at once, run fails) | e2e | kind + Flannel (ignores NetworkPolicy), x86_64, every PR |
| Real application | manual | single-node k3s homelab (arm64): `pod-delete` through the skills; the Redis case study used the prototype this engine came from |
| `chaos-diagnose` agent | manual, 4 runs (2 on the prototype with written evaluations, normal + blind on the plugin) | homelab only — needs Claude auth, so not in CI; findings were mostly right with some wrong guesses (see the case study) |

**Not verified yet:** multi-node and managed clusters (EKS/GKE/AKS), other CNIs (Calico,
Cilium), `scale-zero` under GitOps
self-heal (it gets reverted). Reports from other setups are welcome.

## Why

Most resilience bugs hide in *how the app reacts* to a dependency failing: a health check that
touches the cache, a startup that requires the queue, a metrics endpoint behind a rate limiter.
They only show up when the dependency actually fails. This plugin makes that cheap to try and
safe to repeat — and gives you an investigator that reads the evidence for you.

It was extracted from a real loop on a homelab k3s cluster: cutting Redis off crash-looped the
whole API (liveness went through a Redis-backed rate limiter; startup required the job queue).
After the fix, the same experiment showed 0 restarts and reads kept working.
See [the case study](examples/case-study-redis-partition.md).

## Install

```text
/plugin marketplace add miginho12/k8s-chaos-skill
/plugin install k8s-chaos@k8s-chaos-skill
```

Requirements: `kubectl` with access to a **non-production** namespace, Python 3.11+,
the `claude` CLI (for diagnosis). No other dependencies.

## Quick start

1. In your project, ask Claude: `/k8s-chaos:chaos-plan dev` — it inspects the namespace
   (read-only) and writes `chaos.toml` (template: [examples/chaos.toml](examples/chaos.toml)).
2. `/k8s-chaos:chaos-run <experiment-id>` — you see exactly which pods are affected and approve.
3. `/k8s-chaos:chaos-diagnose <run-id>` — optional; needs the read-only ServiceAccount
   (`chaos.py rbac` prints it, you apply it).
4. `/k8s-chaos:chaos-report <run-id>`.

The engine also works without Claude: `python3 scripts/chaos.py --help`.

## Safety model

Safety is enforced by code and RBAC — not by asking the model nicely.

| Risk | Guard |
|---|---|
| Wrong namespace | `chaos.py` reads `chaos.toml` itself; `forbidden_namespaces` + an always-on floor (`kube-system`, …) are refused whatever the prompt says |
| Fault left behind | A **detached rollback timer** is armed and the undo recorded *before* the cluster changes; inject and rollback share a lock, so the timer can fire at any moment without leaving a fault. Verified in CI by `kill -9` of the observer |
| Blast radius creep | `abort_on_other_namespaces`: if pods there become NotReady during a run, it rolls back immediately |
| Runaway experiments | Duration cap (`max_duration_seconds` ≤ 3600), one active run at a time, explicit `--yes` after showing the blast radius |
| Diagnosis agent changing things | Separate `claude -p` process with a short-lived token of a read-only ServiceAccount (no secrets, no exec, no writes); token only in that process's environment, never on disk |
| Agent escaping its identity | `bin/kc` refuses `--kubeconfig`, `--token`, `--as`, `--context`, `--server`, `-f`…; output filtering via a stdin-only `bin/filt` instead of `grep`/`head` (which could read `~/.kube/config`) |
| Agent reading secrets in source | Optional `source_dirs` are readable, but `.env*`, `*secret*`, `*.pem`, `*.key`, `.git/` are denied |

Not a guarantee: run it against dev/staging namespaces you are allowed to break.

## Experiments (v0.1)

| type | does | rollback |
|---|---|---|
| `network-partition` | NetworkPolicy denying ingress to matching pods; `restart_targets` cuts existing connections | delete the policy |
| `pod-delete` | delete matching pods | controller recreates them |
| `scale-zero` | scale a Deployment/StatefulSet to 0 | scale back to the recorded count |

`network-partition` needs a CNI that enforces NetworkPolicy (k3s, Calico, Cilium, kindnet in
kind ≥ 0.33, …). The engine **verifies it**: a throwaway probe pod (`busybox:1.36`, non-root,
`[probe].image` to change) opens a fresh TCP connection to a target pod before and after the
cut. If it still connects after, the run is rolled back and fails as `not-enforced` instead of
looking like "the app survived". If the baseline probe cannot run (no TCP port — set
`probe_port`; image pull; admission), the run continues with `verdict: inconclusive` in
`state.json`. Needs `create pods` in the namespace.
GitOps self-heal (Argo CD, Flux) may revert `scale-zero` within minutes.

## Diagnosis modes

| | the agent is told | for |
|---|---|---|
| `diagnose <run-id>` | what was injected + the observer log | explain impact and recovery |
| `diagnose <run-id> --blind` | only "users reported problems" + time window | evaluate the agent, game days |
| `diagnose --symptom "..."` | your description | a real incident in that namespace |

## Layout

```
skills/            the four skills (SKILL.md)
scripts/chaos.py   engine: guards, inject, rollback timer, observer, diagnosis launcher
prompts/           diagnosis agent system prompt
rbac/reader.yaml   read-only identity template (rendered by `chaos.py rbac`)
examples/          chaos.toml template, case study
tests/             guard + wrapper tests: python3 -m unittest discover -s tests
docs/design.md     design decisions
```

## Limitations

No node-level faults (CPU/memory stress, node network), no Chaos Mesh/Litmus integration yet,
one namespace per config, HTTP steady-state checks go through `kubectl port-forward`.

## License

MIT
