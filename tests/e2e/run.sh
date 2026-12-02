#!/usr/bin/env bash
# End-to-end test of chaos.py against a THROWAWAY cluster (kind in CI).
# Never point this at a cluster you care about: it injects real faults into
# namespace chaos-e2e.   Usage: tests/e2e/run.sh   (needs kubectl, python3 >= 3.11)
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
WORK="${CHAOS_E2E_WORK:-$(mktemp -d)}"
NS=chaos-e2e
mkdir -p "$WORK"
cp "$ROOT/tests/e2e/chaos.toml" "$WORK/chaos.toml"
CHAOS=(python3 "$ROOT/scripts/chaos.py" --config "$WORK/chaos.toml")
FAILS=0

pass() { echo "PASS  $*"; }
fail() { echo "FAIL  $*"; FAILS=$((FAILS + 1)); }
k() { kubectl -n "$NS" "$@"; }
field() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2]) or "")' "$WORK/.chaos/runs/$1/state.json" "$2"; }
phase() { grep -E "^[0-9:]+ $2 " "$WORK/.chaos/runs/$1/observe.log"; }
wait_ready() { k rollout status deployment/backend --timeout=120s >/dev/null && k rollout status deployment/frontend --timeout=120s >/dev/null; }
run_exp() {  # run_exp <experiment> → sets RUN_ID
  local out
  out="$("${CHAOS[@]}" run "$1" --yes 2>&1 | tee /dev/stderr)"
  RUN_ID="$(sed -n 's/^run_id=\([^ ]*\).*/\1/p' <<<"$out" | head -1)"
}
common_checks() {  # common_checks <run-id> <label>
  [[ "$(field "$1" status)" == done ]] && pass "$2: status=done" || fail "$2: status=$(field "$1" status)"
  # A live observer rolls back on time itself (reason=duration); the detached timer fires
  # TIMER_GRACE_S later and must only win when the observer is dead (see the kill -9 step).
  # Window: the deadline starts just before inject, injected_at is stamped just after → 19-22s.
  local reason window
  reason="$(field "$1" rollback_reason)"
  window="$(python3 -c 'import sys; from datetime import datetime as d; f="%Y-%m-%dT%H:%M:%SZ"
print(int((d.strptime(sys.argv[2], f) - d.strptime(sys.argv[1], f)).total_seconds()))' \
    "$(field "$1" injected_at)" "$(field "$1" rolled_back_at)" 2>/dev/null)"
  [[ "$reason" == duration ]] && (( ${window:-999} >= 19 && ${window:-999} <= 22 )) \
    && pass "$2: rolled back after ${window}s ($reason)" || fail "$2: rollback reason=$reason window=${window:-?}s"
  phase "$1" after | tail -1 | grep -q ' OK ' && pass "$2: steady state recovered" \
    || fail "$2: last 'after' sample not OK: $(phase "$1" after | tail -1)"
}

echo "== setup (work dir: $WORK)"
kubectl apply -f "$ROOT/tests/e2e/fixture.yaml" >/dev/null
wait_ready || { echo "fixture never became ready"; exit 1; }
"${CHAOS[@]}" check || { echo "chaos.py check failed"; exit 1; }

echo "== guard: refuses without --yes"
"${CHAOS[@]}" run backend-kill >/dev/null 2>"$WORK/noyes.err"; rc=$?
[[ $rc == 2 ]] && grep -q REFUSED "$WORK/noyes.err" && [[ ! -d "$WORK/.chaos/runs" ]] \
  && pass "no --yes → exit 2, nothing recorded" || fail "no --yes: rc=$rc $(cat "$WORK/noyes.err")"

echo "== guard: refuses a system namespace"
mkdir -p "$WORK/sys" && sed 's/^namespace = "chaos-e2e"/namespace = "kube-system"/' "$WORK/chaos.toml" >"$WORK/sys/chaos.toml"
python3 "$ROOT/scripts/chaos.py" --config "$WORK/sys/chaos.toml" run backend-kill --yes >/dev/null 2>"$WORK/sys.err"; rc=$?
[[ $rc == 2 ]] && grep -q REFUSED "$WORK/sys.err" && pass "kube-system → exit 2" || fail "kube-system: rc=$rc $(cat "$WORK/sys.err")"

