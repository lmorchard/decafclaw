"""REST coverage for global and per-conversation MCP server controls (#2263)."""

import json

import pytest
from httpx import ASGITransport, AsyncClient

from decafclaw import mcp_client
from decafclaw.events import EventBus
from decafclaw.http_server import create_app
from decafclaw.mcp_client import ConnState, MCPRegistry, MCPServerConfig, MCPServerState, _convert_tool_definition
from decafclaw.web.auth import create_token


def _write_servers(config, servers: dict):
    config.agent_path.mkdir(parents=True, exist_ok=True)
    (config.agent_path / "mcp_servers.json").write_text(json.dumps({"mcpServers": servers}))


def _state(name: str, enabled: bool = True, connected: bool = False):
    cfg = MCPServerConfig(name=name, type="stdio", enabled=enabled)
    state = MCPServerState(config=cfg, status=ConnState.DISABLED if not enabled else ConnState.DISCONNECTED)
    if connected:
        tool = type(
            "Tool",
            (),
            {"name": "summarize", "description": "Summarize", "inputSchema": {"type": "object"}},
        )()
        definition = _convert_tool_definition(name, tool)
        state.status = ConnState.CONNECTED
        state.tools = {definition["function"]["name"]: object()}
        state.tool_definitions = [definition]
    return state


@pytest.fixture
def http_config(config):
    config.http.enabled = True
    config.http.secret = "test-secret"
    config.agent_path.mkdir(parents=True, exist_ok=True)
    config.workspace_path.mkdir(parents=True, exist_ok=True)
    return config


@pytest.fixture
def registry(monkeypatch):
    reg = MCPRegistry()
    monkeypatch.setattr(mcp_client, "_registry", reg)
    return reg


@pytest.fixture
def app(http_config, registry):
    return create_app(http_config, EventBus())


@pytest.fixture
async def client(app, http_config):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as result:
        token = create_token(http_config, "testuser")
        response = await result.post("/api/auth/login", json={"token": token})
        result.cookies = response.cookies
        yield result


@pytest.mark.asyncio
async def test_mcp_routes_require_authentication(app):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/mcp/servers")).status_code == 401
        assert (await client.get("/api/conversations/c1/mcp/servers")).status_code == 401
        assert (await client.patch("/api/mcp/servers/srv", json={"enabled": False})).status_code == 401
        assert (
            await client.patch("/api/conversations/c1/mcp/servers/srv", json={"suppressed": True})
        ).status_code == 401


@pytest.mark.asyncio
async def test_list_reports_tool_count_schema_bytes_and_disabled(client, http_config, registry):
    _write_servers(
        http_config,
        {
            "on-srv": {"type": "stdio", "command": "on"},
            "off-srv": {"type": "stdio", "command": "off", "enabled": False},
        },
    )
    registry.servers["on-srv"] = _state("on-srv", connected=True)
    registry.servers["off-srv"] = _state("off-srv", enabled=False)

    response = await client.get("/api/mcp/servers")
    assert response.status_code == 200
    rows = {row["name"]: row for row in response.json()}
    assert rows["on-srv"]["status"] == "connected"
    assert rows["on-srv"]["tool_count"] == 1
    assert rows["on-srv"]["schema_bytes"] > 0
    assert rows["off-srv"]["status"] == "disabled"
    assert rows["off-srv"]["enabled"] is False
    assert rows["off-srv"]["tool_count"] == 0


@pytest.mark.asyncio
async def test_conversation_suppression_is_isolated_and_persisted(client, http_config, registry):
    _write_servers(http_config, {"on-srv": {"type": "stdio", "command": "on"}})
    registry.servers["on-srv"] = _state("on-srv", connected=True)

    response = await client.patch(
        "/api/conversations/conv-a/mcp/servers/on-srv",
        json={"suppressed": True},
    )
    assert response.status_code == 200
    assert response.json()["suppressed"] is True
    # Shared global config is untouched.
    raw = json.loads((http_config.agent_path / "mcp_servers.json").read_text())
    assert "enabled" not in raw["mcpServers"]["on-srv"]

    listed_a = (await client.get("/api/conversations/conv-a/mcp/servers")).json()
    listed_b = (await client.get("/api/conversations/conv-b/mcp/servers")).json()
    assert listed_a[0]["suppressed"] is True
    assert listed_b[0]["suppressed"] is False
    assert registry.servers["on-srv"].status == ConnState.CONNECTED

    restored = await client.patch(
        "/api/conversations/conv-a/mcp/servers/on-srv",
        json={"suppressed": False},
    )
    assert restored.json()["suppressed"] is False


@pytest.mark.asyncio
async def test_global_toggle_persists_and_disconnects_live(client, http_config, registry):
    _write_servers(
        http_config,
        {"on-srv": {"type": "stdio", "command": "on", "headers": {"X": "${TOKEN}"}}},
    )
    registry.servers["on-srv"] = _state("on-srv", connected=True)

    response = await client.patch("/api/mcp/servers/on-srv", json={"enabled": False})
    assert response.status_code == 200
    assert response.json()["status"] == "disabled"
    raw = json.loads((http_config.agent_path / "mcp_servers.json").read_text())
    assert raw["mcpServers"]["on-srv"]["enabled"] is False
    assert raw["mcpServers"]["on-srv"]["headers"] == {"X": "${TOKEN}"}
    assert registry.servers["on-srv"].status == ConnState.DISABLED

    missing = await client.patch("/api/mcp/servers/nope", json={"enabled": True})
    assert missing.status_code == 404
