"""Tests for the browser extension sensory bridge and page-sensing tools (#2152).

Two layers are pinned:

1. The ``/ws/browser`` WebSocket route (auth, accept, ping/pong) through the
   real ASGI app, and the :class:`~decafclaw.browser_bridge.BrowserBridge`
   request RPC (correlation, timeout, disconnect cleanup) against a fake
   WebSocket driven directly — the same shape as the terminal WS handler
   tests, which keeps the frame loop on one event loop.
2. The ``browser_get_active_tab`` / ``browser_read_selection`` tools:
   result shaping, truncation, and every bridge failure mode mapping to an
   actionable ``[error: ...]`` ToolResult.
"""

import asyncio
import json
import time

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import decafclaw.browser_bridge as bridge_mod
from decafclaw.browser_bridge import (
    BrowserBridge,
    BrowserBridgeError,
    BrowserDisconnectedError,
    BrowserTimeoutError,
    NoBrowserClientError,
)
from decafclaw.media import ToolResult
from decafclaw.tools.browser_tools import (
    tool_browser_get_active_tab,
    tool_browser_read_selection,
)
from decafclaw.web.auth import create_token


async def _wait_until(cond, timeout=2.0):
    """Poll a real signal until true (bounded — never a fixed sleep)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        await asyncio.sleep(0.005)
    raise AssertionError("condition not met within timeout")


class FakeWS:
    """Minimal WebSocket stand-in: queues inbound frames, records outbound."""

    def __init__(self):
        self.sent: list[dict] = []
        self._inbox: asyncio.Queue = asyncio.Queue()

    async def send_json(self, msg):
        self.sent.append(msg)

    async def receive_json(self):
        msg = await self._inbox.get()
        if msg is None:
            raise WebSocketDisconnect(code=1000)
        if isinstance(msg, BaseException):
            raise msg
        return msg

    async def feed(self, msg):
        await self._inbox.put(msg)

    async def feed_error(self, exc):
        await self._inbox.put(exc)

    async def disconnect(self):
        await self._inbox.put(None)

    async def next_sent(self):
        await _wait_until(lambda: bool(self.sent))
        return self.sent[0]


class FakeBridge:
    """Bridge stand-in for tool tests: canned result or raised error."""

    def __init__(self, result=None, error=None):
        self.calls: list[tuple] = []
        self.usernames: list[str | None] = []
        self._result = result
        self._error = error

    async def request(self, method, params=None, timeout=None, username=None):
        self.calls.append((method, params, timeout))
        self.usernames.append(username)
        if self._error is not None:
            raise self._error
        return self._result if self._result is not None else {}


def _use_bridge(monkeypatch, bridge):
    monkeypatch.setattr(bridge_mod, "_bridge", bridge)


# ---------------------------------------------------------------------------
# /ws/browser route (real ASGI app)
# ---------------------------------------------------------------------------


def test_ws_browser_rejects_missing_token(app):
    client = TestClient(app)  # no cookie, no query token
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/browser"):
            pass
    assert exc_info.value.code == 4001


def test_ws_browser_rejects_bad_token(app):
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/browser?token=dfc_not_a_real_token"):
            pass
    assert exc_info.value.code == 4001


def test_ws_browser_accepts_token_query_param(app, http_config):
    """The extension's service worker cannot set cookies on a WS handshake,
    so the dfc_ token rides as a query param — it must authenticate exactly
    like the cookie path, and the frame loop must answer pings."""
    client = TestClient(app)
    token = create_token(http_config, "les")
    with client.websocket_connect(f"/ws/browser?token={token}") as ws:
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}


def test_ws_browser_accepts_cookie(app, http_config):
    client = TestClient(app)
    client.cookies.set("decafclaw_session", create_token(http_config, "les"))
    with client.websocket_connect("/ws/browser") as ws:
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}


def test_ws_browser_accepts_bearer_header(app, http_config):
    """The shared resolver (#2781) also accepts ``Authorization: Bearer``
    on /ws/browser — the extension convention is one credential path, not
    a second convention per surface."""
    client = TestClient(app)
    token = create_token(http_config, "les")
    with client.websocket_connect("/ws/browser", headers={"Authorization": f"Bearer {token}"}) as ws:
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}


def test_ws_browser_rejects_bad_bearer_header(app):
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/browser", headers={"Authorization": "Bearer dfc_not_a_real_token"}):
            pass
    assert exc_info.value.code == 4001


# ---------------------------------------------------------------------------
# BrowserBridge RPC (fake WebSocket, one event loop)
# ---------------------------------------------------------------------------


@pytest.fixture
async def connected_bridge():
    """A bridge with one fake extension connected; tears the socket down."""
    bridge = BrowserBridge()
    ws = FakeWS()
    task = asyncio.create_task(bridge.handle_connection(ws, username="les"))
    await _wait_until(lambda: bridge.client_count == 1)
    try:
        yield bridge, ws
    finally:
        await ws.disconnect()
        await asyncio.gather(task, return_exceptions=True)


async def test_bridge_request_round_trip(connected_bridge):
    bridge, ws = connected_bridge
    request = asyncio.create_task(bridge.request("get_active_tab", username="les"))
    sent = await ws.next_sent()
    assert sent["type"] == "request"
    assert sent["method"] == "get_active_tab"
    await ws.feed({"type": "response", "id": sent["id"], "ok": True, "result": {"url": "https://example.com/"}})
    result = await asyncio.wait_for(request, 2)
    assert result == {"url": "https://example.com/"}


async def test_bridge_extension_error_surfaces(connected_bridge):
    bridge, ws = connected_bridge
    request = asyncio.create_task(bridge.request("read_selection", username="les"))
    sent = await ws.next_sent()
    await ws.feed({"type": "response", "id": sent["id"], "ok": False, "error": "tab closed"})
    with pytest.raises(BrowserBridgeError, match="tab closed"):
        await asyncio.wait_for(request, 2)


async def test_bridge_timeout_and_late_response(connected_bridge):
    bridge, ws = connected_bridge
    request = asyncio.create_task(bridge.request("get_active_tab", timeout=0.05, username="les"))
    sent = await ws.next_sent()
    with pytest.raises(BrowserTimeoutError):
        await asyncio.wait_for(request, 2)
    # A late answer for the expired request must not crash the frame loop.
    await ws.feed({"type": "response", "id": sent["id"], "ok": True, "result": {"url": "https://late/"}})
    await ws.feed({"type": "ping"})
    assert await _wait_until(lambda: len(ws.sent) == 2)
    assert ws.sent[1] == {"type": "pong"}


async def test_bridge_disconnect_fails_pending_request(connected_bridge):
    bridge, ws = connected_bridge
    request = asyncio.create_task(bridge.request("get_active_tab", username="les"))
    await ws.next_sent()
    await ws.disconnect()
    with pytest.raises(BrowserDisconnectedError):
        await asyncio.wait_for(request, 2)
    await _wait_until(lambda: bridge.client_count == 0)


async def test_bridge_no_client_raises():
    bridge = BrowserBridge()
    with pytest.raises(NoBrowserClientError):
        await bridge.request("get_active_tab")


async def test_bridge_newest_client_for_user_serves(connected_bridge):
    bridge, _old_ws = connected_bridge
    new_ws = FakeWS()
    task = asyncio.create_task(bridge.handle_connection(new_ws, username="les"))
    try:
        await _wait_until(lambda: bridge.client_count == 2)
        request = asyncio.create_task(bridge.request("get_active_tab", username="les"))
        sent = await new_ws.next_sent()
        await new_ws.feed({"type": "response", "id": sent["id"], "ok": True, "result": {"url": "https://new/"}})
        result = await asyncio.wait_for(request, 2)
        assert result == {"url": "https://new/"}
    finally:
        await new_ws.disconnect()
        await asyncio.gather(task, return_exceptions=True)


async def test_bridge_ignores_unknown_frames(connected_bridge):
    bridge, ws = connected_bridge
    await ws.feed({"type": "bogus"})
    await ws.feed("not an object")
    await ws.feed({"type": "response", "id": "no-such-id", "ok": True, "result": {}})
    # The loop survives and still answers a ping.
    await ws.feed({"type": "ping"})
    assert await _wait_until(lambda: len(ws.sent) == 1)
    assert ws.sent[0] == {"type": "pong"}


async def test_bridge_drops_malformed_frames(connected_bridge):
    """Invalid JSON and binary frames must not kill the connection."""
    bridge, ws = connected_bridge
    await ws.feed_error(json.JSONDecodeError("Expecting value", "{", 0))
    await ws.feed_error(KeyError("text"))  # starlette receive_json on a binary frame
    await ws.feed({"type": "ping"})
    assert await _wait_until(lambda: len(ws.sent) == 1)
    assert ws.sent[0] == {"type": "pong"}
    assert bridge.client_count == 1


async def test_bridge_survives_pathologically_nested_frame():
    """Parser-stack overflow on one frame is a malformed frame, not a crash."""

    class JsonParsingWS(FakeWS):
        async def receive_json(self):
            msg = await super().receive_json()
            return json.loads(msg) if isinstance(msg, str) else msg

    bridge = BrowserBridge()
    ws = JsonParsingWS()
    task = asyncio.create_task(bridge.handle_connection(ws, username="les"))
    await _wait_until(lambda: bridge.client_count == 1)
    try:
        # Python 3.13's C JSON scanner tolerates several thousand levels, so
        # nest far past any interpreter's recursion limit.
        depth = 100_000
        await ws.feed("[" * depth + "]" * depth)
        await ws.feed({"type": "ping"})
        assert await _wait_until(lambda: len(ws.sent) == 1)
        assert ws.sent[0] == {"type": "pong"}
        assert bridge.client_count == 1
    finally:
        await ws.disconnect()
        await asyncio.gather(task, return_exceptions=True)


async def test_bridge_cancel_during_send_leaves_no_pending():
    """Cancelling a request mid-send must not strand its ``_pending`` entry."""
    bridge = BrowserBridge()
    send_started = asyncio.Event()
    release = asyncio.Event()

    class BlockingSendWS(FakeWS):
        async def send_json(self, msg):
            send_started.set()
            await release.wait()
            await super().send_json(msg)

    ws = BlockingSendWS()
    task = asyncio.create_task(bridge.handle_connection(ws, username="les"))
    await _wait_until(lambda: bridge.client_count == 1)
    try:
        request = asyncio.create_task(bridge.request("get_active_tab", username="les"))
        await asyncio.wait_for(send_started.wait(), 2)
        assert bridge._pending
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert bridge._pending == {}
    finally:
        release.set()
        await ws.disconnect()
        await asyncio.gather(task, return_exceptions=True)


async def test_bridge_refuses_user_without_client(connected_bridge):
    """A user with no connected extension never borrows another user's."""
    bridge, ws = connected_bridge
    with pytest.raises(NoBrowserClientError):
        await bridge.request("get_active_tab", username="other-user")
    with pytest.raises(NoBrowserClientError):
        await bridge.request("get_active_tab")  # unknown/empty user
    assert ws.sent == []
    assert bridge.client_count == 1


async def test_bridge_routes_to_requesting_users_client(connected_bridge):
    bridge, les_ws = connected_bridge
    other_ws = FakeWS()
    other_task = asyncio.create_task(bridge.handle_connection(other_ws, username="other-user"))
    try:
        await _wait_until(lambda: bridge.client_count == 2)
        request = asyncio.create_task(bridge.request("get_active_tab", username="les"))
        sent = await les_ws.next_sent()
        assert other_ws.sent == []
        await les_ws.feed({"type": "response", "id": sent["id"], "ok": True, "result": {"url": "https://les/"}})
        assert await asyncio.wait_for(request, 2) == {"url": "https://les/"}
    finally:
        await other_ws.disconnect()
        await asyncio.gather(other_task, return_exceptions=True)


async def test_bridge_ignores_response_from_other_client(connected_bridge):
    """A different user's connection cannot answer someone else's request."""
    bridge, les_ws = connected_bridge
    other_ws = FakeWS()
    other_task = asyncio.create_task(bridge.handle_connection(other_ws, username="other-user"))
    try:
        await _wait_until(lambda: bridge.client_count == 2)
        request = asyncio.create_task(bridge.request("get_active_tab", username="les"))
        sent = await les_ws.next_sent()

        # The wrong client answers with the right id: it must be ignored.
        await other_ws.feed({"type": "response", "id": sent["id"], "ok": True, "result": {"url": "https://injected/"}})
        await other_ws.feed({"type": "ping"})
        await _wait_until(lambda: bool(other_ws.sent))  # response frame was processed
        assert not request.done()

        await les_ws.feed({"type": "response", "id": sent["id"], "ok": True, "result": {"url": "https://les/"}})
        assert await asyncio.wait_for(request, 2) == {"url": "https://les/"}
    finally:
        await other_ws.disconnect()
        await asyncio.gather(other_task, return_exceptions=True)


# ---------------------------------------------------------------------------
# Tool behavior
# ---------------------------------------------------------------------------


@pytest.fixture
def ctx_with_http(ctx):
    ctx.config.http.browser_bridge_timeout_sec = 10.0
    return ctx


async def test_get_active_tab_shapes_result(monkeypatch, ctx_with_http):
    fake = FakeBridge(
        result={
            "url": "https://example.com/article",
            "title": "Example Article",
            "byline": "Ada Lovelace",
            "published_date": "2026-12-01",
            "description": "An example.",
            "text": "Once upon a time…",
        }
    )
    _use_bridge(monkeypatch, fake)
    out = await tool_browser_get_active_tab(ctx_with_http)
    assert isinstance(out, ToolResult)
    assert "URL: https://example.com/article" in out.text
    assert "Title: Example Article" in out.text
    assert "Byline: Ada Lovelace" in out.text
    assert "Published: 2026-12-01" in out.text
    assert "Page text (readable excerpt):" in out.text
    assert "Once upon a time…" in out.text
    assert out.data["status"] == "ok"
    assert out.data["truncated"] is False
    assert out.display_short_text == "Example Article"
    method, _params, timeout = fake.calls[0]
    assert method == "get_active_tab"
    assert timeout == 10.0


async def test_get_active_tab_scopes_request_to_context_user(monkeypatch, ctx_with_http):
    """The bridge routes by the turn's user, not a global newest client."""
    fake = FakeBridge(result={"url": "https://example.com/"})
    _use_bridge(monkeypatch, fake)
    await tool_browser_get_active_tab(ctx_with_http)
    assert fake.usernames == ["testuser"]


async def test_get_active_tab_truncates_long_text(monkeypatch, ctx_with_http):
    _use_bridge(monkeypatch, FakeBridge(result={"url": "https://e.com/", "text": "x" * 25_000}))
    out = await tool_browser_get_active_tab(ctx_with_http)
    assert isinstance(out, ToolResult)
    assert out.data["truncated"] is True
    assert "[truncated at 20000 chars]" in out.text
    assert len(out.text) < 25_000


async def test_get_active_tab_no_bridge(monkeypatch, ctx_with_http):
    _use_bridge(monkeypatch, None)
    out = await tool_browser_get_active_tab(ctx_with_http)
    assert isinstance(out, ToolResult)
    assert out.text.startswith("[error: no browser extension is connected")


async def test_get_active_tab_timeout(monkeypatch, ctx_with_http):
    _use_bridge(monkeypatch, FakeBridge(error=BrowserTimeoutError(10.0)))
    out = await tool_browser_get_active_tab(ctx_with_http)
    assert isinstance(out, ToolResult)
    assert "did not respond within 10s" in out.text


async def test_get_active_tab_extension_error(monkeypatch, ctx_with_http):
    _use_bridge(monkeypatch, FakeBridge(error=BrowserBridgeError("paywall detected")))
    out = await tool_browser_get_active_tab(ctx_with_http)
    assert isinstance(out, ToolResult)
    assert "paywall detected" in out.text


async def test_read_selection_returns_text_and_anchors(monkeypatch, ctx_with_http):
    _use_bridge(
        monkeypatch,
        FakeBridge(
            result={
                "text": "the selected paragraph",
                "before": "preceding sentence ",
                "after": " following sentence",
                "url": "https://example.com/article",
                "title": "Example Article",
            }
        ),
    )
    out = await tool_browser_read_selection(ctx_with_http)
    assert isinstance(out, ToolResult)
    assert "Selected text:" in out.text
    assert "the selected paragraph" in out.text
    assert "Anchor context:" in out.text
    assert "…preceding sentence" in out.text
    assert "following sentence…" in out.text
    assert "(Source: Example Article — https://example.com/article)" in out.text
    assert out.data["status"] == "ok"
    assert out.data["selected_chars"] == len("the selected paragraph")


async def test_read_selection_no_selection(monkeypatch, ctx_with_http):
    _use_bridge(monkeypatch, FakeBridge(result={"text": "", "url": "https://example.com/"}))
    out = await tool_browser_read_selection(ctx_with_http)
    assert isinstance(out, ToolResult)
    assert out.text == "No text is currently selected in the active browser tab."
    assert out.data["status"] == "no_selection"
    assert out.display_short_text == "no selection"


async def test_read_selection_truncates_selected_text(monkeypatch, ctx_with_http):
    _use_bridge(monkeypatch, FakeBridge(result={"text": "x" * 25_000}))
    out = await tool_browser_read_selection(ctx_with_http)
    assert isinstance(out, ToolResult)
    assert out.data["truncated"] is True
    assert out.data["selected_chars"] == 25_000
    assert "[truncated at 20000 chars]" in out.text
    assert out.display_short_text == "selection · 25000 chars"
    assert len(out.text) < 25_000


async def test_read_selection_truncates_anchors(monkeypatch, ctx_with_http):
    _use_bridge(
        monkeypatch,
        FakeBridge(result={"text": "snippet", "before": "b" * 500, "after": "a" * 500}),
    )
    out = await tool_browser_read_selection(ctx_with_http)
    assert isinstance(out, ToolResult)
    assert out.data["anchor_truncated"] is True
    assert "[truncated at 300 chars]" in out.text


async def test_read_selection_no_bridge(monkeypatch, ctx_with_http):
    _use_bridge(monkeypatch, None)
    out = await tool_browser_read_selection(ctx_with_http)
    assert isinstance(out, ToolResult)
    assert out.text.startswith("[error: no browser extension is connected")


async def test_read_selection_uses_configured_timeout(monkeypatch, ctx_with_http):
    ctx_with_http.config.http.browser_bridge_timeout_sec = 3.5
    fake = FakeBridge(result={"text": ""})
    _use_bridge(monkeypatch, fake)
    await tool_browser_read_selection(ctx_with_http)
    _method, _params, timeout = fake.calls[0]
    assert timeout == 3.5


# ---------------------------------------------------------------------------
# Registry wiring
# ---------------------------------------------------------------------------


def test_browser_tools_are_registered():
    from decafclaw.tools import TOOL_DEFINITIONS, TOOLS

    assert "browser_get_active_tab" in TOOLS
    assert "browser_read_selection" in TOOLS
    defs = {d["function"]["name"]: d for d in TOOL_DEFINITIONS}
    for name in ("browser_get_active_tab", "browser_read_selection"):
        assert name in defs
        assert defs[name]["priority"] == "low"
        assert defs[name]["function"]["parameters"] == {"type": "object", "properties": {}}
        assert defs[name]["function"]["description"]


def test_create_app_publishes_bridge(http_config):
    from decafclaw.events import EventBus
    from decafclaw.http_server import create_app

    app = create_app(http_config, EventBus())
    assert app.state.browser_bridge is not None
    assert bridge_mod.get_browser_bridge() is app.state.browser_bridge
