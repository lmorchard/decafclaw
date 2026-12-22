"""Minimal Chrome DevTools Protocol (CDP) client for the web_research Tier-3 fetch.

Issue #2775: the Tier-3 fallback can point at a real CDP endpoint (e.g.
``http://mandelbrot3:9222`` or ``ws://host:9222/devtools/browser/<id>``)
instead of an HTTP ``POST {"url": ...}`` wrapper sidecar.

This module speaks CDP directly over the ``websockets`` package (a production
dependency), so no Playwright or other heavy runtime dependency is added. The
:class:`CdpSession` is a single-connection client with JSON-RPC id matching,
buffered event delivery, and a background receive loop that fails pending
callers when the connection drops.

Callers (``fetch._fetch_cdp``) own the timeout budget and the CDP command
sequence: create a disposable incognito browser context
(``Target.createBrowserContext``), open a tab inside it, attach with
flatten, navigate, wait for load, and read the document. The session only
moves messages.
"""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol, runtime_checkable

import httpx
import websockets

log = logging.getLogger(__name__)

# How long a single CDP command may take when the caller does not bound it.
DEFAULT_COMMAND_TIMEOUT_SEC = 30.0


class CdpError(Exception):
    """A CDP operation failed: connection, timeout, or protocol error."""


@runtime_checkable
class CdpTransport(Protocol):
    """The message-moving surface :func:`fetch._fetch_cdp` needs from a session.

    :class:`CdpSession` (real WebSocket) and test fakes both satisfy it.
    """

    async def send(self, method: str, params: dict | None = None, *, session_id: str | None = None) -> dict: ...

    async def wait_event(self, method: str, *, session_id: str | None = None, timeout: float | None = None) -> dict: ...

    async def close(self) -> None: ...


CdpConnect = Callable[[str], Awaitable[CdpTransport]]


def resolve_ws_url(cdp_url: str) -> str:
    """Rewrite a CDP endpoint URL to the WebSocket URL to connect to.

    ``cdp://host:port/path`` becomes ``ws://host:port/path``; ``ws://`` and
    ``wss://`` pass through. ``http(s)://`` endpoints are not handled here —
    use :func:`browser_ws_url`, which discovers the debugger URL via
    ``/json/version``.
    """
    url = cdp_url.strip()
    if url.startswith("cdp://"):
        return "ws://" + url[len("cdp://") :]
    if url.startswith(("ws://", "wss://")):
        return url
    raise CdpError(f"unsupported CDP URL scheme in {cdp_url!r} (expected http(s)://, ws://, wss://, or cdp://)")


async def browser_ws_url(cdp_url: str, *, timeout: float, transport: httpx.AsyncBaseTransport | None = None) -> str:
    """Return the browser-level WebSocket URL for ``cdp_url``.

    ``ws(s)://`` and ``cdp://`` URLs are rewritten locally. An ``http(s)://``
    URL (e.g. ``http://mandelbrot3:9222``) is probed at ``/json/version`` and
    its ``webSocketDebuggerUrl`` is returned.
    """
    url = cdp_url.strip()
    if url.startswith(("ws://", "wss://", "cdp://")):
        return resolve_ws_url(url)
    if not url.startswith(("http://", "https://")):
        raise CdpError(f"unsupported CDP URL {cdp_url!r} (expected http(s)://, ws://, wss://, or cdp://)")
    async with httpx.AsyncClient(timeout=timeout, transport=transport) as client:
        resp = await client.get(f"{url.rstrip('/')}/json/version")
        resp.raise_for_status()
    try:
        data = resp.json()
    except ValueError as exc:
        raise CdpError(f"CDP endpoint {url!r} /json/version returned a non-JSON body") from exc
    ws_url = data.get("webSocketDebuggerUrl") if isinstance(data, dict) else None
    if not isinstance(ws_url, str) or not ws_url:
        raise CdpError(f"CDP endpoint {url!r} /json/version has no webSocketDebuggerUrl")
    return ws_url


