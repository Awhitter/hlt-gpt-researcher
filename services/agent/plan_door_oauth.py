"""Browser PKCE OAuth add-seat flow for the Render Plan Door.

Lets Katailyst's admin UI (``katailyst.com/admin/keys``) sign in a new ChatGPT OAuth seat
without shell access or a server restart. Matches Hermes' pinned ``openai-codex`` OAuth
constants (``hermes_cli/auth.py`` at ``29112bef``) and delegates atomic ``auth.json``
persistence to ``plan_door_auth_store.py``.

Security invariants:
- Never returns or logs ``code_verifier``, ``access_token``, ``refresh_token``, ``id_token``,
  authorization ``code``, or user email claims.
- Token exchange ALWAYS posts to the pinned OpenAI token URL with ``follow_redirects=False``
  and uses the server-stored ``redirect_uri`` from ``/plan/v1/oauth/start``.
- Pending PKCE challenges are bounded (max 32), expire after 15 minutes, are matched with
  constant-time comparisons, and are consumed atomically on exchange.
"""

import base64
import hashlib
import hmac
import importlib.util
import ipaddress
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger("plan_door")


def _load_auth_store_module() -> Any:
    existing = sys.modules.get("plan_door_auth_store")
    if existing is not None:
        return existing
    try:
        import plan_door_auth_store  # type: ignore[import-not-found]

        return plan_door_auth_store
    except ImportError:
        sibling = Path(__file__).resolve().with_name("plan_door_auth_store.py")
        spec = importlib.util.spec_from_file_location("plan_door_auth_store", sibling)
        if spec is None or spec.loader is None:
            raise
        module = importlib.util.module_from_spec(spec)
        sys.modules["plan_door_auth_store"] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop("plan_door_auth_store", None)
            raise
        return module


_auth_store = _load_auth_store_module()
AuthStoreError = _auth_store.AuthStoreError
CODEX_BASE_URL = _auth_store.CODEX_BASE_URL
PROVIDER = _auth_store.PROVIDER
SOURCE_MANUAL_DEVICE_CODE = _auth_store.SOURCE_MANUAL_DEVICE_CODE
default_auth_file_path = _auth_store.default_auth_file_path
extract_chatgpt_account_id = _auth_store.extract_chatgpt_account_id
upsert_codex_seat = _auth_store.upsert_codex_seat

# Pinned from Hermes (`hermes_cli/auth.py`) and OpenAI Codex CLI (`codex-rs/login`).
OAUTH_ISSUER = "https://auth.openai.com"
OAUTH_AUTHORIZE_URL = f"{OAUTH_ISSUER}/oauth/authorize"
OAUTH_TOKEN_URL = f"{OAUTH_ISSUER}/oauth/token"
OAUTH_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
OAUTH_DEFAULT_REDIRECT_URI = "http://localhost:1455/auth/callback"
OAUTH_SCOPES = "openid profile email offline_access"
OAUTH_ORIGINATOR = "codex_cli_rs"
OAUTH_USER_AGENT = "hermes-cli/plan-door"
OAUTH_ALLOWED_REDIRECT_HOSTS_ENV = "HLT_PLAN_DOOR_OAUTH_REDIRECT_HOSTS"

OAUTH_CHALLENGE_TTL_SECONDS = 15 * 60.0
OAUTH_MAX_PENDING = 32
OAUTH_EXCHANGE_TIMEOUT = httpx.Timeout(20.0, connect=10.0)

_MAX_START_BODY_BYTES = 8 * 1024
_MAX_EXCHANGE_BODY_BYTES = 16 * 1024
_MAX_REDIRECT_URI_CHARS = 512
_MAX_LABEL_CHARS = 120
_MAX_STATE_CHARS = 256
_MAX_CALLBACK_CHARS = 4096
_CONTROL_OR_WHITESPACE_RE = re.compile(r"[\x00-\x20\x7f]")
_CONTROL_ONLY_RE = re.compile(r"[\x00-\x1f\x7f]")
_SAFE_ERROR_CODE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$"
)
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_RESERVED_HTTPS_SUFFIXES = (".localhost", ".local", ".internal", ".arpa", ".localdomain")


class OAuthFlowError(Exception):
    """Structured error mapped into ``PlanDoorError`` by ``plan_door.py``."""

    def __init__(self, status: int, kind: str, message: str):
        super().__init__(message)
        self.status = status
        self.kind = kind
        self.message = message