echo "== pod-delete"
uid_before="$(k get pods -l app=backend -o jsonpath='{.items[0].metadata.uid}')"
run_exp backend-kill
uid_after="$(k get pods -l app=backend -o jsonpath='{.items[0].metadata.uid}')"
[[ -n "$uid_after" && "$uid_after" != "$uid_before" ]] && pass "pod-delete: backend pod replaced" || fail "pod-delete: pod uid unchanged"
common_checks "$RUN_ID" pod-delete
wait_ready

echo "== network-partition"
run_exp backend-partition
phase "$RUN_ID" chaos | grep -Eq 'BAD .*api=(5[0-9][0-9]|ERR)' && pass "partition: /api failed during chaos" \
  || fail "partition: /api never failed — NetworkPolicy not enforced by this CNI?"
phase "$RUN_ID" chaos | grep -q 'front=200' && ! phase "$RUN_ID" chaos | grep -Eq 'front=([^2]|ERR)' \
  && pass "partition: frontend itself unaffected" || fail "partition: frontend / failed too"
verdict="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("probe", {}).get("verdict", ""))' "$WORK/.chaos/runs/$RUN_ID/state.json")"
[[ "$verdict" == enforced ]] && pass "partition: probe verified the CNI enforces it" || fail "partition: probe verdict=$verdict"
[[ -z "$(k get networkpolicy -o name)" ]] && pass "partition: NetworkPolicy removed" || fail "partition: NetworkPolicy left behind"
sleep 5  # probe pods are deleted with --wait=false
[[ -z "$(k get pods -l k8s-chaos/run-id -o name)" ]] && pass "partition: probe pods cleaned up" || fail "partition: probe pods left: $(k get pods -l k8s-chaos/run-id -o name)"
common_checks "$RUN_ID" partition
wait_ready

echo "== scale-zero"
run_exp backend-down
phase "$RUN_ID" chaos | grep -Eq 'BAD .*api=(5[0-9][0-9]|ERR)' && pass "scale-zero: /api failed during chaos" || fail "scale-zero: /api never failed"
[[ "$(k get deployment backend -o jsonpath='{.spec.replicas}')" == 1 ]] && pass "scale-zero: replicas restored" || fail "scale-zero: replicas not restored"
common_checks "$RUN_ID" scale-zero
wait_ready

echo "== kill -9 the observer → detached timer must still roll back"
"${CHAOS[@]}" run backend-down --yes >"$WORK/kill9.out" 2>&1 &
OBS=$!
RUN_ID=""
for _ in $(seq 60); do
  RUN_ID="$(sed -n 's/^run_id=\([^ ]*\).*/\1/p' "$WORK/kill9.out" | head -1)"
  # the timer is armed before injecting, so status=injected implies timer_pid is set
  [[ -n "$RUN_ID" && "$(field "$RUN_ID" status 2>/dev/null)" == injected ]] && break
  sleep 1
done
if [[ "$(field "$RUN_ID" status 2>/dev/null)" != injected || -z "$(field "$RUN_ID" timer_pid 2>/dev/null)" ]]; then
  fail "kill-9: run never reached 'injected' with a timer armed"; kill -9 "$OBS" 2>/dev/null
else
  kill -9 "$OBS"; wait "$OBS" 2>/dev/null
  pkill -f "port-forward svc/frontend" 2>/dev/null  # orphaned tunnels of the killed observer
  [[ "$(k get deployment backend -o jsonpath='{.spec.replicas}')" == 0 ]] && pass "kill-9: fault active after observer died" \
    || fail "kill-9: backend not at 0 replicas"
  for _ in $(seq 60); do [[ -n "$(field "$RUN_ID" rolled_back_at)" ]] && break; sleep 1; done
  [[ "$(field "$RUN_ID" rollback_reason)" == timer ]] && pass "kill-9: timer rolled back" \
    || fail "kill-9: rollback_reason=$(field "$RUN_ID" rollback_reason)"
  [[ "$(k get deployment backend -o jsonpath='{.spec.replicas}')" == 1 ]] && pass "kill-9: replicas restored" || fail "kill-9: replicas not restored"
fi
wait_ready

echo
[[ $FAILS == 0 ]] && echo "ALL PASSED" || echo "$FAILS FAILED"
exit $(( FAILS > 0 ))
