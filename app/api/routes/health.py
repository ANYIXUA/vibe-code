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


@router.get("/health")
def health() -> dict[str, object]:
    return {"status": "ok", "policies": _refresh_policy_readiness()}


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


def _refresh_policy_readiness() -> dict[str, object]:
    for loader in (load_opencode_project_config, load_rbac_policy, load_sql_tool_policy):
        try:
            loader()
        except PolicyUnavailableError:
            continue
    return policy_readiness_snapshot()
