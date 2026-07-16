from __future__ import annotations

import re
import sys
from functools import lru_cache
from pathlib import Path

from app.core.config import get_settings
from app.services.codeagent_sandbox import SandboxBackend, SandboxResult
from app.services.codeagent_workspace import (
    WorkspaceBoundary,
    WorkspaceEditConflict,
    WorkspaceViolation,
)


PROJECT_ROOT = Path(__file__).resolve().parents[2]
TEST_TARGET_PATTERN = re.compile(
    r"^tests/[A-Za-z0-9_.\-/]+\.py(?:::[A-Za-z0-9_.\[\]-]+)*$"
)
BUILD_PROFILES = {"python_compile", "console"}


class SandboxToolExecutor:
    def __init__(
        self,
        *,
        workspace: WorkspaceBoundary,
        backend: SandboxBackend,
        readonly_backend: SandboxBackend | None = None,
        write_enabled: bool,
        execution_enabled: bool,
        max_file_bytes: int,
        max_patch_bytes: int,
        default_timeout_seconds: int,
    ) -> None:
        self.workspace = workspace
        self.backend = backend
        self.readonly_backend = readonly_backend or backend
        self.write_enabled = write_enabled
        self.execution_enabled = execution_enabled
        self.max_file_bytes = max_file_bytes
        self.max_patch_bytes = max_patch_bytes
        self.default_timeout_seconds = default_timeout_seconds

    def execute(self, tool_name: str, payload: dict[str, object]) -> dict[str, object]:
        handlers = {
            "read_file": self._read_file,
            "apply_patch": self._apply_patch,
            "git_diff": self._git_diff,
            "run_test": self._run_test,
            "run_build": self._run_build,
        }
        handler = handlers.get(tool_name)
        if handler is None:
            return self._blocked("sandbox_unknown_tool", f"Unknown sandbox tool: {tool_name}")
        try:
            return handler(dict(payload))
        except WorkspaceEditConflict as exc:
            return self._blocked("sandbox_patch_conflict", str(exc))
        except WorkspaceViolation as exc:
            error_code = (
                "sandbox_sensitive_path" if "sensitive" in str(exc).casefold() else "sandbox_path_blocked"
            )
            return self._blocked(error_code, str(exc))
        except (TypeError, ValueError) as exc:
            return self._blocked("sandbox_invalid_arguments", str(exc))
        except Exception as exc:
            return {
                "status": "failed",
                "summary": f"Sandbox tool failed: {type(exc).__name__}",
                "error_code": "sandbox_execution_failed",
            }

    def _read_file(self, payload: dict[str, object]) -> dict[str, object]:
        file_path = self._required_string(payload, "file_path")
        if self.workspace.is_sensitive(file_path):
            raise WorkspaceViolation("sensitive workspace path is not readable")
        line_start = self._bounded_int(payload, "line_start", default=1, minimum=1, maximum=1_000_000)
        line_end = self._bounded_int(
            payload,
            "line_end",
            default=line_start + 199,
            minimum=line_start,
            maximum=line_start + 499,
        )
        content = self.workspace.read_text(file_path, max_bytes=self.max_file_bytes)
        lines = content.splitlines()
        selected = [
            {"line_number": number, "text": lines[number - 1]}
            for number in range(line_start, min(line_end, len(lines)) + 1)
        ]
        relative = self.workspace.relative_path(
            self.workspace.resolve(file_path, must_exist=True)
        )
        return {
            "status": "success",
            "summary": f"Read {len(selected)} lines from {relative}.",
            "file_path": relative,
            "line_start": line_start,
            "line_end": min(line_end, len(lines)),
            "lines": selected,
            "citation": f"{relative}:{line_start}",
        }

    def _apply_patch(self, payload: dict[str, object]) -> dict[str, object]:
        if not self.write_enabled:
            return self._blocked(
                "sandbox_write_disabled",
                "Sandbox write tools are disabled by staged rollout policy.",
            )
        file_path = self._required_string(payload, "file_path")
        old_text = self._required_string(payload, "old_text")
        new_value = payload.get("new_text")
        if not isinstance(new_value, str):
            raise ValueError("new_text must be a string")
        if len((old_text + new_value).encode("utf-8")) > self.max_patch_bytes:
            raise ValueError("patch payload exceeds sandbox byte limit")
        edit = self.workspace.replace_text(
            file_path,
            old_text=old_text,
            new_text=new_value,
            max_bytes=self.max_file_bytes,
        )
        return {
            "status": "success",
            "summary": f"Patched {edit.relative_path}; diff and tests are still required.",
            "changed_files": [edit.relative_path] if edit.changed else [],
            "before_sha256": edit.before_sha256,
            "after_sha256": edit.after_sha256,
            "bytes_written": edit.bytes_written,
            "required_next_actions": ["git_diff", "run_test_or_build"],
        }

    def _git_diff(self, payload: dict[str, object]) -> dict[str, object]:
        file_path = payload.get("file_path")
        relative: str | None = None
        if file_path is not None:
            if not isinstance(file_path, str) or not file_path.strip():
                raise ValueError("file_path must be a non-empty string")
            if self.workspace.is_sensitive(file_path):
                raise WorkspaceViolation("sensitive workspace path is not readable")
            relative = self.workspace.relative_path(
                self.workspace.resolve(file_path, must_exist=True)
            )
        safe_directory = (
            "/workspace"
            if self.readonly_backend.mode == "docker"
            else str(self.workspace.root)
        )
        argv = [
            "git",
            "-c",
            f"safe.directory={safe_directory}",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.attributesFile=/dev/null",
            "-c",
            "protocol.allow=never",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--unified=3",
            "--",
        ]
        if relative:
            argv.append(relative)
        result = self.readonly_backend.execute(
            argv,
            cwd=".",
            timeout=self.default_timeout_seconds,
            env={"GIT_CONFIG_NOSYSTEM": "1"},
        )
        payload_result = self._command_result(result, operation="git diff")
        diff_text = result.stdout
        changed_files = sorted(
            {
                line.split(" b/", 1)[1]
                for line in diff_text.splitlines()
                if line.startswith("diff --git a/") and " b/" in line
            }
        )
        payload_result.update(
            {
                "diff": diff_text,
                "changed_files": changed_files,
                "citation": f"diff:sha256:{result.output_sha256}",
            }
        )
        return payload_result

    def _run_test(self, payload: dict[str, object]) -> dict[str, object]:
        if not self.execution_enabled:
            return self._blocked(
                "sandbox_execution_disabled",
                "Sandbox execution tools are disabled by staged rollout policy.",
            )
        target = self._required_string(payload, "test_target").replace("\\", "/")
        if not TEST_TARGET_PATTERN.fullmatch(target):
            raise ValueError("test_target must be a repository test path without command flags")
        file_part = target.split("::", 1)[0]
        self.workspace.resolve(file_part, must_exist=True)
        python_command = "python" if self.backend.mode == "docker" else sys.executable
        result = self.backend.execute(
            [python_command, "-m", "pytest", target, "-q"],
            cwd=".",
            timeout=self.default_timeout_seconds,
            env={"PYTHONHASHSEED": "0", "CODEAGENT_GOLDEN_OFFLINE": "1"},
        )
        payload_result = self._command_result(result, operation="test")
        payload_result.update(
            {
                "test_target": target,
                "test_summary": (result.stdout or result.stderr)[-2000:],
                "evidence_ref": f"test:{target}:sha256:{result.output_sha256}",
            }
        )
        return payload_result

    def _run_build(self, payload: dict[str, object]) -> dict[str, object]:
        if not self.execution_enabled:
            return self._blocked(
                "sandbox_execution_disabled",
                "Sandbox execution tools are disabled by staged rollout policy.",
            )
        profile = self._required_string(payload, "profile")
        if profile not in BUILD_PROFILES:
            raise ValueError("profile must be python_compile or console")
        if profile == "python_compile":
            python_command = "python" if self.backend.mode == "docker" else sys.executable
            argv = [python_command, "-m", "compileall", "app", "tests"]
            cwd = "."
        else:
            npm_command = "npm" if self.backend.mode == "docker" or sys.platform != "win32" else "npm.cmd"
            argv = [
                npm_command,
                "run",
                "build",
                "--",
                "--outDir",
                "/tmp/codeagent-console-dist",
            ]
            cwd = "frontend/console"
            self.workspace.resolve(cwd, must_exist=True)
        result = self.backend.execute(
            argv,
            cwd=cwd,
            timeout=self.default_timeout_seconds,
            env={"CI": "1", "CODEAGENT_GOLDEN_OFFLINE": "1"},
        )
        payload_result = self._command_result(result, operation="build")
        payload_result.update(
            {
                "profile": profile,
                "build_summary": (result.stdout or result.stderr)[-2000:],
                "evidence_ref": f"build:{profile}:sha256:{result.output_sha256}",
            }
        )
        return payload_result

    @staticmethod
    def _command_result(result: SandboxResult, *, operation: str) -> dict[str, object]:
        if result.timed_out:
            status = "failed"
            error_code = "sandbox_timeout"
            summary = f"Sandbox {operation} timed out."
        elif result.succeeded:
            status = "success"
            error_code = None
            summary = f"Sandbox {operation} completed successfully."
        else:
            status = "failed"
            error_code = "sandbox_command_failed"
            summary = f"Sandbox {operation} failed with exit code {result.returncode}."
        return {
            "status": status,
            "summary": summary,
            "error_code": error_code,
            "returncode": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "output_truncated": result.output_truncated,
            "output_sha256": result.output_sha256,
            "duration_ms": result.duration_ms,
            "sandbox_policy": result.sandbox_policy,
        }

    @staticmethod
    def _blocked(error_code: str, summary: str) -> dict[str, object]:
        return {"status": "blocked", "summary": summary, "error_code": error_code}

    @staticmethod
    def _required_string(payload: dict[str, object], key: str) -> str:
        value = payload.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} is required")
        return value

    @staticmethod
    def _bounded_int(
        payload: dict[str, object],
        key: str,
        *,
        default: int,
        minimum: int,
        maximum: int,
    ) -> int:
        value = payload.get(key, default)
        if isinstance(value, bool):
            raise ValueError(f"{key} must be an integer")
        try:
            parsed = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} must be an integer") from exc
        return max(minimum, min(parsed, maximum))


