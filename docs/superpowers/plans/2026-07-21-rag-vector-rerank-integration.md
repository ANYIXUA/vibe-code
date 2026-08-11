# RAG Vector and Rerank Integration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Route knowledge retrieval through the external RAG service's PostgreSQL/pgvector hybrid search and local cross-encoder reranker while preserving local code retrieval and deterministic user-visible degradation disclosure.

**Architecture:** `deepresearch_retrieval` remains the only MCP entrypoint. Knowledge scopes call `RAGKnowledgeClient`, code scopes use the local repository index, and a structured retrieval batch carries hits, RAG status, a sanitized trace, and fallback metadata through DeepResearch to Runtime and Verifier. The RAG repository owns embedding, pgvector, rerank, model packaging, and model cache lifecycle.

**Tech Stack:** Python 3.11, FastAPI, LangGraph, PostgreSQL/pgvector, Redis, sentence-transformers CrossEncoder, Docker Compose, pytest/unittest.

## Global Constraints

- `vibe-code` must not read or write the RAG vector store directly.
- All Agent tool execution must continue through `ToolPolicyGateway -> MCP Client -> MCP Server`.
- RAG knowledge scopes are exactly `docs`, `standards`, and `schema`.
- Local scopes are exactly `code`, `code_symbols`, `call_graph`, and `api_docs`.
- RAG failures are fail-open to local keyword retrieval, but the user response must disclose the degradation.
- RAG trace output is allowlisted and must never expose API keys, Authorization headers, prompts, or raw response bodies.
- The first failed RAG call in one DeepResearch run prevents additional RAG attempts in later rounds of that run.
- Mixed-scope results reserve `ceil(top_k / 2)` slots for RAG and `floor(top_k / 2)` slots for local results, with unused slots filled from the other group.
- Every production behavior change follows RED -> GREEN -> full regression verification.
- Versioned changes in `D:\AgentAIProgect\RAG` and `D:\AgentAIProgect\vibe-code` are committed separately in their owning repositories.

---

### Task 1: Package and enable the RAG cross-encoder service

**Files:**
- Modify: `D:\AgentAIProgect\RAG\Dockerfile`
- Modify: `D:\AgentAIProgect\RAG\docker-compose.yml`
- Modify: `D:\AgentAIProgect\RAG\config\retrieval.json`
- Modify: `D:\AgentAIProgect\RAG\.env.example`
- Modify locally, do not stage: `D:\AgentAIProgect\RAG\.env`
- Modify: `D:\AgentAIProgect\RAG\rag_app\core\models.py`
- Modify: `D:\AgentAIProgect\RAG\rag_app\retrieval\online.py`
- Modify: `D:\AgentAIProgect\RAG\tests\test_rerank.py`
- Modify: `D:\AgentAIProgect\RAG\tests\test_online_processing.py`
- Create: `D:\AgentAIProgect\RAG\tests\test_deployment_config.py`

**Interfaces:**
- Consumes: `create_reranker(settings: Settings) -> Reranker` and the existing `CrossEncoderReranker` implementation.
- Produces: a RAG image with `sentence-transformers` and `torch`, `RAG_RERANK_PROVIDER=cross-encoder`, and a persistent Hugging Face cache mounted at `/root/.cache/huggingface`.

- [ ] **Step 1: Write the failing reranker factory test**

Add this test to `tests/test_rerank.py` and add imports for `sys`, `types`, and `unittest.mock.patch`:

```python
    def test_create_reranker_builds_cross_encoder_provider(self) -> None:
        module = types.ModuleType("sentence_transformers")

        class FakeCrossEncoder:
            def __init__(self, model_name: str) -> None:
                self.model_name = model_name

            def predict(self, pairs):
                return [0.5 for _ in pairs]

        module.CrossEncoder = FakeCrossEncoder
        settings = production_settings(
            Path(".").resolve(),
            data_dir=Path(".").resolve(),
            storage_dir=Path(".").resolve(),
            chunk_size=100,
            chunk_overlap=10,
            rerank_provider="cross-encoder",
            rerank_model="test-cross-encoder",
        )

        with patch.dict(sys.modules, {"sentence_transformers": module}):
            reranker = create_reranker(settings)

        self.assertTrue(reranker.enabled)
        self.assertEqual(reranker.provider_name, "cross-encoder")
        self.assertEqual(reranker.model_name, "test-cross-encoder")
```

Add this assertion to `test_online_processing_builds_augmented_context`:

```python
            self.assertEqual(result.trace.vector_store_provider, "postgresql")
```

- [ ] **Step 2: Write failing deployment-contract tests**

Create `tests/test_deployment_config.py`:

```python
import json
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]


class DeploymentConfigTest(unittest.TestCase):
    def test_production_image_installs_rerank_extra(self) -> None:
        dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn('-e ".[commercial,rerank]"', dockerfile)

    def test_compose_persists_huggingface_model_cache(self) -> None:
        compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("rag-model-cache:/root/.cache/huggingface", compose)
        self.assertIn("rag-model-cache:", compose)

    def test_checked_in_retrieval_config_enables_cross_encoder(self) -> None:
        config = json.loads(
            (REPO_ROOT / "config" / "retrieval.json").read_text(encoding="utf-8")
        )
        self.assertEqual(config["retrieval_mode"], "hybrid")
        self.assertEqual(config["rerank_provider"], "cross-encoder")
        self.assertEqual(config["rerank_trigger"], "always")
        self.assertEqual(config["rerank_candidate_k"], 20)

    def test_example_environment_enables_cross_encoder(self) -> None:
        example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
        self.assertIn("RAG_RERANK_PROVIDER=cross-encoder", example)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 3: Run the focused tests and verify RED**

Run:

```powershell
Set-Location D:\AgentAIProgect\RAG
python -m unittest tests.test_rerank tests.test_deployment_config -v
```

Expected: the existing reranker behavior tests pass; deployment tests fail because the image installs only `commercial`, Compose lacks the model cache, and checked-in configuration still uses `none`.

- [ ] **Step 4: Implement the packaging and configuration changes**

Change the Docker install line to:

```dockerfile
RUN python -m pip install --retries 10 --timeout 120 -e ".[commercial,rerank]"
```

Add this mount to both `rag-api` and `rag-refresh`:

```yaml
      - rag-model-cache:/root/.cache/huggingface
```

Add the named volume:

```yaml
volumes:
  pg_data:
  redis_data:
  rag-model-cache:
