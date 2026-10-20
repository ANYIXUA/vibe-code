from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import status
from jose import jwt
from passlib.context import CryptContext

from app.core.config import Settings
from app.core.errors import ApiError, ErrorCode


password_context = CryptContext(schemes=["bcrypt_sha256"], deprecated="auto")


# 生成密码哈希，供账号持久化时使用。
def hash_password(password: str) -> str:
    return password_context.hash(password)


# 校验明文密码是否匹配保存的哈希。
def verify_password(password: str, password_hash: str) -> bool:
    return password_context.verify(password, password_hash)


# 为账号及角色签发带过期时间的 JWT 访问令牌。
def create_access_token(subject: str, settings: Settings, role: str) -> str:
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=settings.jwt_expire_minutes)
    payload: dict[str, Any] = {"sub": subject, "role": role, "exp": expires_at}
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


# 使用配置的算法和密钥验证 JWT 并解析声明。
def decode_access_token(token: str, settings: Settings) -> dict[str, Any]:
    return jwt.decode(token, settings.jwt_secret_key, algorithms=[settings.jwt_algorithm])


# 构造统一未认证错误，并附带 Bearer 认证响应头。
def unauthorized_error() -> ApiError:
    return ApiError(
        status_code=status.HTTP_401_UNAUTHORIZED,
        code=ErrorCode.AUTH_UNAUTHORIZED,
        message="Could not validate credentials.",
        headers={"WWW-Authenticate": "Bearer"},
    )
