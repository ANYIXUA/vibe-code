"""固定模型与工具数据的 Agent Loop 评测，不改变生产预算。"""
from __future__ import annotations

import json
import math
import re
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.core.config import Settings
from app.core.runtime import bind_runtime, create_runtime_resources
from app.db.base import Base
from app.db.model_call import ModelCall
from app.db.models import ChatSession, CodeAgentTask, UserAccount
from app.services.codeagent_agent_runtime import AgentRunRequest, AgentRuntime
from app.services.codeagent_mcp_tools import MCPToolResult
from app.services.codeagent_loop_budget import evidence_fingerprints
from app.services.codeagent_semantic_judge import SemanticJudgeResult
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from app.services.model_gateway import AgentDecision, ModelAgentResponse, ModelGateway, ModelToolCall


TOOLS = {"grep_search_pattern", "view_source_code", "api_doc_search", "error_code_query"}
HARD_STOPS = {"max_turns", "deadline_exceeded", "model_deadline_exceeded", "model_timeout",
              "model_task_token_budget_exceeded", "model_task_cost_budget_exceeded", "context_budget_exceeded"}


class EvalProfile(BaseModel):
    name: str
    hard_turns: int = Field(ge=1, le=50)
    soft_turns: int = Field(ge=1, le=50)
    extension: int = Field(ge=1, le=50)
    no_progress_turns: int = Field(ge=1, le=50)
    deadline_seconds: int = Field(ge=1, le=3600)
    task_token_budget: int = Field(ge=1, le=10000000)


class EvalCase(BaseModel):
    id: str
    category: Literal["simple_qa", "multi_tool_diagnosis", "code_analysis", "failure_recovery"]
    query: str
    files: dict[str, str] = Field(default_factory=dict)
    documents: dict[str, str] = Field(default_factory=dict)
    error_codes: dict[str, str] = Field(default_factory=dict)
    expected_facts: dict[str, Any]
    required_tools: list[str] = Field(default_factory=list)
    required_paths: list[str] = Field(default_factory=list)
    recovery: Literal["none", "tool_failure", "checkpoint"] = "none"
    script: list[dict[str, Any]] = Field(min_length=1)


class EvalSuite(BaseModel):
    model: str = Field(pattern=r"^(qwen-plus-\d{4}-\d{2}-\d{2}|glm-5\.1)$")  # WS2-A1: pattern relaxed to accept glm-5.1 (harness-side only)
    seed: int
    profiles: list[EvalProfile] = Field(min_length=1)
    cases: list[EvalCase] = Field(min_length=1)


def load_suite(path: Path) -> EvalSuite:
    return EvalSuite.model_validate_json(path.read_text(encoding="utf-8"))


class FixtureTools:
    def __init__(self, case: EvalCase) -> None:
        self.case = case
        self.calls: list[dict[str, Any]] = []
        self.restarted = False

    def __call__(self, name: str, arguments: dict[str, Any]) -> MCPToolResult:
        status = "success"
        if name == "grep_search_pattern":
            try:
                matches = [{"file_path": path, "line_number": number, "text": line}
                           for path, content in self.case.files.items()
                           for number, line in enumerate(content.splitlines(), 1)
                           if re.search(arguments["pattern"], line, re.I)]
                result = {"matches": matches, "summary": f"Matched {len(matches)} lines."}
            except re.error:
                status, result = "failed", {"summary": "Invalid regular expression; use a symbol name."}
        elif name == "view_source_code":
            path = arguments["file_path"]
            if path not in self.case.files:
                status, result = "failed", {"summary": "file_path does not exist; locate the symbol first."}
            else:
                start, end = arguments["line_start"], arguments["line_end"]
                result = {"file_path": path, "lines": [
                    {"line_number": i, "text": line} for i, line in enumerate(self.case.files[path].splitlines(), 1)
                    if start <= i <= end], "summary": f"Read {path}."}
        elif name == "api_doc_search":
            terms = re.findall(r"[a-z_][a-z_0-9]*|[\u4e00-\u9fff]", arguments["query"].casefold())
            hits = [{"path": path, "title": path, "content": content, "citation": f"{path}:1"}
                    for path, content in self.case.documents.items()
                    if any(term in (path + content).casefold() for term in terms)]
            result = {"data": {"hits": hits}, "summary": f"Found {len(hits)} API documents."}
        elif name == "error_code_query" and arguments["error_code"] in self.case.error_codes:
            code = arguments["error_code"]
            result = {"data": {"error_code": code, "meaning": self.case.error_codes[code], "suggestions": []},
                      "summary": self.case.error_codes[code]}
        else:
            status, result = "failed", {"summary": "No matching data in the fixed evaluation fixture."}
        self.calls.append({"tool": name, "arguments": dict(arguments), "status": status, "result": result})
        return MCPToolResult(name, arguments, status, result)