@dataclass(frozen=True)
class PendingChallenge:
    state: str
    code_verifier: str
    redirect_uri: str
    mode: str
    label: str | None
    created_at_mono: float
    expires_at_mono: float
    expires_at_iso: str


def _pkce_verifier() -> str:
    """RFC 7636 verifier: 64 random bytes -> 86 URL-safe base64 chars (512 bits)."""
    return secrets.token_urlsafe(64)


def pkce_challenge_s256(code_verifier: str) -> str:
    """RFC 7636 S256 challenge: BASE64URL-ENCODE(SHA256(ASCII(code_verifier)))."""
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _clean_label(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise OAuthFlowError(400, "invalid_request", "label must be a string")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > _MAX_LABEL_CHARS or _CONTROL_ONLY_RE.search(cleaned):
        raise OAuthFlowError(400, "invalid_request", "label must be 1-120 printable characters")
    return cleaned


def _allowed_https_hosts(env: Mapping[str, str] | None = None) -> frozenset[str] | None:
    raw = ((env if env is not None else os.environ).get(OAUTH_ALLOWED_REDIRECT_HOSTS_ENV) or "").strip()
    if not raw:
        return None
    hosts = frozenset(part.strip().lower() for part in raw.split(",") if part.strip())
    return hosts or None


def _is_ip_literal(hostname: str) -> bool:
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        return False


def validate_redirect_uri(
    raw_uri: Any,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Validate optional ``redirectUri`` and return ``(canonical_uri, mode)``."""
    if raw_uri is None:
        return OAUTH_DEFAULT_REDIRECT_URI, "paste_redirect_url"
    if not isinstance(raw_uri, str):
        raise OAuthFlowError(400, "invalid_redirect_uri", "redirectUri must be a string")
    uri = raw_uri.strip()
    if not uri:
        return OAUTH_DEFAULT_REDIRECT_URI, "paste_redirect_url"
    if len(uri) > _MAX_REDIRECT_URI_CHARS or _CONTROL_OR_WHITESPACE_RE.search(uri):
        raise OAuthFlowError(400, "invalid_redirect_uri", "redirectUri contains invalid characters")

    parsed = urllib.parse.urlsplit(uri)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise OAuthFlowError(400, "invalid_redirect_uri", "redirectUri must use http (loopback) or https")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise OAuthFlowError(400, "invalid_redirect_uri", "redirectUri must not contain credentials")
    if parsed.query or parsed.fragment:
        raise OAuthFlowError(400, "invalid_redirect_uri", "redirectUri must not include query or fragment")
    if not parsed.path or not parsed.path.startswith("/"):
        raise OAuthFlowError(400, "invalid_redirect_uri", "redirectUri must include a path")
    try:
        port = parsed.port
    except ValueError as exc:
        raise OAuthFlowError(400, "invalid_redirect_uri", "redirectUri has an invalid port") from exc
    if port is not None and not (1 <= port <= 65535):
        raise OAuthFlowError(400, "invalid_redirect_uri", "redirectUri has an invalid port")

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise OAuthFlowError(400, "invalid_redirect_uri", "redirectUri must include a hostname")

    if scheme == "http":
        if hostname not in _LOOPBACK_HOSTS:
            raise OAuthFlowError(
                400,
                "invalid_redirect_uri",
                "http redirectUri is only allowed for loopback hosts (localhost or 127.0.0.1)",
            )
        return uri, "paste_redirect_url"

    if (
        hostname in _LOOPBACK_HOSTS
        or _is_ip_literal(hostname)
        or any(hostname.endswith(suffix) for suffix in _RESERVED_HTTPS_SUFFIXES)
        or not _HOSTNAME_RE.match(hostname)
    ):
        raise OAuthFlowError(400, "invalid_redirect_uri", "https redirectUri must use a public hostname")
    allowed_hosts = _allowed_https_hosts(env)
    if allowed_hosts is not None and hostname not in allowed_hosts:
        raise OAuthFlowError(
            400, "invalid_redirect_uri", "redirectUri host is not on the configured allowlist"
        )
    return uri, "direct_callback"


def build_authorize_url(*, redirect_uri: str, code_challenge: str, state: str) -> str:
    """Build OpenAI Codex's PKCE S256 authorization URL."""
    query = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": OAUTH_CLIENT_ID,
            "redirect_uri": redirect_uri,
            "scope": OAUTH_SCOPES,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": state,
            "id_token_add_organizations": "true",
            "codex_cli_simplified_flow": "true",
            "originator": OAUTH_ORIGINATOR,
        }
    )
    return f"{OAUTH_AUTHORIZE_URL}?{query}"


