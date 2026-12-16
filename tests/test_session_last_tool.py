"""Session payload `last_tool` derivation (#2574).

The session listing derives each delegated child's latest tool name from
its archived transcript, so the inline subagent tree under the parent turn
can show what a child is doing without a second endpoint or generated
prose. Kept in its own module: ``test_web_conversations.py`` is at its
code-health ratchet baseline, and the ratchet is shrink-only.
"""

import pytest
from httpx import ASGITransport, AsyncClient

from decafclaw.archive import append_message
from decafclaw.events import EventBus
from decafclaw.http_server import create_app
from decafclaw.web.auth import create_token


@pytest.fixture
def http_config(config):
    config.http.enabled = True
    config.http.secret = "test-secret"
    config.http.host = "127.0.0.1"
    config.http.port = 18880
    config.http.base_url = ""
    config.agent_path.mkdir(parents=True, exist_ok=True)
    return config


@pytest.fixture
def bus():
    return EventBus()


@pytest.fixture
def app(http_config, bus):
    return create_app(http_config, bus)


@pytest.fixture
async def authed_client(app, http_config):
    """Client with a valid auth cookie."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        token = create_token(http_config, "testuser")
        resp = await client.post("/api/auth/login", json={"token": token})
        client.cookies = resp.cookies
        yield client


@pytest.mark.asyncio
async def test_session_items_carry_last_tool(authed_client, http_config):
    """#2574: session conversation items carry the child's latest tool call.

    ``last_tool`` is derived from the child's archived transcript: the name
    of its most recent tool call, '' when it has none. The parent row and
    tool-less children stay ''.
    """
    resp = await authed_client.post("/api/conversations", json={"title": "Parent"})
    assert resp.status_code == 201
    parent_id = resp.json()["conv_id"]
    child_id = f"{parent_id}--child-aabbccdd"
    quiet_id = f"{parent_id}--child-11223344"
    append_message(http_config, child_id, {"role": "user", "content": "do the work"})
    append_message(
        http_config,
        child_id,
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_1", "function": {"name": "shell", "arguments": "{}"}}],
        },
    )
    append_message(
        http_config,
        child_id,
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_2", "function": {"name": "notes_search", "arguments": "{}"}}],
        },
    )
    append_message(http_config, quiet_id, {"role": "assistant", "content": "all done"})

    data = (await authed_client.get("/api/sessions")).json()
    items = {c["conv_id"]: c for s in data["sessions"] for c in s["conversations"]}
    # The latest archived tool call wins.
    assert items[child_id]["last_tool"] == "notes_search"
    assert items[quiet_id]["last_tool"] == ""
    assert items[parent_id]["last_tool"] == ""

    # The per-session route carries the same field.
    detail = (await authed_client.get(f"/api/sessions/{parent_id}/conversations")).json()
    detail_items = {c["conv_id"]: c for c in detail["conversations"]}
    assert detail_items[child_id]["last_tool"] == "notes_search"
    assert detail_items[quiet_id]["last_tool"] == ""
