# P2-Flow-06 — TEST ONLY

Version: `p2-flow-06.test-only.v1`. simulated=true; test_only=true; not_for_formal_gold=true.

Final evidence: [run-v1/P2-Flow-06-端到端实验报告.md](run-v1/P2-Flow-06-端到端实验报告.md).

All A–G checks passed. New real local-Qwen trials: 12; automatic contract Pass/Fail/Invalid: 0/9/3; valid cases: 9. This is workflow execution evidence, not formal Gold or semantic certification. Formal release remains BLOCKED; approved=0. No human signatures or candidate human-review materials generated.

Reused historical paired trials: 28 Baseline vs 28 Improved; 19/4/5 vs 19/5/4. They remain comparable to each other and not_comparable to the new r4 set. No new holdout trial or blind-holdout claim.

```powershell
$py = 'D:/anaconda3/envs/dev/python.exe'
& $py reports/p2-flow-06/run_flow.py verify --test-only --out reports/p2-flow-06/run-v1
& $py reports/p2-flow-06/run_flow.py all --test-only --out reports/p2-flow-06/repro-001
```

Run from the project root; the full command needs the existing local Ollama model. A fresh output directory is mandatory. No real approval step is needed. Reproduction fixes the inputs and procedure, not identical nondeterministic model answers.

`run-v1/artifacts.json` binds final evidence. `delivery.json` binds helpers, this README/plan and all evidence; root SHA in `delivery.sha256`. Pre-registered helpers and post-start validation-only fixes are separately retained with hashes. `postprocessing-attempt-1` contains the explicitly unsuccessful initial postprocessing draft, preserved for audit; use the report directly under `run-v1` as final.
