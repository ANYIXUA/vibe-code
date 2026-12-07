"""Exact-argv authorization and foreground check execution for the local CLI."""
from __future__ import annotations

import os
from pathlib import Path, PureWindowsPath
import shutil
import signal
import subprocess
from threading import Thread
import time
from collections.abc import Callable, Iterable, Sequence

from app.services.model_governance import redact_payload


_SHELLS = frozenset({
    "cmd", "powershell", "powershell_ise", "pwsh", "sh", "bash", "dash", "zsh",
    "ksh", "fish", "csh", "tcsh", "wsl",
})
_BATCH_SUFFIXES = {".bat", ".cmd", ".ps1"}
_SENSITIVE_FLAGS = {
    "--password", "--passwd", "--secret", "--api-key", "--access-token", "--token", "--authorization",
}


def _shell_entrypoint(executable: str) -> bool:
    name = PureWindowsPath(executable).name.casefold()
    return name.removesuffix(".exe") in _SHELLS or PureWindowsPath(name).suffix in _BATCH_SUFFIXES


def _redacted_argv(argv: list[str]) -> list[str]:
    return [
        "[REDACTED]" if index and argv[index - 1].casefold().replace("_", "-") in _SENSITIVE_FLAGS
        else redact_payload(item, "basic")
        for index, item in enumerate(argv)
    ]


