"""Web scraper module for GPT Researcher.

This module provides the Scraper class that extracts content from URLs
using various scraping backends (BeautifulSoup, PyMuPDF, Browser, etc.).
"""

import asyncio
import logging

import requests
from urllib.parse import urljoin

from gpt_researcher.source_policy import (
    SourcePolicy,
    SourcePolicyError,
    require_policy_source_url,
)
from gpt_researcher.utils.imports import check_pkg
from gpt_researcher.utils.url_security import validate_redirect_hook, validate_url
from gpt_researcher.utils.workers import WorkerPool

from . import (
    ArxivScraper,
    BeautifulSoupScraper,
    BrowserScraper,
    FireCrawl,
    NoDriverScraper,
    PyMuPDFScraper,
    TavilyExtract,
    WebBaseLoaderScraper,
)

OPTIONAL_SCRAPER_DEPENDENCIES = {
    "tavily_extract": ("tavily", "tavily-python"),
    "firecrawl": ("firecrawl", "firecrawl-py"),
}

SCRAPER_CLASSES = {
    "pdf": PyMuPDFScraper,
    "arxiv": ArxivScraper,
    "bs": BeautifulSoupScraper,
    "web_base_loader": WebBaseLoaderScraper,
    "browser": BrowserScraper,
    "nodriver": NoDriverScraper,
    "tavily_extract": TavilyExtract,
    "firecrawl": FireCrawl,
}


class Scraper:
    """
    Scraper class to extract the content from the links
    """

    def __init__(
        self,
        urls,
        user_agent,
        scraper,
        worker_pool: WorkerPool,
        *,
        enforce_public_network: bool = False,
        source_policy: SourcePolicy | None = None,
        failure_callback=None,
    ):
        """
        Initialize the Scraper class.
        Args:
            urls: List of URLs to scrape (duplicates will be removed)
        """
        # Optimization: Remove duplicate URLs to avoid redundant scraping
        unique_urls = list(dict.fromkeys(urls))  # Preserves order while removing duplicates
        duplicates_removed = len(urls) - len(unique_urls)

        self.urls = unique_urls
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": user_agent})
        self.enforce_public_network = enforce_public_network
        self.source_policy = source_policy or SourcePolicy()
        self.failure_callback = failure_callback
        if enforce_public_network:
            # Scrapers that use this shared session validate every redirect
            # target before requests follows it. Browser backends revalidate
            # their final URL separately.
            self.session._gptr_enforce_public_network = True
            self.session._gptr_source_policy = self.source_policy
            self.session.hooks["response"].append(self._validate_response_url)
        else:
            self.session.hooks["response"].append(validate_redirect_hook)
        self.scraper = scraper
        dependency = OPTIONAL_SCRAPER_DEPENDENCIES.get(self.scraper)
        if dependency:
            import_name, install_name = dependency
            check_pkg(import_name, install_name)
        self.logger = logging.getLogger(__name__)
        self.worker_pool = worker_pool

        # Log deduplication results if duplicates were found
        if duplicates_removed > 0:
            self.logger.info(
                f"Removed {duplicates_removed} duplicate URL(s). "
                f"Scraping {len(unique_urls)} unique URLs instead of {len(urls)}."
            )

    async def run(self):
        """
        Extracts the content from the links
        """
        contents = await asyncio.gather(
            *(self.extract_data_from_url(url, self.session) for url in self.urls)
        )

        res = [content for content in contents if content["raw_content"] is not None]
        return res

    def _empty_result(
        self, link: str, title: str = "", *, reason: str = "scrape_failed"
    ) -> dict:
        if self.failure_callback:
            self.failure_callback({"url": link, "reason": reason})
        return {
            "url": link,
            "raw_content": None,
            "image_urls": [],
            "title": title,
        }

    async def extract_data_from_url(self, link, session):
        """
        Extracts the data from the link with logging
        """
        async with self.worker_pool.throttle():
            try:
                if self.enforce_public_network:
                    await asyncio.to_thread(
                        require_policy_source_url,
                        self.source_policy,
                        link,
                        resolve_dns=True,
                    )
                else:
                    await asyncio.to_thread(validate_url, link)
                Scraper = self.get_scraper(link)
                scraper = Scraper(link, session)

                # Get scraper name
                scraper_name = scraper.__class__.__name__
                self.logger.info(f"\n=== Using {scraper_name} ===")

                # Get content
                if hasattr(scraper, "scrape_async"):
                    content, image_urls, title = await scraper.scrape_async()
                else:
                    (
                        content,
                        image_urls,
                        title,
                    ) = await asyncio.get_running_loop().run_in_executor(
                        self.worker_pool.executor, scraper.scrape
                    )

                if len(content) < 100:
                    self.logger.warning(f"Content too short or empty for {link}")
                    return self._empty_result(
                        link, title, reason="scrape_content_too_short"
                    )

                # Log results
                self.logger.info(f"\nTitle: {title}")
                self.logger.info(
                    f"Content length: {len(content) if content else 0} characters"
                )
                self.logger.info(f"Number of images: {len(image_urls)}")
                self.logger.info(f"URL: {link}")
                self.logger.info("=" * 50)

                if not content or len(content) < 100:
                    self.logger.warning(f"Content too short or empty for {link}")
                    return self._empty_result(
                        link, title, reason="scrape_content_too_short"
                    )

                return {
                    "url": link,
                    "raw_content": content,
                    "image_urls": image_urls,
                    "title": title,
                }

            except Exception as e:
                self.logger.error(f"Error processing {link}: {str(e)}")
                reason = (
                    str(e)
                    if isinstance(e, SourcePolicyError)
                    else f"scrape_error:{type(e).__name__}"
                )
                return self._empty_result(link, reason=reason)

    def _validate_response_url(self, response, *args, **kwargs):
        require_policy_source_url(
            self.source_policy, response.url, resolve_dns=True
        )
        location = response.headers.get("location")
        if location:
            require_policy_source_url(
                self.source_policy,
                urljoin(response.url, location),
                resolve_dns=True,
            )
        return response

    def get_scraper(self, link):
        """
        The function `get_scraper` determines the appropriate scraper class based on the provided link
        or a default scraper if none matches.

        Args:
          link: The `get_scraper` method takes a `link` parameter which is a URL link to a webpage or a
        PDF file. Based on the type of content the link points to, the method determines the appropriate
        scraper class to use for extracting data from that content.

        Returns:
          The `get_scraper` method returns the scraper class based on the provided link. The method
        checks the link to determine the appropriate scraper class to use based on predefined mappings
        in the `SCRAPER_CLASSES` dictionary. If the link ends with ".pdf", it selects the
        `PyMuPDFScraper` class. If the link contains "arxiv.org", it selects the `ArxivScraper
        """

        scraper_key = None

        if self.enforce_public_network:
            scraper_key = self.scraper
        elif link.endswith(".pdf"):
            scraper_key = "pdf"
        elif "arxiv.org" in link:
            scraper_key = "arxiv"
        else:
            scraper_key = self.scraper

        if self.enforce_public_network and scraper_key != "firecrawl":
            raise SourcePolicyError(
                "strict source policies require the Firecrawl remote scraper "
                "so target URLs are not fetched from the MCP service network"
            )

        scraper_class = SCRAPER_CLASSES.get(scraper_key)
        if scraper_class is None:
            raise Exception("Scraper not found.")

        return scraper_class
