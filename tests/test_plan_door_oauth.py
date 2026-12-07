"""Focused unit tests for the Render Plan Door browser PKCE OAuth add-seat API."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import logging
import stat
import sys
import time
import urllib.parse
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1] / "services" / "agent"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


oauth_module = _load_module("plan_door_oauth", SERVICE_DIR / "plan_door_oauth.py")
door_module = _load_module("plan_door_oauth_test_door", SERVICE_DIR / "plan_door.py")

fastapi = pytest.importorskip("fastapi")
testclient = pytest.importorskip("fastapi.testclient")


def make_jwt(
    *,
    exp: float | None = None,
    account_id: str | None = None,
    email: str | None = None,
) -> str:
    claims: dict = {}
    if exp is not None:
        claims["exp"] = int(exp)
    if email is not None:
        claims["email"] = email
        claims["https://api.openai.com/profile"] = {"email": email}
    if account_id is not None:
        claims["https://api.openai.com/auth"] = {
            "chatgpt_account_id": account_id,
            "chatgpt_plan_type": "pro",
        }

    def encode(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode("utf-8")).decode("ascii").rstrip("=")

    return f"{encode({'alg': 'RS256', 'typ': 'JWT'})}.{encode(claims)}.sig"


class AuthFileBackedPool:
    """Minimal Hermes CredentialPool view backed directly by ``auth.json`` on disk."""

    def __init__(self, auth_file: Path):
        self._auth_file = auth_file

    def entries(self):
        if not self._auth_file.exists():
            return []
        store = json.loads(self._auth_file.read_text(encoding="utf-8"))
        rows = (store.get("credential_pool") or {}).get("openai-codex") or []
        return [
            SimpleNamespace(
                id=row["id"],
                label=row.get("label", ""),
                source=row.get("source", "manual:device_code"),
                access_token=row.get("access_token", ""),
                refresh_token=row.get("refresh_token"),
                runtime_api_key=row.get("access_token", ""),
                last_status=row.get("last_status"),
                last_error_reset_at=row.get("last_error_reset_at"),
            )
            for row in rows
            if isinstance(row, dict)
        ]

    def select(self):
        now = time.time()
        for entry in self.entries():
            if entry.last_status == "dead":
                continue
            if entry.last_status == "exhausted" and (
                entry.last_error_reset_at is None or entry.last_error_reset_at > now
            ):
                continue
            return entry
        return None


def _build_test_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    token: str | None = "door-secret",
    token_handler=None,
    codex_handler=None,
    mono_clock=None,
    wall_clock=None,
    env: dict[str, str] | None = None,
    on_accounts_changed=None,
):
    auth_file = tmp_path / "auth.json"
    if token is None:
        monkeypatch.delenv(door_module.TOKEN_ENV, raising=False)
    else:
        monkeypatch.setenv(door_module.TOKEN_ENV, token)

    oauth_requests: list[httpx.Request] = []
    codex_requests: list[httpx.Request] = []

    def default_token_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "access_token": make_jwt(
                    exp=time.time() + 10 * 24 * 3600,
                    account_id="acct_default",
                    email="alec+secret@hltcorp.com",
                ),
                "refresh_token": "rt_secret_default_token",
                "id_token": make_jwt(
                    exp=time.time() + 3600,
                    account_id="acct_default",
                    email="alec+secret@hltcorp.com",
                ),
                "expires_in": 864000,
            },
        )

    def record_oauth(request: httpx.Request) -> httpx.Response:
        oauth_requests.append(request)
        handler = token_handler or default_token_handler
        return handler(request)

    def default_codex_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"models": [{"slug": "gpt-6.2-astra"}]})

    def record_codex(request: httpx.Request) -> httpx.Response:
        codex_requests.append(request)
        handler = codex_handler or default_codex_handler
        return handler(request)

    clock_fn = mono_clock or (lambda: 1000.0)
    wall_fn = wall_clock or (lambda: 1_800_000_000.0)

    door = door_module.PlanDoor(
        pool_loader=lambda: AuthFileBackedPool(auth_file),
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(record_codex)),
        headers_for=lambda tok: {"Authorization": f"Bearer {tok}"},
        to_input=lambda msgs: msgs,
        clamp_effort=lambda effort, _slug: effort,
        clock=clock_fn,
    )
    manager = oauth_module.PlanDoorOAuthManager(
        auth_file_resolver=lambda: auth_file,
        client_factory=lambda: httpx.Client(
            transport=httpx.MockTransport(record_oauth),
            follow_redirects=False,
        ),
        mono_clock=clock_fn,
        wall_clock=wall_fn,
        env=env if env is not None else {},
    )
    app = fastapi.FastAPI()
    door_module.install(
        app,
        door,
        keeper=False,
        oauth_manager=manager,
        on_accounts_changed=on_accounts_changed,
    )
    client = testclient.TestClient(app)
    return SimpleNamespace(
        client=client,
        door=door,
        manager=manager,
        auth_file=auth_file,
        oauth_requests=oauth_requests,
        codex_requests=codex_requests,
        auth={"Authorization": f"Bearer {token}"} if token else {},
    )


def test_oauth_endpoints_require_bearer_auth_and_fail_closed_when_unconfigured(tmp_path, monkeypatch):
    off = _build_test_harness(tmp_path, monkeypatch, token=None)
    assert off.client.post("/plan/v1/oauth/start", json={}).status_code == 503
    assert off.client.post(
        "/plan/v1/oauth/exchange",
        json={"state": "s", "callbackUrlOrCode": "c"},
    ).status_code == 503

    on = _build_test_harness(tmp_path, monkeypatch, token="door-secret")
    for path, payload in (
        ("/plan/v1/oauth/start", {}),
        ("/plan/v1/oauth/exchange", {"state": "s", "callbackUrlOrCode": "c"}),
    ):
        missing = on.client.post(path, json=payload)
        wrong = on.client.post(path, json=payload, headers={"Authorization": "Bearer wrong"})
        not_bearer = on.client.post(path, json=payload, headers={"Authorization": "Basic door-secret"})
        assert missing.status_code == 401
        assert wrong.status_code == 401
        assert not_bearer.status_code == 401
        assert missing.headers.get("cache-control") == "no-store"


def test_oauth_start_returns_pkce_s256_authorize_url_without_leaking_verifier(tmp_path, monkeypatch, caplog):
    harness = _build_test_harness(tmp_path, monkeypatch)
    caplog.set_level(logging.DEBUG, logger="plan_door")

    # Supports empty body as well as JSON object.
    resp = harness.client.post("/plan/v1/oauth/start", headers=harness.auth)
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    data = resp.json()

    assert data["ok"] is True
    assert data["mode"] == "paste_redirect_url"
    assert data["redirectUri"] == oauth_module.OAUTH_DEFAULT_REDIRECT_URI
    assert data["expiresAt"].endswith("Z")
    assert "code_verifier" not in data
    assert "codeVerifier" not in data

    # Verify stored PKCE challenge matches S256(code_verifier) and verifier never leaked.
    pending = harness.manager._pending[data["state"]]
    assert len(pending.code_verifier) >= 43
    assert pending.code_verifier not in resp.text
    assert pending.code_verifier not in caplog.text

    parsed = urllib.parse.urlsplit(data["authorizeUrl"])
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == oauth_module.OAUTH_AUTHORIZE_URL
    params = urllib.parse.parse_qs(parsed.query)
    assert params["response_type"] == ["code"]
    assert params["client_id"] == [oauth_module.OAUTH_CLIENT_ID]
    assert params["redirect_uri"] == [oauth_module.OAUTH_DEFAULT_REDIRECT_URI]
    assert params["scope"] == [oauth_module.OAUTH_SCOPES]
    assert params["code_challenge_method"] == ["S256"]
    assert params["state"] == [data["state"]]
    assert params["id_token_add_organizations"] == ["true"]
    assert params["codex_cli_simplified_flow"] == ["true"]
    assert params["originator"] == [oauth_module.OAUTH_ORIGINATOR]

    expected_challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(pending.code_verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    assert params["code_challenge"] == [expected_challenge]


def test_oauth_start_validates_custom_redirect_uri_modes_and_rejects_unsafe_uris(tmp_path, monkeypatch):
    harness = _build_test_harness(tmp_path, monkeypatch)

    loopback = harness.client.post(
        "/plan/v1/oauth/start",
        json={"redirectUri": "http://127.0.0.1:1457/auth/callback"},
        headers=harness.auth,
    )
    assert loopback.status_code == 200
    assert loopback.json()["mode"] == "paste_redirect_url"
    assert loopback.json()["redirectUri"] == "http://127.0.0.1:1457/auth/callback"

    direct = harness.client.post(
        "/plan/v1/oauth/start",
        json={"redirectUri": "https://katailyst.com/api/admin/plan-door/oauth/callback"},
        headers=harness.auth,
    )
    assert direct.status_code == 200
    assert direct.json()["mode"] == "direct_callback"
    assert direct.json()["redirectUri"] == "https://katailyst.com/api/admin/plan-door/oauth/callback"

    unsafe_uris = [
        "javascript:alert(1)",
        "file:///etc/passwd",
        "http://evil.example/callback",
        "https://user:pass@katailyst.com/callback",
        "https://katailyst.com/callback?extra=1",
        "https://katailyst.com/callback#frag",
        "https://169.254.169.254/latest/meta-data",
        "https://127.0.0.1/callback",
        "https://localhost/callback",
        "https://internal.local/callback",
        "https://service.internal/callback",
        "https://katailyst.com/callback\r\nX-Injected: 1",
    ]
    for bad in unsafe_uris:
        resp = harness.client.post(
            "/plan/v1/oauth/start",
            json={"redirectUri": bad},
            headers=harness.auth,
        )
        assert resp.status_code == 400, f"expected 400 for {bad!r}, got {resp.status_code}"
        assert resp.json()["error"]["type"] == "invalid_redirect_uri"

    # Optional env allowlist pins HTTPS redirect hosts even tighter.
    pinned = _build_test_harness(
        tmp_path,
        monkeypatch,
        env={oauth_module.OAUTH_ALLOWED_REDIRECT_HOSTS_ENV: "katailyst.com,admin.katailyst.com"},
    )
    assert pinned.client.post(
        "/plan/v1/oauth/start",
        json={"redirectUri": "https://katailyst.com/api/callback"},
        headers=pinned.auth,
    ).status_code == 200
    rejected = pinned.client.post(
        "/plan/v1/oauth/start",
        json={"redirectUri": "https://other.example/api/callback"},
        headers=pinned.auth,
    )
    assert rejected.status_code == 400
    assert rejected.json()["error"]["type"] == "invalid_redirect_uri"


def test_oauth_pending_store_is_bounded_to_32_entries(tmp_path, monkeypatch):
    now = [100.0]
    harness = _build_test_harness(tmp_path, monkeypatch, mono_clock=lambda: now[0])

    states: list[str] = []
    for i in range(40):
        now[0] += 1.0
        resp = harness.client.post("/plan/v1/oauth/start", json={}, headers=harness.auth)
        assert resp.status_code == 200
        states.append(resp.json()["state"])

    assert len(harness.manager._pending) == oauth_module.OAUTH_MAX_PENDING == 32
    # Oldest 8 were evicted; newest 32 remain.
    for old_state in states[:8]:
        assert old_state not in harness.manager._pending
    for new_state in states[8:]:
        assert new_state in harness.manager._pending


def test_oauth_exchange_full_url_and_raw_code_writes_hermes_auth_json_and_invalidates_cache(
    tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG, logger="plan_door")
    exp = time.time() + 10 * 24 * 3600
    existing_token = make_jwt(exp=exp, account_id="acct_existing", email="existing@hltcorp.com")
    seat2_access = make_jwt(exp=exp, account_id="acct_seat_two", email="seat2.private@hltcorp.com")
    seat2_refresh = "rt_secret_seat_two_value"
    seat2_id_token = make_jwt(exp=exp, account_id="acct_seat_two", email="seat2.private@hltcorp.com")
    seat3_access = make_jwt(exp=exp, account_id="acct_seat_three", email="seat3.private@hltcorp.com")
    seat3_refresh = "rt_secret_seat_three_value"

    # Pre-seed auth.json with one existing seat and an unrelated provider to verify preservation.
    initial_store = {
        "version": 1,
        "providers": {
            "anthropic": {"api_key": "preserve-me"},
        },
        "credential_pool": {
            "openai-codex": [
                {
                    "id": "aa11bb",
                    "label": "Existing Pro Seat",
                    "auth_type": "oauth",
                    "priority": 0,
                    "source": "manual:device_code",
                    "access_token": existing_token,
                    "refresh_token": "rt_existing",
                    "last_status": None,
                    "last_status_at": None,
                    "last_error_code": None,
                    "last_error_reason": None,
                    "last_error_message": None,
                    "last_error_reset_at": None,
                    "base_url": oauth_module.CODEX_BASE_URL,
                    "last_refresh": "2026-12-01T00:00:00Z",
                    "request_count": 7,
                }
            ],
            "xai-oauth": [{"id": "x1", "label": "grok"}],
        },
    }

    issued = [
        {"access_token": seat2_access, "refresh_token": seat2_refresh, "id_token": seat2_id_token, "expires_in": 864000},
        {"access_token": seat3_access, "refresh_token": seat3_refresh, "expires_in": 864000},
    ]

    def token_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=issued.pop(0))

    changed_calls: list[int] = []
    harness = _build_test_harness(
        tmp_path,
        monkeypatch,
        token_handler=token_handler,
        on_accounts_changed=lambda: changed_calls.append(1),
    )
    harness.auth_file.write_text(json.dumps(initial_store), encoding="utf-8")

    # Populate /models cache before adding seats so we can prove immediate invalidation.
    assert harness.client.get("/plan/v1/models", headers=harness.auth).status_code == 200
    assert len(harness.codex_requests) == 1
    assert harness.door._models_cache is not None

    # 1) Full pasted callback URL flow
    start1 = harness.client.post("/plan/v1/oauth/start", json={"label": "Seat Two"}, headers=harness.auth).json()
    verifier1 = harness.manager._pending[start1["state"]].code_verifier
    pasted_url = f"http://localhost:1455/auth/callback?code=ac_code_two&state={start1['state']}&scope=openid"

    ex1 = harness.client.post(
        "/plan/v1/oauth/exchange",
        json={"state": start1["state"], "callbackUrlOrCode": pasted_url},
        headers=harness.auth,
    )
    assert ex1.status_code == 200
    assert ex1.headers.get("cache-control") == "no-store"
    body1 = ex1.json()
    assert body1["ok"] is True
    assert body1["added"] is True
    assert body1["updated"] is False
    assert body1["accountsSummary"]["signedIn"] == 2
    assert body1["accountsSummary"]["available"] == 2
    assert [a["account"] for a in body1["accountsSummary"]["accounts"]] == [1, 2]
    assert harness.door._models_cache is None
    assert len(changed_calls) == 1

    # Verify exact token POST parameters sent to OpenAI.
    req1 = harness.oauth_requests[0]
    assert str(req1.url) == oauth_module.OAUTH_TOKEN_URL
    form1 = urllib.parse.parse_qs(req1.content.decode("utf-8"))
    assert form1 == {
        "grant_type": ["authorization_code"],
        "code": ["ac_code_two"],
        "redirect_uri": [oauth_module.OAUTH_DEFAULT_REDIRECT_URI],
        "client_id": [oauth_module.OAUTH_CLIENT_ID],
        "code_verifier": [verifier1],
    }

    # Next /models call re-queries Codex with BOTH seats (cache was invalidated).
    assert harness.client.get("/plan/v1/models", headers=harness.auth).status_code == 200
    assert len(harness.codex_requests) == 3  # 1 initial + 2 seats refreshed

    # 2) Raw code flow (plus label override)
    start2 = harness.client.post("/plan/v1/oauth/start", json={}, headers=harness.auth).json()
    verifier2 = harness.manager._pending[start2["state"]].code_verifier
    ex2 = harness.client.post(
        "/plan/v1/oauth/exchange",
        json={"state": start2["state"], "callbackUrlOrCode": "ac_raw_code_three", "label": "Seat Three"},
        headers=harness.auth,
    )
    assert ex2.status_code == 200
    body2 = ex2.json()
    assert body2["ok"] is True
    assert body2["added"] is True
    assert body2["updated"] is False
    assert body2["accountsSummary"]["signedIn"] == 3
    assert body2["accountsSummary"]["available"] == 3
    assert len(changed_calls) == 2

    req2 = harness.oauth_requests[1]
    form2 = urllib.parse.parse_qs(req2.content.decode("utf-8"))
    assert form2["code"] == ["ac_raw_code_three"]
    assert form2["code_verifier"] == [verifier2]

    # Verify on-disk auth.json schema, permissions (0o600), no leftover tmp files, preserved providers.
    mode = stat.S_IMODE(harness.auth_file.stat().st_mode)
    assert mode == 0o600
    assert not list(tmp_path.glob("auth.json.tmp.*"))

    saved_store = json.loads(harness.auth_file.read_text(encoding="utf-8"))
    assert saved_store["providers"]["anthropic"] == {"api_key": "preserve-me"}
    assert saved_store["credential_pool"]["xai-oauth"] == [{"id": "x1", "label": "grok"}]
    codex_entries = saved_store["credential_pool"]["openai-codex"]
    assert len(codex_entries) == 3
    assert codex_entries[0]["id"] == "aa11bb" and codex_entries[0]["request_count"] == 7
    assert codex_entries[1]["source"] == "manual:device_code"
    assert codex_entries[1]["auth_type"] == "oauth"
    assert codex_entries[1]["label"] == "Seat Two"
    assert codex_entries[1]["access_token"] == seat2_access
    assert codex_entries[1]["refresh_token"] == seat2_refresh
    assert codex_entries[1]["priority"] == 1
    assert codex_entries[1]["last_status"] is None
    assert codex_entries[2]["label"] == "Seat Three"
    assert codex_entries[2]["priority"] == 2

    # Zero secret / PII leakage across responses AND logs!
    combined_output = "\n".join([ex1.text, ex2.text, caplog.text])
    for secret in (
        verifier1,
        verifier2,
        seat2_access,
        seat2_refresh,
        seat2_id_token,
        seat3_access,
        seat3_refresh,
        "ac_code_two",
        "ac_raw_code_three",
        "seat2.private@hltcorp.com",
        "seat3.private@hltcorp.com",
        "acct_seat_two",
        "acct_seat_three",
    ):
        assert secret not in combined_output, f"secret leaked: {secret!r}"


def test_oauth_exchange_deduplicates_reauthed_seat_and_revives_dead_and_singleton_entries(
    tmp_path, monkeypatch
):
    exp = time.time() + 10 * 24 * 3600
    old_manual_access = make_jwt(exp=time.time() - 60, account_id="acct_repeat", email="repeat@hltcorp.com")
    new_manual_access = make_jwt(exp=exp, account_id="acct_repeat", email="repeat@hltcorp.com")
    old_singleton_access = make_jwt(exp=time.time() - 60, account_id="acct_singleton", email="single@hltcorp.com")
    new_singleton_access = make_jwt(exp=exp, account_id="acct_singleton", email="single@hltcorp.com")

    initial_store = {
        "version": 1,
        "providers": {
            "openai-codex": {
                "tokens": {"access_token": old_singleton_access, "refresh_token": "rt_single_old"},
                "last_refresh": "2026-11-01T00:00:00Z",
                "auth_mode": "chatgpt",
            }
        },
        "credential_pool": {
            "openai-codex": [
                {
                    "id": "sng001",
                    "label": "Singleton Seat",
                    "auth_type": "oauth",
                    "priority": 0,
                    "source": "device_code",
                    "access_token": old_singleton_access,
                    "refresh_token": "rt_single_old",
                    "last_status": "dead",
                    "last_status_at": 1700000000.0,
                    "last_error_code": 401,
                    "last_error_reason": "refresh_token_reused",
                    "last_error_message": "revoked",
                    "last_error_reset_at": None,
                    "base_url": oauth_module.CODEX_BASE_URL,
                    "request_count": 12,
                },
                {
                    "id": "man002",
                    "label": "Dead Manual Seat",
                    "auth_type": "oauth",
                    "priority": 1,
                    "source": "manual:device_code",
                    "access_token": old_manual_access,
                    "refresh_token": "rt_manual_old",
                    "last_status": "dead",
                    "last_status_at": 1700000000.0,
                    "last_error_code": 401,
                    "last_error_reason": "invalid_grant",
                    "last_error_message": "revoked",
                    "last_error_reset_at": None,
                    "failure_reason": "billing",
                    "base_url": oauth_module.CODEX_BASE_URL,
                    "request_count": 4,
                },
            ]
        },
    }

    responses = [
        {"access_token": new_manual_access, "refresh_token": "rt_manual_new", "expires_in": 864000},
        {"access_token": new_singleton_access, "refresh_token": "rt_single_new", "expires_in": 864000},
    ]
    harness = _build_test_harness(
        tmp_path,
        monkeypatch,
        token_handler=lambda _r: httpx.Response(200, json=responses.pop(0)),
    )
    harness.auth_file.write_text(json.dumps(initial_store), encoding="utf-8")

    # Re-auth dead manual seat: updates in place, clears dead status, preserves id/priority/singleton.
    st1 = harness.client.post("/plan/v1/oauth/start", json={}, headers=harness.auth).json()["state"]
    r1 = harness.client.post(
        "/plan/v1/oauth/exchange",
        json={"state": st1, "callbackUrlOrCode": f"localhost:1455/auth/callback?code=c1&state={st1}"},
        headers=harness.auth,
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["ok"] is True and d1["added"] is False and d1["updated"] is True
    assert d1["accountsSummary"]["signedIn"] == 2
    assert d1["accountsSummary"]["available"] == 1
    assert [a["state"] for a in d1["accountsSummary"]["accounts"]] == ["signed_out", "ready"]

    store_mid = json.loads(harness.auth_file.read_text(encoding="utf-8"))
    # Singleton was untouched when updating independent manual seat!
    assert store_mid["providers"]["openai-codex"]["tokens"]["access_token"] == old_singleton_access
    man_entry = store_mid["credential_pool"]["openai-codex"][1]
    assert man_entry["id"] == "man002"
    assert man_entry["priority"] == 1
    assert man_entry["label"] == "Dead Manual Seat"
    assert man_entry["access_token"] == new_manual_access
    assert man_entry["refresh_token"] == "rt_manual_new"
    assert man_entry["last_status"] is None
    assert man_entry["last_error_reason"] is None
    assert "failure_reason" not in man_entry

    # Re-auth singleton seat: updates BOTH pool row AND providers.openai-codex in lockstep!
    st2 = harness.client.post("/plan/v1/oauth/start", json={}, headers=harness.auth).json()["state"]
    r2 = harness.client.post(
        "/plan/v1/oauth/exchange",
        json={"state": st2, "callbackUrlOrCode": f"?code=c2&state={st2}"},
        headers=harness.auth,
    )
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["ok"] is True and d2["added"] is False and d2["updated"] is True
    assert d2["accountsSummary"]["signedIn"] == 2
    assert d2["accountsSummary"]["available"] == 2

    store_after = json.loads(harness.auth_file.read_text(encoding="utf-8"))
    assert store_after["providers"]["openai-codex"]["tokens"]["access_token"] == new_singleton_access
    assert store_after["providers"]["openai-codex"]["tokens"]["refresh_token"] == "rt_single_new"
    sng_entry = store_after["credential_pool"]["openai-codex"][0]
    assert sng_entry["id"] == "sng001"
    assert sng_entry["last_status"] is None


def test_oauth_exchange_rejects_state_mismatch_expiry_replay_and_malformed_callbacks(tmp_path, monkeypatch):
    now = [1000.0]
    harness = _build_test_harness(tmp_path, monkeypatch, mono_clock=lambda: now[0])

    # Unknown state
    unknown = harness.client.post(
        "/plan/v1/oauth/exchange",
        json={"state": "never-started", "callbackUrlOrCode": "ac_123"},
        headers=harness.auth,
    )
    assert unknown.status_code == 400
    assert unknown.json()["error"]["type"] == "oauth_state_invalid"

    # State mismatch in pasted URL fails WITHOUT consuming the valid pending challenge!
    st = harness.client.post("/plan/v1/oauth/start", json={}, headers=harness.auth).json()["state"]
    mismatch = harness.client.post(
        "/plan/v1/oauth/exchange",
        json={
            "state": st,
            "callbackUrlOrCode": "http://localhost:1455/auth/callback?code=ac_123&state=wrong-state",
        },
        headers=harness.auth,
    )
    assert mismatch.status_code == 400
    assert mismatch.json()["error"]["type"] == "oauth_state_mismatch"
    assert harness.oauth_requests == []

    # Provider error callback URL fails cleanly without consuming valid pending challenge.
    provider_err = harness.client.post(
        "/plan/v1/oauth/exchange",
        json={
            "state": st,
            "callbackUrlOrCode": f"http://localhost:1455/auth/callback?error=access_denied&state={st}",
        },
        headers=harness.auth,
    )
    assert provider_err.status_code == 400
    assert provider_err.json()["error"]["type"] == "oauth_provider_error"

    # Parameter pollution (duplicate code/state) rejected.
    dup = harness.client.post(
        "/plan/v1/oauth/exchange",
        json={
            "state": st,
            "callbackUrlOrCode": f"http://localhost:1455/auth/callback?code=a&code=b&state={st}",
        },
        headers=harness.auth,
    )
    assert dup.status_code == 400

    # Correct paste now succeeds!
    ok = harness.client.post(
        "/plan/v1/oauth/exchange",
        json={
            "state": st,
            "callbackUrlOrCode": f"http://localhost:1455/auth/callback?code=ac_good&state={st}",
        },
        headers=harness.auth,
    )
    assert ok.status_code == 200

    # Replay of the consumed state is rejected!
    replay = harness.client.post(
        "/plan/v1/oauth/exchange",
        json={"state": st, "callbackUrlOrCode": "ac_good"},
        headers=harness.auth,
    )
    assert replay.status_code == 400
    assert replay.json()["error"]["type"] == "oauth_state_invalid"

    # Expired challenge (after 15 minutes) is rejected!
    st_exp = harness.client.post("/plan/v1/oauth/start", json={}, headers=harness.auth).json()["state"]
    now[0] += oauth_module.OAUTH_CHALLENGE_TTL_SECONDS + 1.0
    expired = harness.client.post(
        "/plan/v1/oauth/exchange",
        json={"state": st_exp, "callbackUrlOrCode": "ac_late"},
        headers=harness.auth,
    )
    assert expired.status_code == 400
    assert expired.json()["error"]["type"] == "oauth_state_invalid"


def test_oauth_exchange_handles_upstream_errors_redirects_and_corrupt_auth_store(tmp_path, monkeypatch):
    # 1) OpenAI 400 invalid_grant
    h400 = _build_test_harness(
        tmp_path / "case400",
        monkeypatch,
        token_handler=lambda _r: httpx.Response(400, json={"error": "invalid_grant", "error_description": "secret"}),
    )
    (tmp_path / "case400").mkdir()
    st = h400.client.post("/plan/v1/oauth/start", json={}, headers=h400.auth).json()["state"]
    r = h400.client.post("/plan/v1/oauth/exchange", json={"state": st, "callbackUrlOrCode": "c"}, headers=h400.auth)
    assert r.status_code == 400
    assert r.json()["error"]["type"] == "oauth_exchange_rejected"
    assert "invalid_grant" in r.json()["error"]["message"]
    assert "secret" not in r.text

    # 2) OpenAI 429 rate limit
    h429 = _build_test_harness(
        tmp_path / "case429",
        monkeypatch,
        token_handler=lambda _r: httpx.Response(429, json={"error": "too_many_requests"}),
    )
    (tmp_path / "case429").mkdir()
    st = h429.client.post("/plan/v1/oauth/start", json={}, headers=h429.auth).json()["state"]
    r = h429.client.post("/plan/v1/oauth/exchange", json={"state": st, "callbackUrlOrCode": "c"}, headers=h429.auth)
    assert r.status_code == 429
    assert r.json()["error"]["type"] == "oauth_rate_limited"

    # 3) Unexpected 302 redirect is refused (never followed)
    h302 = _build_test_harness(
        tmp_path / "case302",
        monkeypatch,
        token_handler=lambda _r: httpx.Response(302, headers={"Location": "https://evil.example/steal"}),
    )
    (tmp_path / "case302").mkdir()
    st = h302.client.post("/plan/v1/oauth/start", json={}, headers=h302.auth).json()["state"]
    r = h302.client.post("/plan/v1/oauth/exchange", json={"state": st, "callbackUrlOrCode": "c"}, headers=h302.auth)
    assert r.status_code == 502
    assert r.json()["error"]["type"] == "oauth_exchange_failed"
    assert len(h302.oauth_requests) == 1

    # 4) Network timeout -> 502 oauth_exchange_unreachable
    def raise_timeout(_r):
        raise httpx.ConnectTimeout("timed out")

    h_net = _build_test_harness(tmp_path / "casenet", monkeypatch, token_handler=raise_timeout)
    (tmp_path / "casenet").mkdir()
    st = h_net.client.post("/plan/v1/oauth/start", json={}, headers=h_net.auth).json()["state"]
    r = h_net.client.post("/plan/v1/oauth/exchange", json={"state": st, "callbackUrlOrCode": "c"}, headers=h_net.auth)
    assert r.status_code == 502
    assert r.json()["error"]["type"] == "oauth_exchange_unreachable"

    # 5) Corrupt existing auth.json fails closed and leaves the file untouched!
    corrupt_dir = tmp_path / "corrupt"
    corrupt_dir.mkdir()
    h_corrupt = _build_test_harness(corrupt_dir, monkeypatch)
    h_corrupt.auth_file.write_text("{broken json", encoding="utf-8")
    st = h_corrupt.client.post("/plan/v1/oauth/start", json={}, headers=h_corrupt.auth).json()["state"]
    r = h_corrupt.client.post(
        "/plan/v1/oauth/exchange",
        json={"state": st, "callbackUrlOrCode": "c"},
        headers=h_corrupt.auth,
    )
    assert r.status_code == 500
    assert r.json()["error"]["type"] == "auth_store_corrupt"
    assert h_corrupt.auth_file.read_text(encoding="utf-8") == "{broken json"

    # 6) Malformed credential_pool type fails closed without clobbering file
    bad_pool_dir = tmp_path / "badpool"
    bad_pool_dir.mkdir()
    h_bad = _build_test_harness(bad_pool_dir, monkeypatch)
    h_bad.auth_file.write_text('{"version": 1, "credential_pool": "corrupt"}', encoding="utf-8")
    st = h_bad.client.post("/plan/v1/oauth/start", json={}, headers=h_bad.auth).json()["state"]
    r = h_bad.client.post(
        "/plan/v1/oauth/exchange",
        json={"state": st, "callbackUrlOrCode": "c"},
        headers=h_bad.auth,
    )
    assert r.status_code == 500
    assert r.json()["error"]["type"] == "auth_store_corrupt"
    assert h_bad.auth_file.read_text(encoding="utf-8") == '{"version": 1, "credential_pool": "corrupt"}'

    # 7) Pasting the authorize URL instead of the callback URL fails safely without consuming state
    auth_dir = tmp_path / "authpaste"
    auth_dir.mkdir()
    h_paste = _build_test_harness(auth_dir, monkeypatch)
    started = h_paste.client.post("/plan/v1/oauth/start", json={}, headers=h_paste.auth).json()
    bad_paste = h_paste.client.post(
        "/plan/v1/oauth/exchange",
        json={"state": started["state"], "callbackUrlOrCode": started["authorizeUrl"]},
        headers=h_paste.auth,
    )
    assert bad_paste.status_code == 400
    assert bad_paste.json()["error"]["type"] == "invalid_request"
    # Session is still intact for the real callback URL.
    good_paste = h_paste.client.post(
        "/plan/v1/oauth/exchange",
        json={
            "state": started["state"],
            "callbackUrlOrCode": f"http://localhost:1455/auth/callback?code=ac_after_typo&state={started['state']}",
        },
        headers=h_paste.auth,
    )
    assert good_paste.status_code == 200

    # 8) Oversized request bodies rejected cleanly
    huge = h_paste.client.post(
        "/plan/v1/oauth/start",
        content=b"{" + b" " * (10 * 1024) + b"}",
        headers={**h_paste.auth, "Content-Type": "application/json"},
    )
    assert huge.status_code == 400
    assert huge.json()["error"]["type"] == "invalid_request"


def test_upsert_codex_seat_concurrent_threads_preserve_all_distinct_seats(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    auth_file = tmp_path / "auth.json"
    exp = time.time() + 10 * 24 * 3600

    def add_seat(idx: int):
        return oauth_module.upsert_codex_seat(
            auth_file,
            access_token=make_jwt(exp=exp, account_id=f"acct_concurrent_{idx}"),
            refresh_token=f"rt_concurrent_{idx}",
            label=f"Seat {idx}",
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(add_seat, range(8)))

    assert all(item["added"] is True and item["updated"] is False for item in results)
    store = json.loads(auth_file.read_text(encoding="utf-8"))
    entries = store["credential_pool"]["openai-codex"]
    assert len(entries) == 8
    assert len({entry["id"] for entry in entries}) == 8
    assert sorted(entry["priority"] for entry in entries) == list(range(8))


def test_health_gateway_mounts_plan_door_oauth_routes(monkeypatch):
    # Leave token unset while importing health_gateway so install() does not spawn the background keeper thread.
    monkeypatch.delenv(door_module.TOKEN_ENV, raising=False)
    saved = {
        name: sys.modules.get(name)
        for name in (
            "grounding",
            "render_config",
            "cron_seed",
            "agent_run_ledger",
            "fleet_run_budget",
            "plan_door",
            "plan_door_oauth",
            "plan_door_auth_store",
        )
    }
    try:
        for mod_name in (
            "grounding",
            "render_config",
            "cron_seed",
            "agent_run_ledger",
            "fleet_run_budget",
            "plan_door_auth_store",
            "plan_door_oauth",
            "plan_door",
        ):
            _load_module(mod_name, SERVICE_DIR / f"{mod_name}.py")
        gw = _load_module("hlt_health_gateway_oauth_test", SERVICE_DIR / "health_gateway.py")
        routes = {getattr(route, "path", None) for route in gw.app.routes}
        assert "/plan/v1/oauth/start" in routes
        assert "/plan/v1/oauth/exchange" in routes
        monkeypatch.setenv(door_module.TOKEN_ENV, "gw-door-secret")
        client = testclient.TestClient(gw.app)
        assert client.post("/plan/v1/oauth/start", json={}).status_code == 401
        ok = client.post(
            "/plan/v1/oauth/start",
            json={},
            headers={"Authorization": "Bearer gw-door-secret"},
        )
        assert ok.status_code == 200
        assert ok.json()["ok"] is True
    finally:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous


