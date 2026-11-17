from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.core.runtime import RuntimeContextNotBound, get_runtime
from app.db.models import (
    CodeAgentAuditOutbox,
    CodeAgentBudgetRecord,
    CodeAgentTask,
    CodeAgentToolCall,
)
from app.services.codeagent_mcp_tools import list_mcp_tools
from app.services.policy_availability import (
    clear_policy_availability_state,
    load_policy_file,
)


BudgetUnit = Literal["count", "seconds"]
BudgetExceedAction = Literal["deny", "require_approval"]
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_POLICY_PATH = PROJECT_ROOT / "config" / "budget_policies.json"
POLICY_VERSION = "20260811-01"
_BUCKET_NAME = re.compile(r"^[a-z][a-z0-9-]{0,99}$")


class BudgetConcurrencyError(RuntimeError):
    """执行前无法安全锁定任务预算。"""


@dataclass(frozen=True)
class BudgetContributor:
    tools: tuple[str, ...]
    amount: int


@dataclass(frozen=True)
class BudgetBucket:
    name: str
    window_type: Literal["task", "rolling"]
    rolling_hours: int | None
    limit: int
    unit: BudgetUnit
    on_exceed: BudgetExceedAction
    contributors: tuple[BudgetContributor, ...]

    # 查找当前工具在该预算桶中一次执行应计入的额度。
    def amount_for(self, tool_name: str) -> int | None:
        for contributor in self.contributors:
            if tool_name in contributor.tools:
                return contributor.amount
        return None


@dataclass(frozen=True)
class BudgetPolicy:
    version: str
    buckets: tuple[BudgetBucket, ...]


@dataclass(frozen=True)
class BudgetUsage:
    bucket_name: str
    used: int
    requested: int
    limit: int
    unit: BudgetUnit
    window_key: str
    on_exceed: BudgetExceedAction

    # 计算本次请求获准后预算桶的预计累计用量。
    @property
    def would_use(self) -> int:
        return self.used + self.requested

    # 序列化预算用量、限额和超额策略，供观察结果与审计复用。
    def as_dict(self) -> dict[str, object]:
        return {
            "bucket_name": self.bucket_name,
            "used": self.used,
            "requested": self.requested,
            "would_use": self.would_use,
            "limit": self.limit,
            "unit": self.unit,
            "window_key": self.window_key,
            "on_exceed": self.on_exceed,
        }


@dataclass(frozen=True)
class BudgetCheck:
    allowed: bool
    requires_approval: bool
    exceeded: tuple[BudgetUsage, ...]
    usages: tuple[BudgetUsage, ...]
    policy_version: str
    consumed: bool


# 对工具名和风险级别取指纹，使注册表变化触发预算策略重新校验。
def _tool_registry_version() -> str:
    payload = [
        {"name": tool.name, "risk_tier": tool.risk_tier}
        for tool in list_mcp_tools(include_attachment_tools=True)
    ]
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# 校验任务窗口或有界的滚动小时窗口，拒绝布尔值等无效配置。
def _parse_window(raw: object) -> tuple[Literal["task", "rolling"], int | None]:
    if raw == "task":
        return "task", None
    if (
        isinstance(raw, dict)
        and set(raw) == {"type", "hours"}
        and raw["type"] == "rolling"
        and isinstance(raw["hours"], int)
        and not isinstance(raw["hours"], bool)
        and 1 <= raw["hours"] <= 8760
    ):
        return "rolling", raw["hours"]
    raise ValueError("Budget window must be task or a bounded rolling-hours object")


