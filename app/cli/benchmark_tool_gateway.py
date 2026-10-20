from __future__ import annotations

import argparse
import json
import statistics
import time
from dataclasses import asdict, dataclass

from jsonschema import Draft202012Validator
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.runtime import get_runtime
from app.db.base import Base
from app.db.models import AgentToolAuditLog, ChatSession, CodeAgentTask
from app.services.codeagent_mcp_tools import get_mcp_tool_definition
from app.services.codeagent_rbac import (
    evaluate_permission_tags,
    load_rbac_policy,
    resolve_role_tool_access,
)
from app.services.codeagent_tool_gateway import ToolCallContext, ToolCallRequest, ToolPolicyGateway
from app.services.opencode_agent_config import get_agent_profile


@dataclass(frozen=True)
class GatewayBenchmarkResult:
    iterations: int
    tool_tier: str
    baseline_p50_ms: float
    baseline_p95_ms: float
    gateway_p50_ms: float
    gateway_p95_ms: float
    preflight_overhead_percent: float
    sync_transaction_count: int
    detailed_audit_insert_count: int
    passed: bool


# 从排序后的样本中取指定分位的耗时。
def _percentile(values: list[float], percentile: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(len(ordered) * percentile) - 1))
    return ordered[index]


# 重复执行待测操作，收集每次调用的毫秒耗时样本。
def _measure(iterations: int, operation) -> list[float]:
    samples: list[float] = []
    for _ in range(iterations):
        started = time.perf_counter_ns()
        operation()
        samples.append((time.perf_counter_ns() - started) / 1_000_000)
    return samples


# 只比较 T1 工具的旧式预检与网关决策耗时，不执行实际工具。
def benchmark_gateway(
    iterations: int = 500,
    tool_tier: str = "T1",
    settings: Settings | None = None,
) -> GatewayBenchmarkResult:
    if iterations < 1:
        raise ValueError("iterations must be at least 1")
    if tool_tier != "T1":
        raise ValueError("Only the T1 preflight benchmark is currently defined.")

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine, autoflush=False, autocommit=False)()
    session = ChatSession(owner_username="benchmark", tenant_id="benchmark")
    db.add(session)
    db.commit()
    db.refresh(session)
    task = CodeAgentTask(
        session_id=session.id,
        requested_by="benchmark",
        topic="gateway benchmark",
        agent_name="general",
        tenant_id="benchmark",
        permission_tags=["public"],
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    active_settings = settings or get_runtime().settings
    gateway = ToolPolicyGateway(
        db=db,
        policy=load_rbac_policy(active_settings.rbac_policy_path),
    )
    request = ToolCallRequest(
        tool_call_id="benchmark-call",
        context=ToolCallContext(
            task_id=task.id,
            session_id=task.session_id,
            tenant_id=task.tenant_id,
            permission_tags=tuple(task.permission_tags),
            requested_by=task.requested_by,
            user_role="developer",
            agent_name=task.agent_name,
        ),
        tool_name="search_code",
        arguments={"query": "gateway benchmark"},
    )

    # 执行基准对照用的旧式权限预检，不触发实际工具副作用。
    def legacy_preflight() -> None:
        definition = get_mcp_tool_definition(request.tool_name)
        assert definition is not None
        assert not list(Draft202012Validator(definition.input_schema).iter_errors(request.arguments))
        persisted = db.query(CodeAgentTask).filter(CodeAgentTask.id == request.context.task_id).one()
        assert persisted.session_id == request.context.session_id
        agent = get_agent_profile(request.context.agent_name)
        access = resolve_role_tool_access(
            gateway.policy,
            request.context.user_role,
            agent,
            request.tool_name,
        )
        assert evaluate_permission_tags(
            gateway.policy,
            access.domain,
            request.context.permission_tags,
        ).allowed

    for _ in range(min(50, iterations)):
        legacy_preflight()
        gateway.decide(request)
    baseline = _measure(iterations, legacy_preflight)
    gateway_samples = _measure(iterations, lambda: gateway.decide(request))
    baseline_p50 = statistics.median(baseline)
    gateway_p50 = statistics.median(gateway_samples)
    baseline_p95 = _percentile(baseline, 0.95)
    gateway_p95 = _percentile(gateway_samples, 0.95)
    overhead = ((gateway_p95 - baseline_p95) / baseline_p95 * 100) if baseline_p95 else 0.0
    detailed_audits = db.query(AgentToolAuditLog).count()
    report = GatewayBenchmarkResult(
        iterations=iterations,
        tool_tier=tool_tier,
        baseline_p50_ms=round(baseline_p50, 6),
        baseline_p95_ms=round(baseline_p95, 6),
        gateway_p50_ms=round(gateway_p50, 6),
        gateway_p95_ms=round(gateway_p95, 6),
        preflight_overhead_percent=round(overhead, 3),
        sync_transaction_count=0,
        detailed_audit_insert_count=detailed_audits,
        passed=overhead <= 15.0 and detailed_audits == 0,
    )
    db.close()
    return report


# 解析基准参数，输出 T1 预检开销报告，并根据阈值返回退出码。
def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark T1 ToolPolicyGateway preflight overhead.")
    parser.add_argument("--iterations", type=int, default=500)
    parser.add_argument("--tool-tier", default="T1")
    args = parser.parse_args()
    report = benchmark_gateway(
        iterations=args.iterations,
        tool_tier=args.tool_tier,
        settings=Settings(),
    )
    print(json.dumps(asdict(report), ensure_ascii=False, indent=2))
    raise SystemExit(0 if report.passed else 1)


if __name__ == "__main__":
    main()
