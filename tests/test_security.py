from app.core.security import hash_password, verify_password


def test_password_hash_can_be_verified() -> None:
    password_hash = hash_password("admin123456")

    assert password_hash != "admin123456"
    assert verify_password("admin123456", password_hash) is True
    assert verify_password("wrong-password", password_hash) is False
