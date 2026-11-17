from secrets import token_urlsafe
from uuid import uuid4

from sqlalchemy.orm import Session

from app.core.config import DEMO_ROLE, Settings
from app.core.security import hash_password, verify_password
from app.db.models import DEFAULT_TENANT_ID, UserAccount


# 按唯一用户名查找账号，供注册、引导创建和认证复用。
def get_user_by_username(db: Session, username: str) -> UserAccount | None:
    return db.query(UserAccount).filter(UserAccount.username == username).one_or_none()


# 对密码做哈希后创建账号，并提交及刷新数据库生成字段。
def create_user_account(
    db: Session, username: str, password: str, role: str = "user", *, tenant_id: str = DEFAULT_TENANT_ID
) -> UserAccount:
    user = UserAccount(username=username, password_hash=hash_password(password), role=role, tenant_id=tenant_id)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def create_demo_guest(db: Session) -> UserAccount:
    """为一次演示登录创建独立身份，供 API 和 Worker 共同识别。"""
    return create_user_account(db, f"demo_{uuid4().hex}", token_urlsafe(32), role=DEMO_ROLE, tenant_id="demo")


# 只更新显式提供的密码、角色及启用状态，密码始终保存哈希。
def update_user_account(
    db: Session,
    user: UserAccount,
    password: str | None = None,
    role: str | None = None,
    is_active: bool | None = None,
) -> UserAccount:
    if password is not None:
        user.password_hash = hash_password(password)
    if role is not None:
        user.role = role
    if is_active is not None:
        user.is_active = is_active
    db.commit()
    db.refresh(user)
    return user


# 按用户名复用或创建账号，仅在允许覆盖时更新并启用已有账号。
def upsert_user_account(
    db: Session,
    username: str,
    password: str,
    role: str = "user",
    update_existing: bool = False,
) -> UserAccount:
    user = get_user_by_username(db, username)
    if user and update_existing:
        return update_user_account(db, user, password=password, role=role, is_active=True)
    if user:
        return user
    return create_user_account(db, username=username, password=password, role=role)


# 仅在显式启用引导账号时校验运行安全配置，再创建或复用账号。
def ensure_development_demo_user(db: Session, settings: Settings) -> UserAccount | None:
    """仅在启用引导创建时，创建显式配置的初始账号。"""
    if not settings.auth_bootstrap_enabled:
        return None
    settings.validate_runtime_security()
    return upsert_user_account(
        db=db,
        username=settings.auth_bootstrap_username,
        password=settings.auth_bootstrap_password,
        role=settings.auth_bootstrap_role,
    )


# 先拒绝不存在或停用账号，再校验密码哈希并返回认证账号。
def authenticate_user(db: Session, username: str, password: str) -> UserAccount | None:
    user = get_user_by_username(db, username)
    if not user or not user.is_active or user.role == DEMO_ROLE:
        return None
    if not verify_password(password, user.password_hash):
        return None
    return user
