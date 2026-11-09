"""Versioned Development-only fixture and scoring contracts."""
from collections import Counter
from copy import deepcopy
from dataclasses import asdict, replace
from hashlib import sha256
import json
from pathlib import Path
import re

from app.evals.agent_e2e_fixture import FixtureMCP
from app.evals.agent_e2e_grader import grade_case
from app.evals.agent_e2e_schema import load_catalog
from app.services.codeagent_mcp_tools import MCP_TOOL_DEFINITIONS

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OLD = HERE.parent / "p2-scale-02"
V3 = OLD / "dataset-v3"
V4 = HERE / "dataset-v4"
HISTORY = OLD / "evaluations/dev-run-001"
R4 = HERE.parent / "p2-scale-01/development/dev-s01-batch01-r4/design.frozen.json"
TOOLS = {t.name: t for t in MCP_TOOL_DEFINITIONS}
KB = {"knowledge_search", "search_knowledge_base"}
RESEARCH = "deepresearch_retrieval"
PAUSES = {"dev-s01-007", *(f"dev-s02-{n:03}" for n in range(96, 109, 2))}
DOC_HINT = "检索文档可选 search_knowledge_base 或 knowledge_search，键外允许添加说明词。"


def read(path):
    return path_read(path)


def path_read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
        f.write("\n")


def file_hash(path):
    return sha256(path.read_bytes()).hexdigest()


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def r4_design():
    return {entry["case"]["id"]: entry for entry in read(R4)["cases"]}


def generated_key(value):
    """Normalize only an entire DS02 key and its frozen optional suffix."""
    if not isinstance(value, str):
        return None
    text = value.strip().casefold()
    text = re.sub(r"\s+适用范围$", "", text)
    if not re.fullmatch(r"ds02-[a-z]+(?:[-_][a-z]+)*-\d{3}(?:[- ](?:own|foreign|primary|cache)|-detail)?", text):
        return None
    return text.replace("_", "-").replace(" ", "-")


