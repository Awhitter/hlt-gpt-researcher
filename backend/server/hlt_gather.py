"""One web search for a Katailyst finding, with the same source order as the prompt."""
from __future__ import annotations

import asyncio
import re
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import Request
from fastapi.responses import JSONResponse

from gpt_researcher.retrievers.firecrawl.firecrawl_search import FirecrawlSearch, FirecrawlSearchError
from gpt_researcher.source_policy import MAX_SOURCE_URL_CHARS, public_source_url_allowed

_FINDING_TYPES = {
    "seo_research": "content_gap",
    "competitor_research": "content_gap",
    "trend_scan": "trend",
    "forum_scan": "pain",
    "audience_language_mining": "language",
    "topic_deep_dive": "topic_opportunity",
    "cross_industry_scan": "trend",
}


def _first_text(row: dict, *keys: str) -> str:
    for key in keys:
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.replace("\x00", "").strip()
    return ""


def _search_pages(results: list) -> list[dict[str, str]]:
    """Filter before numbering. A reference always points to the row seen by the model."""
    pages = []
    for row in results:
        if not isinstance(row, dict):
            continue
        url = _first_text(row, "url", "href", "link")
        if (not url or len(url) > MAX_SOURCE_URL_CHARS
                or re.search(r'[\s\x00-\x1f<>\\]', url)
                or not public_source_url_allowed(url)[0]):
            continue
        # Firecrawl falls back to the title in "body" when it has no page text.
        title = _first_text(row, "title")
        for key in ("content", "body", "raw_content", "snippet"):
            content = _first_text(row, key)
            if content and content != title:
                pages.append({"url": url, "title": title, "content": content})
                break
    return pages


def _finding(kind: str, answer: str, pages: list[dict[str, str]]) -> dict:
    sources, links = [], []
    for index, page in enumerate(pages, 1):
        url = page["url"]
        sources.append({"number": index, "url": url, "title": page["title"][:240]})
        # Use the host as the label. A search result title may contain Markdown.
        host = re.sub(r"[^a-zA-Z0-9.:-]", "", urlsplit(url).hostname or "") or "Website"
        links.append(f"- [{index}. {host}](<{url}>)")
    # Keep the links even when a long summary reaches the existing prose limit.
    detail = answer[:4000].rstrip() + "\n\n## Search results\n\n" + "\n".join(links)
    return {
        "finding_type": _FINDING_TYPES.get(kind, "topic_opportunity"),
        "summary": answer[:240],
        "detail_md": detail,
        "source_kind": "gpt_researcher",
        # The answer is a synthesis. No one page is the source of the entire text.
        "source_ref_json": {"searchResults": sources},
    }


async def katailyst_gather(request: Request):
    """Return one quick summary for the existing authenticated /gather route."""
    from gpt_researcher import GPTResearcher

    body = await request.json()
    query = body.get("query") if isinstance(body, dict) else None
    keyword = _first_text(query, "keyword", "query", "url") if isinstance(query, dict) else ""
    if not keyword:
        return JSONResponse(status_code=400, content={"detail": "query.keyword required"})

    researcher = GPTResearcher(query=keyword, report_type="research_report")
    domains = query.get("domains")
    # The default Firecrawl caller is best-effort and turns provider errors into [].
    # Only a confirmed response can close a synchronous capture with zero results.
    if researcher.retrievers[0] is FirecrawlSearch:
        limit = researcher.cfg.max_search_results_per_query
        search = FirecrawlSearch(keyword, query_domains=domains)
        try:
            results = (await asyncio.to_thread(search.search, max_results=limit, strict=True))[:limit]
        except FirecrawlSearchError:
            return JSONResponse(status_code=502, content={"detail": "Web search unavailable"})
    else:
        results = await researcher.quick_search(
            query=keyword, query_domains=domains, aggregated_summary=False,
        )
    if not isinstance(results, list):
        return JSONResponse(status_code=502, content={"detail": "Invalid web search response"})
    pages = _search_pages(results)
    findings = []
    if pages:
        answer = await researcher.summarize_search_results(keyword, pages)
        if not isinstance(answer, str) or not answer.strip():
            return JSONResponse(status_code=502, content={"detail": "No summary returned"})
        findings.append(_finding(body.get("research_kind"), answer.strip(), pages))

    # A synchronous reply is final even when empty. Its ID is not a background job.
    return {
        "response_id": str(uuid4()),
        "findings": findings,
        "cost_usd": 0.01,  # Existing per-request estimate.
        "external_scan_id": None,
    }
