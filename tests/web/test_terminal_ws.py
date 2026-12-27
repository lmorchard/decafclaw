"""Tests for the `/ws/terminal/{conv_id}/{tab_id}` WebSocket route."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from decafclaw.terminals import TerminalRegistry, TerminalSession, default_terminal_target
from decafclaw.web.auth import create_token
from decafclaw.web.websocket import websocket_terminal


@pytest.fixture
def authed_client(app, http_config):
    """TestClient with a valid `decafclaw_session` cookie set before connecting.

    httpx's cookie jar is applied to the internal websocket handshake
    request, so setting the cookie on the client (rather than reinventing
    ASGI middleware) authenticates via the real `get_current_user` path.
    """
    client = TestClient(app)
    client.cookies.set("decafclaw_session", create_token(http_config, "testuser"))
    return client


@pytest.fixture
def authed_client_with_session(app, http_config, authed_client):
    def _make(buffer: bytes = b""):
        session = TerminalSession(
            conv_id="c1",
            tab_id="canvas_1",
            session_id="s1",
            cwd="/tmp",
            shell="/bin/sh",
            pid=123,
            fd=9,
            buffer=bytearray(buffer),
        )
        app.state.terminal_registry._sessions[("c1", "canvas_1")] = session
        return authed_client

    return _make


def test_terminal_ws_rejects_unauthenticated(app):
    client = TestClient(app)  # no cookie set
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/terminal/c1/canvas_1"):
            pass  # server closes 4001 before accept()
    assert exc_info.value.code == 4001


def test_terminal_ws_session_not_found_sends_ended(authed_client):
    """No such session — the canvas tab outlived the PTY (server restart, or a
    conversation whose sessions were killed). `reason` must say `no_session`
    so the client can auto-close the dead tab; a real shell exit reports
    `exited` instead and is left on screen for the user to read.
    """
    with authed_client.websocket_connect("/ws/terminal/c1/canvas_1") as ws:
        msg = ws.receive_json()
        assert msg == {
            "type": "session_ended",
            "reason": "no_session",
            "exit_status": None,
            "state": "stopped",
        }


# ---------------------------------------------------------------------------
# Visor get-or-spawn route semantics (issue #2172)
# ---------------------------------------------------------------------------


@pytest.fixture
def stub_registry(app):
    """Swap the app's registry for a MagicMock and hand it back for
    assertions. The real registry forks PTYs, which cannot cross TestClient's
    portal loop — these tests pin the route's wiring, not the fork itself
    (tests/test_terminals.py covers real spawns)."""
    registry = MagicMock()

    # The route awaits these; a plain MagicMock would raise TypeError.
    # attach() owns the replay (#2838), so the stub must model that contract
    # or the route's "replay arrives before buffer_replay_done" guarantee is
    # not exercised at all.
    async def _attach(session, send_bytes, send_json):
        if session.buffer:
            await send_bytes(bytes(session.buffer))

    registry.attach = AsyncMock(side_effect=_attach)
    registry.detach = AsyncMock()
    registry.drop_viewport = AsyncMock()
    app.state.terminal_registry = registry
    return registry


def _visor_session(buffer: bytes = b"") -> TerminalSession:
    return TerminalSession(
        conv_id="c1",
        tab_id="visor",
        session_id="s1",
        cwd="/tmp",
        shell="/bin/sh",
        pid=123,
        fd=9,
        buffer=bytearray(buffer),
    )


def test_terminal_ws_visor_tab_get_or_spawns(app, http_config, authed_client, stub_registry):
    """The visor tab id is a stable get-or-spawn key: when the registry has
    no session, the route spawns one via `ensure` (default cwd/shell) instead
    of tombstoning, then serves it like any other session."""
    session = _visor_session(buffer=b"hello\n")
    stub_registry.get.return_value = None
    stub_registry.ensure = AsyncMock(return_value=session)

    with authed_client.websocket_connect("/ws/terminal/c1/visor") as ws:
        assert ws.receive_bytes() == b"hello\n"
        assert ws.receive_json()["type"] == "buffer_replay_done"
        assert ws.receive_json() == {"type": "terminal_state", "state": "running"}

    stub_registry.ensure.assert_awaited_once()
    conv_id, tab_id, cwd, shell = stub_registry.ensure.await_args.args
    assert (conv_id, tab_id) == ("c1", "visor")
    assert (cwd, shell) == default_terminal_target(http_config)


def test_terminal_ws_visor_existing_session_is_not_respawned(app, http_config, authed_client, stub_registry):
    """Hide/reveal toggles reuse the live shell: when the session exists,
    `ensure` must not even be consulted."""
    stub_registry.get.return_value = _visor_session(buffer=b"")
    stub_registry.ensure = AsyncMock()

    with authed_client.websocket_connect("/ws/terminal/c1/visor") as ws:
        assert ws.receive_json()["type"] == "buffer_replay_done"

    stub_registry.ensure.assert_not_awaited()


def test_terminal_ws_visor_spawn_failure_sends_no_session(app, http_config, authed_client, stub_registry):
    """ensure() returning None (session cap reached, fork failure) surfaces
    the same `no_session` frame the tombstone path uses — the visor client
    turns it into a retryable banner."""
    stub_registry.get.return_value = None
    stub_registry.ensure = AsyncMock(return_value=None)

    with authed_client.websocket_connect("/ws/terminal/c1/visor") as ws:
        msg = ws.receive_json()
        assert msg == {
            "type": "session_ended",
            "reason": "no_session",
            "exit_status": None,
            "state": "stopped",
        }


def test_terminal_ws_non_visor_tab_never_ensures(app, http_config, authed_client, stub_registry):
    """Canvas tab ids keep their tombstone semantics: the get-or-spawn path
    is exclusive to the visor's stable key."""
    stub_registry.get.return_value = None
    stub_registry.ensure = AsyncMock()

    with authed_client.websocket_connect("/ws/terminal/c1/canvas_1") as ws:
        msg = ws.receive_json()
        assert msg["reason"] == "no_session"

    stub_registry.ensure.assert_not_awaited()