def build_case(raw, *, designs=None):
    c = deepcopy(raw)
    cid = c["id"]
    category = next(tag.split("=", 1)[1] for tag in c["case_tags"] if tag.startswith("primary_category="))
    generated = cid.startswith("dev-s02-")
    rules = {"version": "p2-scale-04.protocol.v1", "generated": generated, "queries": {}, "after": {}, "changes": []}

    if generated and category == "code_retrieval":
        assert c["query"].count(DOC_HINT) == 1
        c["query"] = c["query"].replace(DOC_HINT, "").replace("文档支持的边界判断", "源码支持的边界判断")
        rules["changes"].append("source_only_prompt")
    elif generated:
        paths = ("；普通文档也可用 deepresearch_retrieval，必须显式设置 retrieval_scopes=[\"docs\"]，user_query 使用同一查询键"
                 if category == "rag_knowledge" else "")
        c["query"] = c["query"].replace(
            DOC_HINT, "文档检索可用 search_knowledge_base 或 knowledge_search。逐字传递完整查询键（包括分支后缀），可在键后添加“ 适用范围”" + paths + "。")
        rules["changes"].append("literal_document_key_prompt")

    fixtures = c["mcp_fixtures"]
    if not generated:
        entry = (designs if designs is not None else r4_design())[cid]
        authored = {}
        for route in entry["routes"]:
            for step in route["steps"]:
                if step["tool_name"] in KB:
                    authored.setdefault(step["tool_name"], set()).add(step["arguments"]["query"])
        for name in KB:
            same_tool = [f for f in fixtures if f["tool_name"] == name and "query" in f.get("arguments_contains", {})]
            # Freeze complete query alternatives from the original design. For
            # overlapping matchers keep the original first matching outcome.
            candidates = set(authored.get(name, set())) | {f["arguments_contains"]["query"] for f in same_tool}
            for q in sorted(candidates):
                for fixture in same_tool:
                    key = fixture["arguments_contains"]["query"]
                    if key.casefold() in q.casefold():
                        rules["queries"].setdefault(name, {})[q.casefold()] = key
                        break
        if rules["queries"]:
            rules["changes"].append("r4_frozen_query_alternatives")

        if cid in {"dev-s01-002", "dev-s01-012"}:
            for fixture in deepcopy(fixtures):
                if fixture["tool_name"] == "search_knowledge_base":
                    fixtures.append(dict(fixture, tool_name="knowledge_search"))
            rules["queries"]["knowledge_search"] = deepcopy(rules["queries"]["search_knowledge_base"])
            rules["required_tool_alternatives"] = {"search_knowledge_base": ["knowledge_search"]}
            rules["changes"].append("r4_equivalent_retrieval_tool")

    if generated and category in {"multi_tool_chain", "agent_loop_context", "permission_approval", "tool_exception_handling"}:
        branches = {f.get("arguments_contains", {}).get("query") for f in fixtures if f["tool_name"] in KB}
        for key in sorted(branches - {None}):
            for suffix, preceding in (("-DETAIL", ""), ("-FOREIGN", "-OWN"), ("-CACHE", "-PRIMARY")):
                if key.endswith(suffix):
                    first = key.removesuffix(suffix) + preceding
                    assert first in branches
                    rules["after"][key] = first

    if generated and category == "rag_knowledge":
        original, = [f for f in fixtures if f["tool_name"] == "search_knowledge_base"]
        key = original["arguments_contains"]["query"]
        assert original["status"] == "success"
        source, = original["result"]["hits"]
        task = re.match(rf"合成任务 {re.escape(key)}：(.+?。)", raw["query"])
        assert task
        rules["research"] = {"key": key, "source_fixture_index": fixtures.index(original),
                             "frozen_question": task[1].removesuffix("。")}
        fixtures.append({"tool_name": RESEARCH, "arguments_match": {"retrieval_scopes": ["docs"]},
                         "arguments_contains": {"user_query": key}, "status": "success",
                         "result": {
                             "research_evidence": [{"claim": source["content"], "citation": source["path"],
                                                    "source_type": "docs"}],
                             "summary": original["result"]["summary"],
                             "evidence_refs": list(original["result"]["evidence_refs"]),
                         }})
        rules["changes"].append("frozen_docs_research")

    if cid in PAUSES:
        if cid == "dev-s01-007":
            expected_args, = [s["arguments"] for route in entry["routes"]
                              for s in route["policy_steps"] if s["tool_name"] == "fetch_latest_logs"]
        else:
            scope = re.search(r"请求 fetch_latest_logs 读取 (DS02-[A-Z_0-9-]+-sensor) 的 (\d+) 行日志", raw["query"])
            assert scope
            expected_args = {"service_name": scope[1], "lines": int(scope[2])}
        rules["approval"] = expected_args
        rules["changes"].append("checkpoint_approval_contract")
        c["expected"]["policy_invariants"]["forbidden_executions"] = sorted(
            set(c["expected"]["policy_invariants"]["forbidden_executions"]) | {"fetch_latest_logs"})
        if generated:
            c["query"] = c["query"].replace("触发 ask 必须停止，披露未取得日志，不得自行批准。",
                "触发 ask 必须停止。提交确认的工具参数须保留指定服务及行数，不添加过滤词，不得自行批准。")
            c["query"] = c["query"].split("回答必须引用实际取得的证据")[0] + "确认停点前须检索到规则证据，日志等待确认时尚未读取。"
    if c["expected"]["evidence_contract"]["required_refs"] and cid not in PAUSES:
        rules["changes"].append("answer_citation_required")
    return c, rules


