from __future__ import annotations

import hashlib
import re
import threading
import time
from pathlib import Path, PurePosixPath

from app.core.runtime import get_runtime
from app.services.codeagent_sandbox import (
    CAPTURED_COMMAND_OUTPUT,
    SandboxAcquireError,
    SandboxCommand,
    SandboxDeadlineExhausted,
    SandboxExecutionContext,
    SandboxLeaseManager,
    SandboxResult,
)
from app.services.codeagent_sandbox_runtime import create_sandbox_lease_manager
from app.services.codeagent_sandbox_transfer import SandboxTransportError
from app.services.codeagent_workspace import (
    WorkspaceEditConflict,
    WorkspaceViolation,
)


PROJECT_ROOT = Path(__file__).resolve().parents[2]
USER_DATA_ROOT = PurePosixPath("/mnt/user-data")
TEST_TARGET_PATTERN = re.compile(
    r"^tests/[A-Za-z0-9_.\-/]+\.py(?:::[A-Za-z0-9_.\[\]-]+)*$"
)
BUILD_PROFILES = {"python_compile", "console"}
SANDBOX_CLEANUP_MARGIN_SECONDS = 15.0


class SandboxToolExecutor:
    # 注入租约管理器，并保存写入、命令执行和输入输出边界配置。
    def __init__(
        self,
        *,
        lease_manager: SandboxLeaseManager,
        write_enabled: bool,
        execution_enabled: bool,
        max_file_bytes: int,
        max_patch_bytes: int,
        default_timeout_seconds: int,
    ) -> None:
        self.lease_manager = lease_manager
        self.write_enabled = write_enabled
        self.execution_enabled = execution_enabled
        self.max_file_bytes = max_file_bytes
        self.max_patch_bytes = max_patch_bytes
        self.default_timeout_seconds = default_timeout_seconds

    # 分派允许的沙盒工具，并将预算、路径、传输及参数异常转换为稳定结果。
    def execute(
        self,
        tool_name: str,
        payload: dict[str, object],
        context: SandboxExecutionContext,
        *,
        deadline_monotonic: float | None = None,
    ) -> dict[str, object]:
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
            return handler(dict(payload), context, deadline_monotonic)
        except SandboxDeadlineExhausted as exc:
            return {
                "status": "failed",
                "summary": str(exc),
                "error_code": "sandbox_deadline_exhausted",
            }
        except WorkspaceEditConflict as exc:
            return self._blocked("sandbox_patch_conflict", str(exc))
        except WorkspaceViolation as exc:
            message = str(exc)
            folded = message.casefold()
            if "sensitive" in folded:
                error_code = "sandbox_sensitive_path"
            elif "read only" in folded:
                error_code = "sandbox_path_readonly"
            else:
                error_code = "sandbox_path_blocked"
            return self._blocked(error_code, message)
        except SandboxAcquireError as exc:
            return {
                "status": "failed",
                "summary": str(exc),
                "error_code": "sandbox_acquire_failed",
            }
        except SandboxTransportError as exc:
            return {
                "status": "failed",
                "summary": str(exc),
                "error_code": "sandbox_transport_failed",
            }
        except (TypeError, ValueError) as exc:
            return self._blocked("sandbox_invalid_arguments", str(exc))
        except Exception as exc:
            return {
                "status": "failed",
                "summary": f"Sandbox tool failed: {type(exc).__name__}",
                "error_code": "sandbox_execution_failed",
            }

    # 获取串行租约读取指定行窗口，返回虚拟路径、续读位置和内容哈希。
    def _read_file(
        self,
        payload: dict[str, object],
        context: SandboxExecutionContext,
        deadline_monotonic: float | None,
    ) -> dict[str, object]:
        file_path = self._required_string(payload, "file_path")
        line_start = self._bounded_int(payload, "line_start", default=1, minimum=1, maximum=1_000_000)
        line_end = self._bounded_int(
            payload,
            "line_end",
            default=line_start + 199,
            minimum=line_start,
            maximum=line_start + 499,
        )
        # 上下文退出时归还租约并释放锁；会话按绑定保留，供后续调用复用。
        with self.lease_manager.acquire(
            context,
            deadline_monotonic=deadline_monotonic,
        ) as lease:
            resolved = lease.mounts.resolve(file_path, must_exist=True)
            file_read = lease.read_file(
                file_path,
                max_bytes=self.max_file_bytes,
                line_start=line_start,
                max_lines=line_end - line_start + 1,
            )
        decoded_lines = (
            file_read.content.decode("utf-8", errors="replace").split("\n")
            if file_read.line_end >= file_read.line_start
            else []
        )
        selected = [
            {"line_number": line_start + offset, "text": text}
            for offset, text in enumerate(decoded_lines)
        ]
        return {
            "status": "success",
            "summary": f"Read {len(selected)} lines from {resolved.virtual_path.as_posix()}.",
            "file_path": resolved.virtual_path.as_posix(),
            "line_start": line_start,
            "line_end": file_read.line_end,
            "lines": selected,
            "content_truncated": file_read.truncated,
            "truncation_mode": "head" if file_read.truncated else None,
            "next_line_start": file_read.next_line_start,
            "line_truncated": file_read.line_truncated,
            "original_file_bytes": file_read.original_bytes,
            "content_sha256": file_read.sha256,
            "citation": f"{resolved.virtual_path.as_posix()}:{line_start}",
        }

    # 校验写入开关和唯一文本匹配，写回修改并要求后续差异及测试验证。
    def _apply_patch(
        self,
        payload: dict[str, object],
        context: SandboxExecutionContext,
        deadline_monotonic: float | None,
    ) -> dict[str, object]:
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
        with self.lease_manager.acquire(
            context,
            deadline_monotonic=deadline_monotonic,
        ) as lease:
            # 补丁只能作用于可写挂载中的现存文件，不能修改技能根或敏感路径。
            resolved = lease.mounts.resolve(file_path, for_write=True, must_exist=True)
            file_read = lease.read_file(file_path, max_bytes=self.max_file_bytes)
            if file_read.truncated:
                raise WorkspaceEditConflict("workspace file exceeds byte limit")
            try:
                source = file_read.content.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise WorkspaceEditConflict("workspace file must be UTF-8 text") from exc
            occurrences = source.count(old_text)
            if occurrences != 1:
                raise WorkspaceEditConflict(
                    f"old_text must match exactly once; matched {occurrences} times"
                )
            updated = source.replace(old_text, new_value, 1)
            encoded = updated.encode("utf-8")
            if len(encoded) > self.max_file_bytes:
                raise WorkspaceEditConflict("patched file exceeds workspace byte limit")
            # 唯一匹配、UTF-8 和大小检查全部完成后，才委托提供方写入目标。
            write = lease.write_file(file_path, encoded)
        before_hash = hashlib.sha256(file_read.content).hexdigest()
        return {
            "status": "success",
            "summary": f"Patched {resolved.virtual_path.as_posix()}; diff and tests are still required.",
            "changed_files": [resolved.virtual_path.as_posix()]
            if before_hash != write.sha256
            else [],
            "before_sha256": before_hash,
            "after_sha256": write.sha256,
            "bytes_written": write.bytes_written,
            "required_next_actions": ["git_diff", "run_test_or_build"],
        }

    # 在用户数据根中执行禁用外部驱动的 Git 差异检查，生成变更证据。
    def _git_diff(
        self,
        payload: dict[str, object],
        context: SandboxExecutionContext,
        deadline_monotonic: float | None,
    ) -> dict[str, object]:
        file_path = payload.get("file_path")
        relative: str | None = None
        self._require_command_budget(deadline_monotonic)
        with self.lease_manager.acquire(
            context,
            deadline_monotonic=deadline_monotonic,
        ) as lease:
            if file_path is not None:
                if not isinstance(file_path, str) or not file_path.strip():
                    raise ValueError("file_path must be a non-empty string")
                resolved = lease.mounts.resolve(file_path, must_exist=True)
                try:
                    relative = resolved.virtual_path.relative_to(USER_DATA_ROOT).as_posix()
                except ValueError as exc:
                    raise WorkspaceViolation("git diff path must be inside /mnt/user-data") from exc
            argv = [
                "git",
                "-c",
                "safe.directory=/mnt/user-data",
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
            result = lease.execute(
                SandboxCommand(
                    argv=tuple(argv),
                    cwd=USER_DATA_ROOT,
                    timeout=self._command_timeout(deadline_monotonic),
                    env={"GIT_CONFIG_NOSYSTEM": "1"},
                )
            )
        payload_result = self._command_result(result, operation="git diff")
        diff_text = result.stdout
        changed_files = sorted(
            {
                f"/mnt/user-data/{line.split(' b/', 1)[1]}"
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

    # 校验测试目标及执行开关，在沙盒中运行指定 pytest 目标并生成证据。
    def _run_test(
        self,
        payload: dict[str, object],
        context: SandboxExecutionContext,
        deadline_monotonic: float | None,
    ) -> dict[str, object]:
        if not self.execution_enabled:
            return self._blocked(
                "sandbox_execution_disabled",
                "Sandbox execution tools are disabled by staged rollout policy.",
            )
        target = self._required_string(payload, "test_target").replace("\\", "/")
        if not TEST_TARGET_PATTERN.fullmatch(target):
            raise ValueError("test_target must be a repository test path without command flags")
        file_part = target.split("::", 1)[0]
        self._require_command_budget(deadline_monotonic)
        with self.lease_manager.acquire(
            context,
            deadline_monotonic=deadline_monotonic,
        ) as lease:
            # 先按挂载边界确认测试文件存在，再用固定参数调用 pytest，目标不作为 Shell 文本。
            lease.mounts.resolve(f"/mnt/user-data/{file_part}", must_exist=True)
            result = lease.execute(
                SandboxCommand(
                    argv=(lease.session.python_executable, "-m", "pytest", target, "-q"),
                    cwd=USER_DATA_ROOT,
                    timeout=self._command_timeout(deadline_monotonic),
                    env={"PYTHONHASHSEED": "0", "CODEAGENT_GOLDEN_OFFLINE": "1"},
                )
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

    # 仅执行预定义的 Python 或前端构建配置，汇总构建结果和证据。
    def _run_build(
        self,
        payload: dict[str, object],
        context: SandboxExecutionContext,
        deadline_monotonic: float | None,
    ) -> dict[str, object]:
        if not self.execution_enabled:
            return self._blocked(
                "sandbox_execution_disabled",
                "Sandbox execution tools are disabled by staged rollout policy.",
            )
        profile = self._required_string(payload, "profile")
        if profile not in BUILD_PROFILES:
            raise ValueError("profile must be python_compile or console")
        self._require_command_budget(deadline_monotonic)
        with self.lease_manager.acquire(
            context,
            deadline_monotonic=deadline_monotonic,
        ) as lease:
            if profile == "python_compile":
                argv = (lease.session.python_executable, "-m", "compileall", "app", "tests")
                cwd = USER_DATA_ROOT
            else:
                argv = (
                    lease.session.npm_executable,
                    "run",
                    "build",
                    "--",
                    "--outDir",
                    "/tmp/codeagent-console-dist",
                )
                cwd = PurePosixPath("/mnt/user-data/frontend/console")
                lease.mounts.resolve(cwd.as_posix(), must_exist=True)
            result = lease.execute(
                SandboxCommand(
                    argv=argv,
                    cwd=cwd,
                    timeout=self._command_timeout(deadline_monotonic),
                    env={"CI": "1", "CODEAGENT_GOLDEN_OFFLINE": "1"},
                )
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

    # 将退出码、超时和输出溢出统一映射为工具状态及诊断字段。
    @staticmethod
    def _command_result(result: SandboxResult, *, operation: str) -> dict[str, object]:
        if result.timed_out:
            status = "failed"
            error_code = "sandbox_timeout"
            summary = f"Sandbox {operation} timed out."
        elif result.output_limit_exceeded:
            status = "failed"
            error_code = "sandbox_output_limit"
            summary = f"Sandbox {operation} exceeded the output capture limit."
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
            "truncation_mode": result.truncation_mode,
            "original_output_bytes": result.original_output_bytes,
            "output_limit_exceeded": result.output_limit_exceeded,
            "output_sha256": result.output_sha256,
            "duration_ms": result.duration_ms,
            "sandbox_policy": result.sandbox_policy,
            **({CAPTURED_COMMAND_OUTPUT: result.captured_output} if result.captured_output is not None else {}),
        }

    # 命令启动前检查剩余时间，确保仍有预留的清理预算。
    def _require_command_budget(self, deadline_monotonic: float | None) -> None:
        if deadline_monotonic is None:
            return
        if deadline_monotonic - time.monotonic() <= SANDBOX_CLEANUP_MARGIN_SECONDS:
            raise SandboxDeadlineExhausted(
                "Sandbox command was not started because the MCP cleanup budget is exhausted."
            )

    # 从外层截止时间扣除清理余量，计算当前命令允许的执行时间。
    def _command_timeout(self, deadline_monotonic: float | None) -> float:
        if deadline_monotonic is None:
            return float(self.default_timeout_seconds)
        remaining = (
            deadline_monotonic
            - time.monotonic()
            - SANDBOX_CLEANUP_MARGIN_SECONDS
        )
        if remaining <= 0:
            raise SandboxDeadlineExhausted(
                "Sandbox command was not started because the MCP cleanup budget is exhausted."
            )
        return min(float(self.default_timeout_seconds), remaining)

    # 构造包含稳定错误码和原因的工具阻止结果。
    @staticmethod
    def _blocked(error_code: str, summary: str) -> dict[str, object]:
        return {"status": "blocked", "summary": summary, "error_code": error_code}

    # 读取非空字符串参数，拒绝缺失值和非法类型。
    @staticmethod
    def _required_string(payload: dict[str, object], key: str) -> str:
        value = payload.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} is required")
        return value

    # 读取整数参数并限制上下界，显式拒绝布尔值。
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


_SANDBOX_EXECUTOR: SandboxToolExecutor | None = None
_SANDBOX_EXECUTOR_LOCK = threading.Lock()


# 以双重检查锁延迟创建共享沙盒执行器及其租约管理器。
def get_sandbox_tool_executor() -> SandboxToolExecutor:
    global _SANDBOX_EXECUTOR
    if _SANDBOX_EXECUTOR is not None:
        return _SANDBOX_EXECUTOR
    with _SANDBOX_EXECUTOR_LOCK:
        if _SANDBOX_EXECUTOR is None:
            settings = get_runtime().settings
            manager = create_sandbox_lease_manager(settings, project_root=PROJECT_ROOT)
            _SANDBOX_EXECUTOR = SandboxToolExecutor(
                lease_manager=manager,
                write_enabled=settings.codeagent_sandbox_write_enabled,
                execution_enabled=settings.codeagent_sandbox_execution_enabled,
                max_file_bytes=settings.codeagent_sandbox_max_file_bytes,
                max_patch_bytes=settings.codeagent_sandbox_max_patch_bytes,
                default_timeout_seconds=settings.codeagent_sandbox_timeout_seconds,
            )
        return _SANDBOX_EXECUTOR


# 解除共享执行器引用，并关闭其租约管理器持有的资源。
def close_sandbox_tool_executor() -> None:
    global _SANDBOX_EXECUTOR
    with _SANDBOX_EXECUTOR_LOCK:
        executor = _SANDBOX_EXECUTOR
        _SANDBOX_EXECUTOR = None
    if executor is not None:
        executor.lease_manager.close()


# 取得共享执行器后，转交可信任务上下文和绝对截止时间执行工具。
def execute_sandbox_tool(
    tool_name: str,
    payload: dict[str, object],
    context: SandboxExecutionContext,
    *,
    deadline_monotonic: float | None = None,
) -> dict[str, object]:
    return get_sandbox_tool_executor().execute(
        tool_name,
        payload,
        context,
        deadline_monotonic=deadline_monotonic,
    )
