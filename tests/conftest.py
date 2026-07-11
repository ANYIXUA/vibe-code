from __future__ import annotations

import pytest
import pytest_socket

from app.core.network_policy import golden_offline_enabled


@pytest.fixture(autouse=True)
def _disable_real_network_for_offline_golden_tests():
    """Make a pytest process fail immediately if an offline Golden run opens a socket."""
    if not golden_offline_enabled():
        yield
        return

    pytest_socket.disable_socket(allow_unix_socket=True)
    try:
        yield
    finally:
        pytest_socket.enable_socket()
