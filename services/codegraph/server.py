"""Streamable-HTTP MCP facade over GitNexus CLI for HLT estate repos.

GPT Researcher connects via CODEGRAPH_MCP_URL / CODEGRAPH_MCP_TOKEN.
Tools shell out to `gitnexus query|context|impact|trace|list` so the
structural graph stays the source of truth without embedding GitNexus.
"""
from __future__ import annotations

import functools
import hmac
import json
import logging
import math
import os
import re
import shutil
import subprocess
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import anyio
import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="[%(asctime)s][%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger("hlt-codegraph")

GITNEXUS_HOME = os.getenv("GITNEXUS_HOME", "/data/gitnexus")
REPOS_DIR = os.getenv("REPOS_DIR", "/data/repos")

# Per-entry body cap. 1200 cut the third bullet off the 2026-08-05 entry — the
# one saying the next publish would have failed EVERY save on /onboarding.
BODY_CHARS = 4000
AUTH_TOKEN = os.getenv("CODEGRAPH_MCP_TOKEN") or os.getenv("GITNEXUS_AUTH_TOKEN")
REPO_GITHUB = {
    "hlt-gpt-researcher": "Awhitter/hlt-gpt-researcher",
    "nursing-mastery": "Awhitter/nursing-mastery",
    "scrapervault": "Awhitter/ScraperVault",
    "katailyst2": "Awhitter/katailyst2",
    "mmm2": "Awhitter/MMM2",
    "ebb": "Awhitter/evidence-based-business",
    "design-registry": "Awhitter/Design-registry",
    "hlt-map": "Awhitter/hlt-map",
    "mira": "Awhitter/Mira",
}
_REPO_ALIASES = {
    "the-vault": "scrapervault",
    "evidence-based-business": "ebb",
}
# Every tool only reads checkouts and graphs on this disk. Saying so lets Katailyst's
# MCP door (tool:hlt-codegraph-mcp) run them on its read lane without an approval.
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
INDEX_STALE_HOURS = int(os.getenv("CODEGRAPH_STALE_HOURS", "36"))
# How long one search may work before it says it didn't finish. Callers hang up at about a minute.
SEARCH_SECONDS = int(os.getenv("CODEGRAPH_SEARCH_SECONDS", "40"))
# How many calls of each kind work at once; the rest wait their turn. The plan has
# one CPU, and a graph call starts a Node process.
_AT_ONCE = {"source": 2, "graph": 1}


def _allowed_hosts() -> list[str]:
    configured = os.getenv("MCP_ALLOWED_HOSTS")
    if configured:
        return [host.strip() for host in configured.split(",") if host.strip()]
    port = os.getenv("PORT", "8080")
    hosts = [
        f"127.0.0.1:{port}",
        f"localhost:{port}",
        "127.0.0.1",
        "localhost",
        "0.0.0.0",
    ]
    # Render terminates TLS at the edge and forwards with the public Host
    # header, so the external hostname must be allowed for MCP clients.
    external = os.getenv("RENDER_EXTERNAL_HOSTNAME")
    if external:
        hosts.append(external)
    return hosts


_CHILD_REDACTED_ENV_KEYS = frozenset(
    {
        "CODEGRAPH_MCP_TOKEN",
        "GITNEXUS_AUTH_TOKEN",
        "KATAILYST2_MCP_TOKEN",
        "KATAILYST_MCP_TOKEN",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "SENTRY_DSN",
        "CODEGRAPH_PREBUILT_GRAPH_TOKEN",
        "CODEGRAPH_PREBUILT_GRAPH_URL_TEMPLATE",
    }
)


def _safe_child_env() -> dict[str, str]:
    """Environment for git/gitnexus subprocesses with all service secrets stripped."""
    env = {k: v for k, v in os.environ.items() if k not in _CHILD_REDACTED_ENV_KEYS}
    env["GITNEXUS_HOME"] = GITNEXUS_HOME
    return env