```

Set `rerank_provider` to `cross-encoder` in `config/retrieval.json`, and set this value in `.env.example` and the local untracked `.env`:

```dotenv
RAG_RERANK_PROVIDER=cross-encoder
```

Add the following defaulted field after `augmented_context` in `OnlineProcessingTrace`:

```python
    vector_store_provider: str = "unknown"
```

Pass the configured provider in the answer-override, normal-query, and exact-error-code `OnlineProcessingTrace` construction sites in `rag_app/retrieval/online.py`:

```python
                    vector_store_provider=self.settings.vector_store_provider,
```

- [ ] **Step 5: Run focused and repository tests**

Run:

```powershell
python -m unittest tests.test_rerank tests.test_deployment_config tests.test_online_processing -v
python -m unittest discover -s tests -v
```

Expected: all RAG unit tests pass without downloading the real model during unit tests.

- [ ] **Step 6: Commit the RAG packaging task**

```powershell
git add Dockerfile docker-compose.yml config/retrieval.json .env.example rag_app/core/models.py rag_app/retrieval/online.py tests/test_rerank.py tests/test_online_processing.py tests/test_deployment_config.py
git commit -m "feat: enable cross-encoder reranking"
```

Do not stage `.env`.

---

### Task 2: Add a sanitized RAG trace and status contract to vibe-code

**Files:**
- Modify: `D:\AgentAIProgect\vibe-code\app\services\rag_knowledge_client.py`
- Modify: `D:\AgentAIProgect\vibe-code\tests\test_rag_knowledge_client.py`

**Interfaces:**
- Consumes: the RAG `/query` response with `sources` and `trace`.
- Produces: `RAGQueryResult(status, hits, degradation_reason, trace)` where trace is an allowlisted `dict[str, object]` and source hits preserve `retrieval_score` and `rerank_score`.

- [ ] **Step 1: Write failing trace-mapping tests**

Extend `FakeTransport` trace and source data:

```python
                    "score": 0.91,
                    "retrieval_score": 0.72,
                    "rerank_score": 0.91,
```

```python
            "trace": {
                "request_id": "req-1",
                "retrieval_mode": "hybrid",
                "vector_store_provider": "postgresql",
                "query_embedding_dimensions": 1024,
                "rerank_provider": "cross-encoder",
                "rerank_model": "test-reranker",
                "rerank_applied": True,
                "rerank_skip_reason": None,
                "embedding_latency_ms": 1.2,
                "vector_search_latency_ms": 2.3,
                "rerank_latency_ms": 3.4,
                "degradation_reason": None,
                "augmented_context": "must not leave the RAG client",
            },
```

Add assertions:

```python
    assert result.trace == {
        "request_id": "req-1",
        "retrieval_mode": "hybrid",
        "vector_store_provider": "postgresql",
        "query_embedding_dimensions": 1024,
        "rerank_provider": "cross-encoder",
        "rerank_model": "test-reranker",
        "rerank_applied": True,
        "rerank_skip_reason": None,
        "embedding_latency_ms": 1.2,
        "vector_search_latency_ms": 2.3,
        "rerank_latency_ms": 3.4,
        "degradation_reason": None,
    }
    assert result.hits[0]["retrieval_score"] == 0.72
    assert result.hits[0]["rerank_score"] == 0.91
    assert "augmented_context" not in result.trace
```

Add two classification tests:

```python
def test_client_marks_embedding_or_rerank_failure_as_degraded():
    transport = FakeTransport()
    original = transport.post_json

    def degraded(url, payload, timeout_seconds):
        raw = original(url, payload, timeout_seconds)
        raw["trace"]["rerank_applied"] = False
        raw["trace"]["rerank_skip_reason"] = "rerank_failed"
        raw["trace"]["degradation_reason"] = "rerank_failed: model unavailable"
        return raw

    transport.post_json = degraded
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=transport,
    )

    result = client.query("SSE")

    assert result.status == "degraded"
    assert result.degradation_reason == "rerank_failed: model unavailable"


def test_client_does_not_treat_not_enough_candidates_as_degraded():
    transport = FakeTransport()
    original = transport.post_json

    def skipped(url, payload, timeout_seconds):
        raw = original(url, payload, timeout_seconds)
        raw["trace"]["rerank_applied"] = False
        raw["trace"]["rerank_skip_reason"] = "not_enough_candidates"
        return raw

    transport.post_json = skipped
    client = RAGKnowledgeClient(
        RAGNodeSettings(enabled=True, base_url="http://rag-api:8000"),
        transport=transport,
    )

    result = client.query("SSE")

    assert result.status == "ok"
```

- [ ] **Step 2: Run the client tests and verify RED**

Run:

```powershell
Set-Location D:\AgentAIProgect\vibe-code
python -m pytest tests/test_rag_knowledge_client.py -q
```

Expected: failures for missing `trace`, missing score fields, and missing degraded classification.

- [ ] **Step 3: Implement the allowlisted trace contract**

Change the result dataclass and add an allowlist:

```python
from dataclasses import dataclass, field

RAG_TRACE_FIELDS = (
    "request_id",
    "retrieval_mode",
    "vector_store_provider",
    "query_embedding_dimensions",
    "rerank_provider",
    "rerank_model",
    "rerank_applied",
    "rerank_skip_reason",
    "embedding_latency_ms",
    "vector_search_latency_ms",
    "rerank_latency_ms",
    "degradation_reason",
)


@dataclass(frozen=True)
class RAGQueryResult:
    status: str
    hits: list[dict[str, object]]
    degradation_reason: str | None = None
    trace: dict[str, object] = field(default_factory=dict)
    raw: dict[str, Any] | None = None
```

Add these helpers:

```python
def _extract_trace(raw: dict[str, Any]) -> dict[str, object]:
    raw_trace = raw.get("trace") or {}
    if not isinstance(raw_trace, dict):
        raise RAGKnowledgeError("RAG response trace must be an object.")
    return {field: raw_trace.get(field) for field in RAG_TRACE_FIELDS}


def _trace_status(trace: dict[str, object]) -> tuple[str, str | None]:
    reason = str(trace.get("degradation_reason") or "").strip() or None
    retrieval_mode = str(trace.get("retrieval_mode") or "").casefold()
    rerank_provider = str(trace.get("rerank_provider") or "").casefold()
    rerank_skip_reason = str(trace.get("rerank_skip_reason") or "").casefold()
    degraded = (
        retrieval_mode == "bm25"
        or rerank_provider in {"none", "off", "disabled"}
        or rerank_skip_reason == "rerank_failed"
        or bool(reason and ("embedding_failed" in reason or "rerank_failed" in reason))
    )
    return ("degraded", reason or "vector_or_rerank_degraded") if degraded else ("ok", None)