# 校验预算结构、工具引用及桶内唯一性，并构造不可变策略。
def _parse_policy(text: str) -> BudgetPolicy:
    raw = json.loads(text)
    if not isinstance(raw, dict) or set(raw) != {"version", "buckets"}:
        raise ValueError("Budget policy root fields are invalid")
    if raw["version"] != POLICY_VERSION:
        raise ValueError("Budget policy version is invalid")
    if not isinstance(raw["buckets"], list):
        raise ValueError("Budget buckets must be an array")

    known_tools = {tool.name for tool in list_mcp_tools(include_attachment_tools=True)}
    names: set[str] = set()
    buckets: list[BudgetBucket] = []
    for item in raw["buckets"]:
        if not isinstance(item, dict) or set(item) != {
            "name",
            "window",
            "limit",
            "unit",
            "on_exceed",
            "contributors",
        }:
            raise ValueError("Budget bucket fields are invalid")
        name = item["name"]
        unit = item["unit"]
        on_exceed = item["on_exceed"]
        limit = item["limit"]
        if not isinstance(name, str) or not _BUCKET_NAME.fullmatch(name) or name in names:
            raise ValueError("Budget bucket name is invalid or duplicated")
        if unit not in {"count", "seconds"}:
            raise ValueError("Budget unit is invalid")
        if on_exceed not in {"deny", "require_approval"}:
            raise ValueError("Budget on_exceed is invalid")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("Budget limit must be a positive integer")
        if not isinstance(item["contributors"], list) or not item["contributors"]:
            raise ValueError("Budget contributors must be a non-empty array")
        window_type, rolling_hours = _parse_window(item["window"])

        contributors: list[BudgetContributor] = []
        contributed_tools: set[str] = set()
        for raw_contributor in item["contributors"]:
            allowed_fields = {"tools"} if unit == "count" else {"tools", "amount"}
            required_fields = {"tools"} if unit == "count" else {"tools", "amount"}
            if (
                not isinstance(raw_contributor, dict)
                or not required_fields <= set(raw_contributor) <= allowed_fields
            ):
                raise ValueError("Budget contributor fields are invalid")
            tools = raw_contributor["tools"]
            if (
                not isinstance(tools, list)
                or not tools
                or any(not isinstance(tool, str) or tool not in known_tools for tool in tools)
                or len(set(tools)) != len(tools)
                or contributed_tools.intersection(tools)
            ):
                raise ValueError("Budget contributor tools are invalid or duplicated")
            amount = 1 if unit == "count" else raw_contributor["amount"]
            if not isinstance(amount, int) or isinstance(amount, bool) or amount < 1:
                raise ValueError("Budget contributor amount must be a positive integer")
            contributed_tools.update(tools)
            contributors.append(BudgetContributor(tools=tuple(tools), amount=amount))

        names.add(name)
        buckets.append(
            BudgetBucket(
                name=name,
                window_type=window_type,
                rolling_hours=rolling_hours,
                limit=limit,
                unit=unit,
                on_exceed=on_exceed,
                contributors=tuple(contributors),
            )
        )
    return BudgetPolicy(version=POLICY_VERSION, buckets=tuple(buckets))


# 按显式路径、运行时配置和默认值的顺序确定预算策略位置。
def _active_policy_path(path: str | Path | None) -> Path:
    if path is not None:
        active = Path(path)
    else:
        try:
            active = Path(get_runtime().settings.budget_policy_path)
        except RuntimeContextNotBound:
            active = DEFAULT_POLICY_PATH
    return active if active.is_absolute() else PROJECT_ROOT / active


# 通过统一策略加载器读取预算规则，并绑定当前工具注册表版本。
def load_budget_policy(path: str | Path | None = None) -> BudgetPolicy:
    return load_policy_file(
        "budget",
        _active_policy_path(path),
        _parse_policy,
        dependency_version_loader=_tool_registry_version,
    )


# 清除预算策略的缓存及可用性状态，供后续加载重新验证。
def clear_budget_policy_cache() -> None:
    clear_policy_availability_state("budget")


# 将有无时区的时间统一成 UTC，确保预算窗口可比较。
def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