def _run_gitnexus(args: list[str], timeout: int = 120) -> str:
    env = _safe_child_env()
    try:
        completed = subprocess.run(
            ["gitnexus", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
        )
    except FileNotFoundError:
        return json.dumps({"error": "gitnexus CLI not installed"})
    except subprocess.TimeoutExpired:
        return json.dumps({"error": "gitnexus command timed out", "args": args})

    stdout = (completed.stdout or "").strip()
    stderr = (completed.stderr or "").strip()
    if completed.returncode != 0:
        return json.dumps(
            {
                "error": "gitnexus command failed",
                "args": args,
                "stdout": stdout[:4000],
                "stderr": stderr[:4000],
                "code": completed.returncode,
            }
        )
    return stdout or stderr or "{}"


class GitUnfinished(Exception):
    """git ran out of time or failed, which says nothing about whether something exists."""


def _git(repo_path: str, *args: str) -> str | None:
    try:
        return _git_or_unfinished(repo_path, *args)
    except GitUnfinished:
        return None


def _git_or_unfinished(repo_path: str, *args: str) -> str | None:
    """Like `_git`, but a run that takes too long raises instead of reading as "not there"."""
    try:
        completed = subprocess.run(
            ["git", "-C", repo_path, *args],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
            env=_safe_child_env(),
            check=False,
        )
    except subprocess.TimeoutExpired as slow:
        raise GitUnfinished from slow
    except OSError:
        return None
    return completed.stdout.strip() if completed.returncode == 0 else None


def _repo_readiness(repo: str) -> dict[str, Any]:
    path = os.path.join(REPOS_DIR, repo)
    result: dict[str, Any] = {
        "repo": repo,
        "branch": None,
        "commitSha": None,
        "indexedAt": None,
        "mode": "structural",
        "status": "unavailable",
        "error": "Repository clone is missing.",
    }
    if not os.path.isdir(os.path.join(path, ".git")):
        return result
    result["branch"] = _git(path, "branch", "--show-current") or "detached"
    result["commitSha"] = _git(path, "rev-parse", "HEAD")
    indexed_file = Path(path) / ".hlt-indexed-at"
    source_ready_file = Path(path) / ".hlt-source-ready-at"
    error_file = Path(path) / ".hlt-index-error"
    graph_error_file = Path(path) / ".hlt-graph-error"
    try:
        if error_file.exists():
            result["error"] = error_file.read_text(encoding="utf-8").strip()[:500]
            result["status"] = "unavailable"
            return result
    except OSError:
        pass
    try:
        if graph_error_file.exists():
            graph_err = graph_error_file.read_text(encoding="utf-8").strip()[:500]
            if graph_err:
                result["graphError"] = graph_err
    except OSError:
        pass
    # A repo whose graph is frozen but whose code refreshes is a source repo:
    # report the newer source time, and keep the graph's date visible.
    try:
        source_exists = source_ready_file.exists()
        indexed_exists = indexed_file.exists()
        if source_exists and (
            not indexed_exists
            or source_ready_file.stat().st_mtime >= indexed_file.stat().st_mtime
        ):
            if indexed_exists:
                result["structuralIndexedAt"] = indexed_file.read_text(encoding="utf-8").strip() or None
            indexed_file = source_ready_file
            result["mode"] = "source"
        if not indexed_file.exists() or not result["commitSha"]:
            result["error"] = "This repository has not completed an index run."
            return result
        indexed_at = indexed_file.read_text(encoding="utf-8").strip()
    except OSError:
        result["error"] = "Index status changed during read; retry."
        return result
    result["indexedAt"] = indexed_at
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(indexed_at.replace("Z", "+00:00"))
        if age.total_seconds() > INDEX_STALE_HOURS * 3600:
            result["status"] = "partial"
            result["error"] = f"Index is older than {INDEX_STALE_HOURS} hours."
        else:
            result["status"] = "ready"
            result["error"] = None
    except ValueError:
        result["status"] = "partial"
        result["error"] = "Index timestamp is invalid."
    return result


mcp = FastMCP(
    name="HLT Codegraph",
    instructions=(
        "Source and structural code intelligence for HLT estate repos (Mastery "
        "Research, mmm2, katailyst2, ebb, scrapervault, nursing-mastery, "
        "design-registry, hlt-map, mira). Each repo's code refreshes daily; "
        "smaller repos build structural GitNexus graphs sequentially with memory "
        "and timeout guards while large monoliths stay source-only on the 2 GB "
        "plan (or sync prebuilt graphs), so structural answers can be older than "
        "the code (see /readiness structuralIndexedAt and graphError). "
        "For implementation questions, "
        "use search_source to find real files, read_source to inspect the exact "
        "current lines, and cite the returned immutable URLs. Use query/context/"
        "impact/trace for structural analysis. Never guess a path or symbol."
    ),
    streamable_http_path="/mcp",
    transport_security=TransportSecuritySettings(allowed_hosts=_allowed_hosts()),
)


_limiters: dict[str, anyio.CapacityLimiter] = {}


def _tool(kind: str) -> Callable[[Callable[..., str]], Callable[..., str]]:
    """Register a read-only tool that runs beside the event loop, a few at a time.

    FastMCP calls a plain function on the event loop itself. On 24 December 2026 two
    agents sent 27 searches together: they ran one after the other, /health couldn't
    answer in between, and the connection closed on the last 21.
    """

    def register(fn: Callable[..., str]) -> Callable[..., str]:
        @functools.wraps(fn)
        async def beside_the_loop(*args: Any, **kwargs: Any) -> str:
            limiter = _limiters.get(kind)
            if limiter is None:
                limiter = _limiters[kind] = anyio.CapacityLimiter(_AT_ONCE[kind])
            return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs), limiter=limiter)

        mcp.tool(annotations=READ_ONLY)(beside_the_loop)
        return fn

    return register


@_tool("graph")
def list_repos() -> str:
    """List indexed estate repositories available for structural queries."""
    return _run_gitnexus(["list"])


@_tool("graph")
def query(q: str, repo: str | None = None) -> str:
    """Structural graph search; use search_source for exact source evidence."""
    args = ["query", q]
    if repo:
        args.extend(["--repo", repo])
    return _run_gitnexus(args)


_SOURCE_STOPWORDS = {
    "about", "actually", "and", "answer", "are", "available", "can", "current",
    "does", "exactly", "for", "from", "has", "have", "how", "into", "live",
    "not", "nursing", "mastery", "our", "research", "signed", "source", "stored",
    "system", "that", "the", "their", "there", "these", "this", "today", "users",
    "what", "when", "where", "which", "with", "would",
}
_SOURCE_EXCLUDED_PREFIXES = (
    ".",
    "dist/",
    "fixtures/",
    "node_modules/",
    "output/",
    "test/fixtures/",
    "tests/fixtures/",
)


