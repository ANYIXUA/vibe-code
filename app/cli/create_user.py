from __future__ import annotations

import argparse
import getpass

from app.core.config import get_settings
from app.core.logging import setup_logging
from app.db.session import SessionLocal, init_db
from app.services.users import upsert_user_account


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Create or update a CodeAgent user account.")
    parser.add_argument("--username", required=True, help="Login username.")
    parser.add_argument("--password", help="Login password. Prompts securely when omitted.")
    parser.add_argument("--role", default="user", choices=["user", "operator", "admin"], help="User role.")
    parser.add_argument("--update-existing", action="store_true", help="Update password and role if the user already exists.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    settings = get_settings()
    setup_logging(settings.log_level)
    settings.validate_production_safety()
    password = args.password or getpass.getpass("Password: ")
    init_db()
    db = SessionLocal()
    try:
        user = upsert_user_account(
            db=db,
            username=args.username,
            password=password,
            role=args.role,
            update_existing=args.update_existing,
        )
        print(f"User ready: username={user.username}, role={user.role}, active={user.is_active}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
