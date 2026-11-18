from __future__ import annotations

import json
from datetime import datetime, timezone
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from app.core.network_policy import assert_network_allowed
from app.core.runtime import get_runtime
from app.services.model_governance import remaining_execution_seconds

BOCHA_WEB_SEARCH_URL = "https://api.bochaai.com/v1/web-search"
MAX_RESPONSE_BYTES = 2_000_000
MAX_SEARCH_RESULTS = 5
WEB_REQUESTS_PER_SEARCH = 1


class WebSearchError(RuntimeError):
    def __init__(self, status: str, reason: str):
        super().__init__(reason)
        self.status = status



class _NoProviderRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _post_search(payload: dict, *, key: str) -> list[dict]:
    assert_network_allowed(BOCHA_WEB_SEARCH_URL)
    remaining = remaining_execution_seconds()
    timeout = min(8.0, remaining) if remaining is not None else 8.0
    request = Request(
        BOCHA_WEB_SEARCH_URL,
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
    if not isinstance(result, dict):
        raise WebSearchError("bad_response", "invalid_results")
    if result.get("code") not in (None, 200, "200"):
        raise WebSearchError("unavailable", "provider_error")
    content = result.get("data", result)
    if not isinstance(content, dict):
        raise WebSearchError("bad_response", "invalid_results")
    pages = content.get("webPages", {})
    results = pages.get("value", []) if isinstance(pages, dict) else None
    if not isinstance(results, list):
        raise WebSearchError("bad_response", "invalid_results")
    return [item for item in results if isinstance(item, dict)]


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
    key = settings.bocha_api_key.strip()
    if not key:
        raise WebSearchError("unavailable", "missing_api_key")

    search = _post_search({
        "query": query, "count": MAX_SEARCH_RESULTS, "summary": True, "freshness": "noLimit",
    }, key=key)
    hits = []
    seen_urls = set()
    limit = min(top_k, settings.web_research_max_sources)
    retrieved_at = datetime.now(timezone.utc).isoformat()
    for item in search[:MAX_SEARCH_RESULTS]:
        url = item.get("url")
        if not _valid_url(url) or url in seen_urls:
            continue
        content = next((text.strip() for text in (item.get("summary"), item.get("snippet"))
                        if isinstance(text, str) and text.strip()), "")
        if not content:
            continue
        seen_urls.add(url)
        hits.append({
            "source_type": "web",
            "path": url,
            "title": str(item.get("name") or "")[:500],
            "content": content[:4000],
            "score": 0.0,
            "line_start": 0,
            "line_end": 0,
            "symbol": None,
            "citation": url,
            "retrieval_strategy": "bocha_web_search",
            "match_reason": "web_search_relevance",
            "retrieved_at": retrieved_at,
        })
        if len(hits) >= limit:
            break

    return hits
