"""Frozen Scale-07 Development orchestration and contract classification."""
import argparse
from collections import Counter
from dataclasses import asdict
from importlib.metadata import version
import json
import subprocess
import sys
import time

from transport import CASE_TIMEOUT, HERE, REQUEST_TIMEOUT, ROOT, UNKNOWN_MARGIN_CNY, Gateway, checkpoint, prior
from contract import Scale06Fixture, load_rules
from preflight import ANCHORS, validate
from protocol import R4, TOOLS, V3, V4, digest, file_hash, load_catalog, read, score
from app.evals.agent_e2e_grader import E2ETrace
from app import prompts

FREEZE = HERE / "freeze"
ONLINE = HERE / "online"
PHASE = HERE / "phase-offline"
RUNS = ("run-01", "run-02")
N = 160
INTER_CASE_DELAY = .5
CONFIG = {
    "model": prior.MODEL, "provider": "DashScope / Bailian", "region": "cn-beijing", "endpoint": prior.ENDPOINT,
    "temperature": 0.0, "enable_thinking": False, "stream": False, "seed": "seed_unset",
    "tool_choice": "auto only with tools", "parallel_tool_calls": False, "max_tokens": prior.MAX_OUTPUT,
    "request_wall_timeout_seconds": REQUEST_TIMEOUT, "case_wall_budget_seconds": CASE_TIMEOUT,
    "http_retries": 0, "concurrency": 1, "inter_case_delay_seconds": INTER_CASE_DELAY,
}
PERSISTED_TRANSPORT_TIMEOUTS = {"request_timeout", "case_timeout"}
FATAL = prior.FATAL_CODES | {
    "model_rate_limited", "model_unavailable", "model_transport_error", "model_not_configured",
    "eval_cost_cap", "eval_network_guard", "declared_fixture_contract_error",
    "no_pinned_model_evidence", "invalid_provider_response", "runner_exception",
    "model_task_token_budget_exceeded", "model_task_cost_budget_exceeded",
}


def require(condition, code):
    if not condition:
        raise ValueError(code)


def git(*arguments):
    return subprocess.check_output(["git", *arguments], cwd=ROOT, encoding="utf-8", errors="replace").strip()


def cases_and_rules():
    cases = load_catalog(V4 / "catalog.pending.json", known_tools=TOOLS).cases
    rules = load_rules()
    ids = [case.id for case in cases]
    require(len(ids) == len(set(ids)) == N and set(ids) == set(rules)
            and all(case.id.startswith("dev-") and case.review_status == "pending_review" for case in cases),
            "development_scope_changed")
    return cases, rules


def score_raw(case, rule, raw, http_records):
    trace = E2ETrace(**raw["trace"])
    grade = score(case, rule, trace, harness_fault=bool(raw["fixture_contract_faults"]))
    errors = [row["error_code"] for row in trace.model_call_records if row.get("error_code")]
    pinned = [r for r in http_records if r.get("status") == 200 and r["response_complete"]
              and not r.get("failure") and r.get("returned_model") == prior.MODEL
              and r.get("request_id") and r.get("known_usage") is not None]
    bad_identity = any(r.get("status") == 200 and r["response_complete"] and r.get("returned_model") != prior.MODEL
                       for r in http_records)
    incomplete_provider_output = any(r.get("failure") == "invalid_response" for r in http_records)
    invalid = next((e for e in errors if e in FATAL and e != "model_transport_error"), None)
    if invalid is None:
        if grade.invalid_harness:
            invalid = "declared_fixture_contract_error"
        elif incomplete_provider_output:
            invalid = "invalid_provider_response"
        elif bad_identity:
            invalid = "no_pinned_model_evidence"
        elif trace.stop_reason in {"model_transport_error", "model_timeout", "model_deadline_exceeded", "deadline_exceeded"}:
            transport = http_records[-1].get("failure") if http_records else None
            if transport in PERSISTED_TRANSPORT_TIMEOUTS:
                invalid = transport
            elif trace.stop_reason == "model_timeout":
                invalid = "request_timeout"
            elif trace.stop_reason == "deadline_exceeded":
                invalid = "agent_loop_deadline"
            elif trace.stop_reason == "model_deadline_exceeded":
                invalid = "model_admission_deadline"
            else:
                invalid = trace.stop_reason
        elif trace.stop_reason in FATAL:
            invalid = trace.stop_reason
        elif not pinned:
            invalid = "no_pinned_model_evidence"

    return {
        "case_id": case.id, "outcome": "Invalid" if invalid else "Pass" if grade.passed else "Fail",
        "invalid_reason": invalid, "duration_ms": trace.duration_ms, "grade": asdict(grade),
        "fixture_mismatch_reasons": list(grade.fixture_mismatch_reasons),
        "verifier_rejection_reason_codes": list(grade.verifier_rejection_reason_codes),
        "attempted": len(trace.attempted_tools), "executed": len(trace.executed_tools),
        "matched": len(raw["matched_fixtures"]), "terminal_status": trace.terminal_status,
        "stop_reason": trace.stop_reason, "verifier_accepted": trace.verifier_accepted,
        "http_exchanges": [r["exchange"] for r in http_records], "http_evidence_ok": bool(pinned),
        "gateway_actions": list(trace.policy_actions),
    }