```

In `query()`, extract trace before mapping sources, classify it, and include it in `RAGQueryResult`. A non-object trace must return `status="bad_response"`.

In `_source_to_hit()`, add:

```python
        "retrieval_score": float(source.get("retrieval_score") or source.get("score") or 0.0),
        "rerank_score": (
            float(source["rerank_score"])
            if source.get("rerank_score") is not None
            else None
        ),
```

- [ ] **Step 4: Run focused and related tests**

Run:

```powershell
python -m pytest tests/test_rag_knowledge_client.py tests/test_codeagent_external_rag.py -q
```

Expected: all tests pass.

- [ ] **Step 5: Commit the client contract**

```powershell
git add app/services/rag_knowledge_client.py tests/test_rag_knowledge_client.py
git commit -m "feat: expose sanitized RAG retrieval trace"
```

---

### Task 3: Route scopes and merge external and local retrieval deterministically

**Files:**
- Modify: `D:\AgentAIProgect\vibe-code\app\services\codeagent_retrieval.py`
- Modify: `D:\AgentAIProgect\vibe-code\tests\test_codeagent_external_rag.py`
- Modify: `D:\AgentAIProgect\vibe-code\app\api\routes\code_agent.py`

**Interfaces:**
- Produces: `RetrievalBatch` and `retrieve_context_batch_for_scopes(query, retrieval_scopes, top_k=5, allow_external_rag=True) -> RetrievalBatch`.
- Preserves: `retrieve_context_for_scopes(query: str, retrieval_scopes: list[str], top_k: int = 5) -> list[dict[str, object]]` as a compatibility wrapper.

- [ ] **Step 1: Write failing scope-routing and quota tests**

Add these tests to `tests/test_codeagent_external_rag.py`:

```python
def test_code_only_scope_never_calls_external_rag(monkeypatch):
    from app.services.rag_knowledge_client import RAGQueryResult

    fake_client = FakeRAGClient(RAGQueryResult(status="ok", hits=[]))
    monkeypatch.setattr(codeagent_retrieval, "get_rag_knowledge_client", lambda: fake_client)

    batch = codeagent_retrieval.retrieve_context_batch_for_scopes(
        "AgentRuntime class",
        ["code", "code_symbols"],
        top_k=3,
    )

    assert fake_client.calls == []
    assert batch.rag_status == "not_applicable"
    assert batch.hits


def test_disabled_rag_falls_back_for_knowledge_scope(monkeypatch):
    from app.services.rag_knowledge_client import RAGQueryResult

    fake_client = FakeRAGClient(
        RAGQueryResult(status="disabled", hits=[], degradation_reason="rag_node_disabled")
    )
    monkeypatch.setattr(codeagent_retrieval, "get_rag_knowledge_client", lambda: fake_client)

    batch = codeagent_retrieval.retrieve_context_batch_for_scopes(
        "SSE progress events",
        ["docs"],
        top_k=3,
    )

    assert fake_client.calls == [("SSE progress events", 3)]
    assert batch.rag_status == "disabled"
    assert batch.fallback_strategy == "local_keyword"
    assert batch.hits


def test_mixed_scopes_reserve_slots_for_both_domains(monkeypatch):
    from app.services.rag_knowledge_client import RAGQueryResult

    rag_hits = [
        {
            "source_type": "external_rag",
            "path": f"kb/{index}.md",
            "title": f"RAG {index}",
            "content": "knowledge",
            "score": 1.0 - index / 10,
            "line_start": 1,
            "line_end": 1,
            "symbol": None,
            "citation": f"rag:default:{index}",
            "retrieval_strategy": "external_rag+postgresql",
            "match_reason": "external RAG source",
        }
        for index in range(4)
    ]
    fake_client = FakeRAGClient(RAGQueryResult(status="ok", hits=rag_hits))
    monkeypatch.setattr(codeagent_retrieval, "get_rag_knowledge_client", lambda: fake_client)

    batch = codeagent_retrieval.retrieve_context_batch_for_scopes(
        "AgentRuntime retrieval documentation",
        ["docs", "code"],
        top_k=4,
    )

    assert len(batch.hits) == 4
    assert len([hit for hit in batch.hits if hit["source_type"] == "external_rag"]) == 2
    assert len([hit for hit in batch.hits if hit["source_type"] != "external_rag"]) == 2
```

- [ ] **Step 2: Run the routing tests and verify RED**

Run:

```powershell
python -m pytest tests/test_codeagent_external_rag.py -q
```

Expected: failures because `RetrievalBatch` and `retrieve_context_batch_for_scopes` do not exist and current external results can crowd out local code hits.

- [ ] **Step 3: Implement `RetrievalBatch` and exact scope groups**

Add:

```python
from dataclasses import asdict, dataclass, field

RAG_KNOWLEDGE_SCOPES = {"docs", "standards", "schema"}
LOCAL_RETRIEVAL_SCOPES = {"code", "code_symbols", "call_graph", "api_docs"}
RAG_FAIL_OPEN_STATUSES = {"unavailable", "disabled", "bad_response"}


@dataclass(frozen=True)
class RetrievalBatch:
    hits: list[dict[str, object]]
    rag_status: str = "not_applicable"
    rag_degradation_reason: str | None = None
    rag_trace: dict[str, object] = field(default_factory=dict)
    fallback_strategy: str | None = None
```

Implement these interfaces:

```python
def retrieve_context_batch_for_scopes(
    query: str,
    retrieval_scopes: list[str],
    top_k: int = 5,
    *,
    allow_external_rag: bool = True,
) -> RetrievalBatch:
    normalized_top_k = max(1, int(top_k))
    scopes = set(retrieval_scopes)
    if _has_code_hint(query):
        scopes |= {"code", "code_symbols"}
    knowledge_active = bool(scopes & RAG_KNOWLEDGE_SCOPES)
    local_active = bool(scopes & LOCAL_RETRIEVAL_SCOPES)

    rag_status = "not_applicable"
    rag_reason: str | None = None
    rag_trace: dict[str, object] = {}
    rag_hits: list[dict[str, object]] = []
    if knowledge_active and allow_external_rag:
        rag_result = get_rag_knowledge_client().query(query, top_k=normalized_top_k)
        rag_status = rag_result.status
        rag_reason = rag_result.degradation_reason
        rag_trace = dict(rag_result.trace)
        rag_hits = list(rag_result.hits)

    local_hits: list[dict[str, object]] = []
    if scopes & {"code", "code_symbols", "call_graph"}:
        local_hits.extend(search_code(query, normalized_top_k))
    if "api_docs" in scopes:
        local_hits.extend(search_api_docs(query, normalized_top_k))
    fallback = knowledge_active and (
        not allow_external_rag or rag_status in RAG_FAIL_OPEN_STATUSES
    )
    if fallback:
        local_hits.extend(search_docs(query, normalized_top_k))
    if not knowledge_active and not local_active:
        local_hits.extend(search_code(query, normalized_top_k))
        local_hits.extend(search_docs(query, normalized_top_k))

    sorted_local_hits = sorted(
        _dedupe_hits(local_hits),
        key=lambda item: float(item.get("score", 0.0)),
        reverse=True,
    )
    hits = _merge_domain_hits(rag_hits, sorted_local_hits, normalized_top_k)
    return RetrievalBatch(
        hits=hits,
        rag_status=rag_status,
        rag_degradation_reason=rag_reason,
        rag_trace=rag_trace,
        fallback_strategy="local_keyword" if fallback else None,
    )


