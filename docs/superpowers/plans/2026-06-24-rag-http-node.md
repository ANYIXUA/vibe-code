# RAG HTTP Node Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a configurable HTTP RAG retrieval node to `vibe-code` while preserving local retrieval fallback, RBAC, SSE, and DeepResearch evidence gating.

**Architecture:** `vibe-code` keeps owning task orchestration and calls external `D:\AgentAIProgect\RAG` only through a small `RAGKnowledgeClient`. The retrieval module merges external RAG hits with existing local hits, and failure handling is explicit through typed degradation metadata. RAG-side Milvus provider work remains in `D:\AgentAIProgect\RAG` and should be implemented after the dirty RAG worktree is reviewed.

**Tech Stack:** Python 3.12, pydantic-settings, urllib, pytest, FastAPI existing routes, existing CodeAgent retrieval and DeepResearch modules.

---

## File Structure

- Create `app/services/rag_knowledge_client.py`: owns HTTP request/response mapping for external RAG.
- Modify `app/core/config.py`: adds RAG node settings and parsing helpers.
- Modify `app/services/codeagent_retrieval.py`: optionally calls external RAG, merges hits, and exposes degradation metadata for tests and later observability.
- Modify `app/api/routes/code_agent.py`: exposes current retrieval strategy as local plus optional external RAG.
- Modify `.env.example` and `.env.production.example`: documents safe defaults.
- Modify `docs/codeagent-rag-retrieval.md`: describes the new RAG HTTP node boundary.
- Test `tests/test_rag_knowledge_client.py`: request shape, source mapping, and error classification.
- Test `tests/test_codeagent_external_rag.py`: retrieval integration, fail-open fallback, and DeepResearch evidence consumption.

## Task 1: RAG Client Contract

**Files:**
- Create: `tests/test_rag_knowledge_client.py`
- Create: `app/services/rag_knowledge_client.py`

- [ ] **Step 1: Write the failing client mapping test**

```python
from app.services.rag_knowledge_client import RAGKnowledgeClient, RAGNodeSettings


class FakeTransport:
    def __init__(self):
        self.requests = []

    def post_json(self, url, payload, timeout_seconds):
        self.requests.append((url, payload, timeout_seconds))
        return {
            "answer": "RAG answer",
            "request_id": "req-1",
            "sources": [
                {
                    "chunk_id": "chunk-1",
                    "document_id": "doc-1",
                    "title": "External Runbook",
                    "text": "SSE progress events reviewer writer evidence",
                    "score": 0.86,
                    "metadata": {
                        "source_path": "kb/runbook.md",
                        "collection_name": "ops_default",
                        "tenant_id": "tenant-a",
                        "permission_tags": ["public"],
                    },
                }
            ],
            "trace": {
                "vector_store_provider": "milvus",
                "collection": "ops_default",
            },
        }


def test_client_posts_rag_query_and_maps_sources_to_retrieval_hits():
    transport = FakeTransport()
    client = RAGKnowledgeClient(
        RAGNodeSettings(
            enabled=True,
            base_url="http://rag-api:8000",
            timeout_seconds=3,
            top_k=5,
            tenant_id="tenant-a",
            permission_tags=("public",),
            fail_open=True,
        ),
        transport=transport,
    )

    result = client.query("SSE progress events", session_id="task-1", user_id="alice", top_k=3)

    assert transport.requests == [
        (
            "http://rag-api:8000/query",
            {
                "question": "SSE progress events",
                "top_k": 3,
                "session_id": "task-1",
                "user_id": "alice",
                "tenant_id": "tenant-a",
                "permission_tags": ["public"],
            },
            3,
        )
    ]
    assert result.status == "ok"
    assert result.degradation_reason is None
    assert result.hits[0]["source_type"] == "external_rag"
    assert result.hits[0]["path"] == "kb/runbook.md"
    assert result.hits[0]["citation"] == "rag:ops_default:chunk-1"
    assert result.hits[0]["retrieval_strategy"] == "external_rag+milvus"
```

- [ ] **Step 2: Run the test and verify RED**

Run: `python -m pytest tests/test_rag_knowledge_client.py::test_client_posts_rag_query_and_maps_sources_to_retrieval_hits -q`

Expected: FAIL with `ModuleNotFoundError: No module named 'app.services.rag_knowledge_client'`.

- [ ] **Step 3: Implement the minimal client**