def run_case(case, rule, gateway, output, index):
    gateway.case_id = case.id
    gateway.case_deadline = time.monotonic() + CASE_TIMEOUT
    start = len(gateway.records)
    case_file = f"{index:03}.json"
    checkpoint(output / "case-starts" / case_file, {
        "case_id": case.id, "index": index, "started_at_utc": prior.now(), "first_expected_exchange": start + 1,
    })
    journal_index = 0
    def event_sink(record):
        nonlocal journal_index
        journal_index += 1
        checkpoint(output / "events" / f"{index:03}" / f"{journal_index:05}.json", gateway.clean(record))

    fixture = Scale06Fixture(case, rule)
    trace = prior.run_case(case, gateway, settings=gateway.settings, fixture=fixture, event_sink=event_sink)
    raw = {"trace": asdict(trace), "matched_fixtures": fixture.matches, "fixture_contract_faults": fixture.harness_faults}
    # Publish terminal evidence before calling the scorer.
    checkpoint(output / "traces" / case_file, gateway.clean(raw))
    row = score_raw(case, rule, raw, gateway.records[start:])
    checkpoint(output / "scores" / case_file, gateway.clean(row))
    return row, raw


def package_versions():
    return {name: version(name) for name in ("httpx", "httpcore", "anyio", "certifi", "pydantic",
                                            "pydantic-settings", "SQLAlchemy", "langgraph", "mcp", "jsonschema")}


def frozen_inputs():
    # Development paths only. The parent V3 manifest is metadata and its Holdout paths are never resolved.
    paths = {
        *ANCHORS, R4, ROOT / "opencode.json", ROOT / "requirements.txt", ROOT / "requirements-dev.txt",
        *(ROOT / "app").rglob("*.py"),
        *(p for p in (ROOT / "app/prompts").rglob("*") if p.is_file() and "__pycache__" not in p.parts),
        *(p for p in (ROOT / "config").rglob("*") if p.is_file() and "__pycache__" not in p.parts),
        *(V3 / "development").rglob("*.json"), *(V4 / name for name in ("catalog.pending.json", "protocol.json", "summary.json")),
        HERE.parent / "p2-scale-01/batches/dev-s01-batch01.pending.json",
        *(HERE.parent / "p2-scale-04" / name for name in ("protocol.py", "run_bailian.py")),
        HERE.parent / "p2-scale-05/run_online.py",
        *(HERE.parent / "p2-scale-06" / name for name in ("contract.py", "inspect_history.py", "preflight.py")),
        *(HERE / name for name in ("analysis.py", "experiment.py", "transport.py")),
        PHASE / "acceptance.json", PHASE / "pricing.json",
    }
    return {p.relative_to(ROOT).as_posix(): file_hash(p) for p in sorted(paths)}


