"""MCP server resource routes — global and per-conversation enablement (#2263),
plus the OAuth browser flow for ``auth: "oauth"`` http servers (#36).

One resource module holds the status/toggle models, handlers, and router.
``create_app`` aggregates it alongside the other resource routers. Status is
read from the live registry (a disabled server may exist only as a config, so
the listing merges configured entries the registry has never connected).

The OAuth routes are browser navigation endpoints and stay out of the OpenAPI
schema (``include_in_schema=False``), so the generated API client is unchanged:

- ``GET /api/mcp/oauth/{server}/authorize`` — starts the interactive flow and
  302s to the provider's authorization URL.
- ``GET /api/mcp/oauth/callback`` — receives the provider's redirect and
  resolves the pending flow.
"""

from __future__ import annotations

import asyncio
import html
import json

from fastapi import APIRouter, Request
from pydantic import BaseModel
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse

from .http_auth import _authenticated

# Upper bounds for the browser-facing waits (#36). The authorize route gives
# the SDK's discovery/registration a bounded window to produce the provider's
# URL; the callback route waits briefly for the connect result so the page can
# say connected or why it failed. Both degrade to an explanatory page instead
# of hanging the tab.
_AUTHORIZE_START_TIMEOUT_S = 60.0
_CALLBACK_RESULT_TIMEOUT_S = 10.0


class McpServerInfo(BaseModel):
    name: str
    type: str
    enabled: bool
    status: str
    suppressed: bool
    tool_count: int
    schema_bytes: int


class McpEnabledRequest(BaseModel):
    enabled: bool


class McpSuppressionRequest(BaseModel):
    suppressed: bool


def _server_rows(config, conv_id: str) -> list[dict]:
    """Merge live registry states with configured servers the registry omits."""
    from ..mcp_client import ConnState, get_registry, load_mcp_config
    from ..mcp_suppression import load_suppressed_servers

    registry = get_registry()
    states = registry.servers if registry is not None else {}
    suppressed_names = load_suppressed_servers(config, conv_id) if conv_id else set()
    configs = {cfg.name: cfg for cfg in load_mcp_config(config)}

    rows = []
    for name in sorted(set(states) | set(configs)):
        state = states.get(name)
        cfg = state.config if state is not None else configs[name]
        if state is not None:
            status = state.status.value
            definitions = state.tool_definitions
            tool_count = len(state.tools)
        else:
            status = (ConnState.DISABLED if not cfg.enabled else ConnState.DISCONNECTED).value
            definitions = []
            tool_count = 0
        schema = json.dumps(definitions, ensure_ascii=False, separators=(",", ":"))
        rows.append(
            {
                "name": name,
                "type": cfg.type,
                "enabled": cfg.enabled,
                "status": status,
                "suppressed": bool(conv_id) and name in suppressed_names,
                "tool_count": tool_count,
                "schema_bytes": len(schema.encode("utf-8")),
            }
        )
    return rows


def _find_row(rows: list[dict], server: str) -> dict | None:
    return next((row for row in rows if row["name"] == server), None)


@_authenticated
async def mcp_list_servers(request: Request, username: str) -> JSONResponse:
    """List globally configured MCP servers with status, tools, and payload size."""
    return JSONResponse(_server_rows(request.app.state.config, ""))


@_authenticated
async def mcp_conversation_list_servers(request: Request, username: str) -> JSONResponse:
    """List MCP servers with this conversation's suppression state."""
    conv_id = request.path_params.get("conv_id", "")
    return JSONResponse(_server_rows(request.app.state.config, conv_id))


@_authenticated
async def mcp_set_server_enabled(request: Request, username: str) -> JSONResponse:
    """Enable or disable one MCP server globally, persisted and applied live."""
    from ..mcp_client import get_registry, set_server_enabled_live

    server = request.path_params.get("server", "")
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid request payload"}, status_code=400)
    if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
        return JSONResponse({"error": "enabled (boolean) required"}, status_code=400)

    config = request.app.state.config
    try:
        await set_server_enabled_live(config, get_registry(), server, body["enabled"])
    except KeyError:
        return JSONResponse({"error": f"MCP server '{server}' not found"}, status_code=404)
    except (ValueError, OSError) as exc:
        return JSONResponse({"error": f"could not update MCP config: {exc}"}, status_code=500)

    row = _find_row(_server_rows(config, ""), server)
    return JSONResponse(row)