# 生成预算窗口标识，并为滚动窗口提供历史用量的查询下界。
def _window(bucket: BudgetBucket, now: datetime) -> tuple[str, datetime | None]:
    if bucket.window_type == "task":
        return "task", None
    assert bucket.rolling_hours is not None
    utc_now = _as_utc(now)
    window_key = f"rolling:{bucket.rolling_hours}:{utc_now.strftime('%Y%m%d%H')}"
    return window_key, utc_now - timedelta(hours=bucket.rolling_hours)


# 对任务版本做条件更新，串行化同一任务的预算检查与预留。
def _lock_task_budget_boundary(db: Session, tenant_id: str, task_id: str) -> None:
    version = (
        db.query(CodeAgentTask.state_version)
        .filter(
            CodeAgentTask.id == task_id,
            CodeAgentTask.tenant_id == tenant_id,
        )
        .scalar()
    )
    if version is None:
        raise BudgetConcurrencyError("Budget task boundary is unavailable")
    try:
        updated = (
            db.query(CodeAgentTask)
            .filter(
                CodeAgentTask.id == task_id,
                CodeAgentTask.tenant_id == tenant_id,
                CodeAgentTask.state_version == version,
            )
            .update(
                {CodeAgentTask.state_version: CodeAgentTask.state_version},
                synchronize_session=False,
            )
        )
    except OperationalError as exc:
        raise BudgetConcurrencyError("Budget task boundary could not be locked") from exc
    if updated != 1:
        raise BudgetConcurrencyError("Budget task boundary changed concurrently")


# 从持久化账本累计任务在指定预算桶及时间窗口内的已用额度。
def _used_amount(
    db: Session,
    *,
    task_id: str,
    bucket_name: str,
    cutoff: datetime | None,
) -> int:
    query = db.query(func.coalesce(func.sum(CodeAgentBudgetRecord.amount), 0)).filter(
        CodeAgentBudgetRecord.task_id == task_id,
        CodeAgentBudgetRecord.bucket_name == bucket_name,
    )
    if cutoff is not None:
        query = query.filter(CodeAgentBudgetRecord.created_at >= cutoff)
    return int(query.scalar() or 0)


# 按工具调用与事件类型去重，暂存预算审计意图以随外层事务提交。
def _add_outbox_once(
    db: Session,
    *,
    event_type: str,
    tool_call: CodeAgentToolCall,
    usages: tuple[BudgetUsage, ...],
) -> None:
    exists = (
        db.query(CodeAgentAuditOutbox.id)
        .filter(
            CodeAgentAuditOutbox.aggregate_type == "tool_call",
            CodeAgentAuditOutbox.aggregate_id == tool_call.id,
            CodeAgentAuditOutbox.event_type == event_type,
        )
        .first()
    )
    if exists is not None:
        return
    db.add(
        CodeAgentAuditOutbox(
            tenant_id=tool_call.tenant_id,
            permission_tags=list(tool_call.permission_tags or []),
            aggregate_type="tool_call",
            aggregate_id=tool_call.id,
            event_type=event_type,
            payload={
                "tool_name": tool_call.tool_name,
                "requested_by": tool_call.requested_by,
                "task_id": tool_call.task_id,
                "session_id": tool_call.session_id,
                "action": event_type,
                "risk_level": "budget",
                "status": event_type,
                "input_summary": {"tool_call_id": tool_call.tool_call_id},
                "output_summary": {
                    "budget_usages": [usage.as_dict() for usage in usages]
                },
            },
            status="pending",
            attempt_count=0,
            available_at=datetime.now(timezone.utc),
        )
    )


