#!/usr/bin/env bash
# e2e for the `not-enforced` path: run on a THROWAWAY cluster whose CNI ignores NetworkPolicy
# (kind + Flannel in CI). network-partition must be rolled back at once and fail, instead of
# looking like "the app survived".   Usage: tests/e2e/unenforced.sh
set -uo pipefail

source "$(dirname "$0")/lib.sh"

echo "== setup (work dir: $WORK)"
kubectl apply -f "$ROOT/tests/e2e/fixture.yaml" >/dev/null
wait_ready || { echo "fixture never became ready"; exit 1; }
"${CHAOS[@]}" check || { echo "chaos.py check failed"; exit 1; }

echo "== premise: this CNI really ignores NetworkPolicy (checked without chaos.py)"
k apply -f - >/dev/null <<'EOF'
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {name: premise-deny}
spec: {podSelector: {matchLabels: {app: backend}}, policyTypes: [Ingress]}
EOF
sleep 5
if k exec deploy/frontend -- wget -qO- -T 5 http://127.0.0.1/api >/dev/null 2>&1; then
  pass "premise: /api still reachable behind a deny-all policy"
else
  fail "premise: the policy was enforced — this cluster cannot test the not-enforced path"
fi
k delete networkpolicy premise-deny >/dev/null

echo "== network-partition on a non-enforcing CNI"
"${CHAOS[@]}" run backend-partition --yes >"$WORK/run.out" 2>"$WORK/run.err"; rc=$?
cat "$WORK/run.out" "$WORK/run.err"
RUN_ID="$(sed -n 's/^run_id=\([^ ]*\).*/\1/p' "$WORK/run.out" | head -1)"
[[ -n "$RUN_ID" ]] || { fail "no run_id printed"; echo "$FAILS FAILED"; exit 1; }

[[ $rc == 1 ]] && grep -q "NOT enforced" "$WORK/run.err" && pass "run failed loudly (exit 1, NOT enforced)" \
  || fail "run: rc=$rc, expected 1 with 'NOT enforced' on stderr"
[[ "$(probe_field "$RUN_ID" before)" == True ]] && pass "probe: baseline connected" \
  || fail "probe: before=$(probe_field "$RUN_ID" before) ($(probe_field "$RUN_ID" before_detail))"
[[ "$(probe_field "$RUN_ID" verdict)" == not-enforced ]] && pass "probe: verdict=not-enforced" \
  || fail "probe: verdict=$(probe_field "$RUN_ID" verdict) ($(probe_field "$RUN_ID" after_detail))"
[[ "$(field "$RUN_ID" rollback_reason)" == not-enforced && "$(field "$RUN_ID" status)" == rolled_back ]] \
  && pass "state: rolled_back (not-enforced)" \
  || fail "state: status=$(field "$RUN_ID" status) reason=$(field "$RUN_ID" rollback_reason)"
# The point is to stop early: well before the 20s duration, without the post-observation phase.
window="$(python3 -c 'import sys; from datetime import datetime as d; f="%Y-%m-%dT%H:%M:%SZ"
print(int((d.strptime(sys.argv[2], f) - d.strptime(sys.argv[1], f)).total_seconds()))' \
  "$(field "$RUN_ID" injected_at)" "$(field "$RUN_ID" rolled_back_at)" 2>/dev/null)"
(( ${window:-999} < 20 )) && ! phase "$RUN_ID" after >/dev/null \
  && pass "stopped early (rolled back ${window}s after inject, no 'after' phase)" \
  || fail "did not stop early: window=${window:-?}s, after samples=$(phase "$RUN_ID" after | wc -l)"
[[ -z "$(k get networkpolicy -o name)" ]] && pass "NetworkPolicy removed" || fail "NetworkPolicy left behind"
sleep 5  # probe pods are deleted with --wait=false
[[ -z "$(k get pods -l k8s-chaos/run-id -o name)" ]] && pass "probe pods cleaned up" \
  || fail "probe pods left: $(k get pods -l k8s-chaos/run-id -o name)"

echo "== the detached timer fires later and must not change anything"
sleep 25  # duration 20s + TIMER_GRACE_S 5s, counted from before the inject
[[ "$(field "$RUN_ID" rollback_reason)" == not-enforced ]] && pass "timer: reason still not-enforced" \
  || fail "timer: reason became $(field "$RUN_ID" rollback_reason)"
[[ -z "$(k get networkpolicy -o name)" ]] && pass "timer: still no NetworkPolicy" || fail "timer: NetworkPolicy reappeared"
# `status` lists "<run-id>  <status>  <reason>"; created/injected would block the next run
"${CHAOS[@]}" status | grep -Eq '  (created|injected)  ' && fail "the failed run still counts as active: $("${CHAOS[@]}" status)" \
  || pass "no run left active: $("${CHAOS[@]}" status)"

echo
[[ $FAILS == 0 ]] && echo "ALL PASSED" || echo "$FAILS FAILED"
exit $(( FAILS > 0 ))
