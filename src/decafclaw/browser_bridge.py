"""Sensory bridge for the browser companion extension (#2152).

The DecafClaw browser extension keeps an ephemeral active-tab buffer
(client-side) and connects here over a local WebSocket. The daemon half —
this module — owns the server side of that channel and the request/response
RPC used by the ``browser_get_active_tab`` / ``browser_read_selection``
tools (``tools/browser_tools.py``).

Wire protocol (JSON text frames; see docs/interfaces/browser-bridge.md):

- Extension → daemon, optional on connect:
  ``{"type": "hello", "client": {"name": ..., "version": ...}}``
- Extension → daemon: ``{"type": "response", "id": <request id>,
  "ok": true, "result": {...}}`` or ``{"type": "response", "id": ...,
  "ok": false, "error": "..."}``
- Extension → daemon: ``{"type": "ping"}`` — answered with ``{"type": "pong"}``
- Daemon → extension: ``{"type": "request", "id": <uuid hex>, "method":
  "get_active_tab" | "read_selection", "params": {...}}``

Reads are strictly on-demand: the daemon never subscribes to ambient tab
updates, and the extension only answers tool-initiated requests. There is no
passive keystroke or form tracking anywhere in the chain.
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from starlette.websockets import WebSocket, WebSocketDisconnect

from .web.auth import extract_credential, validate_token

log = logging.getLogger(__name__)

# Default wait for an extension to answer a request. The browser_* tools
# override this per call from ``http.browser_bridge_timeout_sec``.
DEFAULT_TIMEOUT_SEC = 10.0


class BrowserBridgeError(Exception):
    """Base class for bridge failures surfaced to tools."""


class NoBrowserClientError(BrowserBridgeError):
    """No browser extension is connected to the bridge."""


class BrowserTimeoutError(BrowserBridgeError):
    """The connected extension did not answer within the timeout."""

    def __init__(self, timeout_sec: float) -> None:
        super().__init__(f"the browser extension did not respond within {timeout_sec:g}s")
        self.timeout_sec = timeout_sec


class BrowserDisconnectedError(BrowserBridgeError):
    """The connected extension went away mid-request (or mid-send)."""


@dataclass
class BrowserClient:
    """One connected extension service worker."""

    ws: WebSocket
    username: str = ""
    client_info: dict[str, Any] = field(default_factory=dict)
    connected_at: float = field(default_factory=time.monotonic)


class BrowserBridge:
    """Registry of connected extension clients plus the request RPC.

    Clients are scoped by the authenticated username captured at connect.
    A request is served by the most recently connected client *for the
    requesting user* (a browser restart supersedes that user's stale
    connection without waiting for its socket to time out), and a response
    is only accepted from the client the request was sent to. Users with no
    connected client get :class:`NoBrowserClientError` — never another
    user's page context.
    """

    def __init__(self) -> None:
        self._clients: list[BrowserClient] = []
        # request id -> (future, client) for requests awaiting an answer.
        self._pending: dict[str, tuple[asyncio.Future, BrowserClient]] = {}

    # -- connection lifecycle ------------------------------------------------

    @property
    def client_count(self) -> int:
        return len(self._clients)

    async def handle_connection(self, websocket: WebSocket, username: str = "") -> None:
        """Serve one extension connection until it disconnects.

        Authentication happens before this runs (see ``ws_browser_endpoint``);
        this method only owns the frame loop and cleanup.
        """
        client = BrowserClient(ws=websocket, username=username)
        self._clients.append(client)
        log.info(
            "browser bridge: client connected (%s; %d connected)",
            username or "anonymous",
            len(self._clients),
        )
        try:
            while True:
                try:
                    msg = await websocket.receive_json()
                except WebSocketDisconnect:
                    break
                except RecursionError as e:
                    # Pathologically nested JSON overflows the parser's stack.
                    # RecursionError subclasses RuntimeError, so it must be
                    # caught before the shutdown clause below; the frame is
                    # consumed, so dropping it keeps the connection alive.
                    log.info("browser bridge: dropping malformed frame: %s", e)
                    continue
                except RuntimeError as e:
                    # Server shutdown closes the socket under us.
                    log.debug("browser bridge: receive stopped: %s", e)
                    break
                except (ValueError, KeyError) as e:
                    # Invalid JSON raises JSONDecodeError (a ValueError); a
                    # binary frame has no "text" key (KeyError). Both frames are
                    # consumed, so dropping them is never fatal to the connection.
                    log.info("browser bridge: dropping malformed frame: %s", e)
                    continue
                await self._handle_frame(client, msg)
        finally:
            self._drop_client(client)

    def _drop_client(self, client: BrowserClient) -> None:
        """Remove ``client`` and fail any requests it still owes an answer for."""
        try:
            self._clients.remove(client)
        except ValueError:
            pass
        error = BrowserDisconnectedError("the browser extension disconnected")
        for rid, (fut, owner) in list(self._pending.items()):
            if owner is client and not fut.done():
                fut.set_exception(BrowserDisconnectedError(str(error)))
                self._pending.pop(rid, None)
        log.info(
            "browser bridge: client disconnected (%s; %d connected)",
            client.username or "anonymous",
            len(self._clients),
        )

    async def _handle_frame(self, client: BrowserClient, msg: Any) -> None:
        if not isinstance(msg, dict):
            log.debug("browser bridge: ignoring non-object frame: %.120r", msg)
            return
        mtype = msg.get("type")
        if mtype == "response":
            rid = msg.get("id")
            if not isinstance(rid, str):
                log.debug("browser bridge: ignoring response with non-string id %r", rid)
                return
            entry = self._pending.get(rid)
            if entry is None:
                # Late answer after a timeout, or an unsolicited frame.
                log.debug("browser bridge: ignoring response for unknown id %r", rid)
                return
            fut, owner = entry
            if owner is not client:
                # A different connection may not answer another client's
                # request, even if it knows the id.
                log.warning(
                    "browser bridge: ignoring response for id %r from a different client",
                    rid,
                )
                return
            self._pending.pop(rid, None)
            if fut.done():
                return
            if msg.get("ok"):
                result = msg.get("result")
                fut.set_result(result if isinstance(result, dict) else {})
            else:
                fut.set_exception(BrowserBridgeError(str(msg.get("error") or "unknown error")))
        elif mtype == "ping":
            await client.ws.send_json({"type": "pong"})
        elif mtype == "hello":
            info = msg.get("client")
            client.client_info = info if isinstance(info, dict) else {}
            log.info("browser bridge: hello from %s", client.client_info or client.username)
        else:
            log.debug("browser bridge: ignoring unknown frame type %r", mtype)

    # -- request RPC ----------------------------------------------------------

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
        username: str = "",
    ) -> dict[str, Any]:
        """Send a request to ``username``'s newest connected extension.

        Only that user's clients are eligible: the requesting user's page
        context is never served by (or sent to) another user's connection.

        Raises :class:`NoBrowserClientError` when no extension is connected
        for ``username``, :class:`BrowserTimeoutError` on expiry,
        :class:`BrowserDisconnectedError` when the socket dies mid-request,
        and :class:`BrowserBridgeError` when the extension itself reports an
        error.
        """
        if not self._clients:
            raise NoBrowserClientError("no browser extension is connected to the DecafClaw bridge")
        client = next((c for c in reversed(self._clients) if c.username == username), None)
        if client is None:
            raise NoBrowserClientError(f"no browser extension is connected for user {username or '(unknown)'}")
        rid = uuid4().hex
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending[rid] = (fut, client)
        effective = DEFAULT_TIMEOUT_SEC if timeout is None else timeout
        try:
            try:
                await client.ws.send_json({"type": "request", "id": rid, "method": method, "params": params or {}})
            except Exception as e:
                raise BrowserDisconnectedError(f"failed to reach the browser extension: {e}") from e
            try:
                return await asyncio.wait_for(fut, effective)
            except asyncio.TimeoutError as e:
                raise BrowserTimeoutError(effective) from e
        finally:
            # Covers send failures, timeouts, task cancellation (which is not
            # an Exception subclass), and success: the entry never outlives
            # the request.
            self._pending.pop(rid, None)


# -- module-level accessor ------------------------------------------------------
#
# Tools receive only a Context, which carries no app state; the bridge is
# created once per HTTP app (create_app) and published here so tool calls can
# find it. Tests swap it with set_browser_bridge().

_bridge: BrowserBridge | None = None


def set_browser_bridge(bridge: BrowserBridge | None) -> None:
    """Publish ``bridge`` as the process-wide bridge (None clears it)."""
    global _bridge
    _bridge = bridge


def get_browser_bridge() -> BrowserBridge | None:
    """The process-wide bridge, or None when no HTTP app is running."""
    return _bridge


async def ws_browser_endpoint(websocket: WebSocket, config, bridge: BrowserBridge) -> None:
    """Authenticate and serve one ``/ws/browser`` connection.

    Auth mirrors the web UI through the shared resolver
    (:func:`decafclaw.web.auth.extract_credential`, #2781): the extension
    passes its ``dfc_`` token as a ``?token=`` query parameter (service
    workers cannot set cookies on a WS handshake), an ``Authorization:
    Bearer`` header also resolves, and a same-origin cookie is accepted for
    local testing. The server binds loopback/LAN per ``http.host``; the
    token — not the network position — is the boundary. Unauthenticated
    sockets are closed with 4001 before accept, like ``/ws/chat`` and
    ``/ws/terminal``.
    """
    token = extract_credential(websocket)
    username = validate_token(config, token)
    if not username:
        await websocket.close(code=4001, reason="Not authenticated")
        return
    await websocket.accept()
    await bridge.handle_connection(websocket, username)
