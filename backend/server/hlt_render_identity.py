"""This service's own identity on Render, used as its Katailyst credential.

Render writes a signed token for the service to a file and replaces it before
it expires (https://render.com/docs/oidc). It does this when
``MONGODB_ATLAS_OIDC_AUDIENCE`` is set. That is the one Render setting that
takes any audience, and MongoDB has no part in it. Katailyst checks the token
and knows the service by its id, so there is no key to keep, copy or renew.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Generator
from pathlib import Path
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)

TOKEN_FILE_ENV = "MONGODB_ATLAS_IDENTITY_TOKEN_FILE"
KATAILYST_HOST = "katailyst.com"


def _may_receive(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.netloc == KATAILYST_HOST


def token_for(url: str) -> str | None:
    """The current token when ``url`` is Katailyst's, read afresh every time."""
    path = os.getenv(TOKEN_FILE_ENV)
    if not path or not _may_receive(url):
        return None
    try:
        return Path(path).read_text(encoding="utf-8").strip() or None
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("Render identity token not read: %s", type(exc).__name__)
        return None


class RenderIdentityAuth(httpx.Auth):
    """Signs each request, so a long research run outlives any one token."""

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        token = token_for(str(request.url))
        if token:
            request.headers["Authorization"] = f"Bearer {token}"
        yield request
