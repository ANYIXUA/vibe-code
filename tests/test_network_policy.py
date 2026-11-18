from __future__ import annotations


import pytest
pytestmark = pytest.mark.usefixtures("bound_test_runtime")

from app.core.config import Settings
from app.services.model_gateway import ModelGateway
from app.services.rag_knowledge_client import UrlLibRAGTransport


def test_offline_mode_blocks_model_rag_and_web_before_urlopen(
    monkeypatch: pytest.MonkeyPatch, bound_test_runtime,
) -> None:
    from app.core.network_policy import OfflineNetworkViolation
    from app.services.codeagent_web_provider import retrieve_web

    monkeypatch.setenv("CODEAGENT_GOLDEN_OFFLINE", "1")
    monkeypatch.setattr(bound_test_runtime.settings, "web_research_enabled", True)
    monkeypatch.setattr(bound_test_runtime.settings, "bocha_api_key", "offline-test-key")
    urlopen_calls: list[str] = []

    def forbidden_urlopen(*args, **kwargs):
        urlopen_calls.append("called")
        pytest.fail("urlopen must not run in offline mode")

    monkeypatch.setattr("urllib.request.urlopen", forbidden_urlopen)
    gateway = ModelGateway(
        Settings(
            model_api_key="offline-test-key",
            model_base_url="https://model.example/v1",
            model_chat_model="test-model",
            model_max_retries=0,
        )
    )

    with pytest.raises(OfflineNetworkViolation):
        gateway.chat(messages=[{"role": "user", "content": "hi"}])
    with pytest.raises(OfflineNetworkViolation):
        UrlLibRAGTransport().post_json("https://rag.example/query", {"query": "x"}, 1)
    with pytest.raises(OfflineNetworkViolation):
        retrieve_web("python error", top_k=3)
    assert urlopen_calls == []


def test_mcp_server_environment_preserves_offline_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.codeagent_mcp_client import mcp_server_environment

    monkeypatch.setenv("CODEAGENT_GOLDEN_OFFLINE", "1")

    environment = mcp_server_environment()

    assert environment["CODEAGENT_GOLDEN_OFFLINE"] == "1"
