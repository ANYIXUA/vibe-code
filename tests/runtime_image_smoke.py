"""Run inside the built runtime image, without network or external services."""

from pathlib import Path
from tempfile import TemporaryDirectory

from app.core.config import Settings
from app.services.codeagent_sandbox import SandboxExecutionContext
from app.services.codeagent_sandbox_runtime import create_sandbox_lease_manager


def main() -> None:
    project_root = Path("/app")
    with TemporaryDirectory(prefix="codeagent-image-smoke-") as temporary:
        settings = Settings(
            _env_file=None,
            codeagent_workspace_root=str(project_root),
            codeagent_sandbox_backend="local",
            codeagent_sandbox_workspace_pool_root=str(Path(temporary) / "snapshots"),
            codeagent_sandbox_write_enabled=False,
            codeagent_sandbox_execution_enabled=False,
        )
        manager = create_sandbox_lease_manager(settings, project_root=project_root)
        try:
            context = SandboxExecutionContext(
                task_id="runtime-image-smoke",
                parent_task_id=None,
                sandbox_binding_id="runtime-image-smoke",
                tenant_id="image-smoke",
            )
            with manager.acquire(context) as lease:
                result = lease.read_file("/mnt/user-data/app/core/config.py", max_bytes=1024)
                assert b"from hashlib import sha256" in result.content
            print("Runtime image workspace allocation and file reading passed.")
        finally:
            manager.close()


if __name__ == "__main__":
    main()
