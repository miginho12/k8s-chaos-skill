# Shared helpers for the e2e scripts (sourced, not run).
# shellcheck shell=bash
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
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
probe_field() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("probe", {}).get(sys.argv[2], ""))' "$WORK/.chaos/runs/$1/state.json" "$2"; }
