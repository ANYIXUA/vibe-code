#!/bin/bash
# WS1 component tests: full pytest runs per suite on current repo code.
cd /home/hatch/workspace/vibe-code
PY=.venv-eval/bin/python
OUT=/home/hatch/workspace/codeagent-eval-rerun/ws1
export VIBE_TEST_POSTGRES_URL="$(cat /home/hatch/workspace/eval-phase2/.pg_admin_url)"
run_suite () {
  name="$1"; shift
  echo "=== SUITE $name : $* ==="
  $PY -m pytest "$@" -q 2>&1 | tail -5
  $PY -m pytest "$@" -q --tb=no -rf > "$OUT/${name}.log" 2>&1
  echo "--- suite $name exit=$? summary:"; tail -2 "$OUT/${name}.log"
}
run_suite gateway_main tests/test_codeagent_tool_gateway.py
run_suite schema_validation tests/test_codeagent_tool_gateway_invalid_inputs.py tests/test_codeagent_argument_contract.py
run_suite permission tests/test_codeagent_rbac.py tests/test_codeagent_api_rbac.py
run_suite budget_ledger tests/test_codeagent_budget_ledger.py
run_suite idempotency_ledger tests/test_codeagent_tool_call_store.py tests/test_codeagent_retry_replay.py
echo "WS1 DONE"
