from __future__ import annotations

import os
import socket
from typing import Any


GOLDEN_OFFLINE_ENV = "CODEAGENT_GOLDEN_OFFLINE"
_TRUTHY_VALUES = {"1", "true", "yes", "on"}
_SOCKET_GUARD_INSTALLED = False
_ORIGINAL_SOCKET_CONNECT = socket.socket.connect
_ORIGINAL_SOCKET_CONNECT_EX = socket.socket.connect_ex


class OfflineNetworkViolation(RuntimeError):
    """Golden 测试尝试建立真实网络连接时抛出的异常。"""


# 读取 Golden 测试的离线开关。
def golden_offline_enabled() -> bool:
    return os.getenv(GOLDEN_OFFLINE_ENV, "").strip().casefold() in _TRUTHY_VALUES


# 在离线 Golden 环境中拒绝真实网络访问。
def assert_network_allowed(target: object) -> None:
    if golden_offline_enabled():
        raise OfflineNetworkViolation(
            f"Real network access is disabled while {GOLDEN_OFFLINE_ENV}=1: {target!r}"
        )


def install_offline_socket_guard() -> None:
    """为命令行及 MCP 子进程安装进程级 socket 防护，在离线模式下拒绝网络连接。"""
    global _SOCKET_GUARD_INSTALLED
    if _SOCKET_GUARD_INSTALLED:
        return

    # 在建立 socket 连接前执行离线网络门禁。
    def guarded_connect(sock: socket.socket, address: Any) -> None:
        assert_network_allowed(address)
        return _ORIGINAL_SOCKET_CONNECT(sock, address)

    # 为返回错误码的 socket 连接入口应用相同的离线门禁。
    def guarded_connect_ex(sock: socket.socket, address: Any) -> int:
        assert_network_allowed(address)
        return _ORIGINAL_SOCKET_CONNECT_EX(sock, address)

    socket.socket.connect = guarded_connect  # type: ignore[method-assign]
    socket.socket.connect_ex = guarded_connect_ex  # type: ignore[method-assign]
    _SOCKET_GUARD_INSTALLED = True
