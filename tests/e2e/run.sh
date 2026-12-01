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
  [[ "$(field "$1" rollback_reason)" == duration ]] && pass "$2: rolled back by duration" \
    || fail "$2: rollback_reason=$(field "$1" rollback_reason)"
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
[[ -z "$(k get networkpolicy -o name)" ]] && pass "partition: NetworkPolicy removed" || fail "partition: NetworkPolicy left behind"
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
  # wait for timer_pid, not just status=injected: the timer is armed right after injecting
  [[ -n "$RUN_ID" && -n "$(field "$RUN_ID" timer_pid 2>/dev/null)" ]] && break
  sleep 1
done
if [[ -z "$(field "$RUN_ID" timer_pid 2>/dev/null)" ]]; then
  fail "kill-9: rollback timer never armed"; kill -9 "$OBS" 2>/dev/null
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