def retrieve_context_for_scopes(
    query: str,
    retrieval_scopes: list[str],
    top_k: int = 5,
) -> list[dict[str, object]]:
    return retrieve_context_batch_for_scopes(query, retrieval_scopes, top_k).hits
```

Add the exact quota helper:

```python
def _merge_domain_hits(
    rag_hits: list[dict[str, object]],
    local_hits: list[dict[str, object]],
    top_k: int,
) -> list[dict[str, object]]:
    rag = _dedupe_hits(rag_hits)
    local = _dedupe_hits(local_hits)
    if not rag:
        return local[:top_k]
    if not local:
        return rag[:top_k]
    rag_slots = (top_k + 1) // 2
    local_slots = top_k // 2
    selected = [*rag[:rag_slots], *local[:local_slots]]
    selected_keys = {
        str(item.get("citation") or f"{item.get('path')}:{item.get('line_start')}")
        for item in selected
    }
    for item in [*rag[rag_slots:], *local[local_slots:]]:
        key = str(item.get("citation") or f"{item.get('path')}:{item.get('line_start')}")
        if key in selected_keys:
            continue
        selected.append(item)
        selected_keys.add(key)
        if len(selected) >= top_k:
            break
    return selected[:top_k]
```

The implementation must:

```python
knowledge_active = bool(scopes & RAG_KNOWLEDGE_SCOPES)
local_active = bool(scopes & LOCAL_RETRIEVAL_SCOPES)
```

- Call `get_rag_knowledge_client().query()` only when `knowledge_active and allow_external_rag`.
- Search local documents only when RAG is fail-open or no RAG knowledge scope exists.
- Search local code/API docs when local scopes are active.
- Use `(top_k + 1) // 2` RAG slots and `top_k // 2` local slots when both groups have hits, then fill unused slots in source order.
- Preserve `rag_status`, `degradation_reason`, sanitized trace, and `fallback_strategy="local_keyword"` for fail-open states.

Change local `RetrievalHit.retrieval_strategy` values from the inaccurate `bm25+local_vector+rerank` label to `local_keyword`.

Change `RETRIEVAL_STRATEGY` in `app/api/routes/code_agent.py` to:

```python
RETRIEVAL_STRATEGY = "local_keyword"
```

Change the existing strategy assertion in `tests/test_codeagent_external_rag.py` to:

```python
    assert code_agent._retrieval_strategy() == "local_keyword+external_rag"
```

Change `/retrieval/context` to call `retrieve_context_batch_for_scopes()` and return these additional fields without removing existing fields:

```python
    batch = retrieve_context_batch_for_scopes(
        payload.query,
        intent.retrieval_scopes,
        payload.top_k,
    )
    return {
        "requested_by": current_user["username"],
        "query": payload.query,
        "retrieval_strategy": _retrieval_strategy(),
        "intent": intent_to_dict(intent),
        "hits": batch.hits,
        "rag_status": batch.rag_status,
        "rag_degradation_reason": batch.rag_degradation_reason,
        "rag_trace": batch.rag_trace,
        "fallback_strategy": batch.fallback_strategy,
    }
```

Add a direct route test to `tests/test_codeagent_external_rag.py`:

```python
def test_retrieval_context_api_returns_rag_trace(monkeypatch):
    from app.api.routes import code_agent

    batch = codeagent_retrieval.RetrievalBatch(
        hits=[],
        rag_status="ok",
        rag_trace={"retrieval_mode": "hybrid", "rerank_applied": True},
    )
    monkeypatch.setattr(
        code_agent,
        "retrieve_context_batch_for_scopes",
        lambda query, scopes, top_k: batch,
    )

    result = code_agent.retrieve_codeagent_context(
        code_agent.RetrievalSearchRequest(query="SSE documentation", top_k=3),
        current_user={"username": "alice"},
    )

    assert result["rag_status"] == "ok"
    assert result["rag_trace"]["rerank_applied"] is True
```

- [ ] **Step 4: Run focused and compatibility tests**

Run:

```powershell
python -m pytest tests/test_codeagent_external_rag.py tests/test_codeagent_rag_eval.py tests/test_codeagent_mcp_tools.py -q
```

Expected: all focused tests pass, including the exact `local_keyword+external_rag` strategy assertion.

- [ ] **Step 5: Commit scope routing**

```powershell
git add app/services/codeagent_retrieval.py app/api/routes/code_agent.py tests/test_codeagent_external_rag.py
git commit -m "feat: route knowledge scopes through RAG"
```

---

### Task 4: Propagate RAG state through DeepResearch and MCP

**Files:**
- Modify: `D:\AgentAIProgect\vibe-code\app\services\deepresearch_retrieval.py`
- Modify: `D:\AgentAIProgect\vibe-code\app\services\codeagent_mcp_tools.py`
- Modify: `D:\AgentAIProgect\vibe-code\tests\test_codeagent_external_rag.py`
- Modify: `D:\AgentAIProgect\vibe-code\tests\test_codeagent_mcp_tools.py`

**Interfaces:**
- Consumes: `retrieve_context_batch_for_scopes(query: str, retrieval_scopes: list[str], top_k: int = 5, allow_external_rag: bool = True) -> RetrievalBatch`.
- Produces: DeepResearch and MCP result fields `rag_status`, `rag_degradation_reason`, `rag_trace`, `rag_attempted`, `fallback_strategy`, plus a public `summary`.

- [ ] **Step 1: Write failing one-attempt and propagation tests**

Add a DeepResearch test that supplies an unavailable batch on the first call and records `allow_external_rag` on later calls:

