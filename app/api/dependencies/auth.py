from typing import TypedDict

from fastapi import Depends
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError
from sqlalchemy.orm import Session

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


def get_current_user(
    token: str | None = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> AuthenticatedUser:
    if not token:
        raise unauthorized_error()
    return authenticate_access_token(db, token)


def authenticate_access_token(db: Session, token: str) -> AuthenticatedUser:
    """Resolve an access token without coupling authentication to HTTP dependencies."""

    settings = get_runtime().settings
    try:
        payload = decode_access_token(token, settings)
    except JWTError:
        raise unauthorized_error()
    username = str(payload.get("sub") or "")
    if not username:
        raise unauthorized_error()
    user = get_user_by_username(db, username)
    if not user or not user.is_active:
        raise unauthorized_error()
    return {
        "username": username,
        "role": user.role,
        "tenant_id": user.tenant_id,
        "permission_tags": list(user.permission_tags or []),
    }
