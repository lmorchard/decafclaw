"""MCP server resource routes — global and per-conversation enablement (#2263).

One resource module holds the status/toggle models, handlers, and router.
``create_app`` aggregates it alongside the other resource routers. Status is
read from the live registry (a disabled server may exist only as a config, so
the listing merges configured entries the registry has never connected).
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Request
from pydantic import BaseModel
from starlette.responses import JSONResponse

from .http_auth import _authenticated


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