```python
def test_deepresearch_propagates_rag_outage_and_does_not_retry(monkeypatch):
    from app.services import deepresearch_retrieval
    from app.services.codeagent_retrieval import RetrievalBatch

    calls = []

    def fake_batch(query, retrieval_scopes, top_k=5, *, allow_external_rag=True):
        calls.append(allow_external_rag)
        return RetrievalBatch(
            hits=[],
            rag_status="unavailable" if allow_external_rag else "not_applicable",
            rag_degradation_reason="timeout" if allow_external_rag else None,
            fallback_strategy="local_keyword" if allow_external_rag else None,
        )

    monkeypatch.setattr(
        deepresearch_retrieval,
        "retrieve_context_batch_for_scopes",
        fake_batch,
    )

    result = deepresearch_retrieval.run_deepresearch_retrieval(
        user_query="missing knowledge evidence",
        retrieval_scopes=["docs"],
    )

    assert calls[0] is True
    assert all(value is False for value in calls[1:])
    assert result["rag_status"] == "unavailable"
    assert result["rag_degradation_reason"] == "timeout"
    assert result["fallback_strategy"] == "local_keyword"
```

Add an MCP result assertion:

```python
def test_deepresearch_mcp_result_exposes_rag_degradation(monkeypatch) -> None:
    monkeypatch.setattr(
        codeagent_mcp_tools,
        "run_deepresearch_retrieval",
        lambda **kwargs: {
            "retrieved_context": [],
            "research_evidence": [],
            "retrieval_quality": {"status": "insufficient"},
            "rag_status": "unavailable",
            "rag_degradation_reason": "timeout",
            "rag_trace": {},
            "rag_attempted": True,
            "fallback_strategy": "local_keyword",
            "workflow_status": "context_retrieved",
        },
    )

    result = execute_mcp_tool(
        "deepresearch_retrieval",
        {"user_query": "knowledge", "retrieval_scopes": ["docs"]},
    )

    assert result.status == "success"
    assert result.result["rag_status"] == "unavailable"
    assert "RAG unavailable" in result.result["summary"]
```

- [ ] **Step 2: Run tests and verify RED**

Run:

```powershell
python -m pytest tests/test_codeagent_external_rag.py tests/test_codeagent_mcp_tools.py -q
```

Expected: failures because DeepResearch uses the list-only API and does not return RAG state or summary.

- [ ] **Step 3: Add DeepResearch state and aggregation helpers**

Extend `DeepResearchState` with:

```python
    rag_status: str
    rag_degradation_reason: str | None
    rag_trace: dict[str, object]
    rag_attempted: bool
    fallback_strategy: str | None
```

Add severity and merging helpers:

```python
RAG_STATUS_SEVERITY = {
    "not_applicable": 0,
    "ok": 1,
    "degraded": 2,
    "disabled": 3,
    "bad_response": 3,
    "unavailable": 3,
}


def _merge_rag_state(state: DeepResearchState, batch: RetrievalBatch) -> dict[str, object]:
    current = str(state.get("rag_status") or "not_applicable")
    selected = (
        batch.rag_status
        if RAG_STATUS_SEVERITY.get(batch.rag_status, 0) >= RAG_STATUS_SEVERITY.get(current, 0)
        else current
    )
    return {
        "rag_status": selected,
        "rag_degradation_reason": (
            batch.rag_degradation_reason
            if selected == batch.rag_status and batch.rag_degradation_reason
            else state.get("rag_degradation_reason")
        ),
        "rag_trace": dict(batch.rag_trace or state.get("rag_trace") or {}),
        "rag_attempted": bool(state.get("rag_attempted")) or batch.rag_status != "not_applicable",
        "fallback_strategy": batch.fallback_strategy or state.get("fallback_strategy"),
    }
```

Each search node calls `retrieve_context_batch_for_scopes`. Later nodes pass:

```python
allow_external_rag=str(state.get("rag_status") or "") not in {
    "unavailable",
    "disabled",
    "bad_response",
}
```

Return the five RAG fields from `run_deepresearch_retrieval()`. Add a summary in `_deepresearch_retrieval()`:

```python
result = run_deepresearch_retrieval(
    user_query=query,
    intent=_optional_string(payload, "intent"),
    normalized_query=_optional_string(payload, "normalized_query"),
    retrieval_scopes=_string_list(payload, "retrieval_scopes"),
    task_plan=_string_list(payload, "task_plan"),
)
status = str(result.get("rag_status") or "not_applicable")
if status in {"unavailable", "disabled", "bad_response"}:
    result["summary"] = "RAG unavailable; local keyword fallback used."
elif status == "degraded":
    result["summary"] = "RAG vector or rerank stage degraded."
else:
    result["summary"] = "DeepResearch retrieval completed."
return result
```

- [ ] **Step 4: Run DeepResearch, MCP, and graph tests**

Run:

```powershell
python -m pytest tests/test_codeagent_external_rag.py tests/test_codeagent_mcp_tools.py tests/test_codeagent_runtime_cutover.py -q
```

Expected: all focused tests pass.

- [ ] **Step 5: Commit state propagation**

```powershell
git add app/services/deepresearch_retrieval.py app/services/codeagent_mcp_tools.py tests/test_codeagent_external_rag.py tests/test_codeagent_mcp_tools.py
git commit -m "feat: propagate RAG degradation state"
```

---

### Task 5: Enforce deterministic degradation disclosure in Runtime and Verifier

**Files:**
- Modify: `D:\AgentAIProgect\vibe-code\app\services\codeagent_context.py`
- Modify: `D:\AgentAIProgect\vibe-code\app\services\codeagent_verifier.py`
- Modify: `D:\AgentAIProgect\vibe-code\app\services\codeagent_agent_runtime.py`
- Modify: `D:\AgentAIProgect\vibe-code\tests\test_codeagent_context.py`
- Modify: `D:\AgentAIProgect\vibe-code\tests\test_codeagent_verifier.py`
- Modify: `D:\AgentAIProgect\vibe-code\tests\test_codeagent_dynamic_loop.py`

**Interfaces:**
- Produces: `AgentContext.retrieval_degradations`, deterministic disclosure constants, and idempotent Runtime answer decoration.
- Verifier reason code: `RAG_DEGRADATION_NOT_DISCLOSED`.

- [ ] **Step 1: Write failing context extraction and verifier tests**

Add a context test using this Observation result:

```python
{
    "tool_call_id": "call-rag",
    "tool_name": "deepresearch_retrieval",
    "status": "succeeded",
    "result": {
        "summary": "RAG unavailable; local keyword fallback used.",
        "rag_status": "unavailable",
        "rag_degradation_reason": "timeout",
        "fallback_strategy": "local_keyword",
    },
}
```