def _repo_key(value: str) -> str:
    key = value.strip().split("/")[-1].lower()
    return _REPO_ALIASES.get(key, key)


def _source_repo_keys(repo: str | None) -> list[str]:
    if repo:
        key = _repo_key(repo)
        return [key] if key in REPO_GITHUB else []
    return sorted(REPO_GITHUB)


def _source_terms(query_text: str) -> list[str]:
    terms: list[str] = []
    for raw in re.findall(r"[A-Za-z][A-Za-z0-9_]{2,}", query_text or ""):
        term = raw.lower()
        if term in _SOURCE_STOPWORDS or term in terms:
            continue
        terms.append(term)
    return terms[:10]


def _source_kind(path: str) -> tuple[str, int]:
    lowered = path.lower()
    if (
        lowered.startswith("docs/plans/")
        or lowered.startswith("docs/superpowers/plans/")
        or "/archive/" in lowered
        or lowered.startswith("archive/")
    ):
        return "planning", 0
    if (
        lowered.startswith(("tests/", "test/"))
        or "/tests/" in lowered
        or "/__tests__/" in lowered
        or re.search(r"\.(?:test|spec)\.[a-z]+$", lowered)
    ):
        return "test", 2
    if ".generated." in lowered or lowered.endswith((".lock", "-lock.json", "-lock.yaml", "_snapshot.json")):
        return "generated", 1
    if lowered.startswith("design/"):
        return "documentation", 1
    if lowered.endswith((".json", ".jsonl", ".csv", ".tsv", ".html", ".svg", ".txt", ".snap")):
        return "data", 1
    if lowered.startswith(("docs/campaigns/", "changelog/")) or lowered in {
        "changelog.md",
        "docs/decisions.md",
    }:
        return "operational_receipt", 2
    if lowered.startswith(
        (
            "app/",
            "backend/",
            "client/",
            "lib/",
            "scripts/proof/",
            "server/",
            "services/",
            "shared/",
        )
    ):
        return "implementation", 3
    if lowered.startswith("docs/") or lowered.endswith((".md", ".mdx")):
        return "documentation", 1
    return "implementation", 3


def _source_excerpt(text: str, terms: list[str], limit: int = 600) -> str:
    """Return the matching part of long generated/source lines, not just the prefix."""
    lowered = text.lower()
    positions = [lowered.find(term) for term in terms if lowered.find(term) >= 0]
    if not positions or len(text) <= limit:
        return text[:limit]
    start = max(min(positions) - 120, 0)
    excerpt = text[start : start + limit]
    if start:
        excerpt = f"…{excerpt[1:]}"
    if start + limit < len(text):
        excerpt = f"{excerpt[:-1]}…"
    return excerpt


# A file's place in the answer: how many of the words meet in one spot, rare ones
# first, times what kind of file it is.
_KIND_WEIGHT = {
    "implementation": 1.0,
    "test": 0.9,
    "operational_receipt": 0.9,
    "documentation": 0.7,
    "data": 0.6,
    "generated": 0.2,
    "planning": 0.2,
}
_LINES_PER_FILE = 2
_SPOT_LINES = 40
_LONG_LINE = 1500


def _settled_head(repo_path: str) -> str | None:
    """The commit the checked-out files belong to, or None while a refresh rewrites them."""
    if os.path.exists(os.path.join(repo_path, ".git", "index.lock")):
        return None
    return _git(repo_path, "rev-parse", "HEAD")


def _files_by_term(repo_path: str, sha: str, terms: list[str], deadline: float) -> dict[str, set[str]]:
    """For each word, the files that hold it at `sha`.

    The checked-out files are three times faster to read than the commit, and they
    are the commit unless the daily refresh is moving them. Then the commit is read.
    """
    if _settled_head(repo_path) == sha:
        found = {term: _files_holding(repo_path, term, deadline) for term in terms}
        if _settled_head(repo_path) == sha:
            return found
    return {term: _files_holding(repo_path, term, deadline, sha) for term in terms}


def _files_holding(repo_path: str, term: str, deadline: float, sha: str | None = None) -> set[str]:
    """The tracked files that hold a word, as checked out or at `sha`.

    One word at a time: git finds a single word in the Vault's 14,700 files in 0.15
    seconds, and seven words together in 5 to 15.
    """
    excluded = [f":(exclude,top){prefix}" for prefix in _SOURCE_EXCLUDED_PREFIXES if prefix != "."]
    try:
        completed = subprocess.run(  # noqa: S603 - fixed program, no shell
            [
                "git", "-C", repo_path, "grep", "-l", "-z", "-I", "-i", "-F", "-e", term, *([sha] if sha else []), "--",
                ".", *excluded, ":(exclude,top,glob).*", ":(exclude,top,glob).*/**",
            ],
            capture_output=True,
            timeout=max(0.1, deadline - time.monotonic()),
            env=_safe_child_env(),
            check=False,
        )
    except subprocess.TimeoutExpired as slow:
        raise GitUnfinished from slow
    except OSError as gone:
        raise GitUnfinished from gone
    if completed.returncode not in (0, 1):  # 1 is git's "nothing matched"
        raise GitUnfinished
    named = f"{sha}:" if sha else ""
    return {
        path.removeprefix(named) for path in completed.stdout.decode("utf-8", errors="replace").split("\0") if path
    }


