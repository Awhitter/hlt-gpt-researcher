"""Keep the Brain's two living notes current while the server runs.

``audience/this-week.md`` is what nurses are saying, from the posts Katailyst
already collects every Monday. ``recruiting/content-inventory.md`` is the list
of nursingmastery.com pages, from the site's own sitemap. Both are written into
DOC_PATH, so the Audience tab, the suggestion bank and hybrid research read them
like any other note.

They are written here, at runtime, and never committed: this repository is
public and what nurses say is not ours to publish. When a source can't be
reached, the note already on disk stays as it is.
"""
from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit
import urllib.request

logger = logging.getLogger(__name__)

SITE = "https://www.nursingmastery.com"
REFRESH_SECONDS = 24 * 60 * 60
RETRY_SECONDS = 60 * 60
# Hybrid research reads the whole note, so long sections keep their count and
# show only their first pages.
LINKS_PER_SECTION = 60
MAX_SITEMAPS = 60
MAX_SITEMAP_BYTES = 20 * 1024 * 1024
MAX_POSTS = 40

_LOC = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>")
_SOURCE = re.compile(r"https?://\S+")


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


# --- nursingmastery.com pages -------------------------------------------------


def _fetch_text(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "hlt-researcher"})
    with urllib.request.urlopen(request, timeout=30) as response:
        raw = response.read(MAX_SITEMAP_BYTES + 1)
    if len(raw) > MAX_SITEMAP_BYTES:
        raise ValueError(f"{url} is larger than {MAX_SITEMAP_BYTES} bytes")
    return raw.decode("utf-8")


