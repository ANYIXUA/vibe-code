"""Offline reconciliation for the frozen Scale-07 Development experiment."""

from collections import Counter, defaultdict
from datetime import datetime
from hashlib import sha256
import json
import math
from pathlib import Path
from statistics import mean


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
RUN_NAMES = ("run-01", "run-02")
OUTCOMES = ("Pass", "Fail", "Invalid")
LIMIT_CNY = 30


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, content):
    with path.open("x", encoding="utf-8", newline="\n") as output:
        output.write(content)


def write_json(path, value):
    write(path, json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def reference(path):
    return {"path": path.relative_to(ROOT).as_posix(), "sha256": sha256(path.read_bytes()).hexdigest()}


def timestamp(value):
    time = datetime.fromisoformat(value)
    require(time.tzinfo is not None, "missing timezone in recorded UTC timestamp")
    return time


def archived_body(record, name):
    body = record.get(f"{name}_body_utf8")
    digest = record.get(f"{name}_sha256")
    if body is None:
        require(digest is None, f"{name}_sha256 without archived body")
        return None
    require(isinstance(body, str) and sha256(body.encode("utf-8")).hexdigest() == digest, f"{name}_sha256 mismatch")
    return body


def provider_tokens(response):
    usage = response.get("usage") if isinstance(response, dict) else None
    if not isinstance(usage, dict):
        return None
    prompt = usage.get("prompt_tokens", usage.get("input_tokens"))
    completion = usage.get("completion_tokens", usage.get("output_tokens"))
    if any(type(value) is not int or value < 0 for value in (prompt, completion)):
        return None
    total = usage.get("total_tokens")
    if total is not None and (type(total) is not int or total != prompt + completion):
        return None
    return [prompt, completion]


def verify_http_exchange(start, terminal, model_config):
    for key in (
        "case_id", "exchange", "logical_call", "attempt", "endpoint", "started_at_utc",
        "request_body_utf8", "request_sha256", "reserved_cny",
    ):
        require(key in start and start[key] == terminal.get(key), f"HTTP start/terminal {key} mismatch")
    require(start.get("response_complete") is False, "HTTP start already has a completed response")
    require(terminal["endpoint"] == model_config["endpoint"], "HTTP endpoint mismatch")
    require(terminal["attempt"] == 1, "unexpected transport retry")
    require(timestamp(terminal["started_at_utc"]) <= timestamp(terminal["finished_at_utc"]), "HTTP clock order mismatch")
    require(math.isfinite(terminal["latency_ms"]) and terminal["latency_ms"] >= 0, "invalid HTTP latency")
    request = json.loads(archived_body(terminal, "request"))
    require(request.get("model") == model_config["model"] and request.get("stream") is False, "request model/stream mismatch")
    for key in ("temperature", "enable_thinking"):
        if key in model_config:
            require(request.get(key) == model_config[key], f"request parameter {key} mismatch")
    if "max_tokens" in model_config:
        limit = request.get("max_tokens")
        require(type(limit) is int and 0 < limit <= model_config["max_tokens"], "request max_tokens exceeds frozen ceiling")
    if "request" in terminal:
        require(terminal["request"] == request, "parsed request differs from archived request body")
    for key in ("deadline_kind", "wall_limit_seconds"):
        if key in start or key in terminal:
            require(start.get(key) == terminal.get(key), f"HTTP start/terminal {key} mismatch")
    if "tools" in request:
        require(request.get("tool_choice") == "auto", "tool choice mismatch")
        require(request.get("parallel_tool_calls") is False, "parallel tool call setting mismatch")
    require("seed" not in request, "unexpected seed in request")
    require(type(terminal.get("response_complete")) is bool, "invalid HTTP response completeness flag")
    body = archived_body(terminal, "response")
    if not terminal["response_complete"]:
        require(terminal.get("known_usage") is None, "known_usage attached to incomplete response")
        return None
    require(body is not None, "missing completed HTTP body")
    try:
        response = json.loads(body)
    except ValueError:
        require(terminal.get("failure") and terminal.get("known_usage") is None, "unclassified malformed HTTP body")
        return None
    require(terminal.get("known_usage") == provider_tokens(response), "known_usage differs from raw provider body")
    if "response" in terminal:
        require(terminal["response"] == response, "parsed response differs from archived response body")
    if terminal.get("status") == 200 and not terminal.get("failure"):
        require(isinstance(response, dict) and response.get("model") == terminal.get("returned_model") == model_config["model"],
                "complete HTTP 200 returned an unexpected model")
        require(isinstance(response.get("choices"), list) and bool(response["choices"]), "missing response choices")
    if isinstance(response, dict):
        headers = terminal.get("response_headers") or {}
        request_id = (headers.get("x-request-id") or headers.get("x-dashscope-request-id")
                      or headers.get("request-id") or response.get("request_id") or response.get("id"))
        require(terminal.get("request_id") == request_id, "archived request_id differs from HTTP header/body")
    return response


def verify_case_trace(case_id, raw, journal, http):
    trace = raw["trace"]
    require(trace["case_id"] == case_id, "trace case_id mismatch")
    require(journal and trace["event_records"] == journal, "Runtime journal diverges from stored event records")
    require(trace["events"] == [event["event"] for event in journal], "trace event index mismatch")
    require(trace["terminal_status"] == journal[-1]["event"], "terminal event mismatch")
    reason = journal[-1]["payload"].get("stop_reason")
    require(not reason or trace["stop_reason"] == reason, "terminal stop reason mismatch")
    observations = [
        e["payload"]["observation"] for e in journal
        if e["event"] == "tool_call_completed" and isinstance(e["payload"].get("observation"), dict)
    ]
    require(trace["observation_records"] == observations, "Observation ledger differs from Runtime events")
    started = [e["payload"]["tool"] for e in journal if e["event"] == "tool_call_started" and e["payload"].get("tool")]
    require(trace["attempted_tools"] == started, "attempted tool list differs from Runtime events")
    policies = [
        e["payload"]["permission_action"] for e in journal
        if e["event"] == "tool_policy_decided" and e["payload"].get("permission_action")
    ]
    require(trace["policy_actions"] == policies, "Gateway action list differs from Runtime events")
    ledger = Counter((row["request_hash"], row["provider_attempt"]) for row in trace["model_call_records"])
    exchanges = Counter((row["request_sha256"], row["attempt"]) for row in http)
    require(not (exchanges - ledger), "HTTP request missing corresponding model accounting record")
    accounted_responses = Counter(
        (row["request_hash"], row["response_hash"])
        for row in trace["model_call_records"] if row.get("response_hash")
    )
    raw_responses = Counter()
    for row in http:
        if row.get("response_complete") and row.get("response_body_utf8"):
            try:
                parsed = json.loads(row["response_body_utf8"])
            except ValueError:
                continue
            digest = sha256(json.dumps(parsed, sort_keys=True).encode()).hexdigest()
            raw_responses[(row["request_sha256"], digest)] += 1
    require(not (accounted_responses - raw_responses), "model accounting response missing corresponding HTTP body")


def tool_path(events):
    path = []
    for event in events:
        data = event["payload"]
        if event["event"] == "tool_call_started":
            path.append(["start", data["tool"]])
        elif event["event"] == "tool_policy_decided":
            path.append(["policy", data["tool"], data["permission_action"], data.get("arguments_summary")])
        elif event["event"] == "tool_call_completed" and isinstance(data.get("observation"), dict):
            observed = data["observation"]
            path.append(["observation", observed["tool_name"], observed["status"], observed.get("error_code")])
    return path


def ratio(count, denominator):
    return {"count": count, "denominator": denominator, "rate": count / denominator if denominator else None}


def paired_analysis(order, left, right):
    buckets = dict.fromkeys(("both_pass", "only_run_01_pass", "only_run_02_pass", "neither_pass"), 0)
    matrix = {state: dict.fromkeys(OUTCOMES, 0) for state in OUTCOMES}
    changed_valid = path_changed = terminal_changed = both_valid = 0
    rows = []
    for case_id in order:
        first, second = left[case_id], right[case_id]
        a, b = first["outcome"], second["outcome"]
        matrix[a][b] += 1
        pass_bucket = {(True, True): "both_pass", (True, False): "only_run_01_pass",
                       (False, True): "only_run_02_pass", (False, False): "neither_pass"}
        buckets[pass_bucket[a == "Pass", b == "Pass"]] += 1
        valid = a != "Invalid" and b != "Invalid"
        both_valid += valid
        changed_valid += valid and a != b
        path_mismatch = first["path"] != second["path"]
        terminal_mismatch = first["terminal"] != second["terminal"]
        path_changed += path_mismatch
        terminal_changed += terminal_mismatch
        rows.append({
            "case_id": case_id, "state_mismatch": a != b, "both_valid": valid, "tool_path_mismatch": path_mismatch,
            "terminal_mismatch": terminal_mismatch,
            "absolute_latency_delta_ms": abs(first["duration_ms"] - second["duration_ms"]),
            "run_01": first, "run_02": second,
        })
    ranked = sorted(rows, key=lambda row: (
        row["state_mismatch"], row["terminal_mismatch"], row["tool_path_mismatch"], row["absolute_latency_delta_ms"]
    ), reverse=True)
    return {
        "name": "双跑观测波动（Two-run Observed Variability）",
        "paired_case_count": len(order), "pass_buckets": buckets, "outcome_transition_matrix": matrix,
        "both_valid": both_valid, "pass_fail_change_both_valid": ratio(changed_valid, both_valid),
        "state_mismatch_all_pairs": ratio(len(order) - sum(matrix[state][state] for state in OUTCOMES), len(order)),
        "tool_path_mismatch": ratio(path_changed, len(order)), "terminal_mismatch": ratio(terminal_changed, len(order)),
        "tool_path_signature": "ordered Runtime start, Gateway policy/argument summary, and Observation status/error; volatile IDs excluded",
        "terminal_signature": ["terminal_status", "stop_reason"],
        "largest_deltas": [row["case_id"] for row in ranked[:10]],
        "largest_deltas_ranking": ["outcome change", "terminal change", "tool path change", "absolute latency difference"],
        "pairs": rows,
    }


def ordinal_files(directory, template, count):
    names = [template.format(index) for index in range(1, count + 1)]
    actual = sorted(p.name for p in directory.iterdir() if p.is_file())
    require(actual == names, f"{directory.relative_to(HERE)} missing or unexpected ordinal files")
    return [directory / name for name in names]


def cost(tokens, prices):
    prompt, completion = tokens
    return (prompt * prices["peak_input_per_million"] + completion * prices["peak_output_per_million"]) / 1_000_000


def close_amount(left, right):
    return math.isclose(left, right, rel_tol=0, abs_tol=1e-7)


def scan_http(run_dir, order, model_config, registration, summary, prices):
    count = summary["api_requests"]
    paths = ordinal_files(run_dir / "http", "exchange-{:05}.json", count)
    starts = ordinal_files(run_dir / "http-starts", "exchange-{:05}.json", count)
    by_case = defaultdict(list)
    evidence = []
    ids = set()
    previous_finish = timestamp(registration["started_at_utc"])
    last_logical_call = 0
    stop = timestamp(summary["finished_at_utc"])
    charged = registration["budget_already_reserved_cny"]
    cap = registration["billing_cap_cny"]
    require(0 <= charged <= cap <= LIMIT_CNY, "run registration budget out of bounds")
    for index, (start_path, end_path) in enumerate(zip(starts, paths), 1):
        start, terminal = read(start_path), read(end_path)
        try:
            verify_http_exchange(start, terminal, model_config)
            require(terminal["exchange"] == index, "HTTP exchange ordinal mismatch")
            require(terminal["case_id"] in order, "HTTP case outside frozen Development")
            require(terminal["logical_call"] > last_logical_call, "reused or out-of-order logical model call")
            last_logical_call = terminal["logical_call"]
            started = timestamp(terminal["started_at_utc"])
            finished = timestamp(terminal["finished_at_utc"])
            require(previous_finish <= started <= finished <= stop, "non-serial HTTP timeline or request outside run")
            previous_finish = finished
            request_id = terminal.get("request_id")
            if request_id is not None:
                require(isinstance(request_id, str) and request_id and request_id not in ids, "duplicate or malformed provider request ID")
                ids.add(request_id)
            reserve = terminal["reserved_cny"]
            require(math.isfinite(reserve) and reserve >= 0 and charged + reserve <= cap + 1e-7,
                    "HTTP admission would exceed budget or has an invalid reserve")
            usage = terminal.get("known_usage")
            charge = cost(usage, prices) if usage is not None else reserve
            require(close_amount(charge, terminal["guard_charge_cny"]), "recorded guard charge differs from recomputation")
            charged += charge
            require(charged <= cap + 1e-7, "settled guard exceeds registered cap")
        except (KeyError, OSError, TypeError, ValueError) as exc:
            raise ValueError(f"{end_path.name}: {exc}") from exc
        by_case[terminal["case_id"]].append(terminal)
        evidence.append({
            "exchange": index, "case_id": terminal["case_id"], "request_id": request_id,
            "response_complete": terminal["response_complete"], "status": terminal.get("status"),
            "failure": terminal.get("failure"), "deadline_kind": terminal.get("deadline_kind"),
            "start_record": reference(start_path), "terminal_record": reference(end_path),
        })
    require(list(by_case) == order, "HTTP evidence does not cover all cases in frozen order")
    require([record["exchange"] for case in order for record in by_case[case]] == list(range(1, len(evidence) + 1)),
            "HTTP exchanges for each case must form a contiguous block")
    require(close_amount(charged, summary["budget_guard_cumulative_cny"]), "run cumulative guard mismatch")
    require(close_amount(charged - registration["budget_already_reserved_cny"], summary["budget_guard_consumed_cny"]),
            "run guard consumption mismatch")
    return by_case, ids, evidence


def latency_summary(samples):
    ordered = sorted(samples)
    return {
        "count": len(ordered), "mean": mean(ordered), "quantile": "nearest rank",
        "p50": ordered[math.ceil(0.50 * len(ordered)) - 1],
        "p95": ordered[math.ceil(0.95 * len(ordered)) - 1],
    }


def run_metrics(views, by_case, summary, prices):
    outcomes = Counter(row["outcome"] for row in views.values())
    scored = outcomes["Pass"] + outcomes["Fail"]
    http = [record for rows in by_case.values() for record in rows]
    known = [row["known_usage"] for row in http if row.get("known_usage") is not None]
    prompt = sum(row[0] for row in known)
    completion = sum(row[1] for row in known)
    return {
        "cases": len(views), **{key: outcomes[key] for key in OUTCOMES},
        "effective_cases": scored, "contract_pass": ratio(outcomes["Pass"], scored),
        "invalid_reasons": dict(Counter(row["invalid_reason"] for row in views.values() if row["outcome"] == "Invalid")),
        "fixture_unmatched": sum(row["unmatched"] for row in views.values()),
        "fixture_unmatched_cases": sum(row["unmatched"] > 0 for row in views.values()),
        "fixture_unmatched_reasons": dict(Counter(reason for row in views.values() for reason in row["unmatched_reasons"])),
        "verifier_rejected_cases": sum(row["verifier_rejections"] > 0 for row in views.values()),
        "verifier_rejection_events": sum(row["verifier_rejections"] for row in views.values()),
        "tools": {key: sum(row[key] for row in views.values()) for key in ("attempted", "executed", "matched")},
        "gateway_actions": dict(Counter(action for row in views.values() for action in row["gateway_actions"])),
        "case_latency_ms": latency_summary([row["duration_ms"] for row in views.values()]),
        "http_latency_ms": latency_summary([row["latency_ms"] for row in http]),
        "http_requests": len(http),
        "http_complete_responses": sum(row["response_complete"] for row in http),
        "http_statuses": dict(Counter(str(row.get("status") or "missing") for row in http)),
        "http_failure_reasons": dict(Counter(row["failure"] for row in http if row.get("failure"))),
        "known_input_tokens": prompt, "known_output_tokens": completion, "known_total_tokens": prompt + completion,
        "unknown_usage_requests": len(http) - len(known),
        "estimated_cny_from_known_usage": cost((prompt, completion), prices),
        "budget_guard_consumed_cny": summary["budget_guard_consumed_cny"],
        "budget_guard_cumulative_cny": summary["budget_guard_cumulative_cny"],
        "actual_bill_cny": None,
    }


def case_view(fresh, raw, trace_path):
    trace = raw["trace"]
    events = trace["event_records"]
    unmatched = trace["fixture_unmatched_records"]
    return {
        **{key: fresh[key] for key in (
            "outcome", "invalid_reason", "duration_ms", "http_exchanges",
            "attempted", "executed", "matched", "gateway_actions",
        )},
        "trace_path": trace_path.relative_to(HERE).as_posix(),
        "path": tool_path(events), "terminal": [trace["terminal_status"], trace["stop_reason"]],
        "unmatched": len(unmatched), "unmatched_reasons": [item.get("mismatch_reason", "unknown") for item in unmatched],
        "verifier_rejections": sum(event["event"] == "verification_failed" for event in events),
    }


def audit_run(run_dir, cases, rules, manifest, score_raw, freeze_sha):
    order = manifest["planned_case_ids"]
    prices = manifest["pricing"]["unit_prices_cny_per_million"]
    model_config = manifest["model_config"]
    reg_path, summary_path = run_dir / "registration.json", run_dir / "summary.json"
    registration, summary = read(reg_path), read(summary_path)
    require(registration["planned_case_ids"] == order and registration["repeat"] == 1
            and registration["mode"] == "development", "registration differs from preregistration")
    require(registration["model_config"] == model_config and registration["freeze_sha256"] == freeze_sha
            and summary["freeze_sha256"] == freeze_sha, "run freeze digest or configuration mismatch")
    require(summary["status"] == "complete" and summary["stop"] is None and summary["planned"] == len(order)
            and summary["not_run"] == [], "run did not complete the frozen Development cohort")
    by_case, ids, exchange_evidence = scan_http(run_dir, order, model_config, registration, summary, prices)
    trace_paths = ordinal_files(run_dir / "traces", "{:03}.json", len(order))
    score_paths = ordinal_files(run_dir / "scores", "{:03}.json", len(order))
    start_paths = ordinal_files(run_dir / "case-starts", "{:03}.json", len(order))
    event_root = run_dir / "events"
    require(sorted(p.name for p in event_root.iterdir()) == [f"{i:03}" for i in range(1, len(order) + 1)],
            "case event journal directory mismatch")
    rows = []
    views = {}
    prior_case_finish = timestamp(registration["started_at_utc"])
    for index, (case, trace_path, score_path, start_path) in enumerate(zip(cases, trace_paths, score_paths, start_paths), 1):
        row = {
            "case_id": case.id, "ordinal": index, "trace": reference(trace_path),
            "online_score": reference(score_path), "start": reference(start_path),
        }
        rows.append(row)
        try:
            case_start = read(start_path)
            http = by_case[case.id]
            require(case_start["case_id"] == case.id and case_start["index"] == index
                    and case_start["first_expected_exchange"] == http[0]["exchange"], "case start/first HTTP mismatch")
            require(prior_case_finish <= timestamp(case_start["started_at_utc"]) <= timestamp(http[0]["started_at_utc"]),
                    "case start chronology mismatch")
            prior_case_finish = timestamp(http[-1]["finished_at_utc"])
            raw, online = read(trace_path), read(score_path)
            journal_paths = ordinal_files(event_root / f"{index:03}", "{:05}.json", len(raw["trace"]["event_records"]))
            verify_case_trace(case.id, raw, [read(path) for path in journal_paths], http)
            fresh = json.loads(json.dumps(score_raw(case, rules[case.id], raw, http), allow_nan=False))
            require(fresh["case_id"] == case.id and fresh["outcome"] in OUTCOMES, "invalid scorer output")
            row.update({
                "fresh": fresh, "online_outcome": online.get("outcome"),
                "event_journal_records": len(journal_paths),
                "score_differences": {
                    field: {"online": online.get(field), "offline": fresh.get(field),
                            "online_has_key": field in online, "offline_has_key": field in fresh}
                    for field in sorted(online.keys() | fresh.keys())
                    if online.get(field) != fresh.get(field) or (field in online) != (field in fresh)
                },
            })
            views[case.id] = case_view(fresh, raw, trace_path)
        except (KeyError, OSError, TypeError, ValueError) as exc:
            row["evidence_error"] = str(exc)
    reconciled = sum("evidence_error" not in row and not row.get("score_differences") for row in rows)
    metrics = run_metrics(views, by_case, summary, prices) if reconciled == len(order) else None
    if metrics:
        require(dict(Counter(row["outcome"] for row in views.values())) == summary["outcomes"], "run summary outcome totals mismatch")
    report = {
        "run": run_dir.name, "registration": reference(reg_path), "summary": reference(summary_path),
        "model_api_requests_during_rescore": 0, "planned_case_count": len(order),
        "reconciled_cases": reconciled, "discrepancy_count": len(order) - reconciled,
        "http_integrity": exchange_evidence, "cases": rows, "metrics": metrics,
    }
    return report, views, ids, registration, summary


def formatted_rate(metric):
    count, denominator, rate = (metric[key] for key in ("count", "denominator", "rate"))
    return f"{count}/{denominator} ({rate:.2%})" if rate is not None else f"{count}/{denominator}（无有效分母）"


def final_report(manifest, freeze_sha, reports, paired):
    left, right = (item["metrics"] for item in reports)
    m = manifest["model_config"]
    pair_count = paired["paired_case_count"]
    table = [
        ("Development 案例", "cases"), ("Pass", "Pass"), ("Fail", "Fail"), ("Invalid", "Invalid"),
        ("有效案例", "effective_cases"), ("自动合同通过率", "contract_pass"), ("Fixture unmatched 次数", "fixture_unmatched"),
        ("Verifier 拒绝案例数", "verifier_rejected_cases"), ("Verifier 拒绝事件数", "verifier_rejection_events"),
        ("HTTP 请求数", "http_requests"), ("完整 HTTP 回包", "http_complete_responses"),
        ("已知输入 Token", "known_input_tokens"), ("已知输出 Token", "known_output_tokens"),
        ("已知 Token 合计", "known_total_tokens"), ("用量未知的 HTTP 请求", "unknown_usage_requests"),
        ("已知用量估算费用（元）", "estimated_cny_from_known_usage"), ("本轮预算计入（元）", "budget_guard_consumed_cny"),
    ]
    lines = [
        "# P2-Scale-07 Development 内部正式冻结基线", "",
        f"Development 内部冻结基线可报告。按预注册采用 Run-01，自动合同通过率为 **{formatted_rate(left['contract_pass'])}**。",
        f"Run-01 有 {left['Invalid']} 条 Invalid。两轮各执行冻结的 {pair_count} 条 Development，离线逐案重评分 "
        f"{2 * pair_count}/{2 * pair_count} 与在线评分完全一致。", "",
        "## 冻结与独立核验", "",
        f"北京百炼使用 `{m['model']}`，`seed_unset`，请求墙钟上限 {m['request_wall_timeout_seconds']} 秒，"
        f"案例上限 {m['case_wall_budget_seconds']} 秒，串行执行，传输重试为零。"
        f"两轮登记与总结均绑定同一冻结校验清单，其 SHA-256 为 `{freeze_sha}`。"
        " [冻结协议](freeze/freeze-protocol.md) · [冻结清单](freeze/freeze-manifest.json) · "
        "[冻结 SHA-256](freeze/SHA256SUMS)", "",
        "离线复算核对了 HTTP 起止档、请求及响应哈希、可用请求 ID、用量、模型账本、逐条 Runtime 日志与整案轨迹。"
        "两轮可用请求 ID 互不重叠。无请求 ID 的超时由独立的请求起止档和时间线核验。"
        " [重评分汇总](offline-rescore/summary.json) · [Run-01 逐案](offline-rescore/run-01.json) · "
        "[Run-02 逐案](offline-rescore/run-02.json)", "",
        "## 两轮运行", "",
        "| 指标 | Run-01 | Run-02 |", "| --- | ---: | ---: |",
    ]
    for label, key in table:
        values = (left[key], right[key])
        if key == "contract_pass":
            display = [formatted_rate(v) for v in values]
        elif key.endswith("_cny") or key.startswith("estimated_cny"):
            display = [f"¥{v:.6f}" for v in values]
        else:
            display = [f"{v:,}" for v in values]
        lines.append(f"| {label} | {display[0]} | {display[1]} |")
    for name, key in (("平均", "mean"), ("P50", "p50"), ("P95", "p95")):
        lines.append(f"| 案例延迟 {name} | {left['case_latency_ms'][key] / 1000:.3f} 秒 | {right['case_latency_ms'][key] / 1000:.3f} 秒 |")
    lines.extend(["",
        f"- Run-01 Invalid {json.dumps(left['invalid_reasons'], ensure_ascii=False)}。"
        f"Run-02 Invalid {json.dumps(right['invalid_reasons'], ensure_ascii=False)}。",
        "- 通过率的分母为 Pass + Fail。延迟统计覆盖两轮各自有完整轨迹的全部案例，分位数取最近秩。",
        f"- 工具尝试／执行／Fixture 命中为 Run-01 {left['tools']['attempted']}／{left['tools']['executed']}／"
        f"{left['tools']['matched']}，Run-02 {right['tools']['attempted']}／{right['tools']['executed']}／"
        f"{right['tools']['matched']}。Gateway 动作与 Fixture 错配原因见重评分汇总。",
        f"- 两轮估算费用护栏计入 ¥{right['budget_guard_cumulative_cny']:.6f}，含未知用量预留。"
        "实际账单未取得。", "",
        "## 双跑观测波动（Two-run Observed Variability）", "",
        "| 配对指标 | 结果 |", "| --- | ---: |",
    ])
    labels = {
        "both_pass": "两次均 Pass", "only_run_01_pass": "仅 Run-01 Pass",
        "only_run_02_pass": "仅 Run-02 Pass", "neither_pass": "两次均未 Pass",
    }
    for key, value in paired["pass_buckets"].items():
        lines.append(f"| {labels[key]} | {value}/{pair_count} |")
    lines.append(f"| 两次均有效评分 | {paired['both_valid']}/{pair_count} |")
    for label, key in (
        ("Pass／Fail 状态变化（仅两次均有效）", "pass_fail_change_both_valid"),
        ("整体状态不一致（含 Invalid）", "state_mismatch_all_pairs"),
        ("工具调用路径不一致", "tool_path_mismatch"), ("终态不一致", "terminal_mismatch"),
    ):
        lines.append(f"| {label} | {formatted_rate(paired[key])} |")
    lines.extend(["",
        "工具路径比较运行时记录的工具启动、Gateway 动作与参数摘要、Observation 状态与错误码序列，排除调用 ID。"
        "终态比较 Runtime 终态和停止原因。含 Invalid 的路径按实际观测前缀参与比较。"
        "两次独立运行给出观测差异。 [逐案配对与状态迁移矩阵](paired-analysis.json)", "",
        "### 变化最明显的案例", "",
        "| 案例 | Run-01 结果／停止原因 | Run-02 结果／停止原因 | 路径变化 | 延迟差 |",
        "| --- | --- | --- | --- | ---: |",
    ])
    all_pairs = {row["case_id"]: row for row in paired["pairs"]}
    for case_id in paired["largest_deltas"]:
        row = all_pairs[case_id]
        first, second = (row[key] for key in ("run_01", "run_02"))
        status = [f"[{r['outcome']}／{r['terminal'][1]}]({r['trace_path']})" for r in (first, second)]
        changed = "有" if row["tool_path_mismatch"] else "无"
        lines.append(f"| {case_id} | {status[0]} | {status[1]} | {changed} | {row['absolute_latency_delta_ms'] / 1000:.3f} 秒 |")
    lines.extend(["",
        "优先列状态变化、终态变化和工具路径变化，最后按两轮案例延迟绝对差排序。", "",
        "## 已知边界", "",
        "- 运行经过真实 AgentRuntime、ToolPolicyGateway 和 Verifier，工具返回来自合成 Fixture。"
        "评测范围是冻结 Development 的自动合同。",
        "- Verifier 仍受自然语言声明检测覆盖限制。历史离线调查保留来源归属和元数据等已知残余风险。"
        " [离线根因与修复](phase-offline/根因与修复报告.md)",
        "- 提供方未暴露可复现的 seed。两轮数值按预注册角色报告。",
        "- 正式人工 Gold `approved=0`。正式成功率 `not_measured`。独立 Holdout `not_run`。"
        "真实自由文本语义准确率 `not_verified`。相对历史 Qwen 的性能提升 `not_comparable`。",
        "- 可引用的工程和评测量化措辞见 [简历量化指标](简历量化指标.md)。", "",
    ])
    return "\n".join(lines)


def resume_metrics(reports, paired):
    first, second = (item["metrics"] for item in reports)
    pair_count = paired["paired_case_count"]
    return "\n".join([
        "# P2-Scale-07 简历量化指标", "",
        "## 可引用", "",
        f"- 构建并冻结覆盖 {pair_count} 条合成 Development 案例的 Agent E2E 评测。"
        f"同一百炼模型独立双跑，归档 {first['http_requests'] + second['http_requests']:,} 次 HTTP 交换，"
        f"使用冻结合同离线独立重评分 {2 * pair_count} 条，在线与离线结果 {2 * pair_count}/{2 * pair_count} 完全一致。",
        f"- 预注册 Run-01 在冻结 Development 的自动合同通过率为 {formatted_rate(first['contract_pass'])}，"
        f"{first['Invalid']} 条技术 Invalid。含 Invalid 的双跑状态观测差异为 "
        f"{formatted_rate(paired['state_mismatch_all_pairs'])}。",
        f"- 两轮已知用量合计估算 ¥{first['estimated_cny_from_known_usage'] + second['estimated_cny_from_known_usage']:.6f}，"
        f"计入未知预留的估算护栏累计 ¥{second['budget_guard_cumulative_cny']:.6f}。"
        "引用时保留估算口径。",
        "", "## 缺少测量依据的指标", "",
        "- 正式人工 Gold 数量、独立 Holdout 或生产场景成功率。",
        "- 自由文本语义准确率、历史 Qwen 对照提升、双跑统计置信区间或稳定性保证。",
        "- 实际支付费用或提供方未来版本下的同等表现。", "",
    ])


def main():
    run_dirs = [HERE / "online" / name for name in RUN_NAMES]
    for directory in run_dirs:
        path = directory / "summary.json"
        require(path.is_file() and read(path).get("status") == "complete", f"{directory.name} requires a complete online run")
    # Import the frozen scorer and catalog in a fresh process after both online runs.
    from experiment import cases_and_rules, score_raw, verify_freeze

    manifest = verify_freeze()
    cases, rules = cases_and_rules()
    order = manifest["planned_case_ids"]
    require(len(order) == len(set(order)) == 160 and [case.id for case in cases] == order, "frozen Development order mismatch")
    sha_path = HERE / "freeze" / "SHA256SUMS"
    freeze_sha = reference(sha_path)["sha256"]
    output = HERE / "offline-rescore"
    output.mkdir(exist_ok=False)
    audits = []
    issues = []
    for directory in run_dirs:
        try:
            audit = audit_run(directory, cases, rules, manifest, score_raw, freeze_sha)
        except (KeyError, OSError, TypeError, ValueError) as exc:
            issues.append({"run": directory.name, "evidence_error": str(exc)})
            continue
        report = audit[0]
        write_json(output / f"{directory.name}.json", report)
        if report["discrepancy_count"]:
            issues.append({"run": directory.name, "case_discrepancies": report["discrepancy_count"]})
        audits.append(audit)
    if len(audits) == 2:
        first, second = audits
        if first[2] & second[2]:
            issues.append({"cross_run_request_id_overlap": sorted(first[2] & second[2])})
        if timestamp(first[4]["finished_at_utc"]) > timestamp(second[3]["started_at_utc"]):
            issues.append({"cross_run_chronology": "run-02 started before run-01 finished"})
        if first[3]["budget_already_reserved_cny"] != 0 or not close_amount(
            first[4]["budget_guard_cumulative_cny"], second[3]["budget_already_reserved_cny"]
        ) or first[3]["billing_cap_cny"] != second[3]["billing_cap_cny"]:
            issues.append({"cross_run_budget": "run-02 guard failed to carry forward run-01 consumption"})
    try:
        require(verify_freeze() == manifest and reference(sha_path)["sha256"] == freeze_sha,
                "freeze drift during offline rescore")
    except (KeyError, OSError, TypeError, ValueError) as exc:
        issues.append({"post_rescore_freeze": str(exc)})
    reports = [audit[0] for audit in audits]
    reconciled = sum(report["reconciled_cases"] for report in reports)
    write_json(output / "summary.json", {
        "status": "all_match" if not issues else "baseline_withheld",
        "planned_cases": 2 * len(order), "reconciled_cases": reconciled, "model_api_requests": 0,
        "issues": issues, "freeze_sha256": freeze_sha,
        "metrics": {report["run"]: report["metrics"] for report in reports},
    })
    require(not issues, "offline evidence or scoring discrepancies; see offline-rescore/summary.json")
    paired = paired_analysis(order, audits[0][1], audits[1][1])
    paired["freeze_sha256"] = freeze_sha
    write_json(HERE / "paired-analysis.json", paired)
    write(HERE / "简历量化指标.md", resume_metrics(reports, paired))
    write(HERE / "最终报告.md", final_report(manifest, freeze_sha, reports, paired))
    write_json(HERE / "development-baseline.json", {
        "status": "reportable", "cohort": "Development", "baseline_run": "run-01",
        "run_02_role": "two_run_observed_variability_only", "frozen_case_count": len(order),
        "freeze_manifest": reference(HERE / "freeze" / "freeze-manifest.json"), "freeze_sha256": freeze_sha,
        "online_offline_score_agreement": ratio(reconciled, 2 * len(order)),
        "metrics": reports[0]["metrics"], "formal_gold_approved": 0, "official_success_rate": "not_measured",
        "independent_holdout": "not_run", "real_free_text_semantic_accuracy": "not_verified",
        "historical_qwen_comparison": "not_comparable",
    })


if __name__ == "__main__":
    main()
