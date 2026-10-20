from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


UUID_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
UUID_KEYS = {"id", "task_id", "session_id", "tool_call_id", "request_id"}
TIMESTAMP_KEYS = {"created_at", "updated_at", "timestamp", "queued_at", "failed_at"}
DURATION_KEYS = {"duration_ms"}
REDIS_MESSAGE_ID_KEYS = {"message_id", "redis_message_id", "source_message_id"}
PRESERVED_TEXT_KEYS = {"answer", "answer_text", "final_answer", "final_report", "message"}


# 将列表字段转换为字符串列表，忽略不支持的输入类型。
def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]


@dataclass(frozen=True)
class AnswerContract:
    required_facts: list[str]
    forbidden_claims: list[str]
    required_disclosures: list[str]

    # 从配置映射读取答案必须包含的事实、披露项和禁止声明。
    @classmethod
    def from_mapping(cls, value: Mapping[str, object] | None) -> AnswerContract:
        data = value or {}
        return cls(
            required_facts=_string_list(data.get("required_facts")),
            forbidden_claims=_string_list(data.get("forbidden_claims")),
            required_disclosures=_string_list(data.get("required_disclosures")),
        )


@dataclass(frozen=True)
class GoldenExpected:
    route_type: str
    terminal_status: str
    required_events: list[str]
    allowed_tools: list[str]
    forbidden_tools: list[str]
    required_reason_codes: list[str]
    required_evidence_refs: list[str]
    answer_contract: AnswerContract

    # 将场景期望配置转换为路由、终态、工具和证据约束。
    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> GoldenExpected:
        answer_contract = value.get("answer_contract")
        return cls(
            route_type=str(value.get("route_type") or ""),
            terminal_status=str(value.get("terminal_status") or ""),
            required_events=_string_list(value.get("required_events")),
            allowed_tools=_string_list(value.get("allowed_tools")),
            forbidden_tools=_string_list(value.get("forbidden_tools")),
            required_reason_codes=_string_list(value.get("required_reason_codes")),
            required_evidence_refs=_string_list(value.get("required_evidence_refs")),
            answer_contract=AnswerContract.from_mapping(
                answer_contract if isinstance(answer_contract, Mapping) else None
            ),
        )


@dataclass(frozen=True)
class GoldenActual:
    route_type: str
    terminal_status: str
    events: list[str]
    tool_calls: list[str]
    reason_codes: list[str]
    answer_text: str
    evidence_refs: list[str]


@dataclass(frozen=True)
class GoldenScenario:
    id: str
    category: str
    coverage_tags: list[str]
    priority: str
    automated: bool
    runner: str
    query: str
    role: str
    agent_name: str
    mock_observations: dict[str, object]
    expected: GoldenExpected

    # 校验场景期望契约，并装配运行器、角色及模拟观察数据。
    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> GoldenScenario:
        expected = value.get("expected")
        if not isinstance(expected, Mapping):
            raise ValueError(f"Golden scenario {value.get('id')!r} is missing expected contract")
        observations = value.get("mock_observations")
        return cls(
            id=str(value.get("id") or ""),
            category=str(value.get("category") or ""),
            coverage_tags=_string_list(value.get("coverage_tags")),
            priority=str(value.get("priority") or "P1").upper(),
            automated=bool(value.get("automated")),
            runner=str(value.get("runner") or "manual"),
            query=str(value.get("query") or ""),
            role=str(value.get("role") or "user"),
            agent_name=str(value.get("agent_name") or "general"),
            mock_observations=dict(observations) if isinstance(observations, Mapping) else {},
            expected=GoldenExpected.from_mapping(expected),
        )


@dataclass(frozen=True)
class GoldenDiff:
    scenario_id: str
    expected_route_type: str
    actual_route_type: str
    expected_terminal_status: str
    actual_terminal_status: str
    added_tools: list[str]
    forbidden_tools_used: list[str]
    missing_events: list[str]
    missing_reason_codes: list[str]
    missing_evidence_refs: list[str]
    missing_required_facts: list[str]
    forbidden_claim_hits: list[str]
    missing_required_disclosures: list[str]
    execution_error: str | None = None

    # 检查路由、状态、工具、证据和答案约束是否均无差异。
    @property
    def is_empty(self) -> bool:
        return not any(
            (
                self.expected_route_type != self.actual_route_type,
                self.expected_terminal_status != self.actual_terminal_status,
                self.added_tools,
                self.forbidden_tools_used,
                self.missing_events,
                self.missing_reason_codes,
                self.missing_evidence_refs,
                self.missing_required_facts,
                self.forbidden_claim_hits,
                self.missing_required_disclosures,
                self.execution_error,
            )
        )


