from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path

from app.core.config import get_settings
from app.services.rag_knowledge_client import RAGKnowledgeClient, RAGNodeSettings


REPO_ROOT = Path(__file__).resolve().parents[2]
# 当前版本是本地优先检索：先验证任务链路，后续再接向量库、BM25 服务和 rerank。
SKIP_DIRS = {".git", ".idea", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache"}
CODE_DIRS = ("app", "alembic", "ops")
DOC_FILES = ("README.md",)
DOC_DIRS = ("docs",)
CODE_EXTENSIONS = {".py", ".yml", ".yaml", ".json", ".ini", ".toml"}
DOC_EXTENSIONS = {".md", ".txt"}
MAX_FILE_BYTES = 500_000
TOKEN_FREQUENCY_CAP = 2
DOMAIN_PATH_BOOSTS = (
    (("sql", "select", "limit", "脱敏"), ("codeagent_tools.py", "codeagent_tool_runtime.py")),
    (("ast", "fastapi", "路由", "符号", "调用图", "代码索引"), ("codeagent_code_index.py", "codeagent-code-index.md")),
    (("sse", "进度流"), ("codeagent-architecture.md", "code_agent.py")),
    (("worker", "dlq", "重试", "任务队列"), ("codeagent_worker.py", "task_queue.py", "codeagent-architecture.md")),
    (("prometheus", "grafana", "alertmanager", "pending", "指标"), ("runbook.md", "observability.py", "alerts")),
)
CODE_HINT_TOKENS = {
    "sql",
    "select",
    "limit",
    "ast",
    "fastapi",
    "sse",
    "prometheus",
    "grafana",
    "alertmanager",
    "pending",
    "dlq",
    "worker",
}
CODE_HINT_PHRASES = ("只读", "脱敏", "审计", "路由", "符号", "调用图", "代码索引", "进度流", "任务队列", "重试")
RETRIEVAL_INFRA_PATHS = {"app/services/codeagent_retrieval.py", "app/services/codeagent_rag_eval.py"}
RETRIEVAL_QUERY_MARKERS = ("retrieval", "rag", "检索", "召回", "rerank", "bm25")


@dataclass(frozen=True)
class RetrievalHit:
    # 一个 chunk 的完整检索信息，citation 用来支撑最终报告里的证据引用。
    source_type: str
    path: str
    title: str
    content: str
    score: float
    line_start: int
    line_end: int
    symbol: str | None
    citation: str
    retrieval_strategy: str
    match_reason: str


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


def _external_rag_hits(query: str, top_k: int) -> list[dict[str, object]]:
    if not _rag_node_enabled():
        return []
    result = get_rag_knowledge_client().query(query, top_k=top_k)
    return result.hits if result.status == "ok" else []


def _relative_path(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def _should_skip(path: Path) -> bool:
    return any(part in SKIP_DIRS for part in path.parts)


def _safe_read_text(path: Path) -> str:
    if path.stat().st_size > MAX_FILE_BYTES:
        return ""
    return path.read_text(encoding="utf-8", errors="ignore")


def _tokenize(text: str) -> list[str]:
    return [item.lower() for item in re.findall(r"[A-Za-z0-9_/\-.]+|[\u4e00-\u9fff]", text)]


def _iter_files(base_dirs: tuple[str, ...], root_files: tuple[str, ...], extensions: set[str]) -> list[Path]:
    files: list[Path] = []
    for root_file in root_files:
        path = REPO_ROOT / root_file
        if path.exists() and path.suffix.lower() in extensions:
            files.append(path)
    for base_dir in base_dirs:
        root = REPO_ROOT / base_dir
        if not root.exists():
            continue
        for path in root.rglob("*"):
            if path.is_file() and path.suffix.lower() in extensions and not _should_skip(path):
                files.append(path)
    return files


def _detect_symbol_from_line(line: str) -> str | None:
    match = re.match(r"\s*(?:async\s+def|def|class)\s+([A-Za-z_][A-Za-z0-9_]*)", line)
    return match.group(1) if match else None


def _build_chunks(path: Path, source_type: str) -> list[RetrievalHit]:
    # 按函数/类/Markdown 标题切块，比整文件检索更容易命中相关上下文。
    content = _safe_read_text(path)
    if not content:
        return []
    relative_path = _relative_path(path)
    lines = content.splitlines()
    chunks: list[RetrievalHit] = []
    current_start = 0
    current_title = relative_path
    current_symbol: str | None = None
    for index, line in enumerate(lines):
        symbol = _detect_symbol_from_line(line)
        heading = re.match(r"\s{0,3}#{1,4}\s+(.+)", line)
        if index and (symbol or heading):
            text = "\n".join(lines[current_start:index]).strip()
            if text:
                chunks.append(
                    RetrievalHit(
                        source_type,
                        relative_path,
                        current_title,
                        text[:3600],
                        0.0,
                        current_start + 1,
                        index,
                        current_symbol,
                        f"{relative_path}:{current_start + 1}-{index}",
                        "bm25+local_vector+rerank",
                        "chunk",
                    )
                )
            current_start = index
            current_symbol = symbol
            current_title = symbol or heading.group(1).strip()
    text = "\n".join(lines[current_start:]).strip()
    if text:
        chunks.append(
            RetrievalHit(
                source_type,
                relative_path,
                current_title,
                text[:3600],
                0.0,
                current_start + 1,
                len(lines),
                current_symbol,
                f"{relative_path}:{current_start + 1}-{len(lines)}",
                "bm25+local_vector+rerank",
                "chunk",
            )
        )
    return chunks


@lru_cache(maxsize=8)
def _cached_chunks(index_type: str) -> tuple[RetrievalHit, ...]:
    # 扫描仓库比较耗时，缓存 chunk 可以让多次检索保持轻量。
    if index_type == "code":
        files = _iter_files(CODE_DIRS, tuple(), CODE_EXTENSIONS)
        source_type = "code_repo"
    else:
        files = _iter_files(DOC_DIRS, DOC_FILES, DOC_EXTENSIONS)
        source_type = "knowledge_doc"
    chunks: list[RetrievalHit] = []
    for path in files:
        chunks.extend(_build_chunks(path, source_type))
    return tuple(chunks)


def _score(query: str, hit: RetrievalHit) -> tuple[float, str]:
    # 简化版 BM25/Rerank：词频封顶避免长文档刷分，再叠加标题、路径和工程领域提示。
    query_tokens = _tokenize(query)
    if not query_tokens:
        return 0.0, "empty query"
    haystack = f"{hit.path} {hit.title} {hit.symbol or ''} {hit.content}".lower()
    title_stack = f"{hit.path} {hit.title} {hit.symbol or ''}".lower()
    counts = Counter(_tokenize(haystack))
    raw = sum(min(counts[token], TOKEN_FREQUENCY_CAP) for token in query_tokens)
    exact = 2.0 if query.lower() in haystack else 0.0
    title_boost = 1.5 * sum(1 for token in set(query_tokens) if token in title_stack)
    path_boost = 1.5 if any(token in hit.path.lower() for token in query_tokens) else 0.0
    domain_boost = _domain_path_boost(query, hit.path)
    score = raw + exact + title_boost + path_boost + domain_boost
    if hit.path in RETRIEVAL_INFRA_PATHS and not any(marker in query.lower() for marker in RETRIEVAL_QUERY_MARKERS):
        score *= 0.35
    return math.log1p(score), "keyword/title/path/domain match"


def _domain_path_boost(query: str, path: str) -> float:
    normalized_query = query.lower()
    normalized_path = path.lower()
    for query_markers, path_markers in DOMAIN_PATH_BOOSTS:
        if any(marker in normalized_query for marker in query_markers) and any(
            marker in normalized_path for marker in path_markers
        ):
            return 6.0
    return 0.0


def _has_code_hint(query: str) -> bool:
    normalized_query = query.lower()
    query_tokens = set(_tokenize(query))
    return bool(query_tokens & CODE_HINT_TOKENS) or any(phrase in normalized_query for phrase in CODE_HINT_PHRASES)


def _search_index(query: str, index_type: str, top_k: int) -> list[dict[str, object]]:
    scored = []
    for hit in _cached_chunks(index_type):
        score, reason = _score(query, hit)
        if score <= 0:
            continue
        scored.append((score, reason, hit))
    scored.sort(key=lambda item: item[0], reverse=True)
    results = []
    for score, reason, hit in scored[: max(1, top_k)]:
        payload = asdict(hit)
        payload["score"] = round(score, 4)
        payload["match_reason"] = reason
        results.append(payload)
    return results


def search_code(query: str, top_k: int = 5) -> list[dict[str, object]]:
    return _search_index(query, "code", top_k)


def search_docs(query: str, top_k: int = 5) -> list[dict[str, object]]:
    return _search_index(query, "docs", top_k)


def search_api_docs(query: str, top_k: int = 5) -> list[dict[str, object]]:
    hits = [
        item
        for item in search_docs(query, top_k * 2) + search_code(query, top_k * 2)
        if "api" in f"{item.get('path')} {item.get('content')}".lower()
    ]
    return hits[:top_k]


def _dedupe_hits(hits: list[dict[str, object]]) -> list[dict[str, object]]:
    deduped: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in hits:
        key = str(item.get("citation") or f"{item.get('path')}:{item.get('line_start')}")
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped


def retrieve_context_for_scopes(query: str, retrieval_scopes: list[str], top_k: int = 5) -> list[dict[str, object]]:
    # 根据 intent 的检索范围决定查代码、API 文档、知识文档还是 schema 说明。
    external_hits = _external_rag_hits(query, top_k)
    local_hits: list[dict[str, object]] = []
    scopes = set(retrieval_scopes)
    if _has_code_hint(query):
        scopes |= {"code", "code_symbols"}
    if scopes & {"code", "code_symbols", "call_graph"}:
        local_hits.extend(search_code(query, top_k))
    if "api_docs" in scopes:
        local_hits.extend(search_api_docs(query, top_k))
    if scopes & {"docs", "standards", "schema"}:
        local_hits.extend(search_docs(query, top_k))
    if not local_hits:
        local_hits.extend(search_code(query, top_k))
        local_hits.extend(search_docs(query, top_k))
    sorted_local_hits = sorted(
        _dedupe_hits(local_hits),
        key=lambda item: float(item.get("score", 0)),
        reverse=True,
    )
    return _dedupe_hits(external_hits + sorted_local_hits)[:top_k]


def retrieve_context_for_tools(query: str, tool_names: list[str], top_k: int = 5) -> list[dict[str, object]]:
    # 兼容旧调用方；新的 Agent 主链路应传 retrieval_scopes，而不是混用工具名。
    tool_scope_map = {
        "api_doc_search": "api_docs",
        "call_graph_query": "call_graph",
        "code_symbol_search": "code_symbols",
        "coding_standard_search": "standards",
        "knowledge_search": "docs",
        "search_code": "code",
        "table_schema_search": "schema",
    }
    scopes = [tool_scope_map[tool] for tool in tool_names if tool in tool_scope_map]
    return retrieve_context_for_scopes(query, scopes, top_k)


def clear_retrieval_cache() -> None:
    _cached_chunks.cache_clear()
    get_rag_knowledge_client.cache_clear()
