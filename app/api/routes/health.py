from fastapi import APIRouter, status

from app.core.errors import ApiError, ErrorCode
from app.services.codeagent_rbac import load_rbac_policy
from app.services.codeagent_tools import load_sql_tool_policy
from app.services.opencode_agent_config import load_opencode_project_config
from app.services.policy_availability import (
    PolicyUnavailableError,
    policy_readiness_snapshot,
)


router = APIRouter()


# 返回进程健康状态，并刷新授权策略的可用性快照。
@router.get("/health")
def health() -> dict[str, object]:
    return {"status": "ok", "policies": _refresh_policy_readiness()}


# 重新验证授权策略可读且有效后，报告服务是否可以接收流量。
@router.get("/ready")
def readiness() -> dict[str, object]:
    snapshot = _refresh_policy_readiness()
    if snapshot["ready"] is not True:
        raise ApiError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code=ErrorCode.POLICY_UNAVAILABLE,
            message="Required authorization policies are unavailable.",
        )
    return {"status": "ready", "policies": snapshot}


# 刷新 Agent、RBAC 和 SQL 策略，让就绪检查及时发现授权规则失效。
def _refresh_policy_readiness() -> dict[str, object]:
    for loader in (load_opencode_project_config, load_rbac_policy, load_sql_tool_policy):
        try:
            loader()
        except PolicyUnavailableError:
            continue
    return policy_readiness_snapshot()
