from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from app.core.runtime import RuntimeContextNotBound, get_runtime
from app.services.codeagent_mcp_tools import list_mcp_tools
from app.services.policy_availability import (
    clear_policy_availability_state,
    load_policy_file,
)


ResultTrust = Literal["trusted", "untrusted", "blocked"]
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_POLICY_PATH = PROJECT_ROOT / "config" / "trusted_data_policies.json"
POLICY_VERSION = "20260811-01"
VALID_RESULT_TRUST = frozenset({"trusted", "untrusted", "blocked"})
VALID_OPERATORS = frozenset(
    {
        "equal",
        "notEqual",
        "contains",
        "notContains",
        "startsWith",
        "endsWith",
        "regex",
    }
)
_PATH_PATTERN = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_-]*(?:\[\*\])?"
    r"(?:\.[A-Za-z_][A-Za-z0-9_-]*(?:\[\*\])?)*$"
)


@dataclass(frozen=True)
class TrustedDataCondition:
    key: str
    operator: str
    value: object


@dataclass(frozen=True)
class TrustedDataRule:
    tool: str
    conditions: tuple[TrustedDataCondition, ...]
    result_trust: ResultTrust
    reason: str


@dataclass(frozen=True)
class TrustedDataPolicy:
    version: str
    default_result_trust: ResultTrust
    tools: tuple[TrustedDataRule, ...]


@dataclass(frozen=True)
class TrustedDataDecision:
    result_trust: ResultTrust
    reason: str
    policy_version: str


# 对工具名称、风险和参数模式取指纹，驱动可信数据策略依赖失效。
def _tool_registry_version() -> str:
    payload = [
        {
            "name": tool.name,
            "risk_tier": tool.risk_tier,
            "input_schema": tool.input_schema,
        }
        for tool in list_mcp_tools(include_attachment_tools=True)
    ]
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# 校验参数路径、匹配算子和正则表达式，拒绝无效可信度条件。
def _parse_condition(raw: object) -> TrustedDataCondition:
    if not isinstance(raw, dict):
        raise ValueError("Trusted-data conditions must be objects")
    if set(raw) != {"key", "operator", "value"}:
        raise ValueError("Trusted-data conditions require key, operator, and value")
    key = raw["key"]
    operator = raw["operator"]
    if not isinstance(key, str) or not _PATH_PATTERN.fullmatch(key):
        raise ValueError("Trusted-data condition key is invalid")
    if not isinstance(operator, str) or operator not in VALID_OPERATORS:
        raise ValueError("Trusted-data condition operator is invalid")
    if operator == "regex":
        if not isinstance(raw["value"], str):
            raise ValueError("Trusted-data regex values must be strings")
        re.compile(raw["value"])
    return TrustedDataCondition(key=key, operator=operator, value=raw["value"])


# 校验工具引用、分类等级和条件结构，并强制默认结果为不可信。
def _parse_policy(text: str) -> TrustedDataPolicy:
    raw = json.loads(text)
    if not isinstance(raw, dict):
        raise ValueError("Trusted-data policy root must be an object")
    if set(raw) != {"version", "default_result_trust", "tools"}:
        raise ValueError("Trusted-data policy fields are invalid")
    if raw["version"] != POLICY_VERSION:
        raise ValueError("Trusted-data policy version is invalid")
    if raw["default_result_trust"] != "untrusted":
        raise ValueError("Trusted-data default must be untrusted")
    if not isinstance(raw["tools"], list):
        raise ValueError("Trusted-data tools must be an array")

    known_tools = {tool.name for tool in list_mcp_tools(include_attachment_tools=True)}
    rules: list[TrustedDataRule] = []
    for item in raw["tools"]:
        if not isinstance(item, dict):
            raise ValueError("Trusted-data rules must be objects")
        if not {"tool", "result_trust", "reason"} <= set(item) <= {
            "tool",
            "conditions",
            "result_trust",
            "reason",
        }:
            raise ValueError("Trusted-data rule fields are invalid")
        tool = item["tool"]
        result_trust = item["result_trust"]
        reason = item["reason"]
        conditions = item.get("conditions", [])
        if not isinstance(tool, str) or tool not in known_tools:
            raise ValueError("Trusted-data rule tool is unknown")
        if result_trust not in VALID_RESULT_TRUST:
            raise ValueError("Trusted-data result trust is invalid")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
            raise ValueError("Trusted-data rule reason is invalid")
        if not isinstance(conditions, list):
            raise ValueError("Trusted-data rule conditions must be an array")
        rules.append(
            TrustedDataRule(
                tool=tool,
                conditions=tuple(_parse_condition(condition) for condition in conditions),
                result_trust=result_trust,
                reason=reason.strip(),
            )
        )
    return TrustedDataPolicy(
        version=POLICY_VERSION,
        default_result_trust="untrusted",
        tools=tuple(rules),
    )