def parse_callback_url_or_code(raw: Any) -> tuple[str, str | None]:
    """Extract ``(authorization_code, callback_state_or_none)`` from a pasted URL or raw code."""
    if not isinstance(raw, str):
        raise OAuthFlowError(400, "invalid_request", "callbackUrlOrCode is required")
    text = raw.strip()
    if not text:
        raise OAuthFlowError(400, "invalid_request", "callbackUrlOrCode is required")
    if len(text) > _MAX_CALLBACK_CHARS or _CONTROL_ONLY_RE.search(text):
        raise OAuthFlowError(400, "invalid_request", "callbackUrlOrCode is invalid")

    looks_like_url_or_query = (
        "://" in text
        or "?" in text
        or text.startswith(("code=", "error=", "state="))
        or "&code=" in text
        or "&error=" in text
    )
    if not looks_like_url_or_query:
        if _CONTROL_OR_WHITESPACE_RE.search(text):
            raise OAuthFlowError(400, "invalid_request", "authorization code contains whitespace")
        return text, None

    if "://" in text:
        parsed = urllib.parse.urlsplit(text)
        query_str = parsed.query
        if not query_str and parsed.fragment and ("code=" in parsed.fragment or "error=" in parsed.fragment):
            query_str = parsed.fragment
    elif "?" in text:
        query_str = text.split("?", 1)[1].split("#", 1)[0]
    else:
        query_str = text.split("#", 1)[0]

    params = urllib.parse.parse_qs(query_str, keep_blank_values=False)
    errors = params.get("error")
    if errors:
        raw_err = str(errors[0]).strip()
        safe_err = raw_err if _SAFE_ERROR_CODE_RE.match(raw_err) else "provider_error"
        raise OAuthFlowError(400, "oauth_provider_error", f"OpenAI sign-in returned an error ({safe_err})")

    codes = [value.strip() for value in params.get("code", []) if value.strip()]
    if not codes:
        raise OAuthFlowError(400, "invalid_request", "callback URL did not contain a code parameter")
    if len(codes) > 1:
        raise OAuthFlowError(400, "invalid_request", "callback URL contained multiple code parameters")
    code = codes[0]
    if _CONTROL_OR_WHITESPACE_RE.search(code):
        raise OAuthFlowError(400, "invalid_request", "authorization code is invalid")

    states = [value.strip() for value in params.get("state", []) if value.strip()]
    if len(states) > 1:
        raise OAuthFlowError(400, "invalid_request", "callback URL contained multiple state parameters")
    return code, (states[0] if states else None)


def _safe_provider_error_code(response: httpx.Response) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    raw = payload.get("error")
    if isinstance(raw, dict):
        raw = raw.get("code") or raw.get("type")
    if isinstance(raw, str) and _SAFE_ERROR_CODE_RE.match(raw.strip()):
        return raw.strip()
    return None