Create `app/services/rag_knowledge_client.py` with:

```python
from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Protocol


class RAGKnowledgeError(RuntimeError):
    pass


@dataclass(frozen=True)
class RAGNodeSettings:
    enabled: bool = False
    base_url: str = ""
    timeout_seconds: int = 5
    top_k: int = 5
    tenant_id: str = "default"
    permission_tags: tuple[str, ...] = ("public",)
    fail_open: bool = True


@dataclass(frozen=True)
class RAGQueryResult:
    status: str
    hits: list[dict[str, object]]
    degradation_reason: str | None = None
    raw: dict[str, Any] | None = None


class RAGTransport(Protocol):
    def post_json(self, url: str, payload: dict[str, object], timeout_seconds: int) -> dict[str, Any]:
        ...


class UrlLibRAGTransport:
    def post_json(self, url: str, payload: dict[str, object], timeout_seconds: int) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
                return json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError) as exc:
            raise RAGKnowledgeError(str(exc)) from exc


class RAGKnowledgeClient:
    def __init__(self, settings: RAGNodeSettings, transport: RAGTransport | None = None) -> None:
        self.settings = settings
        self.transport = transport or UrlLibRAGTransport()

    def query(
        self,
        question: str,
        *,
        session_id: str | None = None,
        user_id: str | None = None,
        top_k: int | None = None,
    ) -> RAGQueryResult:
        if not self.settings.enabled:
            return RAGQueryResult(status="disabled", hits=[], degradation_reason="rag_node_disabled")
        if not self.settings.base_url.strip():
            return RAGQueryResult(status="unavailable", hits=[], degradation_reason="rag_node_base_url_missing")
        payload = {
            "question": question,
            "top_k": max(1, int(top_k or self.settings.top_k)),
            "session_id": session_id,
            "user_id": user_id,
            "tenant_id": self.settings.tenant_id,
            "permission_tags": list(self.settings.permission_tags),
        }
        raw = self.transport.post_json(self._query_url(), payload, self.settings.timeout_seconds)
        hits = [_source_to_hit(source, raw) for source in _extract_sources(raw)]
        return RAGQueryResult(status="ok", hits=hits, raw=raw)

    def _query_url(self) -> str:
        return f"{self.settings.base_url.rstrip('/')}/query"
```

Add helper functions in the same file:

```python
def _extract_sources(raw: dict[str, Any]) -> list[dict[str, Any]]:
    sources = raw.get("sources") or raw.get("retrieved_context") or []
    if not isinstance(sources, list):
        raise RAGKnowledgeError("RAG response sources must be a list.")
    return [source for source in sources if isinstance(source, dict)]


def _metadata(source: dict[str, Any]) -> dict[str, Any]:
    metadata = source.get("metadata") or {}
    return metadata if isinstance(metadata, dict) else {}


def _source_to_hit(source: dict[str, Any], raw: dict[str, Any]) -> dict[str, object]:
    metadata = _metadata(source)
    trace = raw.get("trace") if isinstance(raw.get("trace"), dict) else {}
    collection = str(
        metadata.get("collection_name")
        or trace.get("collection")
        or raw.get("collection")
        or "default"
    )
    chunk_id = str(source.get("chunk_id") or source.get("id") or source.get("citation") or "unknown")
    path = str(metadata.get("source_path") or source.get("path") or source.get("document_id") or chunk_id)
    provider = str(trace.get("vector_store_provider") or metadata.get("vector_store_provider") or "rag")
    return {
        "source_type": "external_rag",
        "path": path,
        "title": str(source.get("title") or metadata.get("title") or path),
        "content": str(source.get("text") or source.get("content") or source.get("chunk_text") or ""),
        "score": float(source.get("score") or source.get("retrieval_score") or 0.0),
        "line_start": int(source.get("line_start") or 1),
        "line_end": int(source.get("line_end") or source.get("line_start") or 1),
        "symbol": None,
        "citation": f"rag:{collection}:{chunk_id}",
        "retrieval_strategy": f"external_rag+{provider}",
        "match_reason": f"external RAG source; tenant={metadata.get('tenant_id', 'unknown')}",
    }
```

- [ ] **Step 4: Run the test and verify GREEN**

Run: `python -m pytest tests/test_rag_knowledge_client.py::test_client_posts_rag_query_and_maps_sources_to_retrieval_hits -q`

Expected: PASS.