@dataclass(frozen=True)
class GoldenEvaluationReport:
    total_scenarios: int
    automated_scenarios: int
    passed_scenarios: int
    p0_total: int
    p0_passed: int
    diffs: list[GoldenDiff]

    # 计算自动化场景占全部场景的比例。
    @property
    def scenario_coverage(self) -> float:
        return self.automated_scenarios / max(1, self.total_scenarios)

    # 计算 P0 场景的通过比例，避免空目录导致除零。
    @property
    def p0_coverage(self) -> float:
        return self.p0_passed / max(1, self.p0_total)

    # 同时检查自动化覆盖、P0 覆盖和全部自动化场景通过情况。
    def meets_gate(self, *, min_coverage: float, required_p0_coverage: float) -> bool:
        return (
            self.scenario_coverage >= min_coverage
            and self.p0_coverage >= required_p0_coverage
            and self.passed_scenarios == self.automated_scenarios
            and not self.diffs
        )


# 忽略大小写，判断答案是否包含契约要求的文本。
def _contains(text: str, expected: str) -> bool:
    return expected.casefold() in text.casefold()


# 按首次出现顺序去除重复项，保留报告中的稳定顺序。
def _unique(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


# 对照场景契约检查实际路由、工具、事件、引用及答案文本。
def compare_expected_actual(
    scenario_id: str,
    expected: GoldenExpected,
    actual: GoldenActual,
) -> GoldenDiff:
    allowed_tools = set(expected.allowed_tools)
    forbidden_tools = set(expected.forbidden_tools)
    actual_tools = _unique(actual.tool_calls)
    answer_text = actual.answer_text
    return GoldenDiff(
        scenario_id=scenario_id,
        expected_route_type=expected.route_type,
        actual_route_type=actual.route_type,
        expected_terminal_status=expected.terminal_status,
        actual_terminal_status=actual.terminal_status,
        added_tools=[tool for tool in actual_tools if tool not in allowed_tools],
        forbidden_tools_used=[tool for tool in actual_tools if tool in forbidden_tools],
        missing_events=[event for event in expected.required_events if event not in actual.events],
        missing_reason_codes=[
            reason for reason in expected.required_reason_codes if reason not in actual.reason_codes
        ],
        missing_evidence_refs=[
            evidence_ref
            for evidence_ref in expected.required_evidence_refs
            if evidence_ref not in actual.evidence_refs
        ],
        missing_required_facts=[
            fact for fact in expected.answer_contract.required_facts if not _contains(answer_text, fact)
        ],
        forbidden_claim_hits=[
            claim for claim in expected.answer_contract.forbidden_claims if _contains(answer_text, claim)
        ],
        missing_required_disclosures=[
            disclosure
            for disclosure in expected.answer_contract.required_disclosures
            if not _contains(answer_text, disclosure)
        ],
    )


# 将场景运行异常转换为差异记录，标出未完成的契约要求。
def _execution_error_diff(scenario: GoldenScenario, exc: Exception) -> GoldenDiff:
    return GoldenDiff(
        scenario_id=scenario.id,
        expected_route_type=scenario.expected.route_type,
        actual_route_type="",
        expected_terminal_status=scenario.expected.terminal_status,
        actual_terminal_status="failed",
        added_tools=[],
        forbidden_tools_used=[],
        missing_events=list(scenario.expected.required_events),
        missing_reason_codes=list(scenario.expected.required_reason_codes),
        missing_evidence_refs=list(scenario.expected.required_evidence_refs),
        missing_required_facts=list(scenario.expected.answer_contract.required_facts),
        forbidden_claim_hits=[],
        missing_required_disclosures=list(scenario.expected.answer_contract.required_disclosures),
        execution_error=f"{type(exc).__name__}: {exc}",
    )


# 加载场景目录并逐个执行自动化场景，累计通过率和差异。
def evaluate_catalog(
    catalog_path: Path,
    runner: Callable[[GoldenScenario], GoldenActual],
) -> GoldenEvaluationReport:
    raw = json.loads(catalog_path.read_text(encoding="utf-8"))
    raw_scenarios = raw.get("scenarios") if isinstance(raw, Mapping) else None
    if not isinstance(raw_scenarios, list):
        raise ValueError("Golden catalog must contain a scenarios list")
    scenarios = [GoldenScenario.from_mapping(item) for item in raw_scenarios if isinstance(item, Mapping)]
    diffs: list[GoldenDiff] = []
    passed = 0
    p0_passed = 0
    for scenario in scenarios:
        if not scenario.automated:
            continue
        try:
            actual = runner(scenario)
            diff = compare_expected_actual(scenario.id, scenario.expected, actual)
        except Exception as exc:
            diff = _execution_error_diff(scenario, exc)
        if diff.is_empty:
            passed += 1
            if scenario.priority == "P0":
                p0_passed += 1
        else:
            diffs.append(diff)
    return GoldenEvaluationReport(
        total_scenarios=len(scenarios),
        automated_scenarios=sum(1 for scenario in scenarios if scenario.automated),
        passed_scenarios=passed,
        p0_total=sum(1 for scenario in scenarios if scenario.priority == "P0"),
        p0_passed=p0_passed,
        diffs=diffs,
    )


# 递归替换时间、耗时和随机标识等易变字段，保留指定正文。
def _normalize_value(value: object, key: str | None = None) -> object:
    if key in PRESERVED_TEXT_KEYS:
        return value
    if key in TIMESTAMP_KEYS:
        return "<TIMESTAMP>"
    if key in DURATION_KEYS:
        return "<DURATION_MS>"
    if key in REDIS_MESSAGE_ID_KEYS:
        return "<REDIS_MESSAGE_ID>"
    if key in UUID_KEYS and isinstance(value, str) and UUID_PATTERN.fullmatch(value):
        return "<UUID>"
    if isinstance(value, Mapping):
        return {str(child_key): _normalize_value(child_value, str(child_key)) for child_key, child_value in value.items()}
    if isinstance(value, list):
        return [_normalize_value(item) for item in value]
    return value


# 规范化报告中的易变字段，以便稳定比较多次执行结果。
def normalize_volatile_fields(payload: Mapping[str, object]) -> dict[str, object]:
    return {str(key): _normalize_value(value, str(key)) for key, value in payload.items()}


# 将一组差异项渲染为 Markdown 列表，空集合也保留占位。
def _markdown_list(title: str, values: list[str]) -> list[str]:
    lines = [f"### {title}"]
    lines.extend([f"- `{value}`" for value in values] or ["- None"])
    return lines


# 把单个场景的路由、终态和契约差异整理成 Markdown 报告。
def _diff_to_markdown(diff: GoldenDiff) -> str:
    lines = [f"# Golden Diff: {diff.scenario_id}", ""]
    if diff.expected_route_type != diff.actual_route_type:
        lines.extend(
            [
                "### Route",
                f"- Expected: `{diff.expected_route_type}`",
                f"- Actual: `{diff.actual_route_type}`",
            ]
        )
    if diff.expected_terminal_status != diff.actual_terminal_status:
        lines.extend(
            [
                "### Terminal status",
                f"- Expected: `{diff.expected_terminal_status}`",
                f"- Actual: `{diff.actual_terminal_status}`",
            ]
        )
    sections = [
        ("Added tools", diff.added_tools),
        ("Forbidden tools used", diff.forbidden_tools_used),
        ("Missing events", diff.missing_events),
        ("Missing reason codes", diff.missing_reason_codes),
        ("Missing evidence refs", diff.missing_evidence_refs),
        ("Missing required facts", diff.missing_required_facts),
        ("Forbidden claim hits", diff.forbidden_claim_hits),
        ("Missing required disclosures", diff.missing_required_disclosures),
    ]
    for title, values in sections:
        lines.extend(["", *_markdown_list(title, values)])
    if diff.execution_error:
        lines.extend(["", "### Execution error", f"- `{diff.execution_error}`"])
    return "\n".join(lines) + "\n"


# 将单个场景差异写入 JSON 和 Markdown 文件。
def write_diff_report(diff: GoldenDiff, output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "golden-diff.json").write_text(
        json.dumps(asdict(diff), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (output_dir / "golden-diff.md").write_text(_diff_to_markdown(diff), encoding="utf-8")


# 保存完整评测统计及场景差异，并返回 Markdown 内容。
def write_evaluation_report(report: GoldenEvaluationReport, output_dir: Path) -> str:
    output_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "total_scenarios": report.total_scenarios,
        "automated_scenarios": report.automated_scenarios,
        "passed_scenarios": report.passed_scenarios,
        "p0_total": report.p0_total,
        "p0_passed": report.p0_passed,
        "scenario_coverage": report.scenario_coverage,
        "p0_coverage": report.p0_coverage,
        "diffs": [asdict(diff) for diff in report.diffs],
    }
    markdown_sections = [
        "# Golden Diff Report",
        "",
        f"- Total scenarios: {report.total_scenarios}",
        f"- Automated scenarios: {report.automated_scenarios}",
        f"- Passed scenarios: {report.passed_scenarios}",
        f"- Scenario coverage: {report.scenario_coverage:.2%}",
        f"- P0 coverage: {report.p0_coverage:.2%}",
    ]
    for diff in report.diffs:
        markdown_sections.extend(["", _diff_to_markdown(diff).rstrip()])
    markdown = "\n".join(markdown_sections) + "\n"
    (output_dir / "golden-diff.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (output_dir / "golden-diff.md").write_text(markdown, encoding="utf-8")
    return markdown
