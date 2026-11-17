from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path

from app.core.runtime import get_runtime
from app.services.codeagent_web_provider import WebSearchError, retrieve_web
from app.services.rag_knowledge_client import RAGKnowledgeClient, RAGNodeSettings



REPO_ROOT = Path(__file__).resolve().parents[2]
# 本模块组合本地代码检索与可选外部知识库；外部向量检索和重排由 RAG 服务负责。
SKIP_DIRS = {".git", ".idea", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".codeagent-attachments"}
CODE_DIRS = ("app", "alembic", "ops")
DOC_FILES = ("README.md",)
DOC_DIRS = ("docs",)
DOC_ARCHIVE_DIRS = {("docs", "evals"), ("docs", "superpowers")}
CODE_EXTENSIONS = {".py", ".yml", ".yaml", ".json", ".ini", ".toml"}
DOC_EXTENSIONS = {".md", ".txt"}
MAX_FILE_BYTES = 500_000
TOKEN_FREQUENCY_CAP = 2
DOMAIN_PATH_BOOSTS = (
    (("sql", "select", "limit", "脱敏"), ("codeagent_tools.py", "codeagent_tool_runtime.py")),
    (("ast", "fastapi", "路由", "符号", "调用图", "代码索引"), ("codeagent_code_index.py", "codeagent-code-index.md")),
    (("websocket", "sse", "进度流"), ("codeagent-architecture.md", "code_agent.py")),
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
    "websocket",
    "prometheus",
    "grafana",
    "alertmanager",
    "pending",
    "dlq",
    "worker",
}
CODE_HINT_PHRASES = ("只读", "脱敏", "审计", "路由", "符号", "调用图", "代码索引", "进度流", "任务队列", "重试")
RETRIEVAL_INFRA_PATH = "app/services/codeagent_retrieval.py"
RETRIEVAL_QUERY_MARKERS = ("retrieval", "rag", "检索", "召回", "rerank", "bm25")
RAG_KNOWLEDGE_SCOPES = {"docs", "standards", "schema"}
LOCAL_RETRIEVAL_SCOPES = {"code", "code_symbols", "call_graph", "api_docs"}
RAG_FAIL_OPEN_STATUSES = {"unavailable", "disabled", "bad_response"}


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


@dataclass(frozen=True)
class RetrievalBatch:
    hits: list[dict[str, object]]
    rag_status: str = "not_applicable"
    rag_degradation_reason: str | None = None
    rag_trace: dict[str, object] = field(default_factory=dict)
    fallback_strategy: str | None = None
    web_status: str = "not_applicable"
    web_degradation_reason: str | None = None


# 读取当前运行时配置，创建携带租户与权限标签的 RAG 客户端。
def get_rag_knowledge_client() -> RAGKnowledgeClient:
    settings = get_runtime().settings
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


# 将文件路径转换为仓库相对路径，保持检索引用一致。
def _relative_path(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


# 检查路径是否位于缓存、虚拟环境或仓库内的归档目录。
def _should_skip(path: Path) -> bool:
    return path.relative_to(REPO_ROOT).parts[:2] in DOC_ARCHIVE_DIRS or any(
        part in SKIP_DIRS for part in path.parts
    )


# 跳过超出大小限制的文件，以 UTF-8 容错方式读取候选文本。
def _safe_read_text(path: Path) -> str:
    if path.stat().st_size > MAX_FILE_BYTES:
        return ""
    return path.read_text(encoding="utf-8", errors="ignore")


# 提取英文标识符、路径片段和单个汉字，供关键词打分使用。
def _tokenize(text: str) -> list[str]:
    return [item.lower() for item in re.findall(r"[A-Za-z0-9_/\-.]+|[\u4e00-\u9fff]", text)]


# 按指定根文件、目录和扩展名收集可建立索引的文件。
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


# 识别 Python 函数和类的声明行，提取分块标题。
def _detect_symbol_from_line(line: str) -> str | None:
    match = re.match(r"\s*(?:async\s+def|def|class)\s+([A-Za-z_][A-Za-z0-9_]*)", line)
    return match.group(1) if match else None


# 按源码符号或文档标题切分内容，并为每块保存路径、行号和引用。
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
                        "local_keyword",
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
                "local_keyword",
                "chunk",
            )
        )
    return chunks


