"""Firecrawl search retriever for GPT Researcher.

Uses the Firecrawl `/v2/search` API so retrieval runs on the same paid
Firecrawl plan as scraping. Set `FIRECRAWL_API_KEY` (and optionally
`FIRECRAWL_SERVER_URL` for self-hosted instances).
"""

import json
import os

import requests


class FirecrawlSearchError(RuntimeError):
    """A strict search did not receive a usable response from Firecrawl."""


class FirecrawlSearch:
    """Firecrawl search API retriever."""

    def __init__(self, query, headers=None, topic="general", query_domains=None):
        """
        Args:
            query (str): The search query string.
            headers (dict, optional): Optional headers with `firecrawl_api_key`.
            topic (str, optional): Unused; kept for retriever interface parity.
            query_domains (list, optional): Domains to restrict the search to.
        """
        self.query = query
        self.headers = headers or {}
        self.query_domains = query_domains or []
        self.api_key = self.headers.get("firecrawl_api_key") or os.getenv(
            "FIRECRAWL_API_KEY", ""
        )
        server_url = (
            self.headers.get("firecrawl_server_url")
            or os.getenv("FIRECRAWL_SERVER_URL")
            or "https://api.firecrawl.dev"
        )
        self.base_url = f"{server_url.rstrip('/')}/v2/search"

    def search(self, max_results=10, *, strict=False):
        """Search Firecrawl while distinguishing snippets from fetched page text."""
        if not self.api_key:
            if strict:
                raise FirecrawlSearchError("Firecrawl is unavailable")
            print(
                "Firecrawl API key not found. Set the FIRECRAWL_API_KEY environment "
                "variable to use the firecrawl retriever."
            )
            return []

        query = self.query
        if self.query_domains:
            sites = " OR ".join(f"site:{domain}" for domain in self.query_domains)
            query = f"{query} ({sites})"

        try:
            response = requests.post(
                self.base_url,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                data=json.dumps({"query": query, "limit": max_results}),
                timeout=60,
            )
            response.raise_for_status()
            payload = response.json()
            data = payload.get("data")
            # v2 groups results by source; this retriever asks for web only.
            results = data.get("web") if isinstance(data, dict) else data
            if strict and (payload.get("success") is False or payload.get("error")
                           or not isinstance(results, list)):
                raise FirecrawlSearchError("Invalid Firecrawl response")
            search_response = []
            for result in results or []:
                url = result.get("url")
                if not url:
                    continue
                markdown = result.get("markdown") or ""
                description = result.get("description") or ""
                item = {
                    "href": url,
                    "title": result.get("title") or "",
                    "body": markdown or description or result.get("title") or "",
                }
                # Only `markdown` is full page evidence. A long search
                # description must still be scraped before synthesis.
                if markdown:
                    item["raw_content"] = markdown
                search_response.append(item)
            return search_response
        except FirecrawlSearchError:
            raise
        except Exception as e:
            if strict:
                raise FirecrawlSearchError("Firecrawl search failed") from e
            print(f"Error: {e}. Failed fetching sources. Resulting in empty response.")
            return []