# 根据显式路径或运行时配置定位可信数据策略，未绑定运行时时使用默认路径。
def _active_policy_path(path: str | Path | None) -> Path:
    if path is not None:
        active = Path(path)
    else:
        try:
            active = Path(get_runtime().settings.trusted_data_policy_path)
        except RuntimeContextNotBound:
            active = DEFAULT_POLICY_PATH
    return active if active.is_absolute() else PROJECT_ROOT / active


# 通过统一策略加载器读取分类规则，并绑定当前 MCP 工具定义版本。
def load_trusted_data_policy(path: str | Path | None = None) -> TrustedDataPolicy:
    return load_policy_file(
        "trusted_data",
        _active_policy_path(path),
        _parse_policy,
        dependency_version_loader=_tool_registry_version,
    )


# 清除可信数据策略缓存及可用性记录，触发下次重新验证。
def clear_trusted_data_policy_cache() -> None:
    clear_policy_availability_state("trusted_data")


# 沿点分参数路径递归取值，支持列表通配符展开。
def _extract_values(value: object, key: str) -> list[object]:
    current = [value]
    for segment in key.split("."):
        wildcard = segment.endswith("[*]")
        name = segment[:-3] if wildcard else segment
        next_values: list[object] = []
        for item in current:
            if not isinstance(item, dict) or name not in item:
                continue
            nested = item[name]
            if wildcard:
                if isinstance(nested, list):
                    next_values.extend(nested)
            else:
                next_values.append(nested)
        current = next_values
        if not current:
            break
    return current


# 对字符串和支持成员判断的容器执行包含比较，其他类型返回不匹配。
def _contains(actual: object, expected: object) -> bool:
    if isinstance(actual, str) and isinstance(expected, str):
        return expected in actual
    if isinstance(actual, (list, tuple, set, frozenset, dict)):
        return expected in actual
    return False


# 执行已校验的比较算子，统一处理相等、包含、前后缀及正则匹配。
def _matches_value(operator: str, actual: object, expected: object) -> bool:
    if operator == "equal":
        return actual == expected
    if operator == "notEqual":
        return actual != expected
    if operator == "contains":
        return _contains(actual, expected)
    if operator == "notContains":
        return not _contains(actual, expected)
    if operator == "startsWith":
        return isinstance(actual, str) and isinstance(expected, str) and actual.startswith(expected)
    if operator == "endsWith":
        return isinstance(actual, str) and isinstance(expected, str) and actual.endswith(expected)
    if operator == "regex":
        return isinstance(actual, str) and isinstance(expected, str) and re.search(expected, actual) is not None
    raise AssertionError(f"Unsupported trusted-data operator: {operator}")


# 对路径提取的多值匹配条件，否定算子要求所有值满足。
def _condition_matches(arguments: dict[str, object], condition: TrustedDataCondition) -> bool:
    values = _extract_values(arguments, condition.key)
    if not values:
        return False
    if condition.operator in {"notEqual", "notContains"}:
        return all(
            _matches_value(condition.operator, actual, condition.value)
            for actual in values
        )
    return any(
        _matches_value(condition.operator, actual, condition.value)
        for actual in values
    )


# 仅按工具与参数来源匹配可信规则，未命中时采用不可信默认分类。
def classify_tool_result(
    tool_name: str,
    arguments: dict[str, object],
    result: dict[str, object],
    *,
    path: str | Path | None = None,
) -> TrustedDataDecision:
    del result  # 只根据确定的工具和参数来源分类，不信任结果正文对自身可信度的声明。
    policy = load_trusted_data_policy(path)
    for rule in policy.tools:
        if rule.tool != tool_name:
            continue
        if all(_condition_matches(arguments, condition) for condition in rule.conditions):
            return TrustedDataDecision(
                result_trust=rule.result_trust,
                reason=rule.reason,
                policy_version=policy.version,
            )
    return TrustedDataDecision(
        result_trust=policy.default_result_trust,
        reason="Trusted-data policy default classification is untrusted.",
        policy_version=policy.version,
    )
