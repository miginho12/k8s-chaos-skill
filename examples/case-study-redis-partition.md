# Case study: cutting off Redis crash-looped the whole API

Environment: single-node k3s homelab, Argo CD GitOps, a FastAPI backend (+ arq worker)
using PostgreSQL and Redis. Experiment run in the `dev` namespace only.

## Hypothesis

"If Redis is unreachable, only Redis-backed features (login, token refresh, upload queue)
fail; reads keep working."

## Experiment

`network-partition` on `app.kubernetes.io/instance=redis` with `restart_targets = true`.
Without the restart, nothing happened at first: existing TCP connections survive a new
NetworkPolicy (conntrack), so the app kept talking to Redis through its pool.

## Before the fix

| Signal | Observed |
|---|---|
| `/health/live` | **500** → kubelet restarted the API |
| Restart | startup failed (`create_pool` to the job queue raised) → **CrashLoopBackOff** |
| Reads (feed) | unavailable for ~6 minutes |
| `/metrics` | scrape failed (TargetDown pending) |
| API restarts | 6 |
| Alerts sent | **0** — every relevant rule had `for: 10–15m` |

Root causes found by reading the code after the diagnosis pointed there:
1. Liveness and readiness went through the rate limiter, whose storage is Redis.
2. Application startup treated the job-queue connection as fatal.
3. `/metrics` was also behind the rate limiter.

## The fix

- Health and metrics endpoints exempt from the rate limiter; limiter falls back to
  in-memory counting (same limits) while Redis is down, with 1 s socket timeouts.
- Readiness requires only the database; Redis failure reports `200 {"status": "degraded"}`.
  All pods share the same Redis, so taking them out of the Service would not help anyone.
- Start without the queue pool; enqueue reconnects lazily and logs on failure (a reconcile
  job already marks stuck uploads as failed and notifies the user).
- External uptime monitoring checks the body for `"status":"ready"`, so a degraded API
  still pages — only the restart storm is gone.

## After the fix (same experiment, plus an API pod deletion mid-outage to test startup)

| Signal | Before | After |
|---|---|---|
| `/health/live` | 500 | 200 throughout |
| `/health/ready` | 500 / NotReady | 200 `degraded` |
| Reads (feed) | down | 200 throughout |
| `/metrics` | failing | 200 throughout |
| API restarts | 6 | **0** |
| Start without Redis | CrashLoop | up in ~6 s |
| Worker restarts | 6 | 6 — next fix |
| Alerts | 0 | 0 — next fix |

## What the diagnosis agent got right and wrong

Blind run (told only "the API stopped responding"), read-only access to the namespace and
Prometheus, no source code:

- ✅ Found the NetworkPolicy as root cause, the CrashLoop at startup, the alert gap, the worker restarts.
- △ Generalized the liveness mechanism ("liveness checks dependencies") — it could not see
  that the rate limiter was the path.
- ✗ Attributed the startup failure to the rate limiter instead of the queue pool.
- ✗ Called an alert "noise" that the Alertmanager routing already silences.

Three of the four mistakes came from missing source access, which is why `chaos.toml` has
`[diagnosis].source_dirs` (secret-looking files are still denied).
