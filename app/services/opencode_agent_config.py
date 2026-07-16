from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal


PermissionAction = Literal["allow", "ask", "deny"]
VALID_ACTIONS = {"allow", "ask", "deny"}
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "opencode.json"


# Agent Profile 表示一个可选的 Agent 身份；真正关键的是它绑定的工具权限边界。
@dataclass(frozen=True)
class AgentProfile:
    name: str
    description: str
    model: str
    tools: dict[str, PermissionAction]


@dataclass(frozen=True)
class ToolPermissionDecision:
    agent_name: str
    tool_name: str
    action: PermissionAction
    requires_human_confirm: bool
    reason: str


# 默认配置用于兜底：即使 opencode.json 丢失，本地沙盒仍然能启动并保持安全边界。
DEFAULT_PROJECT_CONFIG: dict[str, object] = {
    "schema": "codeagent.opencode.v1",
    "default_agent": "general",
    "instructions": [
        "Use local code, docs and controlled tools before answering engineering questions.",
        "Disclose missing evidence and tool failures in the final report.",
    ],
    "mcp": {
        "enabled": True,
        "servers": {
            "codeagent-tools": {
                "transport": "stdio",
                "command": "python",
                "args": ["-m", "app.mcp.codeagent_server"],
                "description": "Expose CodeAgent retrieval, code, log and governed runtime tools through MCP.",
            }
        },
    },
    "agents": {
        "general": {
            "description": "通用工程助手，适合代码、文档和普通排障问题。",
            "model": "default",
            "tools": {
                "*": "ask",
                "search_knowledge_base": "allow",
                "deepresearch_retrieval": "allow",
                "web_search_engine": "allow",
                "grep_search_pattern": "allow",
                "view_source_code": "allow",
                "read_file": "allow",
                "git_diff": "allow",
                "apply_patch": "ask",
                "run_test": "ask",
                "run_build": "ask",
                "fetch_latest_logs": "ask",
                "search_code": "allow",
                "api_doc_search": "allow",
                "code_symbol_search": "allow",
                "call_graph_query": "allow",
                "knowledge_search": "allow",
                "coding_standard_search": "allow",
                "error_code_query": "allow",
                "log_query": "ask",
                "ticket_query": "ask",
                "readonly_sql_query": "ask",
            },
        },
        "debugger": {
            "description": "接口报错和线上问题排查助手，可自动查代码、文档和错误码，日志与工单需要确认。",
            "model": "default",
            "tools": {
                "*": "deny",
                "search_knowledge_base": "allow",
                "deepresearch_retrieval": "allow",
                "web_search_engine": "allow",
                "grep_search_pattern": "allow",
                "view_source_code": "allow",
                "read_file": "allow",
                "git_diff": "allow",
                "apply_patch": "ask",
                "run_test": "ask",
                "run_build": "ask",
                "fetch_latest_logs": "ask",
                "search_code": "allow",
                "api_doc_search": "allow",
                "code_symbol_search": "allow",
                "call_graph_query": "allow",
                "knowledge_search": "allow",
                "error_code_query": "allow",
                "log_query": "ask",
                "ticket_query": "ask",
            },
        },
        "reviewer": {
            "description": "只读代码审查助手，只允许检索代码、文档、规范和调用图。",
            "model": "default",
            "tools": {
                "*": "deny",
                "search_knowledge_base": "allow",
                "deepresearch_retrieval": "allow",
                "web_search_engine": "allow",
                "grep_search_pattern": "allow",
                "view_source_code": "allow",
                "read_file": "allow",
                "git_diff": "allow",
                "search_code": "allow",
                "api_doc_search": "allow",
                "code_symbol_search": "allow",
                "call_graph_query": "allow",
                "knowledge_search": "allow",
                "coding_standard_search": "allow",
            },
        },
        "sql_analyst": {
            "description": "只读 SQL 分析助手，SQL 执行必须走人工确认和审计。",
            "model": "default",
            "tools": {
                "*": "deny",
                "search_knowledge_base": "allow",
                "deepresearch_retrieval": "allow",
                "web_search_engine": "allow",
                "table_schema_search": "allow",
                "knowledge_search": "allow",
                "ticket_query": "ask",
                "readonly_sql_query": "ask",
            },
        },
    },
}


