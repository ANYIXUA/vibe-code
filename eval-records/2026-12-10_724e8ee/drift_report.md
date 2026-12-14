# WS2 — Tool-Name Drift Audit & Harness Adaptations

Scope: eval harness (`~/workspace/eval-phase2/codeagent_loop_eval.py`, restored from git
593e02db) vs the current CodeAgent repo (`~/workspace/vibe-code`). No CodeAgent source code
was changed; every adaptation below is harness-side and lives in
`~/workspace/codeagent-eval-rerun/harness/codeagent_loop_eval.py` (built by
`harness/build_harness.py`; the diff against the original is exactly the two adaptations
A1+A2). Scenario semantics were not changed in any case.

## Finding 1 — Streaming path bypasses the harness tool filter (the 6/24 drift)

`AgentRuntime` prefers the streaming entry point whenever it is callable
(`app/services/codeagent_agent_runtime.py`: `stream_model = getattr(model_client,
"stream_chat_with_tools", None)` → used if callable, else `chat_with_tools`).

The harness `EvalModel` applies its fixture tool filter only inside its `chat_with_tools`
override (`tools=[tool for tool in tools if tool["name"] in TOOLS]`) and injects
`seed` / `enable_thinking=False` only inside its `_post_json` override. The base-class
`ModelGateway.stream_chat_with_tools` (→ `app/services/model_streaming.py`) applies
**neither**: no tool filter, no seed. It is therefore the path every live trial actually
took, and the harness's designed conditions never held.

Consequences observed in the previous live run (`~/workspace/eval-phase2/out/rows.jsonl`,
model `qwen-plus-2025-12-01`, 6/24 success):

- The model was offered the full production MCP registry instead of the 4 fixture tools
  (see Finding 2) and spent turns on tools the fixture cannot serve:
  `diagnose_timeout` rows show calls to `search_code` and `code_symbol_search`, both
  answered by the fixture with `failed` / "No matching data in the fixed evaluation fixture."
- 11/24 trials ended with stop reason `invalid_model_output`, 3 with
  `verifier_correction_exhausted`; only 6 `completed`.
- Harness accounting was distorted on the streaming path: `turns` recorded as 0 for every
  live row (the counter lives in the bypassed `chat_with_tools`), and token totals were
  `None` — the rows cannot support per-turn or per-token analysis.

## Finding 2 — Offered tool registry vs fixture tool set

Tools the runtime offers the model (current repo, `mcp_tool_definitions_as_dicts(
include_attachment_tools=False, include_public_web=True)` — the eval runs have
`web_search=None`, so the public-web-included variant is what is built): **24 tools**

```
get_tool_result, search_code, api_doc_search, code_symbol_search, call_graph_query,
knowledge_search, table_schema_search, coding_standard_search, error_code_query,
log_query, readonly_sql_query, ticket_query, search_knowledge_base,
deepresearch_retrieval, web_search_engine, list_repository_files, grep_search_pattern,
view_source_code, fetch_latest_logs, read_file, git_diff, apply_patch, run_test, run_build
```

Fixture tools implemented by the harness (`FixtureTools`): **4 tools**

```
grep_search_pattern, view_source_code, api_doc_search, error_code_query
```

Mismatch table:

| Tool | In production registry | In fixture | Note |
|---|---|---|---|
| grep_search_pattern | yes | yes | name & role match |
| view_source_code | yes | yes | name & role match |
| api_doc_search | yes | yes | name & role match |
| error_code_query | yes | yes | name & role match |
| get_tool_result | yes | no | runtime adds it after the first observation; harness filter drops it on the designed path too |
| search_code, code_symbol_search, call_graph_query, list_repository_files, read_file | yes | no | code-access tools with overlapping purpose; the model picked `search_code`/`code_symbol_search` in the previous run and got fixture failures |
| knowledge_search, search_knowledge_base, deepresearch_retrieval, web_search_engine, table_schema_search, coding_standard_search, log_query, readonly_sql_query, ticket_query, fetch_latest_logs | yes | no | retrieval/data tools not backed by the fixture |
| git_diff, apply_patch, run_test, run_build | yes | no | side-effect tools offered to the model during a read-only fixture eval |

No fixture tool is missing from the registry and no fixture tool was renamed: all four
names exist verbatim in the current registry. The drift is one-directional — the offered
set grew around the fixture set, and the streaming path removed the filter that used to
hide the growth.

## Finding 3 — Suite model pattern rejects glm-5.1

`EvalSuite.model` in the original harness is
`Field(pattern=r"^qwen-plus-\d{4}-\d{2}-\d{2}$")`, so both the frozen extended suite
(`model: "glm-5.1"`) and any glm-5.1 core run fail `load_suite` validation. (Anticipated
by the freeze record for `scenarios_extended.json`.)

## Finding 4 — Trial storage now requires PostgreSQL

`create_runtime_resources` → `create_database_engine` raises
`ValueError: Database engines require a PostgreSQL DSN.` for the harness's default
per-trial SQLite URL. The phase-2 harness copy already supports the `EVAL_TRIAL_DSN`
environment override; the runner therefore provisions one throwaway PostgreSQL database
per trial (created before, dropped after), exactly as the previous phase-2 worker did.
This is runner plumbing, not a semantic change.

## Adaptations applied (all harness-side, in `harness/codeagent_loop_eval.py`)

- **A1 — model pattern**: `EvalSuite.model` pattern relaxed to
  `^(qwen-plus-\d{4}-\d{2}-\d{2}|glm-5\.1)$`. Nothing else in the suite models changed.
- **A2 — streaming-path tool filter**: `EvalModel` gains a `stream_chat_with_tools`
  override that (a) applies the identical fixture filter
  (`tool["name"] in TOOLS`) to the offered tools before delegating to the base-class
  streaming implementation, and (b) records the turn count, response model and cached-token
  accounting that the streaming path otherwise bypasses. The transport remains the
  production streaming path; the runtime, gateway, verifier and fixture are untouched.
- **A3 — core suite run copy**: `harness/agent_loop_eval_core_glm.json` is a byte-level
  copy of `~/workspace/eval-phase2/agent_loop_eval.json` with only the top-level `model`
  field set to `glm-5.1`, so the CORE and EXTENDED lines are measured under identical
  model conditions. Cases, profiles, seed and expected facts are untouched.
- **A4 — runner storage**: per-trial PostgreSQL databases via `EVAL_TRIAL_DSN`
  (Finding 4). One retry on network/model-timeout failures, same policy as the phase-2
  worker; every attempt is recorded in `attempts_*.jsonl`.

Not adapted, deliberately: the streaming payload carries no `seed` and no
`enable_thinking=False` (those existed only in the harness's `_post_json` override for the
non-streaming path, and the streaming implementation in the repo builds its own payload —
changing that would mean editing repo code). Both suite lines in this re-run go through
the same adapted streaming path, so core-vs-extended conditions are identical; the
absence of a seed is recorded in `config_frozen.json` as a known limitation.

## Verification

Smoke trial after adaptation (core `qa_404` / tight, live glm-5.1):
`success=True, stop=completed, turns=1, total_tokens=1521, response_models=["glm-5.1"],
model_pin_verified=True` — the filter, accounting and model pin all behave as designed.
