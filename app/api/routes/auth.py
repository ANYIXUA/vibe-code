from secrets import compare_digest

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.dependencies.auth import AuthenticatedUser, get_current_user
from app.core.config import Settings
from app.core.errors import ApiError, ErrorCode
from app.core.runtime import get_runtime
from app.core.security import create_access_token
from app.db.session import get_db
from app.services.users import authenticate_user, create_demo_guest


router = APIRouter()


class LoginRequest(BaseModel):
    username: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


def _invalid_credentials() -> ApiError:
    return ApiError(
        status_code=status.HTTP_401_UNAUTHORIZED,
        code=ErrorCode.AUTH_INVALID_CREDENTIALS,
        message="Invalid credentials.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _matches_demo_credentials(username: str, password: str, settings: Settings) -> bool:
    return (
        bool(settings.auth_demo_password)
        and username == settings.auth_demo_username
        and compare_digest(password.encode("utf-8", errors="surrogatepass"), settings.auth_demo_password.encode("utf-8"))
    )


# 验证用户名和密码，为启用中的账号签发访问令牌。
@router.post("/login", response_model=TokenResponse)
def login(payload: LoginRequest, db: Session = Depends(get_db)) -> TokenResponse:
    settings = get_runtime().settings
    user = authenticate_user(db, payload.username, payload.password)
    if not user or _matches_demo_credentials(user.username, payload.password, settings):
        raise _invalid_credentials()
    token = create_access_token(user.username, settings, user.role)
    return TokenResponse(access_token=token)


def _require_demo_enabled(settings: Settings) -> None:
    if not settings.auth_demo_enabled:
        raise ApiError(
            status_code=status.HTTP_404_NOT_FOUND,
            code=ErrorCode.NOT_FOUND,
            message="Resource not found.",
        )

def _issue_guest_token(db: Session, settings: Settings, response: Response) -> TokenResponse:
    user = create_demo_guest(db)
    token = create_access_token(user.username, settings, user.role)
    response.headers["Cache-Control"] = "no-store"
    return TokenResponse(access_token=token)


@router.post("/demo/login", response_model=TokenResponse)
def demo_login(payload: LoginRequest, response: Response, db: Session = Depends(get_db)) -> TokenResponse:
    settings = get_runtime().settings
    _require_demo_enabled(settings)
    if not _matches_demo_credentials(payload.username, payload.password, settings):
        raise _invalid_credentials()
    return _issue_guest_token(db, settings, response)


@router.post("/demo/session", response_model=TokenResponse)
def start_guest_session(response: Response, db: Session = Depends(get_db)) -> TokenResponse:
    settings = get_runtime().settings
    _require_demo_enabled(settings)
    return _issue_guest_token(db, settings, response)


# 返回认证依赖已经校验过的当前账号信息。
@router.get("/me")
def me(current_user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, object]:
    return dict(current_user)