@lru_cache(maxsize=1)
def get_sandbox_tool_executor() -> SandboxToolExecutor:
    settings = get_settings()
    configured_root = Path(settings.codeagent_workspace_root)
    workspace_root = configured_root if configured_root.is_absolute() else PROJECT_ROOT / configured_root
    boundary = WorkspaceBoundary(workspace_root)
    mutation_enabled = (
        settings.codeagent_sandbox_write_enabled
        or settings.codeagent_sandbox_execution_enabled
    )
    if mutation_enabled:
        if not settings.codeagent_sandbox_workspace_isolated:
            raise RuntimeError("Sandbox mutation requires an isolated task workspace.")
        boundary.require_isolated_worktree()
    if (
        settings.codeagent_sandbox_execution_enabled
        and settings.codeagent_sandbox_backend.strip().lower() != "docker"
    ):
        raise RuntimeError("Sandbox command execution requires the docker backend.")
    backend = SandboxBackend(
        workspace=boundary,
        mode=settings.codeagent_sandbox_backend,
        image=settings.codeagent_sandbox_image,
        container_runtime=settings.codeagent_sandbox_container_runtime,
        max_output_bytes=settings.codeagent_sandbox_max_output_bytes,
        memory_limit=settings.codeagent_sandbox_memory_limit,
        cpu_limit=settings.codeagent_sandbox_cpu_limit,
        pids_limit=settings.codeagent_sandbox_pids_limit,
        run_as_user=settings.codeagent_sandbox_user,
    )
    readonly_backend = SandboxBackend(
        workspace=boundary,
        mode="local",
        max_output_bytes=settings.codeagent_sandbox_max_output_bytes,
    )
    return SandboxToolExecutor(
        workspace=boundary,
        backend=backend,
        readonly_backend=readonly_backend,
        write_enabled=settings.codeagent_sandbox_write_enabled,
        execution_enabled=settings.codeagent_sandbox_execution_enabled,
        max_file_bytes=settings.codeagent_sandbox_max_file_bytes,
        max_patch_bytes=settings.codeagent_sandbox_max_patch_bytes,
        default_timeout_seconds=settings.codeagent_sandbox_timeout_seconds,
    )


def execute_sandbox_tool(tool_name: str, payload: dict[str, object]) -> dict[str, object]:
    return get_sandbox_tool_executor().execute(tool_name, payload)