def _line_texts(repo_path: str, sha: str, paths: list[str], deadline: float) -> dict[str, list[str]]:
    """The lines of each path at `sha`, read in one git process."""
    if not paths:
        return {}
    try:
        completed = subprocess.run(  # noqa: S603 - fixed program, no shell
            ["git", "-C", repo_path, "cat-file", "--batch"],
            input="".join(f"{sha}:{path}\n" for path in paths).encode("utf-8"),
            capture_output=True,
            timeout=max(0.1, deadline - time.monotonic()),
            env=_safe_child_env(),
            check=False,
        )
    except subprocess.TimeoutExpired as slow:
        raise GitUnfinished from slow
    except OSError as gone:
        raise GitUnfinished from gone
    if completed.returncode != 0:
        raise GitUnfinished
    texts: dict[str, list[str]] = {}
    rest, at = completed.stdout, 0
    for path in paths:
        end = rest.find(b"\n", at)
        size = rest[at:end].rsplit(b" ", 1)[-1] if end >= 0 else b""
        if not size.isdigit() or end + 1 + int(size) >= len(rest):  # "missing", or cut short
            raise GitUnfinished
        at = end + 1
        # git counts lines by "\n" alone, so split the same way to keep its numbers.
        texts[path] = rest[at : at + int(size)].decode("utf-8", errors="replace").split("\n")
        at += int(size) + 1
    return texts


def _best_spot(lines: list[str], worth: dict[str, float]) -> tuple[float, list[int]]:
    """Where the most valuable words stand closest together: its worth, and its best lines."""
    held: list[tuple[int, set[str]]] = []
    for number, line in enumerate(lines, start=1):
        lowered = line.lower()
        here = {term for term in worth if term in lowered}
        if here and len(line) > _LONG_LINE:
            # A whole page on one line isn't one spot; count what its excerpt shows.
            shown = _source_excerpt(line, list(here)).lower()
            here = {term for term in here if term in shown}
        if here:
            held.append((number, here))
    best, best_span = 0.0, (0, 0)
    counts: Counter[str] = Counter()
    first = 0
    for last, (number, here) in enumerate(held):
        counts.update(here)
        while number - held[first][0] >= _SPOT_LINES:
            counts.subtract(held[first][1])
            first += 1
        value = sum(worth[term] for term, count in counts.items() if count > 0)
        if value > best:
            best, best_span = value, (first, last + 1)
    spot = held[best_span[0] : best_span[1]]
    spot.sort(key=lambda item: (-sum(worth[term] for term in item[1]), item[0]))
    return best, sorted(number for number, _ in spot[:_LINES_PER_FILE])


def _search_repository(
    repo_key: str, sha: str, terms: list[str], limit: int, deadline: float
) -> tuple[list[dict[str, Any]], int]:
    """The best lines of one repository's best files, and how many files hold any term."""
    repo_path = os.path.join(REPOS_DIR, repo_key)
    held: dict[str, set[str]] = {}
    for term, paths in _files_by_term(repo_path, sha, terms, deadline).items():
        for path in paths:
            held.setdefault(path, set()).add(term)
    for path, words in held.items():
        words.update(term for term in terms if term in path.lower())
    files_with = Counter(term for words in held.values() for term in words)
    worth = {term: math.log(1 + len(held) / count) for term, count in files_with.items()}

    def file_worth(path: str) -> float:
        lowered = path.lower()
        named = sum(worth[term] for term in held[path] if term in lowered)
        return (sum(worth[term] for term in held[path]) + named / 2) * _KIND_WEIGHT[_source_kind(path)[0]]

    likely = sorted(held, key=lambda path: (-file_worth(path), path))[: limit * 3]
    texts = _line_texts(repo_path, sha, likely, deadline)
    ranked = []
    for path in likely:
        together, numbers = _best_spot(texts[path], {term: worth[term] for term in held[path]})
        # A long file holds many words by chance; count most what stands together.
        value = together * _KIND_WEIGHT[_source_kind(path)[0]] + file_worth(path) / 3
        ranked.append((value, path, numbers))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    matches: list[dict[str, Any]] = []
    for value, path, numbers in ranked[:limit]:
        source_kind, authority = _source_kind(path)
        for number in numbers:
            matches.append(
                {
                    "repo": REPO_GITHUB[repo_key],
                    "commitSha": sha,
                    "path": path,
                    "line": number,
                    "text": _source_excerpt(texts[path][number - 1], terms),
                    "score": len(held[path]),
                    "fileTerms": [term for term in terms if term in held[path]],
                    "sourceKind": source_kind,
                    "authority": authority,
                    "worth": value,
                    "url": f"https://github.com/{REPO_GITHUB[repo_key]}/blob/{sha}/{path}#L{number}",
                }
            )
    return matches, len(held)


