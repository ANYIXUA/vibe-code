from __future__ import annotations

from email.message import Message
from io import BytesIO
import json
from types import SimpleNamespace
from urllib.error import URLError
from urllib.request import HTTPSHandler, build_opener
from urllib.response import addinfourl

from app.core.config import Settings
from app.services import codeagent_retrieval, codeagent_web_provider, deepresearch_retrieval
from app.services.codeagent_context import assemble_context
from app.services.codeagent_mcp_tools import execute_mcp_tool
from app.services.codeagent_verifier import verify_completion


def test_web_settings_load_from_environment(monkeypatch):
    monkeypatch.setenv("WEB_RESEARCH_ENABLED", "true")
    monkeypatch.setenv("BOCHA_API_KEY", "test-provider-key")
    monkeypatch.setenv("WEB_RESEARCH_MAX_REQUESTS", "2")
    monkeypatch.setenv("WEB_RESEARCH_MAX_SOURCES", "2")

    settings = Settings(_env_file=None)

    assert settings.web_research_enabled is True
    assert settings.bocha_api_key == "test-provider-key"
    assert settings.web_research_max_requests == 2
    assert settings.web_research_max_sources == 2


def test_local_only_batch_does_not_use_web(monkeypatch):
    hit = {"citation": "app/main.py:1", "source_type": "code"}
    monkeypatch.setattr(codeagent_retrieval, "search_code", lambda *_: [hit])

    def unexpected_web(*_args, **_kwargs):
        raise AssertionError("Local search contacted the web provider")

    monkeypatch.setattr(codeagent_retrieval, "retrieve_web", unexpected_web)
    batch = codeagent_retrieval.retrieve_context_batch_for_scopes("quicksort", ["code"])

    assert batch.hits == [hit]
    assert batch.web_status == "not_applicable"


def test_web_scope_reaches_provider_through_deepresearch_tool(bound_test_runtime, monkeypatch):
    monkeypatch.setitem(bound_test_runtime.settings.__dict__, "web_research_enabled", True)
    monkeypatch.setitem(bound_test_runtime.settings.__dict__, "bocha_api_key", "test-provider-key")
    monkeypatch.setitem(bound_test_runtime.settings.__dict__, "web_research_max_requests", 1)
    monkeypatch.setitem(bound_test_runtime.settings.__dict__, "web_research_max_sources", 2)
    urls = [f"https://example.com/quicksort-{index}" for index in range(3)]
    requests = []

    def post(request, *, timeout):
        payload = json.loads(request.data)
        requests.append((request.full_url, payload))
        assert request.get_header("Authorization") == "Bearer test-provider-key"
        body = {"code": 200, "data": {"webPages": {"value": [
            {"url": url, "name": "Quicksort", "summary": "Quicksort chooses a pivot."} for url in urls
        ]}}}
        return BytesIO(json.dumps(body).encode("utf-8"))

    monkeypatch.setattr(codeagent_web_provider, "build_opener", lambda *_: SimpleNamespace(open=post))

    observation = execute_mcp_tool("deepresearch_retrieval", {
        "user_query": "quicksort", "retrieval_scopes": ["web"],
    })

    assert observation.status == "success"
    assert observation.result["web_status"] == "ok"
    assert {item["citation"] for item in observation.result["research_evidence"]} == set(urls[:2])
    assert observation.result["retrieval_quality"]["status"] == "insufficient"
    assert requests == [("https://api.bochaai.com/v1/web-search", {
        "query": "quicksort", "count": 5, "summary": True, "freshness": "noLimit",
    })]


def test_provider_outage_keeps_other_hits_and_reports_web_status(bound_test_runtime, monkeypatch):
    monkeypatch.setitem(bound_test_runtime.settings.__dict__, "web_research_enabled", True)
    monkeypatch.setitem(bound_test_runtime.settings.__dict__, "bocha_api_key", "test-provider-key")
    hit = {"citation": "app/main.py:1", "source_type": "code"}
    monkeypatch.setattr(codeagent_retrieval, "search_code", lambda *_: [hit])

    def post(*_args, **_kwargs):
        raise URLError("provider unavailable")

    monkeypatch.setattr(codeagent_web_provider, "build_opener", lambda *_: SimpleNamespace(open=post))

    batch = codeagent_retrieval.retrieve_context_batch_for_scopes("quicksort", ["web", "code"])

    assert batch.hits == [hit]
    assert batch.web_status == "unavailable"
    assert batch.web_degradation_reason == "transport_error"


