import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from backend.server import hlt_extensions
from backend.server import hlt_render_identity as identity
from gpt_researcher.mcp.client import MCPClientManager

KATAILYST = "https://katailyst.com/mcp"


@pytest.fixture
def token_file(tmp_path, monkeypatch):
    path = tmp_path / "mongodb-atlas.jwt"
    path.write_text("first\n")
    monkeypatch.setenv(identity.TOKEN_FILE_ENV, str(path))
    monkeypatch.setenv("KATAILYST2_MCP_URL", KATAILYST)
    monkeypatch.setenv("KATAILYST2_MCP_TOKEN", "old-key")
    return path


def _sent(url, auth):
    """The Authorization header each hop received."""
    seen = []

    def answer(request):
        seen.append((request.url.host, request.headers.get("Authorization")))
        if request.url.path == "/moved":
            return httpx.Response(307, headers={"Location": "https://elsewhere.example/mcp"})
        return httpx.Response(200)

    with httpx.Client(transport=httpx.MockTransport(answer), follow_redirects=True) as client:
        client.post(url, auth=auth)
    return seen


def test_a_long_run_keeps_signing_after_render_replaces_the_token(token_file):
    config = hlt_extensions._mcp_config_for_preset("katailyst")
    server = MCPClientManager([config]).convert_configs_to_langchain_format()["katailyst"]

    assert not server.get("headers")
    assert _sent(KATAILYST, server["auth"]) == [("katailyst.com", "Bearer first")]
    token_file.write_text("second")
    assert _sent(KATAILYST, server["auth"]) == [("katailyst.com", "Bearer second")]


@pytest.mark.parametrize(
    "url",
    [
        "http://katailyst.com/mcp",
        "https://katailyst.com.evil.example/mcp",
        "https://katailyst.com@evil.example/mcp",
        "https://katailyst.com:8443/mcp",
        "https://evil.example/katailyst.com",
    ],
)
def test_the_token_goes_to_katailyst_only(token_file, url):
    assert identity.token_for(url) is None
    assert _sent(url, identity.RenderIdentityAuth())[0][1] is None


def test_a_redirect_elsewhere_does_not_carry_the_token(token_file):
    hops = _sent("https://katailyst.com/moved", identity.RenderIdentityAuth())
    assert hops == [("katailyst.com", "Bearer first"), ("elsewhere.example", None)]


def test_another_address_still_uses_the_key(token_file, monkeypatch):
    monkeypatch.setenv("KATAILYST2_MCP_URL", "https://k2.example/mcp")
    config = hlt_extensions._mcp_config_for_preset("katailyst")
    assert config["connection_headers"] == {"Authorization": "Bearer old-key"}
    assert "connection_auth" not in config


def test_an_unreadable_file_falls_back_to_the_key_and_says_so(token_file, caplog):
    token_file.unlink()
    assert hlt_extensions._katailyst_mcp_token() == "old-key"
    assert "Render identity token not read: FileNotFoundError" in caplog.text


def test_a_browser_cannot_ask_for_the_token(token_file):
    sent = {"name": "x", "connection_url": KATAILYST, "connection_auth": "RenderIdentityAuth"}
    server = MCPClientManager([sent]).convert_configs_to_langchain_format()["x"]
    assert "auth" not in server
