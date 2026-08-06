from __future__ import annotations

import hashlib
from pathlib import Path, PurePosixPath

from app.services import codeagent_sandbox as sandbox


def test_command_output_middle_truncation_preserves_head_tail_and_digest() -> None:
    stdout = "HEAD\n" + ("middle-line\n" * 100) + "TAIL\n"

    output = sandbox.truncate_command_output(stdout, "", max_bytes=256)

    assert output.truncated is True
    assert output.mode == "middle"
    assert output.stdout.startswith("HEAD\n")
    assert output.stdout.endswith("TAIL\n")
    assert "output bytes omitted" in output.stdout
    assert output.original_bytes == len((stdout + "\n").encode("utf-8"))
    assert output.sha256 == hashlib.sha256((stdout + "\n").encode("utf-8")).hexdigest()


def test_command_output_under_limit_is_not_rewritten() -> None:
    output = sandbox.truncate_command_output("ok\n", "warning\n", max_bytes=256)

    assert output.stdout == "ok\n"
    assert output.stderr == "warning\n"
    assert output.truncated is False
    assert output.mode is None


def test_command_output_truncation_keeps_stderr_tail() -> None:
    stderr = "ERROR-HEAD\n" + ("trace\n" * 100) + "ERROR-TAIL\n"

    output = sandbox.truncate_command_output("short\n", stderr, max_bytes=320)

    assert output.stdout == "short\n"
    assert output.stderr.startswith("ERROR-HEAD\n")
    assert output.stderr.endswith("ERROR-TAIL\n")
    assert output.truncated is True


def test_read_file_head_returns_continuation_without_tail_replacement() -> None:
    content = "".join(f"line-{number:03d}\n" for number in range(1, 101)).encode("utf-8")

    window = sandbox.read_text_head(content, line_start=11, max_lines=50, max_bytes=120)

    assert window.lines[0] == "line-011"
    assert "line-100" not in window.lines
    assert window.line_start == 11
    assert window.content_truncated is True
    assert window.truncation_mode == "head"
    assert window.next_line_start == window.line_end + 1
    assert window.original_file_bytes == len(content)
    assert window.content_sha256 == hashlib.sha256(content).hexdigest()


class _ContractProvider:
    name = "contract"

    def acquire(self, spec):
        return sandbox.SandboxSession(
            provider=self.name,
            session_id="session-1",
            binding_id=spec.context.sandbox_binding_id,
            user_data_root=spec.user_data_root,
            skills_root=spec.skills_root,
        )

    def execute(self, session, command):
        return sandbox.SandboxResult(
            returncode=0,
            stdout="ok",
            stderr="",
            timed_out=False,
            output_truncated=False,
            output_sha256="digest",
            duration_ms=1,
            sandbox_policy={"provider": self.name},
            truncation_mode=None,
            original_output_bytes=2,
        )

    def read_file(self, session, path, max_bytes):
        return sandbox.SandboxFileRead(
            content=b"ok",
            original_bytes=2,
            sha256=hashlib.sha256(b"ok").hexdigest(),
            truncated=False,
        )

    def write_file(self, session, path, content):
        return sandbox.SandboxFileWrite(
            bytes_written=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
        )

    def release(self, session):
        return None


def test_provider_protocol_is_runtime_checkable_and_backend_neutral(tmp_path: Path) -> None:
    provider = _ContractProvider()
    context = sandbox.SandboxExecutionContext(
        task_id="task-1",
        parent_task_id=None,
        sandbox_binding_id="binding-1",
        tenant_id="tenant-a",
    )
    spec = sandbox.SandboxAcquireSpec(
        context=context,
        user_data_root=tmp_path / "user-data",
        skills_root=tmp_path / "skills",
    )

    assert isinstance(provider, sandbox.SandboxProvider)
    assert provider.acquire(spec).binding_id == "binding-1"


def test_sandbox_command_normalizes_argv_cwd_and_environment() -> None:
    command = sandbox.SandboxCommand(
        argv=("python", "-m", "pytest"),
        cwd=PurePosixPath("/mnt/user-data"),
        timeout=30,
        env={"CI": "1"},
    )

    assert command.argv == ("python", "-m", "pytest")
    assert command.cwd.as_posix() == "/mnt/user-data"
    assert command.env == {"CI": "1"}