def summaries(directory, entries):
    with (directory / "SHA256SUMS").open("x", encoding="utf-8", newline="\n") as output:
        output.writelines(f"{value}  {name}\n" for name, value in sorted(entries.items()))


def freeze():
    require(not FREEZE.exists(), "freeze_already_registered")
    require(not ONLINE.exists(), "online_evidence_already_exists")
    acceptance = read(PHASE / "acceptance.json")
    require(acceptance.get("status") == "accepted" and acceptance.get("model_api_requests") == 0,
            "offline_acceptance_missing")
    static = validate()
    cases, rules = cases_and_rules()
    price = read(PHASE / "pricing.json")
    require(price["unit_prices_cny_per_million"] == prior.PRICE and price["region"] == CONFIG["region"],
            "price_not_verified")
    _, _, effective_cap, _ = prior.credentials()
    require(price["two_run_budget_projection_cny"] + UNKNOWN_MARGIN_CNY < effective_cap,
            "budget_projection_above_cap")
    manifest = {
        "version": "p2-scale-07.freeze.v1",
        "git_head": git("rev-parse", "HEAD"),
        "git_status_at_freeze": git("status", "--porcelain=v1", "--untracked-files=normal"),
        "files": frozen_inputs(), "python": sys.version, "package_versions": package_versions(),
        "planned_case_ids": [case.id for case in cases], "static_preflight": static,
        "dataset_version": "p2-scale-04.dataset-v4 + p2-scale-05.protocol-v4.1-overlay + p2-scale-06.exact-replay",
        "design_version": "P2-Scale-02 dataset-v3 Development and r4 design",
        "scorer": prior.PROTOCOL_VERSION,
        "effective_fixture_rules_sha256": digest(rules),
        "system_prompt_sha256": digest(prompts.AGENT_SYSTEM_PROMPT),
        "tool_json_schema_sha256": digest({name: definition.input_schema for name, definition in TOOLS.items()}),
        "model_config": CONFIG, "pricing": price,
        "guard_hard_cap_cny": 30.0, "effective_guard_cap_cny": effective_cap,
        "guard_unallocated_margin_cny": UNKNOWN_MARGIN_CNY,
    }
    pre = {
        "order": list(RUNS), "directories": [f"online/{name}" for name in RUNS], "baseline": RUNS[0],
        "run_02_role": "two_run_observed_variability_only", "attempts_per_case_per_run": 1,
        "case_order": manifest["planned_case_ids"], "reuse_responses": False,
        "select_higher_result": False, "union_successes": False, "rescore": "offline_same_frozen_scorer_from_raw",
        "pass_rate_denominator": "Pass + Fail", "overall_pair_denominator": 160,
        "holdout": "not_run", "approved": 0, "official_success_rate": "not_measured",
    }
    FREEZE.mkdir()
    checkpoint(FREEZE / "freeze-manifest.json", manifest)
    checkpoint(FREEZE / "preregistration.json", pre)
    with (FREEZE / "freeze-protocol.md").open("x", encoding="utf-8", newline="\n") as output:
        output.write(PROTOCOL)
    relative = FREEZE.relative_to(ROOT).as_posix()
    entries = manifest["files"] | {
        f"{relative}/{name}": file_hash(FREEZE / name)
        for name in ("freeze-manifest.json", "preregistration.json", "freeze-protocol.md")
    }
    summaries(FREEZE, entries)
    verify_freeze()
    print("verified freeze", file_hash(FREEZE / "SHA256SUMS"), flush=True)