def _on_site(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.netloc == urlsplit(SITE).netloc


def fetch_site_pages(fetch: Callable[[str], str] = _fetch_text) -> list[str]:
    """Every page the site lists for search engines, in its own order.

    One unreadable part fails the whole read: a short list would look like
    pages had been taken down.
    """
    parts = [url for url in _LOC.findall(fetch(f"{SITE}/sitemap.xml")) if _on_site(url)]
    if len(parts) > MAX_SITEMAPS:
        raise ValueError(f"the sitemap lists {len(parts)} parts, over {MAX_SITEMAPS}")
    pages: dict[str, None] = {}
    for part in parts:
        pages.update(dict.fromkeys(url for url in _LOC.findall(fetch(part)) if _on_site(url)))
    return list(pages)


def render_site_pages(pages: list[str], today: str) -> str:
    sections: dict[str, list[str]] = defaultdict(list)
    for url in pages:
        sections[urlsplit(url).path.strip("/").split("/")[0] or "home"].append(url)
    lines = [
        "# Nursing Mastery content inventory",
        "",
        f"{len(pages)} pages in {SITE}/sitemap.xml on {today}.",
    ]
    for section, urls in sorted(sections.items(), key=lambda item: (-len(item[1]), item[0])):
        lines += ["", f"## {section} ({len(urls)} pages)", ""]
        lines += [f"- {url}" for url in urls[:LINKS_PER_SECTION]]
        if len(urls) > LINKS_PER_SECTION:
            lines.append(f"- and {len(urls) - LINKS_PER_SECTION} more")
    return "\n".join(lines) + "\n"


# --- What nurses are saying ---------------------------------------------------


async def _call_katailyst(url: str, token: str) -> dict[str, Any]:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    headers = {"Authorization": f"Bearer {token}"}
    async with streamablehttp_client(url, headers=headers) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(
                "tool_execute",
                {
                    "verb": "topic_list",
                    "args": {},
                    "fields": ["title", "audience_pain", "why_it_matters", "created_at", "demand_json"],
                },
            )
    text = "".join(getattr(block, "text", "") for block in result.content[:1])
    if result.isError:
        raise RuntimeError(f"Katailyst refused topic_list: {text[:200]}")
    return json.loads(text)


def fetch_nurse_posts(url: str, token: str) -> list[dict[str, Any]]:
    """Posts from Katailyst's Monday listening job."""
    payload = asyncio.run(asyncio.wait_for(_call_katailyst(url, token), timeout=90))
    return nurse_posts(payload)


def nurse_posts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """The listening job's posts out of the topic list, newest week first.

    The list also holds article ideas and notes on named hospitals. Those are
    our own planning, so only rows the listening job wrote are kept.
    """
    items = (payload.get("output") or {}).get("items")
    if not isinstance(items, list):
        raise ValueError("Katailyst's topic list came back without items")
    posts = [
        item
        for item in items
        if (item.get("demand_json") or {}).get("provider") == "social_listening"
        and item.get("audience_pain")
    ]
    posts.sort(key=lambda item: (item.get("created_at") or "")[:10], reverse=True)
    return posts[:MAX_POSTS]


def _one_line(value: Any) -> str:
    return " ".join(str(value or "").split())


def render_nurse_posts(posts: list[dict[str, Any]], today: str) -> str:
    lines = [
        "# What nurses are saying",
        "",
        f"Posts Katailyst's Monday listening job collected, as of {today}. "
        "Each one is a single person's words, so it shows that a problem exists, "
        "not how common it is.",
    ]
    week = None
    for post in posts:
        collected = (post.get("created_at") or "")[:10]
        if collected != week:
            week = collected
            lines += ["", f"## Collected {week}"]
        demand = post["demand_json"]
        counts = Counter(
            {
                "upvotes": demand.get("scoreCount") or 0,
                "comments": demand.get("commentCount") or 0,
                "views": demand.get("viewCount") or 0,
            }
        )
        signal = ", ".join(f"{count} {name}" for name, count in counts.items() if count)
        source = _SOURCE.search(post.get("why_it_matters") or "")
        receipt = " · ".join(
            part
            for part in (
                _one_line(demand.get("sourceLabel") or demand.get("sourceKind")),
                signal,
                source.group(0) if source else "",
            )
            if part
        )
        lines += ["", f"### {_one_line(post.get('title'))}", "", f"> {_one_line(post['audience_pain'])}"]
        if receipt:
            lines += ["", receipt]
    return "\n".join(lines) + "\n"


# --- Writing and scheduling ---------------------------------------------------


def _write(subdir: str, name: str, content: str) -> None:
    folder = Path(os.getenv("DOC_PATH", "./my-docs")) / subdir
    folder.mkdir(parents=True, exist_ok=True)
    # Not .md until complete, so a research run never reads half a note.
    handle, temporary = tempfile.mkstemp(dir=folder, suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(content)
        os.replace(temporary, folder / name)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _reason(exc: BaseException) -> str:
    """What went wrong, from inside the wrapper the MCP client puts round it."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return f"{type(exc).__name__}: {exc}"


def refresh(katailyst_url: str, katailyst_token: str | None) -> bool:
    """Rewrite both notes. True when neither source failed."""
    ok = True
    try:
        pages = fetch_site_pages()
        if not pages:
            raise ValueError("the sitemap listed no pages")
        _write("recruiting", "content-inventory.md", render_site_pages(pages, _today()))
        logger.info("Live notes: %d nursingmastery.com pages", len(pages))
    except Exception as exc:  # noqa: BLE001 - the note on disk stays
        ok = False
        logger.warning("Live notes: page list not refreshed: %s", _reason(exc))
    if not katailyst_token:
        logger.info("Live notes: no Katailyst token, so no nurse posts")
        return ok
    try:
        posts = fetch_nurse_posts(katailyst_url, katailyst_token)
        if not posts:
            raise ValueError("Katailyst's list held no listening posts")
        _write("audience", "this-week.md", render_nurse_posts(posts, _today()))
        logger.info("Live notes: %d nurse posts", len(posts))
    except Exception as exc:  # noqa: BLE001 - the note on disk stays
        ok = False
        logger.warning("Live notes: nurse posts not refreshed: %s", _reason(exc))
    return ok


def start(
    stop: threading.Event, katailyst_url: str, katailyst_token: Callable[[], str | None]
) -> threading.Thread:
    """Refresh now and then daily, sooner after a failure, until ``stop``.

    The token is asked for each time, because one read at start is out of date
    by the next day.
    """

    def loop() -> None:
        while not stop.is_set():
            ok = refresh(katailyst_url, katailyst_token())
            stop.wait(REFRESH_SECONDS if ok else RETRY_SECONDS)

    thread = threading.Thread(target=loop, name="hlt-live-notes", daemon=True)
    thread.start()
    return thread
