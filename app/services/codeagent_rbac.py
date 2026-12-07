from __future__ import annotations

import json
import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from app.core.config import DEMO_ROLE, Settings
from app.core.runtime import get_runtime
from app.services.codeagent_tools import TOOL_REGISTRY
from app.services.opencode_agent_config import (
    AgentProfile,
    VALID_ACTIONS,
    list_agent_profiles,
    load_opencode_project_config,
)
from app.services.policy_availability import (
    PolicyUnavailableError,
    clear_policy_availability_state,
    load_policy_file,
)


PermissionAction = Literal["allow", "ask", "deny"]
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RBAC_POLICY_PATH = PROJECT_ROOT / "config" / "rbac_policy.json"
REQUIRED_ROLES = {"user", "developer", "operator", "dba", "auditor", "admin"}
TOOL_DOMAINS: dict[str, str] = {
    "search_knowledge_base": "code_docs",
    "deepresearch_retrieval": "code_docs",
    "web_search_engine": "code_docs",
    "grep_search_pattern": "code_docs",
    "list_repository_files": "code_docs",
    "view_source_code": "code_docs",
    "read_file": "workspace_read",
    "get_tool_result": "code_docs",
    "inspect_attachment_zip": "workspace_read",
    "parse_attachment_file": "workspace_read",
    "read_attachment_parts": "workspace_read",
    "read_attachment_file": "workspace_read",
    "search_attachment_parts": "workspace_read",
    "git_diff": "workspace_read",
    "apply_patch": "workspace_write",
    "run_test": "workspace_write",
    "run_build": "workspace_write",
    "fetch_latest_logs": "runtime",
    "search_code": "code_docs",
    "api_doc_search": "code_docs",
    "code_symbol_search": "code_docs",
    "call_graph_query": "code_docs",
    "knowledge_search": "code_docs",
    "coding_standard_search": "code_docs",
    "error_code_query": "code_docs",
    "log_query": "runtime",
    "ticket_query": "runtime",
    "table_schema_search": "database",
    "readonly_sql_query": "database",
    "agent_tool_audit_logs": "audit",
    "task_events": "audit",
    "metrics": "audit",
    "retrieval_cache_clear": "admin",
}
ACTION_RANK: dict[str, int] = {"allow": 0, "ask": 1, "deny": 2}


@dataclass(frozen=True)
class RolePolicy:
    name: str
    description: str
    agents: list[str]
    tools: dict[str, PermissionAction]


@dataclass(frozen=True)
class RbacPolicy:
    schema: str
    default_role: str
    domain_permission_tags: dict[str, tuple[str, ...]]
    roles: dict[str, RolePolicy]


@dataclass(frozen=True)
class AgentAccessDecision:
    role: str
    agent_name: str
    allowed: bool
    reason: str


@dataclass(frozen=True)
class ToolAccessDecision:
    role: str
    tool_name: str
    action: PermissionAction
    requires_human_confirm: bool
    reason: str


@dataclass(frozen=True)
class MergedToolAccessDecision:
    role: str
    agent_name: str
    tool_name: str
    action: PermissionAction
    domain: str
    requires_human_confirm: bool
    role_action: PermissionAction
    agent_action: PermissionAction
    reason: str


@dataclass(frozen=True)
class PermissionTagDecision:
    domain: str
    allowed: bool
    required_tags: tuple[str, ...]
    matched_tags: tuple[str, ...]
    reason: str