@_tool("source")
def search_source(query_text: str, repo: str | None = None, limit: int = 20) -> str:
    """Find real tracked source lines and return current immutable permalinks.

    Use this before making implementation claims. Files where the most of your words
    stand close together come first, rare words first; `fileTerms` says which words a
    file holds. Follow promising matches with read_source; do not infer a whole
    behavior from a single matching line. An answer with an `error` never shows that
    something isn't there.
    """
    repo_keys = _source_repo_keys(repo)
    if repo and not repo_keys:
        return json.dumps({"error": "Repository is not in the active HLT index."})
    terms = _source_terms(query_text)
    if not terms:
        return json.dumps({"error": "Search needs at least one specific source term."})
    requested_limit = max(1, min(int(limit), 30))
    matches: list[dict[str, Any]] = []
    repositories: list[dict[str, Any]] = []
    unfinished: list[str] = []
    files_found = 0
    deadline = time.monotonic() + SEARCH_SECONDS
    for repo_key in repo_keys:
        sha = _git(os.path.join(REPOS_DIR, repo_key), "rev-parse", "HEAD")
        if not sha or not re.fullmatch(r"[0-9a-f]{40}", sha):
            unfinished.append(REPO_GITHUB[repo_key])
            continue
        readiness = _repo_readiness(repo_key)
        repositories.append(
            {
                "repo": REPO_GITHUB[repo_key],
                "commitSha": sha,
                "status": readiness.get("status"),
                "indexedAt": readiness.get("indexedAt"),
            }
        )
        try:
            repo_matches, repo_files = _search_repository(repo_key, sha, terms, requested_limit, deadline)
        except GitUnfinished:
            unfinished.append(REPO_GITHUB[repo_key])
            continue
        matches.extend(repo_matches)
        files_found += repo_files
    # Keep a file's lines together, best file first.
    matches.sort(key=lambda item: (-item["worth"], item["repo"], item["path"], item["line"]))
    selected = [{key: value for key, value in item.items() if key != "worth"} for item in matches[:requested_limit]]
    payload: dict[str, Any] = {
        "query": query_text,
        "terms": terms,
        "repositories": repositories,
        "matches": selected,
        "truncated": files_found > len({(item["repo"], item["path"]) for item in selected}),
        "guidance": (
            "Read the relevant file context with read_source before drawing a conclusion. "
            "A planning result describes intent and is not current-state proof; prefer "
            "implementation and operational receipts, and name any conflict."
        ),
    }
    if unfinished:
        payload["unfinished"] = unfinished
        payload["error"] = (
            f"The search of {', '.join(unfinished)} didn't finish, so nothing here shows that something is missing there. "
            "Try again, with fewer and rarer words."
        )
    if len(repositories) == 1:
        payload["commitSha"] = repositories[0]["commitSha"]
    return json.dumps(payload)


@_tool("source")
def read_source(
    repo: str,
    path: str,
    start_line: int = 1,
    end_line: int | None = None,
) -> str:
    """Read bounded, numbered lines from a real file at the indexed HEAD commit."""
    repo_key = _repo_key(repo)
    if repo_key not in REPO_GITHUB:
        return json.dumps({"error": "Repository is not in the active HLT index."})
    relative = path.strip().lstrip("/")
    if not relative or ".." in Path(relative).parts:
        return json.dumps({"error": "Invalid repository path."})
    repo_path = os.path.join(REPOS_DIR, repo_key)
    sha = _git(repo_path, "rev-parse", "HEAD") or ""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        return json.dumps({"error": "Repository HEAD is unavailable."})
    try:
        content = _git_or_unfinished(repo_path, "show", f"{sha}:{relative}")
    except GitUnfinished:
        return json.dumps({"error": "Reading this file took too long. That doesn't mean it is missing; try again."})
    if content is None:
        return json.dumps({"error": "Source file does not exist at the indexed commit."})
    first = max(1, int(start_line))
    requested_end = int(end_line) if end_line is not None else first + 199
    last = max(first, min(requested_end, first + 239))
    all_lines = content.splitlines()
    last = min(last, len(all_lines))
    numbered = [
        {"line": number, "text": all_lines[number - 1][:1000]}
        for number in range(first, last + 1)
        if number <= len(all_lines)
    ]
    readiness = _repo_readiness(repo_key)
    line_fragment = f"#L{first}" + (f"-L{last}" if last > first else "")
    return json.dumps(
        {
            "repo": REPO_GITHUB[repo_key],
            "commitSha": sha,
            "path": relative,
            "startLine": first,
            "endLine": last,
            "lines": numbered,
            "truncated": requested_end > last,
            "status": readiness.get("status"),
            "indexedAt": readiness.get("indexedAt"),
            "url": f"https://github.com/{REPO_GITHUB[repo_key]}/blob/{sha}/{relative}{line_fragment}",
        }
    )


@_tool("graph")
def context(symbol: str, repo: str | None = None) -> str:
    """360-degree view of a symbol: callers, callees, cluster participation."""
    args = ["context", symbol]
    if repo:
        args.extend(["--repo", repo])
    return _run_gitnexus(args)


@_tool("graph")
def impact(symbol: str, repo: str | None = None) -> str:
    """Blast-radius analysis for a symbol or file."""
    args = ["impact", symbol]
    if repo:
        args.extend(["--repo", repo])
    return _run_gitnexus(args)


@_tool("graph")
def trace(from_symbol: str, to_symbol: str, repo: str | None = None) -> str:
    """Shortest path between two symbols in the call graph."""
    args = ["trace", from_symbol, to_symbol]
    if repo:
        args.extend(["--repo", repo])
    return _run_gitnexus(args)


