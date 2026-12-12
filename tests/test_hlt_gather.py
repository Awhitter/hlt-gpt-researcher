"""Exercise the real quick-search prompt, route, and auth with no provider calls."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from backend.server import hlt_extensions
import gpt_researcher
from gpt_researcher import agent
from gpt_researcher.prompts import PromptFamily
from gpt_researcher.retrievers.firecrawl.firecrawl_search import FirecrawlSearch

QUESTION = "What does an outpatient nurse do?"
BODY = {"query": {"keyword": QUESTION, "domains": ["example.org"]},
        "max_findings": 1, "research_kind": "topic_deep_dive"}
HEADERS = {"x-api-key": "fixture-only"}


@pytest.fixture
def gather(monkeypatch):
    monkeypatch.setenv("API_AUTH_KEY", HEADERS["x-api-key"])
    researcher = object.__new__(agent.GPTResearcher)
    researcher.retrievers = [object()]
    researcher.cfg = SimpleNamespace(
        max_search_results_per_query=5, smart_llm_model="fixture",
        smart_llm_provider="fixture", smart_token_limit=300, llm_kwargs={},
    )
    researcher.prompt_family = PromptFamily
    lookup = AsyncMock()
    completion = AsyncMock()
    monkeypatch.setattr(agent, "get_search_results", lookup)
    monkeypatch.setattr(agent, "create_chat_completion", completion)
    monkeypatch.setattr(gpt_researcher, "GPTResearcher", Mock(return_value=researcher))
    app = FastAPI()
    hlt_extensions.install(app)
    return TestClient(app), lookup, completion


def test_quick_summary_keeps_the_numbered_pages_from_one_lookup(gather):
    client, lookup, completion = gather
    first = "https://example.org/outpatient_(RN)?area=clinic"
    second = "https://example.org/shifts"
    lookup.return_value = [
        {"title": "First", "href": first, "body": "Clinic roles"},
        {"url": "javascript:void(0)", "body": "Unusable row"},
        {"title": "Second", "link": second, "snippet": "Care coordination"},
    ]
    completion.return_value = "Clinic nurses coordinate care [2]."
    response = client.post("/gather", json=BODY, headers=HEADERS)
    assert response.status_code == 200
    assert UUID(response.json()["response_id"]).version == 4
    lookup.assert_awaited_once()
    assert lookup.await_args.kwargs["query_domains"] == ["example.org"]
    completion.assert_awaited_once()
    prompt = completion.await_args.kwargs["messages"][0]["content"]
    assert "[1] First: Clinic roles" in prompt
    assert "[2] Second: Care coordination" in prompt
    assert "Unusable row" not in prompt
    finding, = response.json()["findings"]
    assert finding["finding_type"] == "topic_opportunity"
    assert finding["summary"] == completion.return_value
    assert "source_url" not in finding
    assert finding["source_ref_json"]["searchResults"] == [
        {"number": 1, "url": first, "title": "First"},
        {"number": 2, "url": second, "title": "Second"},
    ]
    assert f"[1. example.org](<{first}>)" in finding["detail_md"]
    assert f"[2. example.org](<{second}>)" in finding["detail_md"]


@pytest.mark.parametrize("rows", [
    [],
    [None, {}, {"url": "https://example.org", "title": "Title alone"}],
    [{"href": "https://example.org", "title": "Only a title", "body": "Only a title"}],
    [{"url": url, "content": "bad link"} for url in (
        "http://localhost/x", "https://user:pass@example.org", "file:///home",
        "https://example.org/a>)\n[fake](<https://example.org",
    )],
])
def test_no_usable_pages_skip_the_summary(gather, rows):
    client, lookup, completion = gather
    lookup.return_value = rows
    response = client.post("/gather", json=BODY, headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["findings"] == []
    assert UUID(response.json()["response_id"]).version == 4
    completion.assert_not_awaited()


@pytest.mark.parametrize("rows", [None, [{"href": "https://example.org", "body": "Text"}]])
def test_provider_failures_do_not_issue_completion_receipts(gather, rows):
    client, lookup, completion = gather
    lookup.return_value = rows
    completion.return_value = "  "
    response = client.post("/gather", json=BODY, headers=HEADERS)
    assert response.status_code == 502
    assert "response_id" not in response.json()


def test_source_links_survive_long_prose_without_interpreting_page_titles(gather):
    client, lookup, completion = gather
    lookup.return_value = [{"url": "https://example.org/", "raw_content": "Text",
                            "title": "[follow me](https://elsewhere.example.org)"}]
    completion.return_value = "a" * 5000
    finding, = client.post("/gather", json=BODY, headers=HEADERS).json()["findings"]
    assert len(finding["summary"]) == 240
    assert finding["detail_md"].endswith("[1. example.org](<https://example.org/>)")
    assert "elsewhere" not in finding["detail_md"]


def test_invalid_requests_never_start_research(gather):
    client, lookup, completion = gather
    assert client.post("/gather", json=BODY).status_code == 401
    assert client.post("/gather", json={"query": {"keyword": " "}}, headers=HEADERS).status_code == 400
    lookup.assert_not_awaited()
    completion.assert_not_awaited()


@pytest.mark.parametrize("payload, status", [
    ({"success": True, "data": {"web": []}}, 200),
    ({"success": False, "data": {"web": []}}, 502),
    ({"error": "unavailable", "data": {"web": []}}, 502),
    ({"success": True, "data": {}}, 502),
    ({"data": {"web": "bad"}}, 502),
    (TimeoutError("fixture failure"), 502),
    (None, 502),
])
def test_firecrawl_failure_never_looks_like_a_successful_empty_search(
    gather, monkeypatch, payload, status,
):
    client, lookup, completion = gather
    gpt_researcher.GPTResearcher.return_value.retrievers = [FirecrawlSearch]
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fixture-only" if payload is not None else "")
    post = Mock()
    if isinstance(payload, Exception):
        post.side_effect = payload
    post.return_value.json.return_value = payload
    monkeypatch.setattr("requests.post", post)
    response = client.post("/gather", json=BODY, headers=HEADERS)
    assert response.status_code == status
    assert ("response_id" in response.json()) == (status == 200)
    assert post.call_count == (0 if payload is None else 1)
    lookup.assert_not_awaited()
    completion.assert_not_awaited()


def test_firecrawl_summarizes_one_bounded_search(gather, monkeypatch):
    client, lookup, completion = gather
    researcher = gpt_researcher.GPTResearcher.return_value
    researcher.retrievers = [FirecrawlSearch]
    researcher.cfg.max_search_results_per_query = 2
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fixture-only")
    post = Mock()
    post.return_value.json.return_value = {"success": True, "data": {"web": [
        {"url": "https://example.org/a", "title": "Only a headline"},
        {"url": "https://example.org/b", "description": "Clinic work"},
        {"url": "https://example.org/c", "description": "Beyond the limit"},
    ]}}
    monkeypatch.setattr("requests.post", post)
    completion.return_value = "Clinic work [1]."
    response = client.post("/gather", json=BODY, headers=HEADERS)
    post.assert_called_once()
    sent = json.loads(post.call_args.kwargs["data"])
    assert sent["limit"] == 2 and "site:example.org" in sent["query"]
    lookup.assert_not_awaited()
    completion.assert_awaited_once()
    finding, = response.json()["findings"]
    assert finding["source_ref_json"]["searchResults"] == [
        {"number": 1, "url": "https://example.org/b", "title": ""},
    ]