# 按代码或文档类型扫描并缓存检索片段，减少重复读盘。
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


# 结合封顶词频、标题、路径和领域提示计算片段的关键词相关度。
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
    if hit.path == RETRIEVAL_INFRA_PATH and not any(marker in query.lower() for marker in RETRIEVAL_QUERY_MARKERS):
        score *= 0.35
    return math.log1p(score), "keyword/title/path/domain match"


# 查询涉及特定工程领域时，提高对应实现文件的检索权重。
def _domain_path_boost(query: str, path: str) -> float:
    normalized_query = query.lower()
    normalized_path = path.lower()
    for query_markers, path_markers in DOMAIN_PATH_BOOSTS:
        if any(marker in normalized_query for marker in query_markers) and any(
            marker in normalized_path for marker in path_markers
        ):
            return 6.0
    return 0.0


# 判断查询是否包含代码或工程运维线索，以补充本地代码检索范围。
def _has_code_hint(query: str) -> bool:
    normalized_query = query.lower()
    query_tokens = set(_tokenize(query))
    return bool(query_tokens & CODE_HINT_TOKENS) or any(phrase in normalized_query for phrase in CODE_HINT_PHRASES)


# 为缓存片段评分、排序并截取指定数量的检索结果。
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


# 在本地代码片段索引中检索相关实现。
def search_code(query: str, top_k: int = 5) -> list[dict[str, object]]:
    return _search_index(query, "code", top_k)


# 在本地文档片段索引中检索相关说明。
def search_docs(query: str, top_k: int = 5) -> list[dict[str, object]]:
    return _search_index(query, "docs", top_k)


# 合并文档和代码检索结果，筛选包含 API 线索的条目。
def search_api_docs(query: str, top_k: int = 5) -> list[dict[str, object]]:
    hits = [
        item
        for item in search_docs(query, top_k * 2) + search_code(query, top_k * 2)
        if "api" in f"{item.get('path')} {item.get('content')}".lower()
    ]
    return hits[:top_k]


# 优先按引用去重，否则使用路径和起始行标识同一条命中。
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


# 为外部知识和本地实现分配结果名额，再去重补齐剩余名额。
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


