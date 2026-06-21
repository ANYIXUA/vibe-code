from fastapi import APIRouter

from app.api.routes.alerts import router as alerts_router
from app.api.routes.auth import router as auth_router
from app.api.routes.code_agent import router as code_agent_router
from app.api.routes.health import router as health_router


api_router = APIRouter()
api_router.include_router(health_router)#健康检查
api_router.include_router(auth_router, prefix="/auth", tags=["auth"])#认证鉴权
api_router.include_router(code_agent_router, prefix="/code-agent", tags=["code-agent"])#codeAgent核心任务路由
api_router.include_router(alerts_router, prefix="/alerts", tags=["alerts"])#告警回调路由
