"""使用本机临时 PostgreSQL 和 Redis 服务运行按需持久性测试。

用法：python -B tests/run_durable_services.py [附加的 pytest 参数]
需要本地已有 postgres:16-alpine 和 redis:7-alpine Docker 镜像。
不使用现有容器、卷、项目 .env 或业务数据库。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
LABEL = "vibe.durable-verification"


def docker(*arguments: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", *arguments], capture_output=True, text=True, check=check, timeout=60,
    )


def wait_ready(name: str, command: list[str]) -> None:
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if docker("exec", name, *command, check=False).returncode == 0:
            return
        time.sleep(0.5)
    raise RuntimeError(f"Temporary service {name} did not become ready")


def mapped_port(name: str, container_port: int) -> int:
    result = docker("inspect", name)
    bindings = json.loads(result.stdout)[0]["NetworkSettings"]["Ports"]
    return int(bindings[f"{container_port}/tcp"][0]["HostPort"])


def main() -> int:
    token = uuid4().hex
    pg_name, redis_name = f"vibe-durable-pg-{token}", f"vibe-durable-redis-{token}"
    database = f"durable_test_{token}"
    password = secrets.token_hex(24)
    names: list[str] = []
    try:
        docker("info", "--format", "{{.ServerVersion}}")
        for image in ("postgres:16-alpine", "redis:7-alpine"):
            docker("image", "inspect", image)
        # 启动前先记录唯一容器名，确保命令中断后仍能清理。
        # 下方校验归属标签，避免清理其他服务。
        names.append(pg_name)
        docker(
            "run", "--detach", "--rm", "--pull=never", "--name", pg_name,
            "--label", f"{LABEL}={token}", "--publish", "127.0.0.1::5432",
            "--env", "POSTGRES_USER=durable_test",
            "--env", f"POSTGRES_PASSWORD={password}", "--env", f"POSTGRES_DB={database}",
            "postgres:16-alpine",
        )
        names.append(redis_name)
        docker(
            "run", "--detach", "--rm", "--pull=never", "--name", redis_name,
            "--label", f"{LABEL}={token}", "--publish", "127.0.0.1::6379",
            "redis:7-alpine", "redis-server", "--save", "", "--appendonly", "no",
        )
        wait_ready(pg_name, ["pg_isready", "-h", "127.0.0.1", "-U", "durable_test", "-d", database])
        wait_ready(redis_name, ["redis-cli", "ping"])
        environment = dict(os.environ)
        environment["VIBE_TEST_POSTGRES_URL"] = (
            f"postgresql+psycopg://durable_test:{password}@127.0.0.1:{mapped_port(pg_name, 5432)}/{database}"
        )
        environment["VIBE_TEST_REDIS_URL"] = f"redis://127.0.0.1:{mapped_port(redis_name, 6379)}/0"
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        environment["CODEAGENT_GOLDEN_OFFLINE"] = "false"
        print("Temporary PostgreSQL 16 and Redis 7 are ready; running isolated durability checks.", flush=True)
        return subprocess.run(
            [sys.executable, "-B", "-m", "pytest", "-o", "addopts=", "-q", "-ra",
             "-p", "no:cacheprovider", "--tb=short", "tests/integration_durable_services.py", *sys.argv[1:]],
            cwd=ROOT, env=environment, check=False,
        ).returncode
    except subprocess.CalledProcessError as error:
        # 不回显命令参数：容器启动参数包含临时密码。
        print(f"Docker verification setup failed (exit {error.returncode}); check Docker and local images.", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired:
        print("Docker verification setup timed out; check the Docker engine.", file=sys.stderr)
        return 1
    finally:
        cleanup_failed = False
        for name in reversed(names):
            result = docker("inspect", name, check=False)
            if result.returncode:
                continue
            labels = json.loads(result.stdout)[0]["Config"].get("Labels") or {}
            if labels.get(LABEL) != token:
                raise RuntimeError(f"Refusing cleanup of container with unexpected ownership: {name}")
            cleanup_failed |= docker("rm", "--force", "--volumes", name, check=False).returncode != 0
        if cleanup_failed:
            raise RuntimeError("Temporary container cleanup failed; inspect containers labeled vibe.durable-verification")
        if names:
            print("Temporary verification containers and their anonymous volumes removed.", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