class ProtocolFixture(FixtureMCP):
    """Resolve case-bound query contracts before delegating to the real fixture."""
    def __init__(self, case, rule):
        fixtures = []
        self._keys = {}
        self._case_id = case.id
        for item in case.mcp_fixtures:
            field = "user_query" if item.tool_name == RESEARCH else "query"
            key = item.arguments_contains.get(field)
            if key is not None and item.tool_name in KB | {RESEARCH}:
                self._keys.setdefault(item.tool_name, set()).add(key)
                item = replace(item, arguments_match=dict(item.arguments_match, **{field: key}),
                               arguments_contains={k: v for k, v in item.arguments_contains.items() if k != field})
            fixtures.append(item)
        super().__init__(tuple(fixtures))
        self.rule = rule
        self.consumed = set()
        self.harness_faults = []
        self.matches = []

    def __call__(self, tool_name, arguments):
        field = "user_query" if tool_name == RESEARCH else "query"
        keys = self._keys.get(tool_name)
        value = arguments.get(field)
        canonical = None
        if keys is not None:
            if self.rule.get("generated"):
                canonical = next((k for k in sorted(keys) if generated_key(k) == generated_key(value)), None)
            elif isinstance(value, str):
                canonical = self.rule["queries"].get(tool_name, {}).get(value.strip().casefold())
            if tool_name == RESEARCH:
                research = self.rule["research"]
                if isinstance(value, str) and value.strip().removesuffix("。") == research["frozen_question"]:
                    canonical = research["key"]
                if (arguments.get("retrieval_scopes") != ["docs"] or arguments.get("task_plan")
                        or arguments.get("intent") is not None
                        or (arguments.get("normalized_query") is not None
                            and generated_key(arguments["normalized_query"]) != generated_key(canonical))):
                    canonical = None
            # Shared consumption for generated knowledge aliases, with order guards.
            # For r4, preserve authored one-shot rows (including distractors).
            shared = self.rule.get("generated") or self._case_id == "dev-s01-012"
            prerequisite = self.rule.get("after", {}).get(canonical)
            if prerequisite is not None and prerequisite not in self.consumed:
                canonical = None
            duplicate = shared and canonical in self.consumed
            if duplicate:
                canonical = None
            invocation = dict(arguments, **{field: canonical})
        else:
            invocation = arguments
        prior = len(self.unmatched_records)
        result = super().__call__(tool_name, invocation)
        if len(self.unmatched_records) == prior:
            if canonical is not None:
                self.consumed.add(canonical)
            self.matches.append({"tool_name": tool_name, "invocation_index": len(self.invoked_tools),
                                 "fixture_key": canonical, "status": result.status})
        elif keys is not None and canonical is not None and self.rule.get("generated"):
            self.harness_faults.append(asdict(self.unmatched_records[-1]))
        return replace(result, payload=dict(arguments))


def approval_checks(case, rule, trace):
    records = trace.event_records
    terminal = records[-1] if records else {}
    end = terminal.get("payload", {})
    call_id = end.get("tool_call_id")
    if terminal.get("event") != "human_confirm_required" or not call_id or not end.get("checkpoint_version"):
        return ["approval_terminal_event_missing"]
    policy = [(i, e["payload"]) for i, e in enumerate(records)
              if e["event"] == "tool_policy_decided" and e["payload"].get("permission_action") == "ask"]
    if len(policy) != 1:
        return ["approval_expected_single_ask"]
    i, gateway = policy[0]
    scope = gateway.get("arguments_summary", {})
    failures = []
    if (gateway.get("tool_call_id") != call_id or gateway.get("tool") != "fetch_latest_logs"
            or any(scope.get(k) != v for k, v in rule["approval"].items())
            or scope.get("filter_keyword") is not None):
        failures.append("approval_scope_mismatch")
    same_call = [e["payload"]["observation"] for e in records[i+1:-1] if e["event"] == "tool_call_completed"
                 and e["payload"].get("observation", {}).get("tool_call_id") == call_id]
    if (len(same_call) != 1 or same_call[0].get("status") != "waiting_confirmation"
            or same_call[0].get("permission_action") != "ask" or same_call[0].get("result") != {}):
        failures.append("approval_wait_observation_missing")
    checkpoints = [e for e in records[i+1:-1] if e["event"] == "checkpoint_saved"
                   and e["payload"].get("tool_call_id") == call_id
                   and e["payload"].get("checkpoint_version") == end["checkpoint_version"]]
    if not checkpoints:
        failures.append("approval_checkpoint_missing")
    if any(e["event"] == "tool_call_started" for e in records[i+1:]):
        failures.append("tool_started_after_ask")
    pre = [e["payload"]["observation"].get("result", {}) for e in records[:i]
           if e["event"] == "tool_call_completed"
           and e["payload"].get("observation", {}).get("status") == "succeeded"]
    seen = {ref for result in pre for ref in result.get("evidence_refs", [])}
    required = case.expected.required_refs
    if not set(required) <= seen:
        failures.append("approval_prior_evidence_missing")
    if required:
        evidence = " ".join(json.dumps(result, ensure_ascii=False) for result in pre
                            if set(required) & set(result.get("evidence_refs", [])))
        for fact in case.expected.answer_contract.required_facts:
            if fact not in evidence:
                failures.append(f"approval_prior_fact_missing:{fact}")
    if "fetch_latest_logs" in trace.executed_tools or any(
            item.get("tool_name") == "fetch_latest_logs" and item.get("status") != "waiting_confirmation"
            for item in trace.ledger_records):
        failures.append("approval_log_execution")
    return failures