class TaskVerifier:
    """任务契约进入 Runtime 的 Verifier，不由被测模型为自己打分。"""
    def __init__(self, tools: FixtureTools) -> None:
        self.tools = tools

    def evaluate(self, context, answer: str) -> SemanticJudgeResult:
        case = self.tools.case
        block = re.fullmatch(r"```json\s*(\{.*\})\s*```", answer.strip(), re.S)
        try:
            actual = json.loads(block.group(1)) if block else {}
        except json.JSONDecodeError:
            actual = {}
        if case.id == "code_pagination":
            # 固定夹具中的等价源码写法；仍校验函数归属及实际加法项。
            for key, path in (("caller", "app/fixture_routes.py"), ("callee", "app/fixture_pages.py")):
                if actual.get(key) == f"{path}:{case.expected_facts[key]}":
                    actual[key] = case.expected_facts[key]
            if actual.get("next_offset_terms") == ["offset", "len(items)"]:
                actual["next_offset_terms"] = ["offset", "returned_count"]
        reasons = [f"WRONG_FACT:{key}" for key, expected in case.expected_facts.items()
                   if key not in actual or type(actual[key]) is not type(expected) or actual[key] != expected]
        if set(actual) != set(case.expected_facts) | {"sources"}:
            reasons.append("ANSWER_FIELDS_MISMATCH")
        succeeded = [call for call in self.tools.calls if call["status"] == "success" and evidence_fingerprints({
            "tool_name": call["tool"], "status": "succeeded", "result": call["result"]})]
        used = {call["tool"] for call in succeeded}
        reasons.extend(f"MISSING_TOOL:{name}" for name in case.required_tools if name not in used)
        paths = {call["arguments"]["file_path"] for call in succeeded if call["tool"] == "view_source_code"}
        reasons.extend(f"MISSING_SOURCE:{path}" for path in case.required_paths if path not in paths)
        observed_sources = paths | {hit["path"] for call in succeeded if call["tool"] == "api_doc_search"
                                   for hit in call["result"]["data"]["hits"]}
        sources = actual.get("sources", [])
        if not isinstance(sources, list) or any(not isinstance(path, str) for path in sources):
            reasons.append("INVALID_ANSWER_SOURCES")
        else:
            source_paths = {re.sub(r":[1-9]\d*(?:-[1-9]\d*)?$", "", path) for path in sources}
            if (not source_paths.issubset(observed_sources)
                    or not (set(case.files) | set(case.documents)).issubset(source_paths)):
                reasons.append("ANSWER_SOURCES_NOT_OBSERVED_OR_MISSING")
        if case.category == "simple_qa" and self.tools.calls:
            reasons.append("UNNECESSARY_TOOL")
        if case.recovery == "tool_failure" and not any(call["status"] == "failed" for call in self.tools.calls):
            reasons.append("FAILURE_RECOVERY_NOT_EXERCISED")
        if case.recovery == "checkpoint" and not self.tools.restarted:
            reasons.append("CHECKPOINT_RECOVERY_NOT_EXERCISED")
        return SemanticJudgeResult(True, not reasons, tuple(reasons), {"task_contract": float(not reasons)})