## Task 2: RAG Settings and Error Classification

**Files:**
- Modify: `app/core/config.py`
- Modify: `app/services/rag_knowledge_client.py`
- Test: `tests/test_rag_knowledge_client.py`

- [ ] **Step 1: Add failing tests for disabled and transport failures**

```python
import pytest

from app.core.config import Settings
from app.services.rag_knowledge_client import RAGKnowledgeClient, RAGKnowledgeError, RAGNodeSettings


class FailingTransport:
    def post_json(self, url, payload, timeout_seconds):
        raise RAGKnowledgeError("connection refused")


def test_settings_exposes_rag_node_options():
    settings = Settings(
        rag_node_enabled=True,
        rag_node_base_url="http://rag-api:8000",
        rag_node_timeout_seconds=7,
        rag_node_top_k=4,
        rag_node_tenant_id="tenant-a",
        rag_node_permission_tags="public,OPS_L2",
        rag_node_fail_open=False,
    )

    assert settings.rag_node_permission_tag_list == ("public", "OPS_L2")


def test_client_classifies_transport_failure_as_unavailable():
    client = RAGKnowledgeClient(
        RAGNodeSettings(
            enabled=True,
            base_url="http://rag-api:8000",
            timeout_seconds=3,
            top_k=5,
            tenant_id="tenant-a",
            permission_tags=("public",),
            fail_open=True,
        ),
        transport=FailingTransport(),
    )

    result = client.query("SSE")

    assert result.status == "unavailable"
    assert result.hits == []
    assert result.degradation_reason == "connection refused"
```

- [ ] **Step 2: Run tests and verify RED**

Run: `python -m pytest tests/test_rag_knowledge_client.py -q`

Expected: FAIL because settings properties and error handling are missing.

- [ ] **Step 3: Implement settings and error handling**

Add to `Settings`:

```python
rag_node_enabled: bool = False
rag_node_base_url: str = ""
rag_node_timeout_seconds: int = 5
rag_node_top_k: int = 5
rag_node_tenant_id: str = "default"
rag_node_permission_tags: str = "public"
rag_node_fail_open: bool = True
```

Add property:

```python
@property
def rag_node_permission_tag_list(self) -> tuple[str, ...]:
    return tuple(
        item.strip()
        for item in self.rag_node_permission_tags.replace("；", ",").replace(";", ",").split(",")
        if item.strip()
    )
```

Update `RAGKnowledgeClient.query()` to catch `RAGKnowledgeError` and return `status="unavailable"` with `degradation_reason=str(exc)`.

- [ ] **Step 4: Run tests and verify GREEN**

Run: `python -m pytest tests/test_rag_knowledge_client.py -q`

Expected: PASS.

## Task 3: Retrieval Integration

**Files:**
- Modify: `app/services/codeagent_retrieval.py`
- Test: `tests/test_codeagent_external_rag.py`

- [ ] **Step 1: Add failing integration tests**

```python
from app.services import codeagent_retrieval


class FakeRAGClient:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def query(self, question, *, session_id=None, user_id=None, top_k=None):
        self.calls.append((question, top_k))
        return self.result


def test_retrieve_context_prefers_external_rag_hits_when_enabled(monkeypatch):
    from app.services.rag_knowledge_client import RAGQueryResult

    fake_client = FakeRAGClient(
        RAGQueryResult(
            status="ok",
            hits=[
                {
                    "source_type": "external_rag",
                    "path": "kb/runbook.md",
                    "title": "Runbook",
                    "content": "SSE progress events reviewer writer evidence",
                    "score": 0.95,
                    "line_start": 1,
                    "line_end": 1,
                    "symbol": None,
                    "citation": "rag:ops:chunk-1",
                    "retrieval_strategy": "external_rag+milvus",
                    "match_reason": "external RAG source",
                }
            ],
        )
    )
    monkeypatch.setattr(codeagent_retrieval, "get_rag_knowledge_client", lambda: fake_client)
    monkeypatch.setattr(codeagent_retrieval, "_rag_node_enabled", lambda: True)

    hits = codeagent_retrieval.retrieve_context_for_scopes("SSE progress events", ["docs"], top_k=3)

    assert fake_client.calls == [("SSE progress events", 3)]
    assert hits[0]["citation"] == "rag:ops:chunk-1"
    assert hits[0]["source_type"] == "external_rag"


def test_retrieve_context_falls_back_to_local_hits_when_rag_unavailable(monkeypatch):
    from app.services.rag_knowledge_client import RAGQueryResult

    fake_client = FakeRAGClient(RAGQueryResult(status="unavailable", hits=[], degradation_reason="timeout"))
    monkeypatch.setattr(codeagent_retrieval, "get_rag_knowledge_client", lambda: fake_client)
    monkeypatch.setattr(codeagent_retrieval, "_rag_node_enabled", lambda: True)

    hits = codeagent_retrieval.retrieve_context_for_scopes("SSE progress events reviewer writer evidence", ["docs"], top_k=3)

    assert fake_client.calls == [("SSE progress events reviewer writer evidence", 3)]
    assert hits
    assert all(item["source_type"] != "external_rag" for item in hits)
```