# 校验角色、权限域和动作结构，并拒绝缺失角色或未知工具等无效引用。
def _parse_rbac_policy(text: str) -> RbacPolicy:
    raw = json.loads(text)
    if not isinstance(raw, dict):
        raise ValueError("RBAC policy root must be an object")
    if raw.get("schema") != "codeagent.rbac.v1":
        raise ValueError("RBAC policy schema is invalid")
    if not isinstance(raw.get("roles"), dict):
        raise ValueError("RBAC policy roles must be an object")
    if not isinstance(raw.get("domain_permission_tags"), dict):
        raise ValueError("RBAC policy domain_permission_tags must be an object")
    for domain, tags in raw["domain_permission_tags"].items():
        if not isinstance(domain, str) or not isinstance(tags, list) or any(
            not isinstance(tag, str) or not tag.strip() for tag in tags
        ):
            raise ValueError("RBAC domain permission tags must be arrays of strings")
    for role_name, role_value in raw["roles"].items():
        if not isinstance(role_name, str) or not isinstance(role_value, dict):
            raise ValueError("RBAC roles must contain role objects")
        agents = role_value.get("agents")
        tools = role_value.get("tools")
        if not isinstance(agents, list) or any(
            not isinstance(agent, str) or not agent.strip() for agent in agents
        ):
            raise ValueError("RBAC role agents must be an array of strings")
        if not isinstance(tools, dict) or any(
            not isinstance(tool_name, str) or str(action) not in VALID_ACTIONS
            for tool_name, action in tools.items()
        ):
            raise ValueError("RBAC role tool actions are invalid")
    roles: dict[str, RolePolicy] = {}
    raw_roles = raw.get("roles", {})
    if isinstance(raw_roles, dict):
        for role_name, role_value in raw_roles.items():
            if isinstance(role_value, dict):
                roles[str(role_name)] = _role_from_mapping(str(role_name), role_value)
    raw_domain_tags = raw.get("domain_permission_tags", {})
    if not isinstance(raw_domain_tags, dict):
        raw_domain_tags = {}
    domain_permission_tags = {
        str(domain): tuple(str(tag) for tag in tags if str(tag).strip())
        for domain, tags in raw_domain_tags.items()
        if isinstance(tags, list)
    }
    policy = RbacPolicy(
        schema=str(raw["schema"]),
        default_role=str(raw.get("default_role") or ""),
        domain_permission_tags=domain_permission_tags,
        roles=roles,
    )
    errors = validate_rbac_policy(policy)
    if policy.default_role not in policy.roles:
        errors.append("default_role must reference a configured role")
    if errors:
        raise ValueError("; ".join(errors))
    return policy


