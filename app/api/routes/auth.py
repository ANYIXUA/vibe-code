from fastapi import APIRouter, Depends, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.dependencies.auth import AuthenticatedUser, get_current_user
from app.core.errors import ApiError, ErrorCode
from app.core.runtime import get_runtime
from app.core.security import create_access_token
from app.db.session import get_db
from app.services.users import authenticate_user


router = APIRouter()


class LoginRequest(BaseModel):
    username: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


# 验证用户名和密码，为启用中的账号签发访问令牌。
@router.post("/login", response_model=TokenResponse)
def login(payload: LoginRequest, db: Session = Depends(get_db)) -> TokenResponse:
    settings = get_runtime().settings
    user = authenticate_user(db, payload.username, payload.password)
    if not user:
        raise ApiError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code=ErrorCode.AUTH_INVALID_CREDENTIALS,
            message="Invalid credentials.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = create_access_token(user.username, settings, user.role)
    return TokenResponse(access_token=token)


# 返回认证依赖已经校验过的当前账号信息。
@router.get("/me")
def me(current_user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, object]:
    return dict(current_user)