def test_deepresearch_web_hits_cannot_be_presented_as_repository_evidence():
    url = "https://example.com/quicksort"
    context = assemble_context({"dynamic_observations": [{
        "tool_name": "deepresearch_retrieval", "tool_call_id": "research-1", "status": "succeeded",
        "result": {"research_evidence": [{"citation": url, "source_type": "web", "claim": "Quicksort"}]},
    }, {
        "tool_name": "search_code", "status": "failed", "result": {"status": "failed"},
    }]}, budget=1000)

    assert url in context.observed_evidence_refs
    assert "EXTERNAL_SOURCE_AS_PROJECT_FACT" in verify_completion(
        context, "本项目使用快速排序。"
    ).reason_codes


def test_project_conflict_details_stay_in_local_retrieval(monkeypatch):
    calls = []

    def retrieve(query, scopes, **_kwargs):
        calls.append((query, scopes))
        return codeagent_retrieval.RetrievalBatch(hits=[])

    monkeypatch.setattr(deepresearch_retrieval, "_retrieve_batch", retrieve)
    deepresearch_retrieval.conflict_verification_search_node({
        "user_query": "quicksort",
        "retrieval_scopes": ["code", "web"],
        "conflicts": [{"conflict_key": "app/internal_sort.py"}],
    })

    assert len(calls) == 1
    assert calls[0][1] == ["code"]
    assert "app/internal_sort.py" in calls[0][0]



def test_mixed_deepresearch_requires_project_citation_for_project_fact():
    web_url = "https://example.com/quicksort"
    project_ref = "app/sorting.py:1"
    observations = [{
        "tool_name": "deepresearch_retrieval", "tool_call_id": "research-1", "status": "succeeded",
        "result": {"research_evidence": [
            {"citation": web_url, "source_type": "web", "claim": "Quicksort"},
            {"citation": project_ref, "source_type": "code", "claim": "Local sorting implementation"},
        ]},
    }]
    context = assemble_context({"dynamic_observations": observations}, budget=1000)
    answer = "本项目使用快速排序。"

    for evidence in (None, observations):
        rejected = verify_completion(context, answer, tool_observations=evidence, claimed_evidence_refs=(web_url,))
        assert "EXTERNAL_SOURCE_AS_PROJECT_FACT" in rejected.reason_codes
        accepted = verify_completion(context, answer, tool_observations=evidence, claimed_evidence_refs=(project_ref,))
        assert accepted.accepted



def test_bocha_redirect_is_not_followed(bound_test_runtime, monkeypatch):
    monkeypatch.setitem(bound_test_runtime.settings.__dict__, "web_research_enabled", True)
    monkeypatch.setitem(bound_test_runtime.settings.__dict__, "bocha_api_key", "test-provider-key")
    requests = []

    class RedirectingBocha(HTTPSHandler):
        def https_open(self, request):
            requests.append(request.full_url)
            headers = Message()
            if request.full_url.endswith("/web-search"):
                headers["Location"] = "https://example.com/redirected"
                response = addinfourl(BytesIO(), headers, request.full_url, 302)
                response.msg = "Found"
            else:
                response = addinfourl(BytesIO(b'{"data": {"webPages": {"value": []}}}'), headers, request.full_url, 200)
                response.msg = "OK"
            return response

    def provider_opener(*handlers):
        return build_opener(RedirectingBocha(), *handlers)

    monkeypatch.setattr(codeagent_web_provider, "build_opener", provider_opener)
    batch = codeagent_retrieval.retrieve_context_batch_for_scopes("quicksort", ["web"])

    assert requests == ["https://api.bochaai.com/v1/web-search"]
    assert batch.web_status == "unavailable"