class PlanDoorOAuthManager:
    """Manages short-lived PKCE challenges and exchanges OpenAI Codex authorization codes."""

    def __init__(
        self,
        *,
        auth_file_resolver: Callable[[], Path] = default_auth_file_path,
        client_factory: Callable[[], httpx.Client] | None = None,
        mono_clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        env: Mapping[str, str] | None = None,
    ):
        self._auth_file_resolver = auth_file_resolver
        self._client_factory = client_factory or (
            lambda: httpx.Client(timeout=OAUTH_EXCHANGE_TIMEOUT, follow_redirects=False)
        )
        self._mono_clock = mono_clock
        self._wall_clock = wall_clock
        self._env = env
        self._lock = threading.Lock()
        self._pending: dict[str, PendingChallenge] = {}

    def _prune_unlocked(self, now_mono: float) -> None:
        expired = [key for key, item in self._pending.items() if now_mono >= item.expires_at_mono]
        for key in expired:
            del self._pending[key]

    def _find_state_key_unlocked(self, candidate: str) -> str | None:
        matched: str | None = None
        for stored_state in self._pending:
            if hmac.compare_digest(stored_state, candidate):
                matched = stored_state
        return matched

    def start(self, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
        payload = body if isinstance(body, Mapping) else {}
        redirect_uri, mode = validate_redirect_uri(payload.get("redirectUri"), env=self._env)
        label = _clean_label(payload.get("label"))

        verifier = _pkce_verifier()
        challenge = pkce_challenge_s256(verifier)
        state = secrets.token_urlsafe(32)
        now_mono = self._mono_clock()
        expires_mono = now_mono + OAUTH_CHALLENGE_TTL_SECONDS
        expires_iso = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(self._wall_clock() + OAUTH_CHALLENGE_TTL_SECONDS)
        )
        entry = PendingChallenge(
            state=state,
            code_verifier=verifier,
            redirect_uri=redirect_uri,
            mode=mode,
            label=label,
            created_at_mono=now_mono,
            expires_at_mono=expires_mono,
            expires_at_iso=expires_iso,
        )
        with self._lock:
            self._prune_unlocked(now_mono)
            while len(self._pending) >= OAUTH_MAX_PENDING:
                oldest_key = min(self._pending, key=lambda key: self._pending[key].created_at_mono)
                del self._pending[oldest_key]
            self._pending[state] = entry

        authorize_url = build_authorize_url(
            redirect_uri=redirect_uri, code_challenge=challenge, state=state
        )
        logger.info("plan door oauth: started browser sign-in flow (mode=%s)", mode)
        return {
            "ok": True,
            "authorizeUrl": authorize_url,
            "state": state,
            "expiresAt": expires_iso,
            "mode": mode,
            "redirectUri": redirect_uri,
        }

    def exchange(self, body: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(body, Mapping):
            raise OAuthFlowError(400, "invalid_request", "the body must be an object")

        raw_state = body.get("state")
        if not isinstance(raw_state, str) or not raw_state.strip():
            raise OAuthFlowError(400, "invalid_request", "state is required")
        state = raw_state.strip()
        if len(state) > _MAX_STATE_CHARS or _CONTROL_OR_WHITESPACE_RE.search(state):
            raise OAuthFlowError(400, "oauth_state_invalid", "sign-in session is invalid or expired")

        code, callback_state = parse_callback_url_or_code(body.get("callbackUrlOrCode"))
        label_override = _clean_label(body.get("label"))

        # Validate CSRF state binding BEFORE consuming the active PKCE challenge so an accidental
        # paste from another tab fails safely without breaking the active sign-in session.
        if callback_state is not None and not hmac.compare_digest(callback_state, state):
            raise OAuthFlowError(
                400,
                "oauth_state_mismatch",
                "callback state does not match the active sign-in session",
            )

        now_mono = self._mono_clock()
        with self._lock:
            self._prune_unlocked(now_mono)
            matched_key = self._find_state_key_unlocked(state)
            if matched_key is None:
                raise OAuthFlowError(
                    400,
                    "oauth_state_invalid",
                    "sign-in session was not found or has expired; start a fresh sign-in",
                )
            pending = self._pending.pop(matched_key)

        tokens = self._exchange_code_with_openai(
            code=code, redirect_uri=pending.redirect_uri, code_verifier=pending.code_verifier
        )
        final_label = label_override if label_override is not None else pending.label
        try:
            saved = upsert_codex_seat(
                self._auth_file_resolver(),
                access_token=tokens["access_token"],
                refresh_token=tokens.get("refresh_token"),
                id_token=tokens.get("id_token"),
                expires_in=tokens.get("expires_in"),
                label=final_label,
            )
        except AuthStoreError as exc:
            raise OAuthFlowError(exc.status, exc.kind, exc.message) from exc

        action = "updated" if saved["updated"] else "added"
        logger.info("plan door oauth: %s ChatGPT plan seat (seats=%d)", action, saved["seatCount"])
        return saved

    def _exchange_code_with_openai(
        self, *, code: str, redirect_uri: str, code_verifier: str
    ) -> dict[str, Any]:
        try:
            with self._client_factory() as client:
                response = client.post(
                    OAUTH_TOKEN_URL,
                    headers={
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Accept": "application/json",
                        "User-Agent": OAUTH_USER_AGENT,
                    },
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": redirect_uri,
                        "client_id": OAUTH_CLIENT_ID,
                        "code_verifier": code_verifier,
                    },
                    follow_redirects=False,
                )
        except httpx.HTTPError as exc:
            logger.warning("plan door oauth: token exchange unreachable (%s)", type(exc).__name__)
            raise OAuthFlowError(
                502, "oauth_exchange_unreachable", "could not reach OpenAI to finish sign-in"
            ) from exc

        if response.status_code == 429:
            logger.warning("plan door oauth: token exchange rate-limited (429)")
            raise OAuthFlowError(
                429,
                "oauth_rate_limited",
                "OpenAI is rate-limiting sign-in requests; wait a minute and try again",
            )
        if 300 <= response.status_code < 400:
            logger.warning("plan door oauth: token exchange refused redirect (%s)", response.status_code)
            raise OAuthFlowError(
                502, "oauth_exchange_failed", "OpenAI token endpoint returned an unexpected redirect"
            )
        if 400 <= response.status_code < 500:
            err_code = _safe_provider_error_code(response)
            logger.info(
                "plan door oauth: token exchange rejected (%s, code=%s)",
                response.status_code,
                err_code or "unknown",
            )
            detail = f" ({err_code})" if err_code else ""
            raise OAuthFlowError(
                400,
                "oauth_exchange_rejected",
                f"OpenAI rejected the sign-in code{detail}; start a fresh sign-in",
            )
        if response.status_code != 200:
            logger.warning("plan door oauth: token exchange failed (status=%s)", response.status_code)
            raise OAuthFlowError(
                502,
                "oauth_exchange_failed",
                f"OpenAI sign-in endpoint answered {response.status_code}",
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise OAuthFlowError(
                502, "oauth_exchange_invalid", "OpenAI sign-in returned an unreadable response"
            ) from exc
        if not isinstance(payload, dict):
            raise OAuthFlowError(
                502, "oauth_exchange_invalid", "OpenAI sign-in returned an invalid payload"
            )
        access_token = str(payload.get("access_token") or "").strip()
        if not access_token:
            raise OAuthFlowError(
                502, "oauth_exchange_invalid", "OpenAI sign-in did not return an access token"
            )
        raw_expires = payload.get("expires_in")
        return {
            "access_token": access_token,
            "refresh_token": str(payload.get("refresh_token") or "").strip() or None,
            "id_token": str(payload.get("id_token") or "").strip() or None,
            "expires_in": raw_expires if isinstance(raw_expires, (int, float)) else None,
        }


def install_oauth_routes(
    app: Any,
    *,
    oauth: PlanDoorOAuthManager,
    closed: Callable[[str | None], Any],
    refusal: Callable[[int, str, str], Any],
    accounts_payload: Callable[[], Awaitable[dict[str, Any]]],
    on_seat_saved: Callable[[], None],
) -> None:
    """Register authenticated ``/plan/v1/oauth/start`` and ``/plan/v1/oauth/exchange`` routes."""
    from fastapi import Header, Request
    from fastapi.concurrency import run_in_threadpool
    from fastapi.responses import JSONResponse

    no_store = {"Cache-Control": "no-store"}

    async def _read_json_object(
        request: Request, *, max_bytes: int, allow_empty: bool
    ) -> tuple[dict[str, Any] | None, Any]:
        raw = await request.body()
        if len(raw) > max_bytes:
            return None, refusal(400, "invalid_request", "request body is too large")
        if not raw.strip():
            if allow_empty:
                return {}, None
            return None, refusal(400, "invalid_request", "the body is not JSON")
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None, refusal(400, "invalid_request", "the body is not JSON")
        if not isinstance(parsed, dict):
            return None, refusal(400, "invalid_request", "the body must be an object")
        return parsed, None

    @app.post("/plan/v1/oauth/start")
    async def plan_oauth_start(request: Request, authorization: str | None = Header(default=None)):
        if (shut := closed(authorization)) is not None:
            return shut
        body, err_resp = await _read_json_object(
            request, max_bytes=_MAX_START_BODY_BYTES, allow_empty=True
        )
        if err_resp is not None or body is None:
            return err_resp
        try:
            started_flow = await run_in_threadpool(oauth.start, body)
        except OAuthFlowError as error:
            return refusal(error.status, error.kind, error.message)
        return JSONResponse(started_flow, headers=no_store)

    @app.post("/plan/v1/oauth/exchange")
    async def plan_oauth_exchange(request: Request, authorization: str | None = Header(default=None)):
        if (shut := closed(authorization)) is not None:
            return shut
        body, err_resp = await _read_json_object(
            request, max_bytes=_MAX_EXCHANGE_BODY_BYTES, allow_empty=False
        )
        if err_resp is not None or body is None:
            return err_resp
        try:
            saved = await run_in_threadpool(oauth.exchange, body)
        except OAuthFlowError as error:
            return refusal(error.status, error.kind, error.message)
        on_seat_saved()
        summary = await accounts_payload()
        return JSONResponse(
            {
                "ok": True,
                "added": bool(saved["added"]),
                "updated": bool(saved["updated"]),
                "accountsSummary": summary,
            },
            headers=no_store,
        )