class CdpSession:
    """One WebSocket connection to a CDP endpoint.

    Commands are JSON-RPC style ``{"id": n, "method": ..., "params": ...}``
    messages; responses are matched by ``id``. Server-pushed events
    (``{"method": ..., "params": ...}``) are buffered per method name and
    handed to :meth:`wait_event`. If the connection drops, every pending
    caller fails with :class:`CdpError` instead of hanging.
    """

    def __init__(self, ws, *, command_timeout: float = DEFAULT_COMMAND_TIMEOUT_SEC):
        self._ws = ws
        self._command_timeout = command_timeout
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._events: dict[str, list[dict]] = {}
        self._event_waiters: dict[str, list[asyncio.Future]] = {}
        self._closed = False
        self._recv_task = asyncio.create_task(self._recv_loop(), name="web_research-cdp-recv")

    @property
    def closed(self) -> bool:
        return self._closed

    async def _recv_loop(self):
        try:
            async for raw in self._ws:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    log.debug("web_research: ignoring non-JSON CDP message")
                    continue
                self._dispatch(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._shutdown(CdpError(f"CDP connection closed: {exc}"))
            return
        self._shutdown(CdpError("CDP connection closed"))

    def _dispatch(self, msg: dict):
        if "id" in msg:
            fut = self._pending.pop(msg["id"], None)
            if fut is None or fut.done():
                return
            if "error" in msg:
                err = msg.get("error") or {}
                fut.set_exception(CdpError(f"{err.get('code', '?')}: {err.get('message', 'CDP error')}"))
            else:
                fut.set_result(msg.get("result") or {})
            return
        method = msg.get("method", "")
        waiters = self._event_waiters.get(method)
        if waiters:
            fut = waiters.pop(0)
            if not fut.done():
                fut.set_result(msg)
        else:
            self._events.setdefault(method, []).append(msg)

    def _shutdown(self, error: CdpError):
        """Mark the session closed and fail every pending caller with ``error``."""
        if self._closed:
            return
        self._closed = True
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(error)
        self._pending.clear()
        for waiters in self._event_waiters.values():
            for fut in waiters:
                if not fut.done():
                    fut.set_exception(error)
        self._event_waiters.clear()

    async def send(self, method: str, params: dict | None = None, *, session_id: str | None = None) -> dict:
        """Send a CDP command and await its response."""
        if self._closed:
            raise CdpError(f"CDP session is closed (cannot send {method})")
        self._next_id += 1
        msg_id = self._next_id
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = fut
        payload: dict = {"id": msg_id, "method": method}
        if params is not None:
            payload["params"] = params
        if session_id:
            payload["sessionId"] = session_id
        try:
            await self._ws.send(json.dumps(payload))
        except Exception as exc:
            self._pending.pop(msg_id, None)
            raise CdpError(f"CDP send failed for {method}: {exc}") from exc
        try:
            return await asyncio.wait_for(fut, timeout=self._command_timeout)
        except asyncio.TimeoutError as exc:
            raise CdpError(f"CDP {method} timed out after {self._command_timeout}s") from exc
        finally:
            self._pending.pop(msg_id, None)

    async def wait_event(self, method: str, *, session_id: str | None = None, timeout: float | None = None) -> dict:
        """Return the next buffered-or-future event for ``method``.

        Events that arrived before this call are buffered and returned first.
        When ``timeout`` is set, raises :class:`CdpError` if no event arrives
        within it; callers may instead bound the call with their own deadline.
        """
        buffered = self._events.get(method)
        if buffered:
            return buffered.pop(0)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._event_waiters.setdefault(method, []).append(fut)
        try:
            if timeout is None:
                return await fut
            try:
                return await asyncio.wait_for(fut, timeout=timeout)
            except asyncio.TimeoutError as exc:
                raise CdpError(f"timed out waiting for {method} event") from exc
        finally:
            waiters = self._event_waiters.get(method)
            if waiters and fut in waiters:
                waiters.remove(fut)

    async def close(self):
        if self._closed:
            return
        self._closed = True
        self._recv_task.cancel()
        try:
            await self._recv_task
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            log.debug("web_research: CDP recv loop ended with %s", exc)
        try:
            await self._ws.close()
        except Exception as exc:
            log.debug("web_research: CDP websocket close failed: %s", exc)


async def open_cdp_session(
    cdp_url: str, *, timeout: float, transport: httpx.AsyncBaseTransport | None = None
) -> CdpSession:
    """Connect to the CDP endpoint ``cdp_url`` and return a live session.

    ``timeout`` bounds the WebSocket handshake (an ``http(s)://`` endpoint is
    also probed at ``/json/version`` within the same budget). Raises
    :class:`CdpError` when the endpoint cannot be reached or understood.
    """
    ws_url = await browser_ws_url(cdp_url, timeout=timeout, transport=transport)
    connect_cm = websockets.connect(ws_url, open_timeout=timeout, max_size=None)
    try:
        ws = await asyncio.wait_for(connect_cm.__aenter__(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise CdpError(f"CDP endpoint {ws_url!r} did not accept a connection within {timeout}s") from exc
    except Exception as exc:
        raise CdpError(f"could not connect to CDP endpoint {ws_url!r}: {exc}") from exc
    return CdpSession(ws)
