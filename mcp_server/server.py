"""Hosted streamable-HTTP MCP server for GPT Researcher."""
from __future__ import annotations

import logging
import os
import threading
from contextlib import asynccontextmanager

import uvicorn
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse

from gpt_researcher.utils.langfuse_observability import get_langfuse_runtime_status
from mcp_server.auth import BearerAuthMiddleware
from mcp_server.automation_research import (
    install_automation_research_route,
    schedule_automation_research_recovery,
)
from mcp_server.tools import register_tools

load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="[%(asctime)s][%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger(__name__)


def _allowed_hosts() -> list[str]:
    configured = os.getenv("MCP_ALLOWED_HOSTS")
    if configured:
        return [host.strip() for host in configured.split(",") if host.strip()]
    port = os.getenv("PORT", "8001")
    return [
        f"127.0.0.1:{port}",
        f"localhost:{port}",
        "127.0.0.1",
        "localhost",
        "0.0.0.0",
        "gpt-researcher-mcp-production.up.railway.app",
        "hlt-research-mcp.onrender.com",
    ]


mcp = FastMCP(
    name="GPT Researcher",
    instructions=(
        "Use GPT Researcher for current web research and for questions about "
        "the HLT estate. Start with quick_search for fast public-web lookups. "
        "Use deep_research for richer source-backed context; its default "
        "scope=\"auto\" automatically pulls in internal context (estate repos "
        "nursing-mastery, ScraperVault, katailyst2, MMM2, EBB; the Katailyst2 "
        "registry; internal metrics; media; nurse audience corpora) when the "
        "query is about it, and stays pure web research when it is not."
    ),
    streamable_http_path="/mcp",
    transport_security=TransportSecuritySettings(allowed_hosts=_allowed_hosts()),
)
register_tools(mcp)
install_automation_research_route(mcp)


@mcp.custom_route("/health", methods=["GET"])
async def health_check(request):  # noqa: D401, ANN001
    return JSONResponse(
        {
            "status": "ok",
            "service": "gpt-researcher-mcp",
            "version": (
                os.getenv("RENDER_GIT_COMMIT")
                or os.getenv("RAILWAY_GIT_COMMIT_SHA")
                or "local"
            )[:7],
            "deploy_marker": os.getenv("HLT_DEPLOY_MARKER", "local"),
            "observability": {
                "langfuse": get_langfuse_runtime_status(),
            },
        }
    )


app = mcp.streamable_http_app()
_streamable_http_lifespan = app.router.lifespan_context


@asynccontextmanager
async def _automation_app_lifespan(application):  # noqa: ANN001
    """Compose boot recovery and the living notes with the transport's own lifespan."""

    from backend.server.hlt_extensions import start_live_notes

    schedule_automation_research_recovery()
    stop_live_notes = threading.Event()
    start_live_notes(stop_live_notes)
    try:
        async with _streamable_http_lifespan(application) as state:
            yield state
    finally:
        stop_live_notes.set()


app.router.lifespan_context = _automation_app_lifespan
app.add_middleware(BearerAuthMiddleware)


def run_server() -> None:
    """Run the MCP app for local `python -m mcp_server.server` use."""

    port = int(os.getenv("PORT", "8001"))
    uvicorn.run("mcp_server.server:app", host="0.0.0.0", port=port, reload=False)


if __name__ == "__main__":
    run_server()