Assert:

```python
assert context.retrieval_degradations == (
    {
        "status": "unavailable",
        "reason": "timeout",
        "fallback_strategy": "local_keyword",
    },
)
```

Add verifier tests:

```python
def test_verifier_requires_rag_unavailable_disclosure() -> None:
    context = assemble_context(
        {
            "user_query": "knowledge",
            "dynamic_observations": [
                {
                    "tool_call_id": "call-rag",
                    "tool_name": "deepresearch_retrieval",
                    "status": "succeeded",
                    "result": {
                        "rag_status": "unavailable",
                        "rag_degradation_reason": "timeout",
                        "fallback_strategy": "local_keyword",
                    },
                }
            ],
        },
        budget=500,
    )

    result = verify_completion(context, "这里是本地检索结果。")

    assert result.accepted is False
    assert "RAG_DEGRADATION_NOT_DISCLOSED" in result.reason_codes


def test_verifier_accepts_explicit_rag_unavailable_disclosure() -> None:
    context = assemble_context(
        {
            "user_query": "knowledge",
            "dynamic_observations": [
                {
                    "tool_call_id": "call-rag",
                    "tool_name": "deepresearch_retrieval",
                    "status": "succeeded",
                    "result": {
                        "rag_status": "unavailable",
                        "rag_degradation_reason": "timeout",
                        "fallback_strategy": "local_keyword",
                    },
                }
            ],
        },
        budget=500,
    )

    result = verify_completion(
        context,
        "[检索降级] RAG 服务当前不可用，本次回答已降级为本地关键词检索，结果可能不完整。",
    )

    assert result.accepted is True
```

- [ ] **Step 2: Write a failing Runtime prefix test**

In `tests/test_codeagent_dynamic_loop.py`, add:

```python
class RagUnavailableGateway(RecordingGateway):
    def execute(self, request):
        self.calls.append(request)
        return ToolObservation(
            tool_call_id=request.tool_call_id,
            tool_name=request.tool_name,
            status="succeeded",
            permission_action="allow",
            requires_human_confirm=False,
            result={
                "summary": "RAG unavailable; local keyword fallback used.",
                "rag_status": "unavailable",
                "rag_degradation_reason": "timeout",
                "fallback_strategy": "local_keyword",
            },
            error_code=None,
            reason="test policy",
        )


def test_dynamic_loop_discloses_rag_outage_in_events_and_final_report() -> None:
    events = list(
        AgentRuntime(
            model=FakeModel(
                [
                    tool_call(
                        "call-rag",
                        "deepresearch_retrieval",
                        {"user_query": "knowledge", "retrieval_scopes": ["docs"]},
                    ),
                    finish(
                        answer="这里是本地检索结果。",
                        evidence_refs=("tool:call-rag",),
                    ),
                ]
            ),
            gateway=RagUnavailableGateway(),
        ).run(REQUEST)
    )

    tool_event = next(event for event in events if event.event == "tool_call_completed")
    final_report = str(events[-1].payload["result"]["final_report"])
    assert tool_event.payload["observation"]["result"]["rag_status"] == "unavailable"
    assert final_report.startswith(
        "[检索降级] RAG 服务当前不可用，本次回答已降级为本地关键词检索，结果可能不完整。"
    )
    assert final_report.count("[检索降级]") == 1
```

- [ ] **Step 3: Run tests and verify RED**

Run:

```powershell
python -m pytest tests/test_codeagent_context.py tests/test_codeagent_verifier.py tests/test_codeagent_dynamic_loop.py -q
```

Expected: failures for missing context field, verifier rule, and Runtime prefix.

- [ ] **Step 4: Implement context extraction**

Add to `AgentContext`:

```python
    retrieval_degradations: tuple[dict[str, str], ...]
```

Extract from raw observations:

```python
def _retrieval_degradations(observations: list[dict[str, object]]) -> list[dict[str, str]]:
    degradations: list[dict[str, str]] = []
    for observation in observations:
        result = observation.get("result")
        if not isinstance(result, dict):
            continue
        status = str(result.get("rag_status") or "")
        if status not in {"unavailable", "disabled", "bad_response", "degraded"}:
            continue
        degradations.append(
            {
                "status": status,
                "reason": str(result.get("rag_degradation_reason") or ""),
                "fallback_strategy": str(result.get("fallback_strategy") or ""),
            }
        )
    return degradations
```

Include the field in `_estimate()` and `_fit_budget()` without dropping the final degradation record.

- [ ] **Step 5: Implement deterministic Runtime decoration and verifier rule**

Add constants to `app/services/codeagent_verifier.py`:

```python
RAG_UNAVAILABLE_DISCLOSURE = (
    "[检索降级] RAG 服务当前不可用，本次回答已降级为本地关键词检索，结果可能不完整。"
)
RAG_DEGRADED_DISCLOSURE = (
    "[检索降级] RAG 服务可用，但向量检索或重排未完整执行，本次结果使用了降级召回。"
)
```

Import both constants from `codeagent_verifier` in `codeagent_agent_runtime.py` together with `verify_completion`.

Add an idempotent helper to `AgentRuntime`:

```python
    @staticmethod
    def _apply_rag_disclosure(answer: str, observations: list[dict[str, object]]) -> str:
        statuses = {
            str(observation.get("result", {}).get("rag_status") or "")
            for observation in observations
            if isinstance(observation.get("result"), dict)
        }
        prefix = ""
        if statuses & {"unavailable", "disabled", "bad_response"}:
            prefix = RAG_UNAVAILABLE_DISCLOSURE
        elif "degraded" in statuses:
            prefix = RAG_DEGRADED_DISCLOSURE
        normalized = answer.strip()
        if not prefix or normalized.startswith(prefix):
            return normalized
        return f"{prefix}\n\n{normalized}" if normalized else prefix
```

Apply this helper before `_verify_dynamic_completion()` and use the decorated answer for `answer_generated` and `_dynamic_terminal()`.

In `verify_completion()`, require the exact prefix that matches the most severe degradation status. On failure add:

```python
reasons.append("RAG_DEGRADATION_NOT_DISCLOSED")
missing.append("explicit RAG degradation disclosure")
actions.append("disclose_rag_degradation")
```

- [ ] **Step 6: Run focused and Runtime regression tests**

Run:

```powershell
python -m pytest tests/test_codeagent_context.py tests/test_codeagent_verifier.py tests/test_codeagent_dynamic_loop.py tests/test_codeagent_agent_runtime.py tests/test_codeagent_runtime_api.py -q
```

Expected: all focused tests pass and the prefix appears exactly once.