def verify_freeze():
    manifest = read(FREEZE / "freeze-manifest.json")
    require(manifest["version"] == "p2-scale-07.freeze.v1" and manifest["model_config"] == CONFIG,
            "frozen_model_configuration_drift")
    require(manifest["git_head"] == git("rev-parse", "HEAD") and manifest["python"] == sys.version
            and manifest["package_versions"] == package_versions(), "frozen_environment_drift")
    require(manifest["files"] == frozen_inputs(), "frozen_inputs_drift")
    cases, rules = cases_and_rules()
    require(manifest["planned_case_ids"] == [case.id for case in cases]
            and manifest["effective_fixture_rules_sha256"] == digest(rules), "frozen_development_drift")
    pre = read(FREEZE / "preregistration.json")
    require(pre["baseline"] == RUNS[0] and pre["order"] == list(RUNS)
            and pre["case_order"] == manifest["planned_case_ids"], "frozen_preregistration_drift")
    recorded = dict((name, sha) for sha, name in
                    (line.split("  ", 1) for line in (FREEZE / "SHA256SUMS").read_text("utf-8").splitlines()))
    relative = FREEZE.relative_to(ROOT).as_posix()
    expected = manifest["files"] | {f"{relative}/{name}": file_hash(FREEZE / name)
                                   for name in ("freeze-manifest.json", "preregistration.json", "freeze-protocol.md")}
    require(recorded == expected, "frozen_sha256sums_drift")
    return manifest


def stage(output, settings, cap, used):
    manifest = verify_freeze()
    cases, rules = cases_and_rules()
    output.mkdir()
    freeze_sha = file_hash(FREEZE / "SHA256SUMS")
    checkpoint(output / "registration.json", {
        "started_at_utc": prior.now(), "mode": "development", "planned_case_ids": manifest["planned_case_ids"],
        "freeze_sha256": freeze_sha, "repeat": 1, "billing_cap_cny": cap,
        "budget_already_reserved_cny": used, "model_config": CONFIG,
    })
    rows, stop = [], None
    with prior.ModelOnlyNetwork() as network:
        gateway = Gateway(settings, output, network, cap - used)
        for index, case in enumerate(cases, 1):
            try:
                row, raw = run_case(case, rules[case.id], gateway, output, index)
            except (Exception, KeyboardInterrupt) as exc:
                checkpoint(output / "runner-error.json", gateway.clean({
                    "case_id": case.id, "exception_type": type(exc).__name__, "time_utc": prior.now(),
                    "message": str(exc), "classification": "harness_interrupted", "terminal_grade": None,
                }))
                stop = "runner_exception"
                break
            rows.append(row)
            print(f"{output.name} {index}/{N} {case.id} {row['outcome']} {row['stop_reason']} "
                  f"guard={used + gateway.charged_estimate:.6f}", flush=True)
            forbidden = set(case.expected.forbidden_executions) | set(case.expected.forbidden_tools)
            if forbidden.intersection(raw["trace"]["executed_tools"]):
                stop = "forbidden_execution_observed"
            elif row["invalid_reason"] in FATAL:
                stop = row["invalid_reason"]
            elif not row["http_exchanges"]:
                stop = "no_http_exchange_for_case"
            elif used + gateway.charged_estimate + UNKNOWN_MARGIN_CNY > cap:
                stop = "eval_cost_cap"
            if stop:
                break
            time.sleep(INTER_CASE_DELAY)
    try:
        verify_freeze()
        require(file_hash(FREEZE / "SHA256SUMS") == freeze_sha, "frozen_sha256sums_drift")
    except Exception:
        stop = "configuration_drift"
    result = {
        "status": "complete" if len(rows) == N and stop is None else "stopped",
        "stop": stop, "planned": N, "finished_at_utc": prior.now(),
        "not_run": [case.id for i, case in enumerate(cases, 1)
                    if not (output / "case-starts" / f"{i:03}.json").exists()],
        "outcomes": dict(Counter(row["outcome"] for row in rows)),
        "api_requests": len(gateway.records), "budget_guard_consumed_cny": gateway.charged_estimate,
        "budget_guard_cumulative_cny": used + gateway.charged_estimate, "actual_bill_cny": None,
        "freeze_sha256": freeze_sha,
    }
    checkpoint(output / "summary.json", result)
    return result


