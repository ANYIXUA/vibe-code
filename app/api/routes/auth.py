from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.dependencies.auth import AuthenticatedUser, get_current_user
from app.core.runtime import get_runtime
from app.core.security import create_access_token
from app.db.session import get_db
from app.services.users import authenticate_user, ensure_development_demo_user


router = APIRouter()


class LoginRequest(BaseModel):
    username: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


@router.post("/login", response_model=TokenResponse)
def login(payload: LoginRequest, db: Session = Depends(get_db)) -> TokenResponse:
    settings = get_runtime().settings
    ensure_development_demo_user(db, settings)
    user = authenticate_user(db, payload.username, payload.password)
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")
    token = create_access_token(user.username, settings, user.role)
    return TokenResponse(access_token=token)


@router.get("/me")
def me(current_user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, object]:
    return dict(current_user)