@_authenticated
async def mcp_set_conversation_suppression(request: Request, username: str) -> JSONResponse:
    """Suppress or restore one server's tools for a single conversation."""
    from ..mcp_suppression import set_server_suppressed

    config = request.app.state.config
    conv_id = request.path_params.get("conv_id", "")
    server = request.path_params.get("server", "")
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid request payload"}, status_code=400)
    if not isinstance(body, dict) or not isinstance(body.get("suppressed"), bool):
        return JSONResponse({"error": "suppressed (boolean) required"}, status_code=400)
    if not conv_id:
        return JSONResponse({"error": "conversation id required"}, status_code=400)

    if _find_row(_server_rows(config, conv_id), server) is None:
        return JSONResponse({"error": f"MCP server '{server}' not found"}, status_code=404)
    set_server_suppressed(config, conv_id, server, body["suppressed"])

    row = _find_row(_server_rows(config, conv_id), server)
    return JSONResponse(row)


mcp_router = APIRouter()

mcp_router.add_api_route(
    "/api/mcp/servers",
    mcp_list_servers,
    methods=["GET"],
    response_model=list[McpServerInfo],
    operation_id="mcp_list_servers",
)
mcp_router.add_api_route(
    "/api/mcp/servers/{server}",
    mcp_set_server_enabled,
    methods=["PATCH"],
    response_model=McpServerInfo,
    operation_id="mcp_set_server_enabled",
    openapi_extra={
        "parameters": [
            {
                "name": "server",
                "in": "path",
                "required": True,
                "schema": {"type": "string"},
            }
        ],
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": McpEnabledRequest.model_json_schema(),
                }
            },
        },
    },
)
mcp_router.add_api_route(
    "/api/conversations/{conv_id}/mcp/servers",
    mcp_conversation_list_servers,
    methods=["GET"],
    response_model=list[McpServerInfo],
    operation_id="mcp_conversation_list_servers",
    openapi_extra={
        "parameters": [
            {
                "name": "conv_id",
                "in": "path",
                "required": True,
                "schema": {"type": "string"},
            }
        ],
    },
)
mcp_router.add_api_route(
    "/api/conversations/{conv_id}/mcp/servers/{server}",
    mcp_set_conversation_suppression,
    methods=["PATCH"],
    response_model=McpServerInfo,
    operation_id="mcp_set_conversation_suppression",
    openapi_extra={
        "parameters": [
            {
                "name": "conv_id",
                "in": "path",
                "required": True,
                "schema": {"type": "string"},
            },
            {
                "name": "server",
                "in": "path",
                "required": True,
                "schema": {"type": "string"},
            },
        ],
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": McpSuppressionRequest.model_json_schema(),
                }
            },
        },
    },
)


# -- OAuth browser flow for http servers (#36) --------------------------------


def _oauth_page(title: str, message: str, status_code: int = 200) -> HTMLResponse:
    """A small standalone HTML page for OAuth browser navigation endpoints."""
    return HTMLResponse(
        "<!doctype html>"
        '<html lang="en"><head><meta charset="utf-8">'
        f"<title>{html.escape(title)}</title>"
        "<style>body{font-family:system-ui,sans-serif;max-width:40rem;margin:4rem auto;padding:0 1rem;"
        "color:#1c1e21;background:#f7f7f8}h1{font-size:1.4rem}p{line-height:1.5}</style></head>"
        f"<body><h1>{html.escape(title)}</h1><p>{html.escape(message)}</p></body></html>",
        status_code=status_code,
    )


def _oauth_server_state(server: str):
    """The registry state for ``server``, or None when unknown or not OAuth."""
    from ..mcp_client import get_registry

    registry = get_registry()
    if registry is None:
        return None
    state = registry.servers.get(server)
    if state is None or state.config.type != "http" or state.config.auth != "oauth":
        return None
    return state