def test_terminal_ws_replays_buffer_then_done(authed_client_with_session):
    client = authed_client_with_session(buffer=b"hello\n")
    with client.websocket_connect("/ws/terminal/c1/canvas_1") as ws:
        assert ws.receive_bytes() == b"hello\n"
        assert ws.receive_json()["type"] == "buffer_replay_done"
        assert ws.receive_json() == {"type": "terminal_state", "state": "running"}


def test_terminal_ws_tolerates_malformed_control_frames(authed_client_with_session):
    """A bad frame (invalid JSON, or missing a required key) must not crash
    the connection — the handler should log and keep the loop alive so
    subsequent valid frames still work."""
    client = authed_client_with_session(buffer=b"")
    with client.websocket_connect("/ws/terminal/c1/canvas_1") as ws:
        assert ws.receive_json()["type"] == "buffer_replay_done"
        assert ws.receive_json()["type"] == "terminal_state"

        # Non-JSON text frame.
        ws.send_text("not json{{{")

        # Well-formed JSON but missing a required key for its type.
        ws.send_text('{"type": "resize"}')

        # Connection must still be alive: a valid resize frame is processed
        # and answered normally.
        ws.send_text('{"type": "resize", "cols": 80, "rows": 24}')
        msg = ws.receive_json()
        assert msg == {"type": "size_changed", "cols": 80, "rows": 24}


# The spawn path deliberately keeps Python 3.13's forkpty DeprecationWarning
# visible in production (terminals.py:71-73) — this fork is safe (chdir+execvpe
# only between fork and exec). Exempt it per-site rather than suite-wide so an
# unaudited forkpty elsewhere still dirties the suite. #638
@pytest.mark.filterwarnings("ignore:.*use of forkpty.*:DeprecationWarning")
@pytest.mark.asyncio
async def test_ws_handler_serves_real_spawned_session(http_config):
    """End-to-end seam the other tests stub around: a REAL spawned PTY session
    (real fd + live reader) served through `websocket_terminal` — its buffer is
    replayed to the socket and a resize round-trips to `size_changed`.

    Driven against the handler directly with a fake WebSocket rather than
    Starlette's TestClient: a live PTY reader is bound to the event loop it was
    spawned on (`loop.add_reader`), and TestClient runs the app on a separate
    portal loop — so a real-spawn-over-TestClient would cross loops. Here the
    spawn, the reader, and the handler all share the one test loop (same shape
    as `tests/test_terminals.py::test_real_pty_echo_and_cleanup`).
    """
    registry = TerminalRegistry(http_config)
    # /bin/cat stays alive (echoes stdin), so the session is still attachable
    # when the handler connects — unlike a one-shot command that exits first.
    session = await registry.spawn("c1", "canvas_1", "s1", cwd="/tmp", shell="/bin/cat")
    try:
        # Input is only accepted from the attached writer (#2841), so attach a
        # viewer first — the same order the route uses.
        async def _sink(chunk: bytes) -> None:  # noqa: ARG001 - not asserted here
            return None

        async def _noop_json(msg: dict) -> None:  # noqa: ARG001
            return None

        await registry.attach(session, _sink, _noop_json)
        assert await registry.write_input(session, _sink, b"ping-42\n") == "ok"
        # Wait on the real signal (buffer fills), not a fixed sleep.
        for _ in range(200):
            if b"ping-42" in bytes(session.buffer):
                break
            await asyncio.sleep(0.01)
        assert b"ping-42" in bytes(session.buffer)

        sent_bytes: list[bytes] = []
        sent_json: list[dict] = []
        ws = MagicMock()
        # The shared resolver reads headers, query_params, and cookies in
        # order (#2781); model the real WebSocket interface so the cookie
        # below is what authenticates.
        ws.headers = {}
        ws.query_params = {}
        ws.cookies = {"decafclaw_session": create_token(http_config, "testuser")}
        ws.path_params = {"conv_id": "c1", "tab_id": "canvas_1"}
        ws.accept = AsyncMock()
        ws.close = AsyncMock()
        ws.send_bytes = AsyncMock(side_effect=lambda b: sent_bytes.append(bytes(b)))
        ws.send_json = AsyncMock(side_effect=lambda m: sent_json.append(m))
        # One resize frame, then disconnect.
        ws.receive = AsyncMock(
            side_effect=[
                {"type": "websocket.receive", "text": json.dumps({"type": "resize", "cols": 100, "rows": 30})},
                {"type": "websocket.disconnect"},
            ]
        )

        await websocket_terminal(ws, http_config, registry)

        # Replay: the real session's buffer went out as a binary frame...
        assert any(b"ping-42" in chunk for chunk in sent_bytes)
        # ...followed by buffer_replay_done, and the resize round-tripped.
        assert any(m.get("type") == "buffer_replay_done" for m in sent_json)
        assert {"type": "size_changed", "cols": 100, "rows": 30} in sent_json
        # Disconnect cleanup released the viewport (no leak).
        assert session.viewports == {}
    finally:
        # Short grace: cat dies on SIGHUP immediately; no need for the full
        # default 1s SIGHUP→SIGKILL window (keeps this test off the slow list).
        await registry.kill(session, grace=0.1)