class _WindowsJob:
    """Keep a handle to the check's Windows process tree even if its leader exits."""

    def __init__(self, process: subprocess.Popen):
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateJobObjectW": ([wintypes.LPVOID, wintypes.LPCWSTR], wintypes.HANDLE),
            "OpenProcess": ([wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            "AssignProcessToJobObject": ([wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
            "TerminateJobObject": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
            "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
        }
        for name, (argtypes, restype) in signatures.items():
            function = getattr(kernel, name)
            function.argtypes = argtypes
            function.restype = restype
        self.kernel = kernel
        self.handle = kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        # AssignProcessToJobObject requires PROCESS_SET_QUOTA and PROCESS_TERMINATE.
        process_handle = kernel.OpenProcess(0x100 | 0x1, False, process.pid)
        try:
            if not process_handle or not kernel.AssignProcessToJobObject(self.handle, process_handle):
                raise ctypes.WinError(ctypes.get_last_error())
        except OSError:
            self.close()
            raise
        finally:
            if process_handle:
                kernel.CloseHandle(process_handle)

    def terminate(self) -> bool:
        return bool(self.kernel.TerminateJobObject(self.handle, 1))

    def close(self) -> None:
        self.kernel.CloseHandle(self.handle)


class _OutputCapture:
    def __init__(self, max_bytes: int):
        self.max_bytes = max_bytes
        self.prefix = bytearray()
        self.truncated = False

    def drain(self, stream):
        with stream:
            while chunk := stream.read(8192):
                remaining = self.max_bytes - len(self.prefix)
                self.prefix.extend(chunk[:remaining])
                self.truncated |= len(chunk) > remaining

    def preview(self, *, incomplete: bool) -> tuple[str, bool]:
        if self.truncated or incomplete:
            # Drop the partial line at the capture boundary before redacting values.
            prefix = bytes(self.prefix).rpartition(b"\n")[0]
        else:
            prefix = bytes(self.prefix)
        redacted = redact_payload(prefix.decode("utf-8", errors="replace"), "basic").encode("utf-8")
        return redacted[:self.max_bytes].decode("utf-8", errors="ignore"), (
            incomplete or self.truncated or len(redacted) > self.max_bytes
        )


class LocalCheckRunner:
    def __init__(
        self,
        root: Path,
        *,
        allowed_commands: Iterable[Sequence[str]] = (),
        approve: Callable[[list[str]], bool] | None = None,
        cancelled: Callable[[], bool] | None = None,
        deadline: float | None = None,
        timeout_seconds: float = 120,
        max_output_bytes: int = 8192,
    ):
        self.root = Path(root).resolve()
        self.allowed_commands = frozenset(tuple(argv) for argv in allowed_commands)
        self.approve = approve
        self.cancelled = cancelled
        self.deadline = deadline
        self.timeout_seconds = timeout_seconds
        self.max_output_bytes = max_output_bytes
        self.records: list[dict[str, object]] = []

    def run(self, argv: object, *, change_sequence: int = 0) -> dict[str, object]:
        record: dict[str, object] = dict(
            argv=[], status="invalid", exit_code=None, output="", truncated=False,
            change_sequence=change_sequence, reason="Check requires a nonempty argv array.",
        )
        self.records.append(record)
        if (not isinstance(argv, list) or not argv or not isinstance(argv[0], str)
                or not argv[0].strip() or any(not isinstance(item, str) or "\x00" in item for item in argv)):
            return record
        argv = list(argv)
        record["argv"] = _redacted_argv(argv)
        if _shell_entrypoint(argv[0]):
            return self._stop(record, "invalid", "Check must directly invoke a test executable.")
        if self.cancelled is not None and self.cancelled():
            return self._stop(record, "cancelled", "Check cancelled before launch.")
        if self.deadline is not None and time.monotonic() >= self.deadline:
            return self._stop(record, "timed_out", "Check deadline exceeded before launch.")
        if tuple(argv) not in self.allowed_commands and (self.approve is None or not self.approve(list(argv))):
            return self._stop(record, "denied", "The exact check argv is not authorized.")
        return self._execute(argv, record)

    @staticmethod
    def _stop(record: dict[str, object], status: str, reason: str) -> dict[str, object]:
        record.update(status=status, reason=reason)
        return record

    def _execute(self, argv: list[str], record: dict[str, object]) -> dict[str, object]:
        resolved = self._find_executable(argv[0])
        if resolved is None:
            return self._stop(record, "error", "Check executable was not found.")
        if _shell_entrypoint(resolved):
            return self._stop(record, "invalid", "Check must directly invoke a test executable.")
        deadline = time.monotonic() + self.timeout_seconds
        if self.deadline is not None:
            deadline = min(deadline, self.deadline)
        if self.cancelled is not None and self.cancelled():
            return self._stop(record, "cancelled", "Check cancelled before launch.")
        if time.monotonic() >= deadline:
            return self._stop(record, "timed_out", "Check deadline exceeded before launch.")
        try:
            process = subprocess.Popen(
                argv, executable=resolved, cwd=self.root, shell=False, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                start_new_session=os.name != "nt",
            )
        except (OSError, ValueError):
            return self._stop(record, "error", "Check executable could not be started.")

        capture = _OutputCapture(self.max_output_bytes)
        reader = Thread(target=capture.drain, args=(process.stdout,), daemon=True)
        job = None
        try:
            if os.name == "nt":
                try:
                    job = _WindowsJob(process)
                except OSError:
                    # Some callers run inside a job that prohibits nesting.
                    pass
            reader.start()
            while process.poll() is None or reader.is_alive():
                if self.cancelled is not None and self.cancelled():
                    return self._stop(record, "cancelled", "Check cancelled.")
                if time.monotonic() >= deadline:
                    return self._stop(record, "timed_out", "Check deadline exceeded.")
                if reader.is_alive():
                    reader.join(timeout=0.02)
                else:
                    time.sleep(0.02)
            status = "passed" if process.returncode == 0 else "failed"
            return self._stop(record, status, "")
        except KeyboardInterrupt:
            self._stop(record, "cancelled", "Check interrupted.")
            raise
        finally:
            try:
                # A successful leader can leave descendants with redirected stdio.
                # The entire check process group belongs to this invocation.
                self._terminate_tree(process, job)
            finally:
                if job is not None:
                    job.close()
            if reader.ident is not None:
                reader.join(timeout=0.25)
            record["output"], record["truncated"] = capture.preview(incomplete=reader.is_alive())
            record["exit_code"] = process.poll()

    def _find_executable(self, command: str) -> str | None:
        if os.path.dirname(command):
            candidate = Path(shutil.which(str(self.root / command)) or self.root / command)
        else:
            found = shutil.which(command)
            if found is None:
                return None
            candidate = Path(found)
        if not candidate.is_file():
            return None
        if _shell_entrypoint(str(candidate)):
            return str(candidate)
        return str(candidate.resolve())

    @staticmethod
    def _terminate_tree(process: subprocess.Popen, job: _WindowsJob | None) -> None:
        try:
            if os.name == "nt":
                if job is None or not job.terminate():
                    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
                    subprocess.run(
                        [str(system_root / "System32" / "taskkill.exe"), "/PID", str(process.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        stdin=subprocess.DEVNULL, timeout=2,
                    )
            else:
                os.killpg(process.pid, signal.SIGKILL)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if process.poll() is None:
            try:
                process.kill()
                process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