# 在任务边界锁内检查所有适用预算，按调用幂等扣减并记录超额审批需求。
def evaluate_and_consume_budget(
    db: Session,
    *,
    tenant_id: str,
    task_id: str,
    tool_call: CodeAgentToolCall,
    tool_name: str,
    approved_overage: bool = False,
    approved_bucket_names: frozenset[str] | None = None,
    path: str | Path | None = None,
    now: datetime | None = None,
) -> BudgetCheck:
    policy = load_budget_policy(path)
    applicable = [
        (bucket, amount)
        for bucket in policy.buckets
        if (amount := bucket.amount_for(tool_name)) is not None
    ]
    if not applicable:
        return BudgetCheck(
            allowed=True,
            requires_approval=False,
            exceeded=(),
            usages=(),
            policy_version=policy.version,
            consumed=False,
        )
    if (
        tool_call.task_id != task_id
        or tool_call.tenant_id != tenant_id
        or tool_call.tool_name != tool_name
    ):
        raise ValueError("Budget tool call does not match its task boundary")

    # 先锁任务再读取历史用量，防止不同调用同时通过相同的剩余额度检查。
    _lock_task_budget_boundary(db, tenant_id, task_id)
    active_now = now or datetime.now(timezone.utc)
    usages: list[BudgetUsage] = []
    existing_buckets = {
        name
        for (name,) in (
            db.query(CodeAgentBudgetRecord.bucket_name)
            .filter(
                CodeAgentBudgetRecord.task_id == task_id,
                CodeAgentBudgetRecord.tool_call_id == tool_call.id,
            )
            .all()
        )
    }
    for bucket, amount in applicable:
        window_key, cutoff = _window(bucket, active_now)
        usages.append(
            BudgetUsage(
                bucket_name=bucket.name,
                used=_used_amount(
                    db,
                    task_id=task_id,
                    bucket_name=bucket.name,
                    cutoff=cutoff,
                ),
                requested=0 if bucket.name in existing_buckets else amount,
                limit=bucket.limit,
                unit=bucket.unit,
                window_key=window_key,
                on_exceed=bucket.on_exceed,
            )
        )
    usage_tuple = tuple(usages)
    exceeded = tuple(
        usage
        for usage in usage_tuple
        if usage.requested > 0 and usage.would_use > usage.limit
    )
    hard_denial = any(usage.on_exceed == "deny" for usage in exceeded)
    approved_names = (
        frozenset(usage.bucket_name for usage in exceeded)
        if approved_overage and approved_bucket_names is None
        else (approved_bucket_names or frozenset())
    )
    unapproved_overage = any(
        usage.on_exceed == "require_approval"
        and usage.bucket_name not in approved_names
        for usage in exceeded
    )
    requires_approval = bool(exceeded) and not hard_denial and unapproved_overage
    if hard_denial or requires_approval:
        _add_outbox_once(
            db,
            event_type="budget_exceeded",
            tool_call=tool_call,
            usages=exceeded,
        )
        return BudgetCheck(
            allowed=False,
            requires_approval=requires_approval,
            exceeded=exceeded,
            usages=usage_tuple,
            policy_version=policy.version,
            consumed=False,
        )

    created = False
    for usage in usage_tuple:
        if usage.requested == 0:
            continue
        record = CodeAgentBudgetRecord(
            id=str(uuid.uuid4()),
            tenant_id=tenant_id,
            task_id=task_id,
            bucket_name=usage.bucket_name,
            tool_call_id=tool_call.id,
            unit=usage.unit,
            amount=usage.requested,
            window_key=usage.window_key,
            created_at=active_now,
        )
        try:
            # 唯一键竞争仅回滚当前保存点，保留外层已取得的任务预算锁。
            with db.begin_nested():
                db.add(record)
                db.flush()
        except IntegrityError:
            # 同一调用的竞争按幂等重放处理；任务锁阻止不同调用
            # 同时预留额度而突破同一任务的预算上限。
            continue
        created = True
    if created:
        _add_outbox_once(
            db,
            event_type="budget_approved" if exceeded and approved_overage else "budget_consumed",
            tool_call=tool_call,
            usages=usage_tuple,
        )
    return BudgetCheck(
        allowed=True,
        requires_approval=False,
        exceeded=exceeded,
        usages=usage_tuple,
        policy_version=policy.version,
        consumed=created,
    )