@_tool("graph")
def repo_overview(repo: str) -> str:
    """Plain-English overview: path on disk plus gitnexus status for one repo."""
    repo_key = _repo_key(repo)
    if repo_key not in REPO_GITHUB:
        return json.dumps({"error": "Repository is not in the active HLT index."})
    path = os.path.join(REPOS_DIR, repo_key)
    status = _run_gitnexus(["status"], timeout=60)
    listing = _run_gitnexus(["list"], timeout=60)
    return json.dumps(
        {
            "repo": repo_key,
            "path": path,
            "exists": os.path.isdir(path),
            "status": status,
            "registry": listing,
            "readiness": _repo_readiness(repo_key),
        }
    )


@_tool("source")
def verify_source_ref(repo: str, path: str, commit_sha: str | None = None) -> str:
    """Verify that a source path exists at an exact commit and return its permalink."""
    repo_key = _repo_key(repo)
    if repo_key not in REPO_GITHUB:
        return json.dumps({"exists": False, "error": "Repository is not in the active HLT index."})
    relative = path.strip().lstrip("/")
    if not relative or ".." in Path(relative).parts:
        return json.dumps({"exists": False, "error": "Invalid repository path."})
    repo_path = os.path.join(REPOS_DIR, repo_key)
    current_sha = _git(repo_path, "rev-parse", "HEAD")
    requested_sha = (commit_sha or current_sha or "").lower()
    if not re.fullmatch(r"[0-9a-f]{40}", requested_sha):
        return json.dumps({"exists": False, "error": "An exact 40-character commit SHA is required."})
    exists = _git(repo_path, "cat-file", "-e", f"{requested_sha}:{relative}") is not None
    readiness = _repo_readiness(repo_key)
    return json.dumps(
        {
            "repo": REPO_GITHUB[repo_key],
            "commitSha": requested_sha,
            "path": relative,
            "exists": exists,
            "indexedAt": readiness.get("indexedAt"),
            "status": readiness.get("status"),
            "url": f"https://github.com/{REPO_GITHUB[repo_key]}/blob/{requested_sha}/{relative}",
        }
    )


@_tool("source")
def recent_changes(
    repo: str, days: int = 14, limit: int = 12, dates: str = ""
) -> str:
    """What actually shipped in a repo recently, in plain language.

    Reads the repo's CHANGELOG.md, which both nursing-mastery and ScraperVault
    keep as dated, thematic prose ("a day that shipped forty PRs gets grouped by
    what actually changed for a nurse") and hold complete with a coverage gate
    that asserts every merged PR appears in it.

    This is a far better answer than Linear for shipped work: these repos merge
    hundreds of PRs a fortnight, while Linear's completed feed is capped and
    ordered by last-touched. Use Linear for what is OPEN, and this for what is
    DONE.

    Returns TWO things, and the difference matters:

    * ``index`` — every entry in the window as ``{date, title}``. Cheap, and
      always complete for the period asked for. Read this first; it is how you
      see the whole fortnight rather than the newest slice of it.
    * ``entries`` — full bodies, for the newest ``limit`` entries or exactly the
      ``dates`` you ask for (comma-separated ``YYYY-MM-DD``).

    Why: this repo's fortnight is ~340KB of prose. Handed all of it, a reader
    takes the top and stops — which is how an agent explained the product from
    three days of a window it had asked fourteen days for, and never mentioned
    that sign-in had moved eight days earlier. The index makes the whole period
    visible at a glance; a second call fetches only the bodies that matter.

    Note the clone here is `--depth=1`, so `git log` has no history — the
    CHANGELOG file is the record, and it is the better one anyway.
    """
    repo_key = _repo_key(repo)
    if repo_key not in REPO_GITHUB:
        return json.dumps({"error": f"Unknown repo {repo!r}.", "known": sorted(REPO_GITHUB)})

    path = os.path.join(REPOS_DIR, repo_key, "CHANGELOG.md")
    if not os.path.isfile(path):
        return json.dumps({"error": f"{repo_key} has no CHANGELOG.md in the indexed clone."})

    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError as error:
        return json.dumps({"error": f"Could not read CHANGELOG.md: {error}"})

    cutoff = (datetime.now(timezone.utc) - timedelta(days=max(days, 1))).strftime("%Y-%m-%d")
    wanted = {d.strip() for d in dates.split(",") if d.strip()}
    index = []
    entries = []
    bodies_truncated = []
    for match in re.finditer(r"^##\s+(\d{4}-\d{2}-\d{2})\s*[-–—]?\s*(.*)$", text, re.M):
        date, title = match.group(1), match.group(2).strip()
        if date < cutoff:
            break  # newest-first, so the first old entry ends the window
        # The index is ALWAYS complete for the window — titles are cheap, and
        # seeing every headline is what stops a reader mistaking the newest
        # slice for the period.
        index.append({"date": date, "title": title})
        take = (date in wanted) if wanted else (len(entries) < limit)
        if not take:
            continue
        body = text[match.end() : text.find("\n## ", match.end())].strip()
        if len(body) > BODY_CHARS:
            bodies_truncated.append(date)
            body = body[:BODY_CHARS]
        entries.append({"date": date, "title": title, "body": body})
    in_window = len(index)

    return json.dumps(
        {
            "repo": repo_key,
            "github": REPO_GITHUB[repo_key],
            # `since` is what was ASKED for. `covers` is what is actually in
            # this payload — they differ the moment `limit` bites, and the gap
            # is the whole bug this reports. Cleo was asked to explain the
            # product, requested 21 days, received the newest 25 entries
            # (three days), and correctly said "8/3-8/5" — while the auth
            # change she needed sat 8 days outside what she was handed. A tool
            # that names a window it did not deliver makes the reader wrong.
            "since": cutoff,
            "covers": {
                "from": entries[-1]["date"] if entries else None,
                "to": entries[0]["date"] if entries else None,
            },
            "index": index,
            "index_complete": True,
            "complete": len(entries) == in_window and not bodies_truncated,
            "entries_in_window": in_window,
            "entries_returned": len(entries),
            "entries_omitted": max(in_window - len(entries), 0),
            "bodies_truncated": bodies_truncated,
            "truncation_note": (
                None
                if len(entries) == in_window and not bodies_truncated
                else (
                    f"`index` lists ALL {in_window} entries since {cutoff} and is "
                    f"complete — read it to see the whole period. Full bodies are "
                    f"included for only {len(entries)} of them"
                    + (f" ({len(bodies_truncated)} cut at {BODY_CHARS} chars)" if bodies_truncated else "")
                    + ". Scan the index, then call again with "
                    f"`dates=\"YYYY-MM-DD,YYYY-MM-DD\"` for the entries that matter. "
                    f"Do NOT describe the bodies you happen to have as the full period."
                )
            ),
            "readiness": _repo_readiness(repo_key),
            "entry_count": len(entries),
            "entries": entries,
        }
    )


