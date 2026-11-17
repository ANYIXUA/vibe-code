from __future__ import annotations

import json
from datetime import datetime, timezone
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from app.core.network_policy import assert_network_allowed
from app.core.runtime import get_runtime
from app.services.model_governance import remaining_execution_seconds

API_ROOT = "https://api.tavily.com"
MAX_RESPONSE_BYTES = 2_000_000
MAX_SEARCH_RESULTS = 5
WEB_REQUESTS_PER_SEARCH = 2


class WebSearchError(RuntimeError):
    def __init__(self, status: str, reason: str):
        super().__init__(reason)
        self.status = status



class _NoProviderRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _post(path: str, payload: dict, *, key: str) -> list[dict]:
    url = API_ROOT + path
    assert_network_allowed(url)
    remaining = remaining_execution_seconds()
    timeout = min(8.0, remaining) if remaining is not None else 8.0
    request = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with build_opener(_NoProviderRedirect()).open(request, timeout=timeout) as response:
            data = response.read(MAX_RESPONSE_BYTES + 1)
    except OSError as exc:
        remaining_execution_seconds()
        raise WebSearchError("unavailable", "transport_error") from exc

    remaining_execution_seconds()
    if len(data) > MAX_RESPONSE_BYTES:
        raise WebSearchError("bad_response", "response_too_large")
    try:
        result = json.loads(data)
    except ValueError as exc:
        raise WebSearchError("bad_response", "invalid_json") from exc
    if not isinstance(result, dict) or not isinstance(result.get("results"), list):
        raise WebSearchError("bad_response", "invalid_results")
    return [item for item in result["results"] if isinstance(item, dict)]


def _valid_url(url: object) -> bool:
    if not isinstance(url, str) or len(url) > 2048:
        return False
    try:
        parsed = urlsplit(url)
        return parsed.scheme == "https" and bool(parsed.hostname) and parsed.username is None and parsed.password is None
    except ValueError:
        return False


def retrieve_web(query: str, *, top_k: int) -> list[dict]:
    settings = get_runtime().settings
    if not settings.web_research_enabled:
        raise WebSearchError("disabled", "disabled")
    key = settings.tavily_api_key.strip()
    if not key:
        raise WebSearchError("unavailable", "missing_api_key")

    search = _post("/search", {
        "query": query, "search_depth": "basic", "max_results": MAX_SEARCH_RESULTS, "include_answer": False,
    }, key=key)
    candidates = {}
    limit = min(top_k, settings.web_research_max_sources)
    for item in search[:MAX_SEARCH_RESULTS]:
        url = item.get("url")
        if _valid_url(url):
            candidates.setdefault(url, item)
        if len(candidates) >= limit:
            break
    if not candidates:
        return []

    extracted = _post("/extract", {
        "urls": list(candidates), "query": query, "chunks_per_source": 3, "extract_depth": "basic",
    }, key=key)
    contents = {
        item["url"]: item["raw_content"]
        for item in extracted
        if isinstance(item.get("url"), str) and isinstance(item.get("raw_content"), str)
    }
    hits = []
    retrieved_at = datetime.now(timezone.utc).isoformat()
    for url, item in candidates.items():
        content = contents.get(url, "").strip()
        if not content:
            continue
        score = item.get("score")
        score = score if isinstance(score, (int, float)) and 0 <= score <= 1 else 0.0
        hits.append({
            "source_type": "web",
            "path": url,
            "title": str(item.get("title") or "")[:500],
            "content": content[:4000],
            "score": score,
            "line_start": 0,
            "line_end": 0,
            "symbol": None,
            "citation": url,
            "retrieval_strategy": "tavily_search_extract",
            "match_reason": "web_search_relevance",
            "retrieved_at": retrieved_at,
        })

    return hits