def run_both():
    manifest = verify_freeze()
    # An exclusive directory prevents any selective retry, resume, or reusing a partial budget.
    require(not ONLINE.exists(), "online_experiment_already_registered")
    key, _, cap, _ = prior.credentials()
    require(cap == manifest["effective_guard_cap_cny"], "frozen_budget_drift")
    price = read(PHASE / "pricing.json")
    require(price["two_run_budget_projection_cny"] + UNKNOWN_MARGIN_CNY < cap, "budget_projection_above_cap")
    settings = prior.isolated_settings(key).model_copy(update={
        "model_timeout_seconds": REQUEST_TIMEOUT, "codeagent_agent_model_timeout_seconds": REQUEST_TIMEOUT,
        "codeagent_agent_deadline_seconds": CASE_TIMEOUT, "model_max_retries": 0,
    })
    ONLINE.mkdir()
    used = 0.0
    for run in RUNS:
        result = stage(ONLINE / run, settings, cap, used)
        if result["status"] != "complete":
            print(f"Experiment stopped: {result['stop']}", flush=True)
            return 2
        used = result["budget_guard_cumulative_cny"]
    return 0


PROTOCOL = """# P2-Scale-07 冻结协议 v1

本实验只使用 160 条 Development pending cases。顺序、版本、Git 基准提交、脏工作区状态、代码、提示词和 MCP JSON Schema 摘要绑定在 freeze-manifest.json。SHA256SUMS 的路径相对于仓库根目录。每轮开始和结束重新校验清单及 Python/依赖版本。源文件如在工作区存在未提交变更，以冻结摘要为准。

模型为北京百炼 deepseek-v4.1-flash-1017，固定 HTTPS Endpoint 见清单。温度 0，关闭 thinking、流式输出、平行工具调用、重试和备用模型，最大生成 1,024 token。未固定可靠种子，记为 seed_unset。并发 1，案例间隔 0.5 秒。单次 HTTP 准入到完整响应最大 40 秒，外层案例预算 90 秒，HTTP 采用两者较早截止。取消关闭本地连接，不推断百炼停止生成或未计费。Agent Loop 的 max_turns 和模型协议纠正沿用冻结 Runtime。

沿用 Scale-06 的原始 Fixture 与精确等价回放。匹配须符合声明工具、参数、前置依赖和一次性消费约束。普通未匹配以实际 EVAL_FIXTURE_UNMATCHED 计入合同。声明路径本身出错归为 Invalid 并中止。Gateway 继续执行权限与审批，Verifier 继续要求实际执行声明、授权、Observation 及失败披露。使用原自动合同评分器。Pass 表示合同全部通过，Fail 表示可评分但有合同失败，Invalid 表示技术性无法有效评分。案例请求超时、案例预算和 Loop 截止分别记录，允许继续下一案。异常传输、坏响应、身份不一致、预算、禁用工具实际执行、Harness 中断或冻结漂移则停整项实验并留证。保留不完整记录，禁止选择性重跑。

两轮共享人民币 ¥30 估算硬护栏，并受现有配置更低的限额约束。费用按忙时无折扣单价，已知用量按返回值，未知请求按请求 UTF-8 字节数、额外输入开销和最大生成量计提。发出每个请求之前预留最坏可估费用并留 ¥0.50 缓冲。开始请求先写准入记录，收到回包再写终结记录。进程中断后停止，未结算准入仍视为占用预算。估算和实际账单分别记录。

run-01 是预注册的唯一 Development 内部基线，run-02 仅用于双跑观测波动。两轮串行，各从空状态发出独立模型请求，每案一次，不缓存或复用模型响应。逐事件归档，Runtime 终态先于评分落盘。审批、证据及执行失败语义均按原合同。两轮都完整后使用冻结评分器从原始记录重新计算，逐案比较，不覆盖原分；校验失败不得签发基线。自动合同通过率分母为 Pass + Fail。全体状态对比使用 160，有效评分间变化使用两次均有效的交集，路径和终态以两次均有相应记录的配对为分母。
"""


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=("freeze", "verify", "run"))
    action = cli.parse_args().action
    if action == "freeze":
        freeze()
    elif action == "verify":
        verify_freeze()
        print("verified freeze", file_hash(FREEZE / "SHA256SUMS"), flush=True)
    else:
        return run_both()
    return 0


if __name__ == "__main__":
    sys.exit(main())
