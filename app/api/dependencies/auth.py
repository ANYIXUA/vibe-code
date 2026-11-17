from typing import TypedDict

from fastapi import Depends, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError
from sqlalchemy.orm import Session

from app.core.config import DEMO_ROLE
from app.core.errors import ApiError, ErrorCode
from app.core.runtime import get_runtime
from app.core.security import decode_access_token, unauthorized_error
from app.db.session import get_db
from app.services.users import get_user_by_username


oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login", auto_error=False)


class AuthenticatedUser(TypedDict):
    username: str
    role: str
    tenant_id: str
    permission_tags: list[str]


# 从请求依赖中取得访问令牌，再验证账号是否存在且处于启用状态。
def get_current_user(
    token: str | None = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> AuthenticatedUser:
    if not token:
        raise unauthorized_error()
    return authenticate_access_token(db, token)


def get_internal_user(current_user: AuthenticatedUser = Depends(get_current_user)) -> AuthenticatedUser:
    if current_user["role"] == DEMO_ROLE:
        raise ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.AUTH_FORBIDDEN, "This endpoint is unavailable to demo guests.")
    return current_user


def authenticate_access_token(db: Session, token: str) -> AuthenticatedUser:
    """独立验证访问令牌，避免将认证逻辑绑定到 HTTP 依赖注入。"""

    settings = get_runtime().settings
    try:
        payload = decode_access_token(token, settings)
    except JWTError:
        raise unauthorized_error()
    username = str(payload.get("sub") or "")
    if not username:
        raise unauthorized_error()
    user = get_user_by_username(db, username)
    if not user or not user.is_active or (user.role == DEMO_ROLE and not settings.auth_demo_enabled):
        raise unauthorized_error()
    return {
        "username": username,
        "role": user.role,
        "tenant_id": user.tenant_id,
        "permission_tags": list(user.permission_tags or []),
    }