@mcp.custom_route("/health", methods=["GET"])
async def health_check(request):  # noqa: ANN001
    """Liveness only. Deliberately says nothing about what we index.

    Render's ipAllowList is 0.0.0.0/0, so this endpoint is world-readable. It
    used to return repo slugs, branches and 40-char commit SHAs for five
    private repositories — a map of the estate, free to anyone who guessed the
    hostname. Index truth moved to /readiness, behind the bearer token.

    It does say, without naming anything, when the index is going stale: the
    disk filled for days in October 2026 while this answered "ok".
    """
    try:
        reason = _index_problem()
    except Exception:  # noqa: BLE001 - liveness must answer even if this check breaks
        reason = "Index health could not be checked; answers may be stale."
    if reason:
        return JSONResponse({"status": "degraded", "service": "hlt-codegraph", "reason": reason})
    return JSONResponse({"status": "ok", "service": "hlt-codegraph"})


def _index_problem() -> str | None:
    """Why answers may be stale, or None. Reads reindex.sh's status line."""
    try:
        free_mb = shutil.disk_usage(REPOS_DIR).free // (1024 * 1024)
    except OSError:
        free_mb = None
    try:
        configured = os.getenv("CODEGRAPH_MIN_FREE_MB") or "1024"
        min_free_mb = int(configured) if re.fullmatch(r"[0-9]+", configured) else 1024
    except ValueError:
        min_free_mb = 1024
    if free_mb is not None and free_mb < min_free_mb:
        return "The index disk is nearly full; answers may be stale."
    try:
        state, stamp, *detail = (Path(REPOS_DIR) / ".hlt-reindex-status").read_text(encoding="utf-8").split()
    except FileNotFoundError:
        return "No completed re-index has been verified; answers may be stale."
    except (OSError, ValueError):
        return "Index health could not be checked; answers may be stale."
    if state == "failed":
        if detail and detail[0] == "github-auth":
            return _github_auth_reason(detail[1:])
        return "The last re-index did not finish; answers may be stale."
    try:
        started = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return "Index health could not be checked; answers may be stale."
    age = datetime.now(timezone.utc) - started
    if state == "running":
        if age > timedelta(hours=3):
            return "The last re-index did not finish; answers may be stale."
        return "A re-index is in progress; freshness has not been verified."
    if state in {"ok", "paused"} and age > timedelta(hours=INDEX_STALE_HOURS):
        return "The last re-index is stale; answers may be stale."
    if state == "paused":
        return _paused_reason(started, detail)
    if state not in {"running", "ok"}:
        return "Index health could not be checked; answers may be stale."
    return None


# Why a repository had no Katailyst token, as reindex.sh records it per repository.
_NO_MINT_REASONS = {
    "unset": "no Katailyst credential is set (KATAILYST2_MCP_TOKEN)",
    "scope": "the Katailyst key lacks the github.token scope (KATAILYST2_MCP_TOKEN)",
    "key-refused": "Katailyst refused the key (KATAILYST2_MCP_TOKEN)",
    "no-answer": "Katailyst did not answer the token request",
    "refused": "Katailyst did not mint a GitHub token",
}