- [ ] **Step 2: Run tests and verify RED**

Run: `python -m pytest tests/test_codeagent_external_rag.py -q`

Expected: FAIL because retrieval does not call RAG client.

- [ ] **Step 3: Wire RAG client into retrieval**

In `app/services/codeagent_retrieval.py` import:

```python
from app.core.config import get_settings
from app.services.rag_knowledge_client import RAGKnowledgeClient, RAGNodeSettings
```

Add:

```python
def _rag_node_enabled() -> bool:
    return bool(get_settings().rag_node_enabled)


@lru_cache(maxsize=1)
def get_rag_knowledge_client() -> RAGKnowledgeClient:
    settings = get_settings()
    return RAGKnowledgeClient(
        RAGNodeSettings(
            enabled=settings.rag_node_enabled,
            base_url=settings.rag_node_base_url,
            timeout_seconds=settings.rag_node_timeout_seconds,
            top_k=settings.rag_node_top_k,
            tenant_id=settings.rag_node_tenant_id,
            permission_tags=settings.rag_node_permission_tag_list,
            fail_open=settings.rag_node_fail_open,
        )
    )
```

Add helper:

```python
def _external_rag_hits(query: str, top_k: int) -> list[dict[str, object]]:
    if not _rag_node_enabled():
        return []
    result = get_rag_knowledge_client().query(query, top_k=top_k)
    return result.hits if result.status == "ok" else []
```

At the start of `retrieve_context_for_scopes()`, collect `external_hits = _external_rag_hits(query, top_k)` and append them before local hits.

- [ ] **Step 4: Run tests and verify GREEN**

Run: `python -m pytest tests/test_codeagent_external_rag.py tests/test_rag_knowledge_client.py -q`

Expected: PASS.

## Task 4: DeepResearch Evidence Guard

**Files:**
- Test: `tests/test_codeagent_external_rag.py`

- [ ] **Step 1: Add failing DeepResearch evidence test**

```python
def test_deepresearch_accepts_external_rag_citations(monkeypatch):
    from app.services.deepresearch_retrieval import run_deepresearch_retrieval
    from app.services.rag_knowledge_client import RAGQueryResult

    fake_client = FakeRAGClient(
        RAGQueryResult(
            status="ok",
            hits=[
                {
                    "source_type": "external_rag",
                    "path": "kb/sse.md",
                    "title": "SSE Evidence",
                    "content": "SSE progress events reviewer writer evidence workflow citations",
                    "score": 0.99,
                    "line_start": 1,
                    "line_end": 1,
                    "symbol": None,
                    "citation": "rag:ops:chunk-sse",
                    "retrieval_strategy": "external_rag+milvus",
                    "match_reason": "external RAG source SSE progress events reviewer writer evidence",
                }
            ],
        )
    )
    monkeypatch.setattr(codeagent_retrieval, "get_rag_knowledge_client", lambda: fake_client)
    monkeypatch.setattr(codeagent_retrieval, "_rag_node_enabled", lambda: True)

    result = run_deepresearch_retrieval(
        user_query="SSE progress events reviewer writer evidence",
        retrieval_scopes=["docs"],
    )

    assert any(item["citation"] == "rag:ops:chunk-sse" for item in result["research_evidence"])
```

- [ ] **Step 2: Run test and verify RED or GREEN**

Run: `python -m pytest tests/test_codeagent_external_rag.py::test_deepresearch_accepts_external_rag_citations -q`

Expected: PASS if Task 3 integration already satisfies DeepResearch, otherwise FAIL because confidence or mapping needs adjustment.

