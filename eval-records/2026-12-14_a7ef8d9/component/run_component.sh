#!/bin/bash
# Component tests on vibe-code @ a7ef8d9 (worktree), reusing old .venv-eval python.
# cwd = new worktree so `app` imports resolve to new code (verified separately).
set -u
cd /home/hatch/workspace/vibe-code-a7ef8d9 || exit 1
PY=/home/hatch/workspace/vibe-code/.venv-eval/bin/python
OUT=/home/hatch/workspace/codeagent-eval-20261214/component
export VIBE_TEST_POSTGRES_URL="$(cat /home/hatch/workspace/eval-phase2/.pg_admin_url)"
export PYTHONDONTWRITEBYTECODE=1
FILES="
tests/test_codeagent_tool_gateway.py
tests/test_codeagent_tool_gateway_invalid_inputs.py
tests/test_codeagent_argument_contract.py
tests/test_codeagent_rbac.py
tests/test_codeagent_api_rbac.py
tests/test_codeagent_budget_ledger.py
tests/test_codeagent_tool_call_store.py
tests/test_codeagent_retry_replay.py
tests/test_codeagent_constraints.py
tests/test_codeagent_constraint_runtime.py
tests/test_codeagent_constraint_enforcement.py
tests/test_codeagent_workspace_dedup.py
tests/test_mae_skills.py
tests/test_codeagent_context_builder.py
tests/test_codeagent_sandbox_paths.py
tests/test_codeagent_dynamic_loop.py
"
for f in $FILES; do
  name=$(basename "$f" .py)
  echo "=== $f start $(date -Is) ==="
  $PY -m pytest "$f" -q --tb=short -rf --junitxml="$OUT/${name}.xml" > "$OUT/${name}.log" 2>&1
  rc=$?
  echo "--- $f exit=$rc : $(tail -1 "$OUT/${name}.log")"
done
echo "COMPONENT DONE $(date -Is)"