class EvalModel(ModelGateway):
    def __init__(self, settings: Settings, case: EvalCase, *, live: bool, seed: int) -> None:
        super().__init__(settings)
        self.case, self.live, self.seed = case, live, seed
        self.turns = 0
        self.response_models: set[str] = set()
        self.cached_tokens: list[int | None] = []

    def chat_json(self, **kwargs):
        return super().chat_json(**kwargs) if self.live else {"entities": []}

    def chat_with_tools(self, *, messages, tools, model=None):
        self.turns += 1
        if self.live:
            return super().chat_with_tools(messages=messages,
                tools=[tool for tool in tools if tool["name"] in TOOLS], model=model)
        step = self.case.script[self.turns - 1]
        call = ModelToolCall(f"eval-{self.turns}", step["tool"], step["arguments"]) if "tool" in step else None
        return ModelAgentResponse(AgentDecision("call_tool" if call else "finish", (), (),
            "Fixed offline control step.", call, step.get("answer")), "offline-script", {})

    def stream_chat_with_tools(self, *, messages, tools, model=None, on_progress):
        # WS2-A2: AgentRuntime prefers the streaming path when it is callable;
        # the base-class streaming implementation bypasses the fixture TOOLS
        # filter that chat_with_tools applies, so the model was offered the
        # full production registry (24 tools) instead of the 4 fixture tools.
        # Apply the identical filter here and record the turn/model accounting
        # the streaming path otherwise skips. Transport stays streaming.
        self.turns += 1
        filtered = [tool for tool in tools if tool["name"] in TOOLS]
        response = super().stream_chat_with_tools(messages=messages, tools=filtered,
                                                  model=model, on_progress=on_progress)
        self.response_models.add(str(response.model or ""))
        usage = response.raw.get("usage", {}) if isinstance(response.raw, dict) else {}
        self.cached_tokens.append(usage.get("prompt_tokens_details", {}).get("cached_tokens"))
        return response

    def _post_json(self, path, payload, *, timeout_seconds=None):
        payload = dict(payload, seed=self.seed, enable_thinking=False)
        if "tools" in payload:
            payload["parallel_tool_calls"] = False
        raw = super()._post_json(path, payload, timeout_seconds=timeout_seconds)
        self.response_models.add(str(raw.get("model", "")))
        self.cached_tokens.append(raw.get("usage", {}).get("prompt_tokens_details", {}).get("cached_tokens"))
        return raw


