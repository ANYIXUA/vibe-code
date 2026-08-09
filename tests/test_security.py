import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.routes import auth as auth_routes
from app.api.routes.auth import LoginRequest
from app.core.config import Settings
from app.core.runtime import bind_runtime
from app.core.security import hash_password, verify_password
from app.db.base import Base
from app.db.models import UserAccount
from app.services.users import (
    authenticate_user,
    create_user_account,
    ensure_development_demo_user,
)


def test_password_hash_can_be_verified() -> None:
    password = "test-only-strong-password"
    password_hash = hash_password(password)

    assert password_hash != password
    assert verify_password(password, password_hash) is True
    assert verify_password("wrong-password", password_hash) is False


def _make_user_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return engine, sessionmaker(bind=engine, autoflush=False, autocommit=False)()


def _secure_settings(**overrides) -> Settings:
    values = {
        "app_env": "test",
        "database_url_override": "sqlite:///:memory:",
        "jwt_secret_key": "j" * 48,
        "alert_webhook_token": "a" * 48,
        "codeagent_confirmation_secret": "c" * 48,
        "auth_bootstrap_enabled": False,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_bootstrap_user_is_disabled_without_explicit_opt_in() -> None:
    engine, db = _make_user_db()
    try:
        assert ensure_development_demo_user(db, _secure_settings()) is None
        assert db.query(UserAccount).count() == 0
    finally:
        db.close()
        engine.dispose()


def test_explicit_bootstrap_creates_the_configured_user() -> None:
    engine, db = _make_user_db()
    settings = _secure_settings(
        auth_bootstrap_enabled=True,
        auth_bootstrap_username="bootstrap-operator",
        auth_bootstrap_password="test-only-bootstrap-password",
        auth_bootstrap_role="operator",
    )
    try:
        settings.validate_runtime_security()
        user = ensure_development_demo_user(db, settings)

        assert user is not None
        assert user.username == "bootstrap-operator"
        assert user.role == "operator"
        assert authenticate_user(db, "bootstrap-operator", "test-only-bootstrap-password") is user
    finally:
        db.close()
        engine.dispose()


def test_invalid_explicit_bootstrap_never_creates_an_account() -> None:
    engine, db = _make_user_db()
    settings = _secure_settings(
        auth_bootstrap_enabled=True,
        auth_bootstrap_username="",
        auth_bootstrap_password="weak",
    )
    try:
        with pytest.raises(RuntimeError, match="AUTH_BOOTSTRAP"):
            ensure_development_demo_user(db, settings)
        assert db.query(UserAccount).count() == 0
    finally:
        db.close()
        engine.dispose()


def test_login_never_bootstraps_an_account_implicitly(monkeypatch, make_test_runtime) -> None:
    settings = _secure_settings()
    runtime = make_test_runtime(settings)
    Base.metadata.create_all(bind=runtime.engine)
    db = runtime.session_factory()
    create_user_account(db, "existing-user", "test-only-existing-password", role="user")
    monkeypatch.setattr(
        auth_routes,
        "ensure_development_demo_user",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("login bootstrapped an account")),
        raising=False,
    )
    try:
        with bind_runtime(runtime):
            response = auth_routes.login(
                LoginRequest(
                    username="existing-user",
                    password="test-only-existing-password",
                ),
                db=db,
            )
        assert response.access_token
    finally:
        db.close()