def _github_auth_reason(detail: list[str]) -> str:
    """Why GitHub turned the refresh away. Settings and counts only: /health is public, so no repository names."""
    fields = dict(word.split("=", 1) for word in detail if "=" in word)
    refused = set(fields.get("refused", "").split(","))
    causes = []
    if "katailyst" in refused:
        causes.append("GitHub refused the token Katailyst minted")
    if "github-token" in refused:
        causes.append("GitHub refused GITHUB_TOKEN")
    if "none" in refused:
        causes.append("no GitHub key is set")
    # For each repository GitHub turned away ("slug:source:why:refused"), why it had no Katailyst token.
    whys: Counter[str] = Counter()
    for entry in fields.get("repos", "").split(","):
        parts = entry.split(":")
        if len(parts) == 4 and parts[3] == "refused":
            whys[parts[2]] += 1

    def repositories(count: int) -> str:
        return f"{count} {'repository' if count == 1 else 'repositories'}"

    if whys["not-covered"]:
        causes.append(f"Katailyst refused {repositories(whys['not-covered'])} (not covered by the GitHub App)")
    if whys["outside-app"]:
        causes.append(f"{repositories(whys['outside-app'])} outside Katailyst's GitHub App (another owner)")
    causes.extend(text for why, text in _NO_MINT_REASONS.items() if whys[why])
    if not causes:
        causes.append("GitHub refused the key")
    return f"The last re-index did not finish: {'; '.join(causes)}. Answers may be stale."


def _paused_reason(ran: datetime, detail: list[str]) -> str:
    """The run finished; some repositories sit on CODEGRAPH_SKIP_REPOS. No names: /health is public."""
    count = detail[0] if detail and detail[0].isdigit() else "Some"
    since = ""
    if len(detail) > 1:
        try:
            oldest = datetime.strptime(detail[1], "%Y-%m-%dT%H:%M:%SZ")
            since = f" since {oldest.day} {oldest:%b}"
        except ValueError:  # "never": at least one paused repo has no index yet
            pass
    noun = "repository" if count == "1" else "repositories"
    return (
        f"Daily refresh ran {ran.day} {ran:%b %H:%M} UTC. "
        f"{count} {noun} paused{since}; answers about them are stale."
    )


@mcp.custom_route("/readiness", methods=["GET"])
async def readiness_check(request):  # noqa: ANN001
    """Per-repository index truth. Authenticated (see BearerAuthMiddleware)."""
    return JSONResponse(await anyio.to_thread.run_sync(_readiness))


def _readiness() -> dict[str, Any]:
    repos = []
    if os.path.isdir(REPOS_DIR):
        repos = sorted(
            name
            for name in os.listdir(REPOS_DIR)
            if os.path.isdir(os.path.join(REPOS_DIR, name))
        )
    return {
        "status": "ok",
        "service": "hlt-codegraph",
        "repos": repos,
        "repositories": [_repo_readiness(repo) for repo in REPO_GITHUB],
        "gitnexus_home": GITNEXUS_HOME,
    }


@mcp.custom_route("/verify-source", methods=["POST"])
async def verify_source_route(request: Request) -> JSONResponse:
    """Validate a private repository path through the authenticated checkout."""
    try:
        payload = await request.json()
    except (json.JSONDecodeError, ValueError):
        return JSONResponse({"error": "A JSON body is required."}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "A JSON object is required."}, status_code=400)
    checked = functools.partial(
        verify_source_ref,
        str(payload.get("repo") or ""),
        str(payload.get("path") or ""),
        str(payload.get("commitSha") or "") or None,
    )
    return JSONResponse(json.loads(await anyio.to_thread.run_sync(checked)))


# Only liveness is public. "/" used to be exempt too, which on a
# streamable-HTTP MCP app is a live transport path, not a landing page.
PUBLIC_PATHS = frozenset({"/health"})


def auth_failure(path: str, authorization: str, token: str | None) -> tuple[int, str] | None:
    """Return ``(status, detail)`` when a request must be rejected, else ``None``.

    Split out from the middleware so the decision itself can be tested — this
    is the whole perimeter of the sidecar, and it previously failed open.
    """
    if path in PUBLIC_PATHS:
        return None

    # Fail CLOSED. CODEGRAPH_MCP_TOKEN is `sync: false` in render.yaml, so a
    # blank value is one dashboard slip away — and an unauthenticated tool
    # surface here serves every private repo's source via `gitnexus query`.
    # 503 rather than exiting: a hard exit deploy-loops, where this leaves the
    # instance up and legible.
    if not token:
        return 503, "Service is not configured with an auth token"

    provided = ""
    if authorization.lower().startswith("bearer "):
        provided = authorization[7:].strip()
    # Encode both sides: compare_digest raises TypeError on non-ASCII str,
    # which would turn a 401 into a 500.
    if not hmac.compare_digest(provided.encode("utf-8"), token.encode("utf-8")):
        return 401, "Unauthorized"
    return None


class BearerAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        failure = auth_failure(
            request.url.path, request.headers.get("authorization", ""), AUTH_TOKEN
        )
        if failure is None:
            return await call_next(request)
        status, detail = failure
        if status == 503:
            logger.error("CODEGRAPH_MCP_TOKEN is unset — refusing all authenticated routes")
        return JSONResponse({"detail": detail}, status_code=status)


app = mcp.streamable_http_app()
app.add_middleware(BearerAuthMiddleware)


def run() -> None:
    port = int(os.getenv("PORT", "8080"))
    uvicorn.run("server:app", host="0.0.0.0", port=port, reload=False)


if __name__ == "__main__":
    run()