@lru_cache(maxsize=1)
def load_opencode_project_config(path: str | Path | None = None) -> dict[str, object]:
    # 配置加载做了缓存，避免每次任务执行都重复读取 JSON 文件。
    config_path = Path(path) if path else DEFAULT_CONFIG_PATH
    if not config_path.exists():
        return dict(DEFAULT_PROJECT_CONFIG)
    with config_path.open("r", encoding="utf-8") as file:
        config = json.load(file)
    return _normalize_config(config)


def list_agent_profiles(config: dict[str, object] | None = None) -> list[dict[str, object]]:
    active_config = config or load_opencode_project_config()
    agents = active_config.get("agents", {})
    if not isinstance(agents, dict):
        return []
    return [asdict(_agent_from_mapping(name, value)) for name, value in agents.items() if isinstance(value, dict)]


def get_agent_profile(agent_name: str | None = None, config: dict[str, object] | None = None) -> AgentProfile:
    """
    Agent配置选择器
    :param agent_name:
    :param config:
    :return:
    """
    # 未传或传错 agent 时回退到 default_agent，防止用户输入导致工作流中断。
    active_config = config or load_opencode_project_config()
    agents = active_config.get("agents", {})
    #配置异常时回退到默认配置
    if not isinstance(agents, dict) or not agents:
        active_config = DEFAULT_PROJECT_CONFIG
        agents = active_config["agents"]
    default_agent = str(active_config.get("default_agent") or "general")
    #决定用户真正请求的Agent
    requested = (agent_name or default_agent).strip() or default_agent
    #获取Agent具体配置
    raw_profile = agents.get(requested) or agents.get(default_agent) or DEFAULT_PROJECT_CONFIG["agents"]["general"]
    profile_name = requested if requested in agents else default_agent
    #字典转为标准的AgentProfile对象
    return _agent_from_mapping(profile_name, raw_profile if isinstance(raw_profile, dict) else {})


def evaluate_tool_permission(profile: AgentProfile, tool_name: str) -> ToolPermissionDecision:
    # opencode 风格权限：allow 自动执行，ask 需要确认，deny 直接阻断。
    action = profile.tools.get(tool_name) or profile.tools.get("*") or "deny"
    if action not in VALID_ACTIONS:
        action = "deny"
    reason = f"Agent {profile.name} policy marks {tool_name} as {action}."
    return ToolPermissionDecision(
        agent_name=profile.name,
        tool_name=tool_name,
        action=action,  # type: ignore[arg-type]
        requires_human_confirm=action == "ask",
        reason=reason,
    )


def serialize_agent_profile(profile: AgentProfile) -> dict[str, object]:
    return asdict(profile)


def _normalize_config(config: dict[str, object]) -> dict[str, object]:
    normalized = dict(DEFAULT_PROJECT_CONFIG)
    normalized.update(config)
    if not isinstance(normalized.get("agents"), dict):
        normalized["agents"] = DEFAULT_PROJECT_CONFIG["agents"]
    if not normalized.get("default_agent"):
        normalized["default_agent"] = "general"
    if not normalized.get("schema"):
        normalized["schema"] = "codeagent.opencode.v1"
    return normalized


def _agent_from_mapping(name: str, value: dict[str, object]) -> AgentProfile:
    """
    把不可信的原始配置，转换成安全、可控、结构化的 AgentProfile
    :param name:
    :param value:
    :return:
    """
    raw_tools = value.get("tools", {})
    tools: dict[str, PermissionAction] = {}
    if isinstance(raw_tools, dict):
        for tool_name, action in raw_tools.items():
            action_text = str(action)
            if action_text in VALID_ACTIONS:
                tools[str(tool_name)] = action_text  # type: ignore[assignment]
    return AgentProfile(
        name=name,
        description=str(value.get("description") or ""),
        model=str(value.get("model") or "default"),
        tools=tools or {"*": "deny"},
    )
