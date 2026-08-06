from __future__ import annotations

import base64
import hashlib
import subprocess
from pathlib import Path

import pytest

from app.services import codeagent_sandbox_transfer as transfer
from app.services.codeagent_sandbox import SandboxDeadlineExhausted
from app.services.codeagent_sandbox_paths import SandboxMountTable


class MemoryChunkTransport:
    def __init__(self, initial: bytes = b"") -> None:
        self.files: dict[str, bytes] = {"/mnt/user-data/value.bin": initial}
        self.calls: list[tuple[list[str], str | None]] = []
        self.decode_calls = 0
        self.fail_decode_call: int | None = None

    def __call__(self, argv, *, input_text=None):
        command = list(argv)
        self.calls.append((command, input_text))
        program = command[2]
        arguments = command[4:]
        if ": >" in program:
            self.files[arguments[1]] = b""
        elif "base64 -d" in program:
            self.decode_calls += 1
            if self.decode_calls == self.fail_decode_call:
                return subprocess.CompletedProcess(command, 9, stdout="", stderr="decode failed")
            self.files[arguments[0]] += base64.b64decode(input_text or "")
        elif "sha256sum" in program:
            payload = self.files[arguments[0]]
            stdout = f"{len(payload)}\n{hashlib.sha256(payload).hexdigest()}\n"
            return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")
        elif "mv -f" in program:
            self.files[arguments[1]] = self.files.pop(arguments[0])
        elif "rm -f" in program:
            self.files.pop(arguments[0], None)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")


def _resolved_target(tmp_path: Path):
    user_data = tmp_path / "user-data"
    skills = tmp_path / "skills"
    user_data.mkdir()
    skills.mkdir()
    (user_data / "value.bin").write_bytes(b"original")
    return SandboxMountTable(user_data_root=user_data, skills_root=skills).resolve(
        "/mnt/user-data/value.bin",
        for_write=True,
    )


def test_chunk_writer_transfers_multiple_chunks_without_payload_in_argv(tmp_path: Path) -> None:
    target = _resolved_target(tmp_path)
    transport = MemoryChunkTransport(initial=b"original")
    writer = transfer.Base64ChunkWriter(transport, chunk_bytes=1024)
    payload = bytes(range(256)) * 20

    result = writer.write(target, payload)

    assert transport.files["/mnt/user-data/value.bin"] == payload
    assert result.bytes_written == len(payload)
    assert result.sha256 == hashlib.sha256(payload).hexdigest()
    assert transport.decode_calls == 5
    assert all(input_text not in " ".join(argv) for argv, input_text in transport.calls if input_text)
    assert all(max(map(len, argv)) < 4000 for argv, _ in transport.calls)
    joined = "\n".join(" ".join(argv) for argv, _ in transport.calls)
    assert "base64 -d" in joined
    assert "--decode" not in joined
    assert "mv -f" in joined


def test_chunk_failure_removes_temporary_file_and_preserves_original(tmp_path: Path) -> None:
    target = _resolved_target(tmp_path)
    transport = MemoryChunkTransport(initial=b"original")
    transport.fail_decode_call = 2
    writer = transfer.Base64ChunkWriter(transport, chunk_bytes=4)

    with pytest.raises(transfer.SandboxTransportError, match="decode failed"):
        writer.write(target, b"replacement payload")

    assert transport.files["/mnt/user-data/value.bin"] == b"original"
    assert set(transport.files) == {"/mnt/user-data/value.bin"}


def test_digest_mismatch_never_replaces_original(tmp_path: Path) -> None:
    target = _resolved_target(tmp_path)
    transport = MemoryChunkTransport(initial=b"original")
    original_call = transport.__call__

    def wrong_digest(argv, *, input_text=None):
        result = original_call(argv, input_text=input_text)
        if "sha256sum" in list(argv)[2]:
            return subprocess.CompletedProcess(argv, 0, stdout="11\nwrong\n", stderr="")
        return result

    writer = transfer.Base64ChunkWriter(wrong_digest, chunk_bytes=1024)

    with pytest.raises(transfer.SandboxTransportError, match="verification"):
        writer.write(target, b"replacement")

    assert transport.files["/mnt/user-data/value.bin"] == b"original"


def test_cleanup_runner_removes_temporary_file_inside_reserved_deadline_window(
    tmp_path: Path,
) -> None:
    target = _resolved_target(tmp_path)
    transport = MemoryChunkTransport(initial=b"original")

    def deadline_bound_runner(argv, *, input_text=None):
        if "base64 -d" in list(argv)[2]:
            raise SandboxDeadlineExhausted("cleanup budget started")
        return transport(argv, input_text=input_text)

    writer = transfer.Base64ChunkWriter(
        deadline_bound_runner,
        chunk_bytes=4,
        cleanup_runner=transport,
    )

    with pytest.raises(SandboxDeadlineExhausted, match="cleanup budget"):
        writer.write(target, b"replacement payload")

    assert transport.files == {"/mnt/user-data/value.bin": b"original"}
    assert any("rm -f" in call[0][2] for call in transport.calls)
