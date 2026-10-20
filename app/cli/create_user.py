from __future__ import annotations

import argparse
import getpass

from app.core.config import load_settings
from app.core.logging import setup_logging
from app.core.runtime import bind_runtime, create_runtime_resources
from app.db.session import init_db
from app.services.users import upsert_user_account


# 解析命令行参数，用于显式创建或更新初始登录账号。
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Create or update a CodeAgent user account.")
    parser.add_argument("--username", required=True, help="Login username.")
    parser.add_argument("--password", help="Login password. Prompts securely when omitted.")
    parser.add_argument("--role", default="user", choices=["user", "operator", "admin"], help="User role.")
    parser.add_argument("--update-existing", action="store_true", help="Update password and role if the user already exists.")
    return parser.parse_args()


# 命令行入口：显式创建或更新初始登录账号，并管理所需运行资源。
def main() -> None:
    args = parse_args()
    settings = load_settings()
    setup_logging(settings.log_level)
    settings.validate_runtime_security()
    password = args.password or getpass.getpass("Password: ")
    runtime = create_runtime_resources(settings)
    try:
        with bind_runtime(runtime):
            if runtime.settings.should_auto_init_db:
                init_db()
            db = runtime.session_factory()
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
    finally:
        runtime.close()


if __name__ == "__main__":
    main()
