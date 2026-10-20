from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from app.services.policy_availability import (
    clear_policy_availability_state,
    load_policy_file,
)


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


# 通过统一策略加载器读取并校验 OpenCode 配置，避免使用陈旧授权内容。
def load_opencode_project_config(path: str | Path | None = None) -> dict[str, object]:
    config_path = Path(path) if path else DEFAULT_CONFIG_PATH
    return load_policy_file("opencode", config_path, _parse_config)


# 清除 OpenCode 配置缓存和可用性记录，触发下次重新读取。
def clear_opencode_project_config_cache() -> None:
    clear_policy_availability_state("opencode")


# 将配置中的合法 Agent 条目规范化并序列化为身份列表。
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
    default_agent = str(active_config.get("default_agent") or "general")
    #决定用户真正请求的Agent
    requested = (agent_name or default_agent).strip() or default_agent
    #获取Agent具体配置
    raw_profile = agents.get(requested) or agents[default_agent]
    profile_name = requested if requested in agents else default_agent
    #字典转为标准的AgentProfile对象
    return _agent_from_mapping(profile_name, raw_profile if isinstance(raw_profile, dict) else {})


# 按工具名或通配符解析 Agent 权限，无效动作默认拒绝。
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


# 将标准 Agent 身份对象转换为字典供接口展示。
def serialize_agent_profile(profile: AgentProfile) -> dict[str, object]:
    return asdict(profile)


# 仅保留支持的顶层配置字段，并复制容器防止修改原始配置。
def _normalize_config(config: dict[str, object]) -> dict[str, object]:
    return {
        "schema": config["schema"],
        "default_agent": config["default_agent"],
        "instructions": list(config.get("instructions", [])),
        "mcp": dict(config.get("mcp", {})),
        "agents": dict(config["agents"]),
    }


# 校验配置版本、默认 Agent 和工具动作后，返回规范化配置。
def _parse_config(text: str) -> dict[str, object]:
    config = json.loads(text)
    if not isinstance(config, dict):
        raise ValueError("agent config root must be an object")
    if config.get("schema") != "codeagent.opencode.v1":
        raise ValueError("agent config schema is invalid")
    agents = config.get("agents")
    if not isinstance(agents, dict) or not agents:
        raise ValueError("agent config must define agents")
    default_agent = config.get("default_agent")
    if not isinstance(default_agent, str) or default_agent not in agents:
        raise ValueError("agent config default_agent must reference a configured agent")
    instructions = config.get("instructions", [])
    if not isinstance(instructions, list) or not all(isinstance(item, str) for item in instructions):
        raise ValueError("agent config instructions must be a list of strings")
    mcp = config.get("mcp", {})
    if not isinstance(mcp, dict):
        raise ValueError("agent config mcp must be an object")
    for agent_name, value in agents.items():
        if not isinstance(agent_name, str) or not isinstance(value, dict):
            raise ValueError("agent config entries must be objects")
        tools = value.get("tools")
        if not isinstance(tools, dict):
            raise ValueError("agent tools must be an object")
        if any(str(action) not in VALID_ACTIONS for action in tools.values()):
            raise ValueError("agent tool action is invalid")
    return _normalize_config(config)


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