- [ ] **Step 7: Commit deterministic disclosure**

```powershell
git add app/services/codeagent_context.py app/services/codeagent_verifier.py app/services/codeagent_agent_runtime.py tests/test_codeagent_context.py tests/test_codeagent_verifier.py tests/test_codeagent_dynamic_loop.py
git commit -m "feat: disclose RAG retrieval degradation"
```

---

### Task 6: Wire Compose configuration, document the active path, and perform live acceptance

**Files:**
- Modify: `D:\AgentAIProgect\vibe-code\docker-compose.yml`
- Modify locally, do not stage: `D:\AgentAIProgect\vibe-code\.env`
- Modify: `D:\AgentAIProgect\vibe-code\tests\test_config_safety.py`
- Modify: `D:\AgentAIProgect\vibe-code\docs\codeagent-rag-retrieval.md`
- Modify: `D:\AgentAIProgect\vibe-code\docs\model-gateway-qwen.md`

**Interfaces:**
- Produces: identical RAG configuration for `codeagent-api` and `codeagent-worker` and operator-visible documentation of the real path.
- Live evidence: healthy RAG dependencies, non-empty pgvector collection, real `/query` trace with vector and rerank, real CodeAgent task with `external_rag` evidence, and verified fail-open disclosure.

- [ ] **Step 1: Write failing Compose pass-through tests**

Add to `tests/test_config_safety.py`:

```python
from pathlib import Path


def test_compose_passes_rag_node_settings_to_api_and_worker() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    compose = (repo_root / "docker-compose.yml").read_text(encoding="utf-8")
    required = (
        "RAG_NODE_ENABLED: ${RAG_NODE_ENABLED:-false}",
        "RAG_NODE_BASE_URL: ${RAG_NODE_BASE_URL:-}",
        "RAG_NODE_TIMEOUT_SECONDS: ${RAG_NODE_TIMEOUT_SECONDS:-5}",
        "RAG_NODE_TOP_K: ${RAG_NODE_TOP_K:-5}",
        "RAG_NODE_TENANT_ID: ${RAG_NODE_TENANT_ID:-default}",
        "RAG_NODE_PERMISSION_TAGS: ${RAG_NODE_PERMISSION_TAGS:-public}",
        "RAG_NODE_FAIL_OPEN: ${RAG_NODE_FAIL_OPEN:-true}",
    )
    for setting in required:
        assert compose.count(setting) == 2
```

- [ ] **Step 2: Run the config test and verify RED**

Run:

```powershell
python -m pytest tests/test_config_safety.py -q
```

Expected: the new test fails because Compose does not pass `RAG_NODE_*` into API or Worker.

- [ ] **Step 3: Add the exact environment block to API and Worker**

Add to both service environment mappings:

```yaml
      RAG_NODE_ENABLED: ${RAG_NODE_ENABLED:-false}
      RAG_NODE_BASE_URL: ${RAG_NODE_BASE_URL:-}
      RAG_NODE_TIMEOUT_SECONDS: ${RAG_NODE_TIMEOUT_SECONDS:-5}
      RAG_NODE_TOP_K: ${RAG_NODE_TOP_K:-5}
      RAG_NODE_TENANT_ID: ${RAG_NODE_TENANT_ID:-default}
      RAG_NODE_PERMISSION_TAGS: ${RAG_NODE_PERMISSION_TAGS:-public}
      RAG_NODE_FAIL_OPEN: ${RAG_NODE_FAIL_OPEN:-true}
```

Set the local untracked `vibe-code\.env` values:

```dotenv
RAG_NODE_ENABLED=true
RAG_NODE_BASE_URL=http://host.docker.internal:18080
RAG_NODE_TIMEOUT_SECONDS=8
RAG_NODE_TOP_K=5
RAG_NODE_TENANT_ID=default
RAG_NODE_PERMISSION_TAGS=public
RAG_NODE_FAIL_OPEN=true
```

- [ ] **Step 4: Update retrieval documentation**

Update both documents to state these verified boundaries:

```text
知识 scope：RAG /query -> embedding -> PostgreSQL/pgvector + BM25 -> cross-encoder rerank。
代码 scope：vibe-code 本地代码索引。
RAG 不可用：本地关键词 fail-open，并在用户回复中显示固定 [检索降级] 前缀。
```

Remove statements that embedding/rerank are only reserved interfaces or that local hits use real `local_vector+rerank`.

- [ ] **Step 5: Run the complete static and automated verification**

In `vibe-code`:

```powershell
python -m compileall app tests alembic
python -m pytest -q
python -m app.cli.evaluate_rag --top-k 5 --gate --output build/rag-eval.json
```

In `RAG`:

```powershell
python -m compileall rag_app tests
python -m unittest discover -s tests -v
```

Expected: both repositories report zero test failures; the existing RAG quality gate passes.

- [ ] **Step 6: Commit versioned Compose and documentation changes**

```powershell
Set-Location D:\AgentAIProgect\vibe-code
git add docker-compose.yml tests/test_config_safety.py docs/codeagent-rag-retrieval.md docs/model-gateway-qwen.md
git commit -m "docs: wire external RAG retrieval service"
```

Do not stage `.env`.

- [ ] **Step 7: Rebuild and start RAG dependencies**

```powershell
Set-Location D:\AgentAIProgect\RAG
docker compose up -d --build postgres redis rag-api
```

Poll instead of sleeping until both endpoints respond or the 5-minute startup deadline expires:

```powershell
$deadline = (Get-Date).AddMinutes(5)
do {
    try {
        $health = Invoke-RestMethod http://127.0.0.1:18080/health -TimeoutSec 10
    } catch {
        $health = $null
    }
    if ($health) { break }
} while ((Get-Date) -lt $deadline)
if (-not $health) { throw "RAG health endpoint did not recover within 5 minutes." }
```

Read `/ready`. If it reports an empty vector store, run the refresh exactly once; otherwise propagate the readiness error:

```powershell
$ready = $null
try {
    $ready = Invoke-RestMethod http://127.0.0.1:18080/ready -TimeoutSec 10
} catch {
    $readyError = $_.ErrorDetails.Message | ConvertFrom-Json
    if ($readyError.knowledge.reasons -contains "vector_store_empty") {
        docker compose run --rm rag-refresh
        $ready = Invoke-RestMethod http://127.0.0.1:18080/ready -TimeoutSec 30
    } else {
        throw
    }
}
if ($ready.status -ne "ready") { throw "RAG vector store is not ready." }
```

- [ ] **Step 8: Prove pgvector and rerank with one real RAG query**

Send a query with `top_k=1` so more than one candidate triggers rerank:

```powershell
$payload = @{
    question = "光猫 LOS 红灯如何排查"
    top_k = 1
    tenant_id = "default"
    permission_tags = @("public")
} | ConvertTo-Json
$rag = Invoke-RestMethod `
    -Uri http://127.0.0.1:18080/query `
    -Method Post `
    -ContentType "application/json" `
    -Body $payload `
    -TimeoutSec 180
$rag.trace | ConvertTo-Json -Depth 5
```

Assert manually and in a PowerShell guard:

```powershell
if ($rag.trace.retrieval_mode -ne "hybrid") { throw "hybrid retrieval was not used" }
if ($rag.trace.vector_store_provider -ne "postgresql") { throw "pgvector was not used" }
if ([int]$rag.trace.query_embedding_dimensions -le 0) { throw "embedding was not used" }
if ($rag.trace.rerank_provider -ne "cross-encoder") { throw "cross-encoder was not selected" }
if (-not $rag.trace.rerank_applied) { throw "rerank was not applied" }
if ($null -eq $rag.sources[0].rerank_score) { throw "rerank score is missing" }
```

- [ ] **Step 9: Restart CodeAgent with the RAG configuration**

```powershell
Set-Location D:\AgentAIProgect\vibe-code
docker compose up -d --build api worker
Invoke-RestMethod http://127.0.0.1:18001/api/v1/health
```

Verify both containers received identical safe configuration values:

```powershell
docker inspect codeagent-api codeagent-worker `
  --format "{{.Name}} {{range .Config.Env}}{{println .}}{{end}}" |
  Select-String "RAG_NODE_(ENABLED|BASE_URL|TIMEOUT_SECONDS|TOP_K|TENANT_ID|PERMISSION_TAGS|FAIL_OPEN)"
```

- [ ] **Step 10: Run a real CodeAgent retrieval and fail-open acceptance**

Authenticate and call the real `/retrieval/context` endpoint:

```powershell
# 使用通过 AUTH_BOOTSTRAP 显式创建、并由密钥管理系统提供的测试账号；
# 本计划不提供可运行的管理员凭证或默认密码。
$loginBody = @{ username = "<bootstrap username>"; password = "<bootstrap password>" } | ConvertTo-Json
$login = Invoke-RestMethod `
    -Uri http://127.0.0.1:18001/api/v1/auth/login `
    -Method Post `
    -ContentType "application/json" `
    -Body $loginBody
$headers = @{ Authorization = "Bearer $($login.access_token)" }
$retrievalBody = @{
    query = "光猫 LOS 红灯如何排查"
    top_k = 3
} | ConvertTo-Json
$retrieval = Invoke-RestMethod `
    -Uri http://127.0.0.1:18001/api/v1/code-agent/retrieval/context `
    -Method Post `
    -Headers $headers `
    -ContentType "application/json" `
    -Body $retrievalBody `
    -TimeoutSec 180
```

Verify the response contains:

```json
{
  "rag_status": "ok",
  "rag_trace": {
    "retrieval_mode": "hybrid",
    "vector_store_provider": "postgresql",
    "rerank_provider": "cross-encoder"
  }
}
```

Use guards rather than visual inspection:

```powershell
if ($retrieval.rag_status -ne "ok") { throw "CodeAgent did not receive an OK RAG result" }
if ($retrieval.rag_trace.retrieval_mode -ne "hybrid") { throw "CodeAgent trace is not hybrid" }
if ($retrieval.rag_trace.vector_store_provider -ne "postgresql") { throw "CodeAgent trace did not preserve pgvector provider" }
if ($retrieval.rag_trace.rerank_provider -ne "cross-encoder") { throw "CodeAgent trace did not preserve rerank provider" }
if (-not ($retrieval.hits | Where-Object { $_.source_type -eq "external_rag" })) { throw "No external RAG hit reached CodeAgent" }
```

Submit one asynchronous Agent task and poll it to a terminal state:

```powershell
$taskBody = @{
    query = "请调用 deepresearch_retrieval 查询光猫 LOS 红灯排查知识，并基于检索证据回答。"
    agent = "general"
    context = @{}
} | ConvertTo-Json -Depth 5
$queued = Invoke-RestMethod `
    -Uri http://127.0.0.1:18001/api/v1/code-agent/tasks `
    -Method Post `
    -Headers $headers `
    -ContentType "application/json" `
    -Body $taskBody
$taskId = $queued.task.task_id
$deadline = (Get-Date).AddMinutes(3)
do {
    $taskResponse = Invoke-RestMethod `
        -Uri "http://127.0.0.1:18001/api/v1/code-agent/tasks/$taskId" `
        -Headers $headers
    if ($taskResponse.task.status -in @("completed", "failed", "waiting_confirmation")) { break }
    Start-Sleep -Seconds 1
} while ((Get-Date) -lt $deadline)
if ($taskResponse.task.status -ne "completed") {
    throw "CodeAgent task did not complete: $($taskResponse.task.status)"
}
$events = Invoke-RestMethod `
    -Uri "http://127.0.0.1:18001/api/v1/code-agent/tasks/$taskId/events?after_sequence=0&limit=200" `
    -Headers $headers
$ragObservations = @(
    $events.events |
        Where-Object { $_.event -eq "tool_call_completed" } |
        ForEach-Object { $_.payload.observation } |
        Where-Object { $_.tool_name -eq "deepresearch_retrieval" }
)
if ($ragObservations.Count -lt 1) { throw "The live Agent task did not call deepresearch_retrieval" }
if ($ragObservations[-1].result.rag_status -ne "ok") { throw "The live Agent task did not preserve RAG status" }
if ($taskResponse.task.final_answer -match "\[检索降级\]") { throw "A healthy RAG request was incorrectly marked degraded" }
```

Then run the automated degradation tests again rather than stopping a shared service:

```powershell
python -m pytest tests/test_codeagent_external_rag.py tests/test_codeagent_dynamic_loop.py tests/test_codeagent_verifier.py -q
```

Expected: the unavailable-path test proves local fallback and the final report begins with the exact `[检索降级]` prefix. A final normal live request must not contain `[检索降级]`.

- [ ] **Step 11: Final repository and runtime evidence check**

Run:

```powershell
Set-Location D:\AgentAIProgect\RAG
git status --short --branch
docker compose ps

Set-Location D:\AgentAIProgect\vibe-code
git status --short --branch
docker compose ps
```

Expected: only intentionally untracked/local `.env` values remain outside Git; RAG PostgreSQL, Redis, and API are healthy; CodeAgent API and Worker are running; all versioned changes are committed.
