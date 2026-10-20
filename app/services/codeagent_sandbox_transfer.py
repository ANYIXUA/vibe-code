from __future__ import annotations

import base64
import hashlib
import uuid
from collections.abc import Callable, Sequence

from app.services.codeagent_sandbox import SandboxFileWrite, SandboxSessionError
from app.services.codeagent_sandbox_paths import SandboxResolvedPath
from app.services.codeagent_workspace import WorkspaceViolation


class SandboxTransportError(SandboxSessionError):
    """提供方传输层无法完成受控文件操作。"""


ChunkRunner = Callable[..., object]


class Base64ChunkWriter:
    """通过大小受限的 base64 标准输入分块原子写入字节内容。"""

    # 校验传输块大小，并配置正常命令与失败清理的运行器。
    def __init__(
        self,
        runner: ChunkRunner,
        *,
        chunk_bytes: int,
        cleanup_runner: ChunkRunner | None = None,
    ) -> None:
        if chunk_bytes < 1 or chunk_bytes > 49152:
            raise ValueError("sandbox transfer chunk bytes must be between 1 and 49152")
        self.runner = runner
        self.cleanup_runner = cleanup_runner or runner
        self.chunk_bytes = chunk_bytes

    # 将字节分块写入容器临时文件，核验长度和哈希后原子替换目标。
    def write(self, target: SandboxResolvedPath, content: bytes) -> SandboxFileWrite:
        if not target.writable:
            raise WorkspaceViolation("sandbox mount is read only")
        payload = bytes(content)
        target_path = target.virtual_path.as_posix()
        temporary_path = (
            target.virtual_path.parent
            / f".{target.virtual_path.name}.{uuid.uuid4().hex}.codeagent-tmp"
        ).as_posix()
        expected_digest = hashlib.sha256(payload).hexdigest()
        try:
            self._run(
                [
                    "sh",
                    "-c",
                    'set -eu; mkdir -p "$1"; : > "$2"',
                    "codeagent",
                    target.virtual_path.parent.as_posix(),
                    temporary_path,
                ]
            )
            for start in range(0, len(payload), self.chunk_bytes):
                encoded = base64.b64encode(payload[start : start + self.chunk_bytes]).decode("ascii")
                self._run(
                    [
                        "sh",
                        "-c",
                        'set -eu; base64 -d >> "$1"',
                        "codeagent",
                        temporary_path,
                    ],
                    input_text=encoded,
                )
            # 发布前同时核对远端字节数和 SHA-256，防止分块缺失或内容损坏。
            verified = self._run(
                [
                    "sh",
                    "-c",
                    'set -eu; wc -c < "$1"; sha256sum "$1" | cut -d " " -f 1',
                    "codeagent",
                    temporary_path,
                ]
            )
            lines = str(getattr(verified, "stdout", "") or "").splitlines()
            if len(lines) < 2:
                raise SandboxTransportError("sandbox file verification returned an invalid response")
            try:
                actual_bytes = int(lines[0].strip())
            except ValueError as exc:
                raise SandboxTransportError("sandbox file verification returned an invalid byte count") from exc
            actual_digest = lines[1].strip().split()[0]
            if actual_bytes != len(payload) or actual_digest != expected_digest:
                raise SandboxTransportError("sandbox file verification did not match the payload")
            # 校验通过后才原子替换目标，调用方不会读到中途写入的内容。
            self._run(
                [
                    "sh",
                    "-c",
                    'set -eu; mv -f "$1" "$2"',
                    "codeagent",
                    temporary_path,
                    target_path,
                ]
            )
        except Exception:
            try:
                self._run(
                    [
                        "sh",
                        "-c",
                        'rm -f "$1"',
                        "codeagent",
                        temporary_path,
                    ],
                    # 使用清理专用运行器，使正常步骤耗尽预算后仍有收尾机会。
                    runner=self.cleanup_runner,
                )
            except Exception:
                pass
            raise
        return SandboxFileWrite(bytes_written=len(payload), sha256=expected_digest)

    # 调用指定传输运行器，非零退出码统一转换为沙盒传输异常。
    def _run(
        self,
        argv: Sequence[str],
        *,
        input_text: str | None = None,
        runner: ChunkRunner | None = None,
    ):
        result = (runner or self.runner)(list(argv), input_text=input_text)
        returncode = int(getattr(result, "returncode", 1))
        if returncode != 0:
            message = str(getattr(result, "stderr", "") or "sandbox transport command failed")
            raise SandboxTransportError(message.strip())
        return result
