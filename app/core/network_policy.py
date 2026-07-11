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
    """Raised when a Golden Test attempts a real network connection."""


def golden_offline_enabled() -> bool:
    return os.getenv(GOLDEN_OFFLINE_ENV, "").strip().casefold() in _TRUTHY_VALUES


def assert_network_allowed(target: object) -> None:
    if golden_offline_enabled():
        raise OfflineNetworkViolation(
            f"Real network access is disabled while {GOLDEN_OFFLINE_ENV}=1: {target!r}"
        )


def install_offline_socket_guard() -> None:
    """Install a process-wide fail-closed socket guard for CLI and MCP child processes."""
    global _SOCKET_GUARD_INSTALLED
    if _SOCKET_GUARD_INSTALLED:
        return

    def guarded_connect(sock: socket.socket, address: Any) -> None:
        assert_network_allowed(address)
        return _ORIGINAL_SOCKET_CONNECT(sock, address)

    def guarded_connect_ex(sock: socket.socket, address: Any) -> int:
        assert_network_allowed(address)
        return _ORIGINAL_SOCKET_CONNECT_EX(sock, address)

    socket.socket.connect = guarded_connect  # type: ignore[method-assign]
    socket.socket.connect_ex = guarded_connect_ex  # type: ignore[method-assign]
    _SOCKET_GUARD_INSTALLED = True
