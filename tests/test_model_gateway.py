import json

import pytest

from app.core.config import Settings
from app.services.model_gateway import ModelGateway, ModelGatewayError, model_status


@pytest.fixture(autouse=True)
def accounting_database(bound_test_runtime):
    from app.db.base import Base
    Base.metadata.create_all(bound_test_runtime.engine)


class _FakeHttpResponse:
    def __init__(self, payload: dict[str, object]) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self) -> "_FakeHttpResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


def test_model_status_exposes_vllm_ready_interfaces() -> None:
    settings = Settings(
        model_provider="vllm",
        model_api_key="local-vllm-token",
        model_base_url="http://model-host:8000/v1",
        model_chat_model="Qwen/Qwen3-8B-Instruct",
        model_embedding_model="Qwen/Qwen3-Embedding-0.6B",
        model_rerank_model="Qwen/Qwen3-Reranker-0.6B",
        model_enable_embeddings=True,
        model_enable_rerank=True,
    )

    status = model_status(settings)

    assert status["provider"] == "vllm"
    assert status["base_url"] == "http://model-host:8000/v1"
    assert status["chat_model"] == "Qwen/Qwen3-8B-Instruct"
    assert status["embedding_model"] == "Qwen/Qwen3-Embedding-0.6B"
    assert status["rerank_model"] == "Qwen/Qwen3-Reranker-0.6B"
    assert status["api_key_configured"] is True
    assert status["interfaces"] == {
        "chat": "/chat/completions",
        "embeddings": "/embeddings",
        "rerank": "/rerank",
    }
    assert status["features"]["embeddings"] is True
    assert status["features"]["rerank"] is True


def test_model_gateway_chat_uses_openai_compatible_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = []

    def fake_urlopen(request, timeout):
        requests.append((request, timeout))
        return _FakeHttpResponse(
            {
                "model": "Qwen/Qwen3-8B-Instruct",
                "choices": [{"message": {"content": "local answer"}}],
            }
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    gateway = ModelGateway(
        Settings(
            model_api_key="local-vllm-token",
            model_base_url="http://model-host:8000/v1",
            model_chat_model="Qwen/Qwen3-8B-Instruct",
            model_timeout_seconds=11,
            model_max_retries=0,
        )
    )

    result = gateway.chat(messages=[{"role": "user", "content": "hi"}])

    assert result.content == "local answer"
    assert result.model == "Qwen/Qwen3-8B-Instruct"
    request, timeout = requests[0]
    assert request.full_url == "http://model-host:8000/v1/chat/completions"
    assert 0 < timeout <= 11
    assert request.headers["Authorization"] == "Bearer local-vllm-token"
    assert json.loads(request.data.decode("utf-8")) == {
        "model": "Qwen/Qwen3-8B-Instruct",
        "messages": [{"role": "user", "content": "hi"}],
        "temperature": 0.2,
        "max_tokens": gateway.settings.model_max_output_tokens,
    }


def test_structured_extraction_output_limit_is_enforced_before_provider_dispatch(monkeypatch):
    sent = []

    def transport(request, timeout):
        sent.append(json.loads(request.data))
        return _FakeHttpResponse({"choices": [{"message": {"content": '{"entities": []}'}}]})

    monkeypatch.setattr("urllib.request.urlopen", transport)
    gateway = ModelGateway(Settings(_env_file=None, model_api_key="test", model_max_output_tokens=1024))
    assert gateway.chat_json(messages=[{"role": "user", "content": "客户名称"}], max_output_tokens=512) == {"entities": []}
    assert sent[0]["max_tokens"] == 512
    gateway.chat_json(messages=[{"role": "user", "content": "客户名称"}], max_output_tokens=4096)
    assert sent[1]["max_tokens"] == 1024


def test_model_gateway_embeddings_are_reserved_for_later_vllm_service(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = []

    def fake_urlopen(request, timeout):
        requests.append(request)
        return _FakeHttpResponse(
            {
                "model": "Qwen/Qwen3-Embedding-0.6B",
                "data": [
                    {"index": 0, "embedding": [0.1, 0.2]},
                    {"index": 1, "embedding": [0.3, 0.4]},
                ],
            }
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    gateway = ModelGateway(
        Settings(
            model_api_key="local-vllm-token",
            model_base_url="http://model-host:8000/v1",
            model_embedding_model="Qwen/Qwen3-Embedding-0.6B",
            model_enable_embeddings=True,
            model_max_retries=0,
        )
    )

    result = gateway.embed(["alpha", "beta"])

    assert result.embeddings == [[0.1, 0.2], [0.3, 0.4]]
    assert result.model == "Qwen/Qwen3-Embedding-0.6B"
    request = requests[0]
    assert request.full_url == "http://model-host:8000/v1/embeddings"
    assert json.loads(request.data.decode("utf-8")) == {
        "model": "Qwen/Qwen3-Embedding-0.6B",
        "input": ["alpha", "beta"],
    }


def test_model_gateway_rerank_interface_is_configurable(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = []

    def fake_urlopen(request, timeout):
        requests.append(request)
        return _FakeHttpResponse(
            {
                "model": "Qwen/Qwen3-Reranker-0.6B",
                "results": [
                    {"index": 1, "relevance_score": 0.91},
                    {"index": 0, "relevance_score": 0.62},
                ],
            }
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    gateway = ModelGateway(
        Settings(
            model_api_key="local-vllm-token",
            model_base_url="http://model-host:8000/v1",
            model_rerank_model="Qwen/Qwen3-Reranker-0.6B",
            model_enable_rerank=True,
            model_rerank_path="/rerank",
            model_max_retries=0,
        )
    )

    result = gateway.rerank("query", ["first", "second"], top_n=2)

    assert result.results == [
        {"index": 1, "score": 0.91, "document": "second"},
        {"index": 0, "score": 0.62, "document": "first"},
    ]
    request = requests[0]
    assert request.full_url == "http://model-host:8000/v1/rerank"
    assert json.loads(request.data.decode("utf-8")) == {
        "model": "Qwen/Qwen3-Reranker-0.6B",
        "query": "query",
        "documents": ["first", "second"],
        "top_n": 2,
    }


def test_model_gateway_rejects_disabled_optional_interfaces() -> None:
    gateway = ModelGateway(Settings(model_api_key="local-vllm-token"))

    with pytest.raises(ModelGatewayError, match="Embedding interface is disabled"):
        gateway.embed(["alpha"])

    with pytest.raises(ModelGatewayError, match="Rerank interface is disabled"):
        gateway.rerank("query", ["doc"])