# 按范围组合 Web、外部 RAG、本地检索。
def retrieve_context_batch_for_scopes(
    query: str,
    retrieval_scopes: list[str],
    top_k: int = 5,
    *,
    allow_external_rag: bool = True,
) -> RetrievalBatch:
    normalized_top_k = max(1, int(top_k))
    scopes = set(retrieval_scopes)

    # 纯 Web 检索不自动扩展为本地代码检索
    if _has_code_hint(query) and scopes != {"web"}:
        scopes |= {"code", "code_symbols"}

    knowledge_active = bool(scopes & RAG_KNOWLEDGE_SCOPES)
    local_active = bool(scopes & LOCAL_RETRIEVAL_SCOPES)
    web_active = "web" in scopes

    # 1. 外部 RAG
    rag_status = "not_applicable"
    rag_reason: str | None = None
    rag_trace: dict[str, object] = {}
    rag_hits: list[dict[str, object]] = []
    rag_fail_open = True

    if knowledge_active:
        rag_client = get_rag_knowledge_client()
        rag_fail_open = bool(
            getattr(rag_client.settings, "fail_open", True)
        )

        if allow_external_rag:
            rag_result = rag_client.query(
                query, top_k=normalized_top_k
            )
            rag_status = rag_result.status
            rag_reason = rag_result.degradation_reason
            rag_trace = dict(rag_result.trace)
            rag_hits = list(rag_result.hits)

    # 2. 在线 Web 检索
    web_hits: list[dict[str, object]] = []
    web_status = "not_applicable"
    web_reason: str | None = None

    if web_active:
        try:
            web_hits = retrieve_web(query, top_k=normalized_top_k)
            web_status = "ok" if web_hits else "empty"
        except WebSearchError as exc:
            web_status = exc.status
            web_reason = str(exc)

    # 3. 本地检索
    local_hits: list[dict[str, object]] = []

    if scopes & {"code", "code_symbols", "call_graph"}:
        local_hits.extend(
            search_code(query, normalized_top_k)
        )

    if "api_docs" in scopes:
        local_hits.extend(
            search_api_docs(query, normalized_top_k)
        )

    outage_or_suppressed = knowledge_active and (
        not allow_external_rag
        or rag_status in RAG_FAIL_OPEN_STATUSES
    )

    fallback = outage_or_suppressed and rag_fail_open
    fail_closed = outage_or_suppressed and not rag_fail_open

    if fallback:
        local_hits.extend(
            search_docs(query, normalized_top_k)
        )

    # 只有完全没有指定有效来源时才默认检索本地
    if not knowledge_active and not local_active and not web_active:
        local_hits.extend(
            search_code(query, normalized_top_k)
        )
        local_hits.extend(
            search_docs(query, normalized_top_k)
        )

    sorted_local_hits = sorted(
        _dedupe_hits(local_hits),
        key=lambda item: float(item.get("score", 0.0)),
        reverse=True,
    )

    # 4. 合并三个来源
    rag_local_hits = _merge_domain_hits(
        rag_hits,
        sorted_local_hits,
        normalized_top_k,
    )

    hits = _merge_domain_hits(
        web_hits,
        rag_local_hits,
        normalized_top_k,
    )

    # 5. 返回结果
    return RetrievalBatch(
        hits=hits,
        rag_status=rag_status,
        rag_degradation_reason=rag_reason,
        rag_trace=rag_trace,
        fallback_strategy=(
            "local_keyword" if fallback
            else "fail_closed" if fail_closed
            else None
        ),
        web_status=web_status,
        web_degradation_reason=web_reason,
    )


# 为旧 MCP 知识工具执行本地检索，不创建或调用外部 RAG 客户端。
def retrieve_local_context_for_scopes(
    query: str,
    retrieval_scopes: list[str],
    top_k: int = 5,
) -> list[dict[str, object]]:
    """为旧 MCP 工具解析本地检索范围，不创建或调用外部 RAG。"""
    normalized_top_k = max(1, int(top_k))
    scopes = set(retrieval_scopes)
    if _has_code_hint(query):
        scopes |= {"code", "code_symbols"}

    hits: list[dict[str, object]] = []
    if scopes & {"code", "code_symbols", "call_graph"}:
        hits.extend(search_code(query, normalized_top_k))
    if "api_docs" in scopes:
        hits.extend(search_api_docs(query, normalized_top_k))
    if scopes & RAG_KNOWLEDGE_SCOPES:
        hits.extend(search_docs(query, normalized_top_k))
    if not scopes & (RAG_KNOWLEDGE_SCOPES | LOCAL_RETRIEVAL_SCOPES):
        hits.extend(search_code(query, normalized_top_k))
        hits.extend(search_docs(query, normalized_top_k))
    return sorted(
        _dedupe_hits(hits),
        key=lambda item: float(item.get("score", 0.0)),
        reverse=True,
    )[:normalized_top_k]


# 执行按范围检索，并仅向兼容调用方返回命中列表。
def retrieve_context_for_scopes(
    query: str,
    retrieval_scopes: list[str],
    top_k: int = 5,
) -> list[dict[str, object]]:
    return retrieve_context_batch_for_scopes(query, retrieval_scopes, top_k).hits


# 将旧工具名映射成检索范围，再复用统一的上下文检索入口。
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


# 清除本地片段缓存，使后续检索重新读取代码和文档。
def clear_retrieval_cache() -> None:
    _cached_chunks.cache_clear()
