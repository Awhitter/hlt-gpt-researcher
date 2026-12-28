"""The two notes the server refreshes itself: site pages and nurses' posts."""
from __future__ import annotations

import threading

import pytest

from backend.server import hlt_brain, hlt_live_notes as notes, hlt_suggestions

SITEMAPS = {
    f"{notes.SITE}/sitemap.xml": (
        f"<sitemapindex><sitemap><loc>{notes.SITE}/sitemaps/core.xml</loc></sitemap>"
        "<sitemap><loc>https://elsewhere.example/sitemap.xml</loc></sitemap></sitemapindex>"
    ),
    f"{notes.SITE}/sitemaps/core.xml": "<urlset>"
    + "".join(f"<url><loc>{notes.SITE}/articles/a-{n}</loc></url>" for n in range(70))
    + f"<url><loc>{notes.SITE}</loc></url><url><loc>{notes.SITE}/articles/a-1</loc></url></urlset>",
}

LISTENED = {
    "title": "Mistake on\norientation",
    "audience_pain": "I feel awful.\nIs this normal?",
    "why_it_matters": "Source: https://www.reddit.com/r/newgradnurse/comments/1/x/ (score=16)",
    "created_at": "2026-12-28T12:30:48.471Z",
    "demand_json": {
        "provider": "social_listening",
        "sourceLabel": "r/newgradnurse",
        "scoreCount": 16,
        "commentCount": 26,
        "viewCount": None,
    },
}
OUR_PLANNING = {
    "title": "Which nurses are hardest for a named hospital to find?",
    "audience_pain": "Our own planning",
    "created_at": "2026-12-28T12:31:00Z",
    "demand_json": None,
}


@pytest.fixture
def docs(tmp_path, monkeypatch):
    monkeypatch.setenv("DOC_PATH", str(tmp_path))
    return tmp_path


def test_page_list_feeds_the_suggestions():
    pages = notes.fetch_site_pages(SITEMAPS.__getitem__)
    text = notes.render_site_pages(pages, "2026-12-28")

    assert len(pages) == 71
    assert "## articles (70 pages)" in text
    assert "- and 10 more" in text
    chips = hlt_suggestions.from_content_inventory(text)
    assert [chip["id"] for chip in chips] == ["content-gap:articles"]


def test_only_listening_posts_are_kept_newest_first():
    older = {**LISTENED, "title": "Older", "created_at": "2026-12-21T12:30:00Z"}
    posts = notes.nurse_posts({"output": {"items": [older, OUR_PLANNING, LISTENED]}})
    text = notes.render_nurse_posts(posts, "2026-12-28")

    assert OUR_PLANNING["title"] not in text
    assert text.index("Collected 2026-12-28") < text.index("Collected 2026-12-21")
    assert "> I feel awful. Is this normal?" in text
    assert "r/newgradnurse · 16 upvotes, 26 comments · https://www.reddit.com/r/newgradnurse/comments/1/x/" in text


def test_refresh_reaches_the_audience_tab(docs, monkeypatch):
    monkeypatch.setattr(notes, "fetch_site_pages", lambda: [f"{notes.SITE}/pay"])
    monkeypatch.setattr(notes, "fetch_nurse_posts", lambda url, token: [LISTENED])

    assert notes.refresh("https://k2.example/mcp", "token") is True
    payload = hlt_brain.get_brain_audience()
    assert "this-week.md" in [doc["filename"] for doc in payload["documents"]]
    assert "content-inventory.md" in [doc["filename"] for doc in payload["recruiting_documents"]]
    assert not list(docs.rglob("*.tmp"))


def test_a_source_that_fails_leaves_its_note_and_not_the_other(docs, monkeypatch):
    (docs / "audience").mkdir()
    (docs / "audience" / "this-week.md").write_text("last week")
    monkeypatch.setattr(notes, "fetch_site_pages", lambda: [f"{notes.SITE}/pay"])

    def refused(url, token):
        raise RuntimeError("Katailyst refused")

    monkeypatch.setattr(notes, "fetch_nurse_posts", refused)

    assert notes.refresh("https://k2.example/mcp", "token") is False
    assert (docs / "audience" / "this-week.md").read_text() == "last week"
    assert (docs / "recruiting" / "content-inventory.md").exists()


def test_a_refused_key_is_named_in_the_log(docs, monkeypatch, caplog):
    def refused(url, token):
        raise ExceptionGroup("unhandled errors in a TaskGroup", [RuntimeError("401 Unauthorized")])

    monkeypatch.setattr(notes, "fetch_site_pages", lambda: [f"{notes.SITE}/jobs"])
    monkeypatch.setattr(notes, "fetch_nurse_posts", refused)

    assert notes.refresh("https://k2.test/mcp", "token") is False
    assert "401 Unauthorized" in caplog.text


def test_one_unreadable_part_keeps_the_old_page_list():
    def fetch(url):
        if url.endswith("core.xml"):
            raise OSError("down")
        return SITEMAPS[url]

    with pytest.raises(OSError):
        notes.fetch_site_pages(fetch)


def test_the_daily_loop_stops_with_the_server(monkeypatch):
    stop = threading.Event()
    ran = threading.Event()
    seen = []
    monkeypatch.setattr(notes, "refresh", lambda url, token: seen.append(token) or ran.set() or True)
    thread = notes.start(stop, "https://k2.example/mcp", lambda: "read just now")
    assert ran.wait(5)
    assert seen == ["read just now"]
    stop.set()
    thread.join(5)
    assert not thread.is_alive()