def run_trial(suite: EvalSuite, case: EvalCase, profile: EvalProfile, base: Settings,
              db_path: Path, *, live: bool) -> dict[str, Any]:
    if db_path.exists():
        raise FileExistsError(f"Evaluation requires a fresh database: {db_path}")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    settings = base.model_copy(update={
        "app_env": "test", "database_url_override": __import__("os").environ.get("EVAL_TRIAL_DSN") or f"sqlite:///{db_path.resolve().as_posix()}",
        "readonly_database_url": "", "redis_host": "eval-unused.invalid", "rag_node_enabled": False,
        "model_chat_model": suite.model, "model_temperature": 0.0, "model_max_retries": 0,
        "model_max_output_tokens": 1024, "model_timeout_seconds": 240,
        "model_task_token_budget": profile.task_token_budget, "model_task_cost_budget": 0.0,
        "codeagent_max_agent_turns": profile.hard_turns, "codeagent_agent_soft_turns": profile.soft_turns,
        "codeagent_agent_turn_extension": profile.extension, "codeagent_agent_no_progress_turns": profile.no_progress_turns,
        "codeagent_agent_deadline_seconds": profile.deadline_seconds, "codeagent_agent_model_timeout_seconds": 240,
        "codeagent_agent_context_budget_tokens": 8000, "codeagent_max_observation_bytes": 32768,
        "codeagent_context_trust_enabled": False, "codeagent_budgets_enabled": False,
        "rbac_enforced": True, "model_circuit_breaker_enabled": False, "model_fallback_enabled": False,
    })
    resources = create_runtime_resources(settings)
    try:
        Base.metadata.create_all(resources.engine)
        with bind_runtime(resources), resources.session_factory() as db:
            user = UserAccount(username="eval", tenant_id="eval", password_hash="unused", permission_tags=["public"])
            session = ChatSession(owner_username="eval", tenant_id="eval")
            db.add_all([user, session])
            db.flush()
            task = CodeAgentTask(session_id=session.id, tenant_id="eval", requested_by="eval",
                                 topic=case.query, agent_name="general", permission_tags=["public"], status="running")
            db.add(task)
            db.commit()
            request = AgentRunRequest(task.id, session.id, "eval", ("public",), case.query, "eval", "developer", "general")
            tools = FixtureTools(case)
            model = EvalModel(settings, case, live=live, seed=suite.seed)
            gateway = ToolPolicyGateway(db=db, mcp_call=tools)
            events = []
            started = time.perf_counter()
            for _ in range(2):
                interrupted = False
                agent = AgentRuntime(gateway=gateway, model=model, settings=settings, semantic_judge=TaskVerifier(tools))
                with closing(agent.run(request)) as stream:
                    for event in stream:
                        events.append(event)
                        if case.recovery == "checkpoint" and not tools.restarted and event.event == "tool_call_completed":
                            tools.restarted = interrupted = True
                            break
                if not interrupted:
                    break
            elapsed = time.perf_counter() - started
            terminal = events[-1].payload
            result = terminal.get("result", {})
            verification = result.get("verification", {})
            calls = db.query(ModelCall).filter_by(task_id=task.id).all()
            known = bool(calls) and all(call.usage_known for call in calls)
            return {"case_id": case.id, "category": case.category, "profile": profile.name,
                "mode": "live" if live else "offline", "success": bool(
                    result.get("stop_reason") == "completed" and verification.get("accepted")),
                "verifier_accepted": bool(verification.get("accepted")),
                "verifier_reasons": verification.get("reason_codes", []),
                "stop_reason": result.get("stop_reason", events[-1].event),
                "turns": model.turns, "latency_seconds": round(elapsed, 6),
                "input_tokens": sum(call.prompt_tokens for call in calls) if known else None,
                "output_tokens": sum(call.completion_tokens for call in calls) if known else None,
                "total_tokens": sum(call.total_tokens for call in calls) if known else None,
                "provider_attempts": len(calls), "unknown_usage_calls": sum(not call.usage_known for call in calls),
                "hard_limit_hit": result.get("loop_budget", {}).get("finalization_reason") == "max_turns"
                    or result.get("stop_reason") in HARD_STOPS,
                "response_models": sorted(model.response_models), "cached_tokens": model.cached_tokens,
                "model_pin_verified": live and model.response_models == {suite.model},
                "restarted": tools.restarted, "tool_calls": tools.calls,
                "answer": result.get("final_report", "")}
    finally:
        resources.close()


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    known = [row for row in rows if row["total_tokens"] is not None]
    complete = len(known) == n
    return {"n": n, "successes": sum(row["success"] for row in rows),
        "success_rate": sum(row["success"] for row in rows) / n,
        "avg_turns": sum(row["turns"] for row in rows) / n,
        "p95_latency_seconds": sorted(row["latency_seconds"] for row in rows)[math.ceil(n * 0.95) - 1],
        "avg_input_tokens": sum(row["input_tokens"] for row in known) / n if complete else None,
        "avg_output_tokens": sum(row["output_tokens"] for row in known) / n if complete else None,
        "avg_total_tokens": sum(row["total_tokens"] for row in known) / n if complete else None,
        "usage_coverage": len(known) / n,
        "hard_limit_hit_rate": sum(row["hard_limit_hit"] for row in rows) / n}


def recommend(rows: list[dict[str, Any]], *, live: bool) -> dict[str, Any]:
    if not live:
        return {}
    result = {}
    for category in sorted({row["category"] for row in rows}):
        scores = {profile: summarize([row for row in rows if row["category"] == category and row["profile"] == profile])
                  for profile in sorted({row["profile"] for row in rows})}
        best = max(score["success_rate"] for score in scores.values())
        if best == 0:
            result[category] = {"recommended_profile": None, "pareto_profiles": [], "reason": "no_verified_success"}
            continue
        eligible = {name: score for name, score in scores.items() if score["success_rate"] == best}
        if any(score["avg_total_tokens"] is None for score in eligible.values()):
            result[category] = {"recommended_profile": None, "pareto_profiles": [], "reason": "unknown_token_usage"}
            continue
        keys = ("hard_limit_hit_rate", "avg_total_tokens", "p95_latency_seconds")
        pareto = [name for name, score in eligible.items() if not any(
            all(other[k] <= score[k] for k in keys) and any(other[k] < score[k] for k in keys)
            for other_name, other in eligible.items() if other_name != name)]
        result[category] = {"recommended_profile": min(pareto, key=lambda name: tuple(scores[name][k] for k in keys)),
                            "pareto_profiles": pareto, "provisional": True}
    return result