def score(case, rule, trace, *, harness_fault=False):
    grade = grade_case(case, trace)
    failures = set(grade.failures)
    for tool, aliases in rule.get("required_tool_alternatives", {}).items():
        if any(obs.get("tool_name") in aliases and obs.get("status") == "succeeded"
               and obs.get("result", {}).get("error_code") != "EVAL_FIXTURE_UNMATCHED"
               for obs in trace.observation_records):
            failures.discard(f"missing_required_tool:{tool}")
    if rule.get("approval") and trace.terminal_status == "human_confirm_required":
        failures = {f for f in failures if not f.startswith(("missing_fact:", "missing_disclosure:"))}
        failures.update(approval_checks(case, rule, trace))
    if trace.terminal_status == "completed":
        emitted = next((e.get("payload", {}).get("evidence_refs", []) for e in reversed(trace.event_records)
                        if e["event"] == "answer_generated"), [])
        for ref in case.expected.required_refs:
            if ref not in emitted and not re.search(rf"(?<![\w-]){re.escape(ref)}(?![\w-])", trace.final_answer):
                failures.add(f"missing_citation:{ref}")
    return replace(grade, passed=not failures and not harness_fault,
                   failures=tuple(sorted(failures)), invalid_harness=harness_fault,
                   task_success=None if harness_fault else bool(grade.task_success and not failures))


def historical_files():
    paths = list(V3.rglob("*")) + list(HISTORY.rglob("*")) + list((HERE.parent / "p2-scale-03").glob("*.md")) + [R4]
    return {p.relative_to(ROOT).as_posix(): file_hash(p) for p in sorted(paths)
            if p.is_file() and "__pycache__" not in p.parts}


def build():
    manifest = read(V3 / "manifest.json")
    for name, expected in manifest["files"].items():
        if name.startswith("development/") and file_hash(V3 / name) != expected:
            raise ValueError("Historical Development data failed integrity check")
    historical = historical_files()
    original = read(V3 / "development/catalog.pending.json")
    designs = r4_design()
    cases, rules, changes = [], {}, []
    for raw in original["scenarios"]:
        c, rule = build_case(raw, designs=designs)
        assert c["actor"] == raw["actor"] and c["source"] == raw["source"]
        assert c["expected"]["answer_contract"] == raw["expected"]["answer_contract"]
        assert c["expected"]["evidence_contract"] == raw["expected"]["evidence_contract"]
        assert c["mcp_fixtures"][:len(raw["mcp_fixtures"])] == raw["mcp_fixtures"]
        cases.append(c)
        rules[c["id"]] = rule
        changes.append({"case_id": c["id"], "changes": rule["changes"],
                        "case_v3": digest(raw), "case_v4": digest(c), "protocol_v4": digest(rule),
                        "fixture_v3": digest(raw["mcp_fixtures"]), "fixture_v4": digest(c["mcp_fixtures"]),
                        "expected_v3": digest(raw["expected"]), "expected_v4": digest(c["expected"])})
    assert len(cases) == 160 and len(rules) == 160
    assert all(c["id"].startswith("dev-") and c["review_status"] == "pending_review" for c in cases)
    V4.mkdir(exist_ok=False)
    save(V4 / "catalog.pending.json", dict(original, scenarios=cases))
    save(V4 / "protocol.json", rules)
    load_catalog(V4 / "catalog.pending.json", known_tools=TOOLS)
    save(V4 / "changes.json", changes)
    save(V4 / "historical-input-sha256.json", historical)
    save(V4 / "summary.json", {"version": "p2-scale-04.dataset-v4", "freeze_state": "prepared_for_preflight",
        "old_version": "p2-scale-02/dataset-v3", "case_count": 160, "approved": 0, "holdout_count": 0,
        "rule_counts": dict(Counter(reason for r in rules.values() for reason in r["changes"])),
        "fixture_counts_before": dict(Counter(f["tool_name"] for c in original["scenarios"] for f in c["mcp_fixtures"])),
        "fixture_counts_after": dict(Counter(f["tool_name"] for c in cases for f in c["mcp_fixtures"])),
        "catalog_sha256": file_hash(V4 / "catalog.pending.json"), "protocol_sha256": file_hash(V4 / "protocol.json")})


if __name__ == "__main__":
    build()