@_authenticated
async def mcp_oauth_authorize(request: Request, username: str):
    """Start the interactive OAuth flow and bounce the browser to the provider (#36).

    404 for a server that is unknown or does not use OAuth; 302 to the
    provider's authorization URL once the flow produces one.
    """
    from ..mcp_client import get_registry

    server = request.path_params.get("server", "")
    if _oauth_server_state(server) is None:
        return _oauth_page(
            "Unknown OAuth server",
            f"MCP server '{server}' is not configured, or does not use OAuth.",
            status_code=404,
        )

    registry = get_registry()
    if registry is None:
        return _oauth_page("Not connected", "The MCP registry is not running.", status_code=503)

    try:
        outcome = await asyncio.wait_for(
            registry.authorize_server(server, username),
            timeout=_AUTHORIZE_START_TIMEOUT_S,
        )
    except asyncio.TimeoutError:
        return _oauth_page(
            "Authorization did not start",
            "The MCP server did not answer in time. Try opening the authorize link again.",
            status_code=504,
        )
    except KeyError:
        return _oauth_page(
            "Unknown OAuth server",
            f"MCP server '{server}' is not configured, or does not use OAuth.",
            status_code=404,
        )

    if outcome.authorize_url:
        return RedirectResponse(outcome.authorize_url, status_code=302)
    if outcome.connected:
        return _oauth_page(
            "Already connected",
            f"MCP server '{server}' is already connected; no authorization needed.",
        )
    return _oauth_page(
        "Could not start authorization",
        outcome.error or "The authorization flow could not start.",
        status_code=502,
    )


@_authenticated
async def mcp_oauth_callback(request: Request, username: str):
    """Receive the provider's redirect and resolve the pending flow (#36).

    An unknown ``state``, or one belonging to a different user, is a 400 that
    resolves nothing. A valid callback resolves the flow, waits briefly for
    the connect result, and reports connected or the failure reason.
    """
    from ..mcp_client import ConnState, get_registry

    registry = get_registry()
    state_token = request.query_params.get("state", "")
    code = request.query_params.get("code", "")
    provider_error = request.query_params.get("error", "")
    iss = request.query_params.get("iss") or None

    if registry is None or not state_token:
        return _oauth_page(
            "Authorization failed",
            "Missing or unknown authorization state. Open the authorize link again.",
            status_code=400,
        )

    if provider_error:
        flow = registry.fail_oauth_flow(state_token, username, f"provider returned error: {provider_error}")
        if flow is None:
            return _oauth_page(
                "Authorization failed",
                "Unknown, expired, or mismatched authorization state. Open the authorize link again.",
                status_code=400,
            )
        return _oauth_page(
            "Authorization ended",
            f"The provider returned '{provider_error}'. Open the authorize link to try again.",
        )

    if not code:
        return _oauth_page(
            "Authorization failed",
            "The callback carried no authorization code. Open the authorize link again.",
            status_code=400,
        )

    flow = registry.complete_oauth_flow(state_token, username, code, iss=iss)
    if flow is None:
        return _oauth_page(
            "Authorization failed",
            "Unknown, expired, or mismatched authorization state. Open the authorize link again.",
            status_code=400,
        )

    # Wait briefly for the connect result so the page can report it.
    server_state = registry.servers.get(flow.server)
    if server_state is not None:
        try:
            await asyncio.wait_for(server_state.settled_event.wait(), timeout=_CALLBACK_RESULT_TIMEOUT_S)
        except asyncio.TimeoutError:
            return _oauth_page(
                "Connecting",
                f"Authorization received. MCP server '{flow.server}' is still connecting.",
            )
        if server_state.status == ConnState.CONNECTED:
            return _oauth_page(
                "Connected",
                f"MCP server '{flow.server}' is connected. Its tools are available now.",
            )
        if server_state.status == ConnState.NEEDS_AUTH:
            return _oauth_page(
                "Not connected",
                f"MCP server '{flow.server}' still needs authorization: {server_state.error or 'unknown reason'}",
            )
        return _oauth_page(
            "Not connected",
            f"MCP server '{flow.server}' failed to connect: {server_state.error or 'unknown error'}",
        )
    return _oauth_page(
        "Connecting",
        f"Authorization received. MCP server '{flow.server}' is still connecting.",
    )


mcp_router.add_api_route(
    "/api/mcp/oauth/{server}/authorize",
    mcp_oauth_authorize,
    methods=["GET"],
    include_in_schema=False,
)
mcp_router.add_api_route(
    "/api/mcp/oauth/callback",
    mcp_oauth_callback,
    methods=["GET"],
    include_in_schema=False,
)