# 对 Agent 配置取内容指纹，使其变化触发依赖该配置的 RBAC 重载。
def _opencode_policy_version() -> str:
    # 策略依赖保持单向：RBAC 可以加载 OpenCode，OpenCode 不反向加载 RBAC。
    # 执行 I/O 时不持有共享注册表锁，以避免锁顺序形成环。
    config = load_opencode_project_config()
    canonical = json.dumps(
        config,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# 解析配置路径并通过统一加载器读取 RBAC，同时验证 OpenCode 依赖版本。
def load_rbac_policy(path: str | Path | None = None) -> RbacPolicy:
    active_path = Path(path) if path else Path(get_runtime().settings.rbac_policy_path)
    if not active_path.is_absolute():
        active_path = PROJECT_ROOT / active_path
    return load_policy_file(
        "rbac",
        active_path,
        _parse_rbac_policy,
        dependency_version_loader=_opencode_policy_version,
    )


# 清除 RBAC 缓存和可用性记录，强制下一次重新检查策略。
def clear_rbac_policy_cache() -> None:
    clear_policy_availability_state("rbac")


# 按角色的 Agent 列表及通配符判断是否允许选择该身份。
def evaluate_role_agent_access(policy: RbacPolicy, role: str, agent_name: str) -> AgentAccessDecision:
    role_policy = _resolve_role(policy, role)
    normalized_agent = agent_name.strip()
    allowed = "*" in role_policy.agents or normalized_agent in role_policy.agents
    reason = (
        f"Role {role_policy.name} can use agent {normalized_agent}."
        if allowed
        else f"Role {role_policy.name} cannot use agent {normalized_agent}."
    )
    return AgentAccessDecision(role=role_policy.name, agent_name=normalized_agent, allowed=allowed, reason=reason)


# 解析角色对工具的具体或通配动作，缺失及无效动作统一拒绝。
def evaluate_role_tool_access(policy: RbacPolicy, role: str, tool_name: str) -> ToolAccessDecision:
    role_policy = _resolve_role(policy, role)
    normalized_tool = tool_name.strip()
    action = role_policy.tools.get(normalized_tool) or role_policy.tools.get("*") or "deny"
    if action not in VALID_ACTIONS:
        action = "deny"
    reason = f"Role {role_policy.name} policy marks {normalized_tool} as {action}."
    return ToolAccessDecision(
        role=role_policy.name,
        tool_name=normalized_tool,
        action=action,  # type: ignore[arg-type]
        requires_human_confirm=action == "ask",
        reason=reason,
    )


# 查询工具所属权限域，未知工具归入限制更严格的管理域。
def get_tool_domain(tool_name: str) -> str:
    return TOOL_DOMAINS.get(tool_name, "admin")


# 要求请求标签至少命中权限域的一项配置标签，未配置时拒绝。
def evaluate_permission_tags(
    policy: RbacPolicy,
    domain: str,
    permission_tags: tuple[str, ...] | list[str],
) -> PermissionTagDecision:
    required_tags = policy.domain_permission_tags.get(domain, ())
    active_tags = {str(tag) for tag in permission_tags if str(tag).strip()}
    matched_tags = tuple(sorted(active_tags.intersection(required_tags)))
    allowed = bool(matched_tags) if required_tags else False
    reason = (
        f"Domain {domain} matched permission tags: {', '.join(matched_tags)}."
        if allowed
        else f"Domain {domain} requires one of: {', '.join(required_tags) or 'no configured tags'}."
    )
    return PermissionTagDecision(
        domain=domain,
        allowed=allowed,
        required_tags=required_tags,
        matched_tags=matched_tags,
        reason=reason,
    )


# 对影响授权的角色与权限域配置生成稳定版本指纹。
def rbac_policy_version(policy: RbacPolicy) -> str:
    payload = {
        "schema": policy.schema,
        "default_role": policy.default_role,
        "domain_permission_tags": {
            domain: list(tags) for domain, tags in sorted(policy.domain_permission_tags.items())
        },
        "roles": {
            name: {
                "agents": list(role.agents),
                "tools": dict(sorted(role.tools.items())),
            }
            for name, role in sorted(policy.roles.items())
        },
    }
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"{policy.schema}:{digest[:16]}"


# 汇总角色说明及其非拒绝工具涉及的权限域。
def get_role_summary(policy: RbacPolicy, role: str) -> dict[str, object]:
    role_policy = _resolve_role(policy, role)
    domains = sorted(
        {
            get_tool_domain(tool_name)
            for tool_name, action in role_policy.tools.items()
            if tool_name != "*" and action != "deny"
        }
    )
    return {"name": role_policy.name, "description": role_policy.description, "domains": domains}


# 从当前 Agent 配置中筛出该角色允许使用的身份。
def resolve_role_agent_profiles(policy: RbacPolicy, role: str) -> list[dict[str, object]]:
    role_policy = _resolve_role(policy, role)
    allowed_agents = set(role_policy.agents)
    profiles: list[dict[str, object]] = []
    for profile in list_agent_profiles():
        name = str(profile.get("name") or "")
        if "*" in allowed_agents or name in allowed_agents:
            profiles.append(profile)
    return profiles


# 合并角色与 Agent 的工具动作，始终选择更严格的授权结果。
def resolve_role_tool_access(
    policy: RbacPolicy,
    role: str,
    agent: AgentProfile,
    tool_name: str,
) -> MergedToolAccessDecision:
    role_decision = evaluate_role_tool_access(policy, role, tool_name)
    agent_action = agent.tools.get(tool_name) or agent.tools.get("*") or "deny"
    if agent_action not in VALID_ACTIONS:
        agent_action = "deny"
    action = _merge_actions(role_decision.action, agent_action)  # type: ignore[arg-type]
    reason = (
        f"Role {role_decision.role} marks {tool_name} as {role_decision.action}; "
        f"Agent {agent.name} marks it as {agent_action}; final action is {action}."
    )
    return MergedToolAccessDecision(
        role=role_decision.role,
        agent_name=agent.name,
        tool_name=tool_name,
        action=action,
        domain=get_tool_domain(tool_name),
        requires_human_confirm=action == "ask",
        role_action=role_decision.action,
        agent_action=agent_action,  # type: ignore[arg-type]
        reason=reason,
    )


# 将合并后的授权动作、确认要求和原因转为接口载荷。
def serialize_tool_access(decision: MergedToolAccessDecision) -> dict[str, object]:
    return {
        "action": decision.action,
        "domain": decision.domain,
        "requires_human_confirm": decision.requires_human_confirm,
        "role_action": decision.role_action,
        "agent_action": decision.agent_action,
        "reason": decision.reason,
    }


# 检查 RBAC 是否启用且策略可用，返回试点缺失控制项与校验错误。
def evaluate_rbac_readiness(
    settings: Settings | None = None,
    *,
    root: str | Path = ".",
    policy_path: str | Path | None = None,
) -> dict[str, object]:
    active_settings = settings or get_runtime().settings
    root_path = Path(root)
    configured_path = Path(policy_path or active_settings.rbac_policy_path)
    resolved_path = configured_path if configured_path.is_absolute() else root_path / configured_path
    missing_controls: list[str] = []
    policy_errors: list[str] = []
    role_count = 0

    if not active_settings.rbac_enforced:
        missing_controls.append("rbac_not_enforced")

    try:
        policy = load_rbac_policy(resolved_path)
        role_count = len(policy.roles)
        policy_errors = validate_rbac_policy(policy)
        if policy_errors:
            missing_controls.append("rbac_policy_invalid")
    except PolicyUnavailableError as exc:
        missing_controls.append(
            "rbac_policy_missing" if exc.reason == "missing" else "rbac_policy_invalid"
        )
        policy_errors.append(f"RBAC policy is unavailable: {exc.reason}")

    return {
        "status": "passed" if not missing_controls else "warning",
        "ready_for_pilot": not missing_controls,
        "missing_controls": missing_controls,
        "policy_errors": policy_errors,
        "policy_name": "rbac",
        "role_count": role_count,
        "required_roles": sorted(REQUIRED_ROLES),
    }


# 校验必需角色、权限域及 Agent 和工具引用的完整性。
def validate_rbac_policy(policy: RbacPolicy) -> list[str]:
    errors: list[str] = []
    if policy.schema != "codeagent.rbac.v1":
        errors.append("schema must be codeagent.rbac.v1")
    missing_roles = sorted(REQUIRED_ROLES - set(policy.roles))
    if missing_roles:
        errors.append(f"missing required roles: {', '.join(missing_roles)}")
    missing_domains = sorted(set(TOOL_DOMAINS.values()) - set(policy.domain_permission_tags))
    if missing_domains:
        errors.append(f"missing domain permission tags: {', '.join(missing_domains)}")
    configured_agents = _configured_agent_names()
    configured_tools = _configured_tool_names()
    for role in policy.roles.values():
        if not role.agents:
            errors.append(f"role {role.name} has no agents")
        for agent_name in role.agents:
            if agent_name != "*" and agent_name not in configured_agents:
                errors.append(f"role {role.name} references unknown agent {agent_name}")
        if not role.tools:
            errors.append(f"role {role.name} has no tools")
        for tool_name, action in role.tools.items():
            if action not in VALID_ACTIONS:
                errors.append(f"role {role.name} tool {tool_name} has invalid action {action}")
            if tool_name != "*" and tool_name not in configured_tools:
                errors.append(f"role {role.name} references unknown tool {tool_name}")
    return errors


# 访客策略缺失时拒绝访问，其他角色保留默认策略回退。
def _resolve_role(policy: RbacPolicy, role: str) -> RolePolicy:
    normalized = role.strip() or policy.default_role
    role_policy = policy.roles.get(normalized)
    if role_policy is None and normalized != DEMO_ROLE:
        role_policy = policy.roles.get(policy.default_role)
    return role_policy or RolePolicy(
        name="anonymous",
        description="No RBAC role matched.",
        agents=[],
        tools={"*": "deny"},
    )


# 按 deny、ask、allow 的严格程度合并两层动作。
def _merge_actions(role_action: PermissionAction, agent_action: PermissionAction) -> PermissionAction:
    return max((role_action, agent_action), key=lambda action: ACTION_RANK[action])  # type: ignore[return-value]


# 规范角色配置，丢弃无效列表值并将无效工具动作收紧为拒绝。
def _role_from_mapping(name: str, value: dict[str, object]) -> RolePolicy:
    agents = [str(item).strip() for item in _as_list(value.get("agents", [])) if str(item).strip()]
    tools: dict[str, PermissionAction] = {}
    raw_tools = value.get("tools", {})
    if isinstance(raw_tools, dict):
        for tool_name, action in raw_tools.items():
            action_text = str(action).strip()
            tools[str(tool_name).strip()] = action_text if action_text in VALID_ACTIONS else "deny"  # type: ignore[assignment]
    return RolePolicy(
        name=name,
        description=str(value.get("description") or ""),
        agents=agents,
        tools=tools or {"*": "deny"},
    )


# 将支持的列表、元组或单个字符串统一成列表。
def _as_list(value: object) -> list[object]:
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, str):
        return [value]
    return []


# 从已校验的 OpenCode 配置中读取可引用的 Agent 名称。
def _configured_agent_names() -> set[str]:
    config = load_opencode_project_config()
    agents = config.get("agents", {})
    return set(agents) if isinstance(agents, dict) else set()


# 合并旧工具注册表与 MCP 目录，为策略引用校验提供完整工具集合。
def _configured_tool_names() -> set[str]:
    from app.services.codeagent_mcp_tools import list_mcp_tools

    return {tool.name for tool in TOOL_REGISTRY} | {tool.name for tool in list_mcp_tools(include_attachment_tools=True)}