- [ ] **Step 3: Minimal fix if needed**

If the test fails because confidence is too low, adjust the test fixture content/match_reason only if it does not represent intended behavior. If the code drops external citations, preserve `citation`, `content`, `score`, and `match_reason` in retrieval integration.

- [ ] **Step 4: Run external RAG tests**

Run: `python -m pytest tests/test_codeagent_external_rag.py -q`

Expected: PASS.

## Task 5: Configuration and Documentation

**Files:**
- Modify: `.env.example`
- Modify: `.env.production.example`
- Modify: `docs/codeagent-rag-retrieval.md`
- Modify: `app/api/routes/code_agent.py`

- [ ] **Step 1: Add failing route strategy test**

Append to `tests/test_codeagent_external_rag.py`:

```python
def test_retrieval_strategy_mentions_external_rag_when_configured(monkeypatch):
    from app.api.routes import code_agent

    monkeypatch.setattr(code_agent, "_external_rag_strategy_suffix", lambda: "+external_rag")

    assert code_agent._retrieval_strategy() == "bm25+local_vector+rerank+external_rag"
```

- [ ] **Step 2: Run test and verify RED**

Run: `python -m pytest tests/test_codeagent_external_rag.py::test_retrieval_strategy_mentions_external_rag_when_configured -q`

Expected: FAIL because `_retrieval_strategy()` does not exist.

- [ ] **Step 3: Add strategy helper and env docs**

In `app/api/routes/code_agent.py`, replace constant use with:

```python
def _external_rag_strategy_suffix() -> str:
    return "+external_rag" if get_settings().rag_node_enabled else ""


def _retrieval_strategy() -> str:
    return f"{RETRIEVAL_STRATEGY}{_external_rag_strategy_suffix()}"
```

Use `_retrieval_strategy()` in retrieval route payloads.

Add env keys with safe defaults:

```dotenv
RAG_NODE_ENABLED=false
RAG_NODE_BASE_URL=http://rag-api:8000
RAG_NODE_TIMEOUT_SECONDS=5
RAG_NODE_TOP_K=5
RAG_NODE_TENANT_ID=default
RAG_NODE_PERMISSION_TAGS=public
RAG_NODE_FAIL_OPEN=true
```

Update docs to say external RAG is optional and Milvus is owned by `D:\AgentAIProgect\RAG`.

- [ ] **Step 4: Run docs/config tests**

Run: `python -m pytest tests/test_codeagent_external_rag.py tests/test_codeagent_rag_eval.py tests/test_codeagent_api_rbac.py -q`

Expected: PASS.

## Task 6: Verification

**Files:**
- All changed files

- [ ] **Step 1: Run targeted backend tests**

Run: `python -m pytest tests/test_rag_knowledge_client.py tests/test_codeagent_external_rag.py tests/test_codeagent_rag_eval.py tests/test_codeagent_workflow.py tests/test_codeagent_api_rbac.py -q`

Expected: PASS.

- [ ] **Step 2: Run full backend test suite if targeted tests pass**

Run: `python -m pytest -q`

Expected: PASS or report exact pre-existing/new failures.

- [ ] **Step 3: Inspect diff**

Run: `git diff --stat` and `git diff --check`

Expected: no whitespace errors; changes are scoped to RAG HTTP node integration and docs.

- [ ] **Step 4: Commit**

```bash
git add app/core/config.py app/services/rag_knowledge_client.py app/services/codeagent_retrieval.py app/api/routes/code_agent.py tests/test_rag_knowledge_client.py tests/test_codeagent_external_rag.py .env.example .env.production.example docs/codeagent-rag-retrieval.md docs/superpowers/plans/2026-06-24-rag-http-node.md
git commit -m "feat: add external rag retrieval node"
```

Expected: commit succeeds on branch `codex/rag-http-node-milvus`.

## Deferred RAG Repository Task

`D:\AgentAIProgect\RAG` currently has uncommitted Redis answer memory changes. Do not implement Milvus provider in that repository until those changes are either committed by the user or explicitly approved for editing. The follow-up plan should cover:

- `rag_app/indexing/milvus_vector_store.py`
- `rag_app/indexing/vector_store.py` factory update
- `rag_app/core/config.py` Milvus settings
- `pyproject.toml` optional `milvus` dependency
- RAG compose overlay with Milvus service
- RAG tests for provider factory, fake Milvus client, and `/ready` provider status
