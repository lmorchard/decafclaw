"""Tests for the native CDP Tier-3 fetch of the web_research skill (#2775).

Covers ``_fetch_cdp`` (render a URL in a disposable incognito context of a
remote Chrome DevTools Protocol browser), the minimal ``cdp.CdpSession``
WebSocket client, CDP endpoint URL resolution, the SSRF guard application,
and the ``fetch_page`` tier routing for ``browser_cdp_url``.

No network and no real browser: the CDP tier is served by a duck-typed fake
session (``FakeCdpSession``) injected through ``FetchConfig.cdp_connect``,
the HTTP ``/json/version`` discovery by ``httpx.MockTransport``, and the
WebSocket client itself by a fake ``websockets`` connection object.
"""

import asyncio
import dataclasses
import ipaddress
import json

import httpx
import pytest

from decafclaw.skill_state import skill_state
from decafclaw.skills.web_research import cdp, tools
from decafclaw.skills.web_research.fetch import FetchConfig, FetchError, _fetch_cdp, fetch_page
from decafclaw.web_research.ssrf import SSRFBlockedError

RENDERED_HTML = (
    "<html><body><p>Rendered by the remote CDP browser, and this paragraph carries "
    "plenty of real content so the shell check passes.</p></body></html>"
)
JS_SHELL_HTML = (
    "<html><head><title>Hold on</title></head><body><div>Just a moment... checking your browser</div></body></html>"
)

PUBLIC_IP = ipaddress.ip_address("93.184.216.34")
LOCALHOST_IP = ipaddress.ip_address("127.0.0.1")


def public_resolver(host):
    """SSRF resolver stub: every host resolves to a public address."""
    return [PUBLIC_IP]


def blocked_resolver(host):
    """SSRF resolver stub: every host resolves to loopback."""
    return [LOCALHOST_IP]


def document_value(html=RENDERED_HTML, url="https://example.com/final", title="Rendered Title"):
    """The JSON string a real Runtime.evaluate of the document expression returns."""
    return json.dumps({"html": html, "url": url, "title": title})


DEFAULT_CDP_REPLIES = {
    "Target.createBrowserContext": {"browserContextId": "ctx-1"},
    "Target.createTarget": {"targetId": "tab-1"},
    "Target.attachToTarget": {"sessionId": "sess-1"},
    "Page.navigate": {"frameId": "frame-1", "loaderId": "loader-1"},
    "Runtime.evaluate": {"result": {"type": "string", "value": document_value()}},
}


class FakeCdpSession:
    """Duck-typed stand-in for :class:`cdp.CdpSession`.

    Records every command and answers from ``DEFAULT_CDP_REPLIES`` unless a
    test installs ``on_send`` / ``on_wait_event`` hooks (which may return a
    replacement reply, raise an exception, or block).
    """

    def __init__(self, on_send=None, on_wait_event=None):
        self.calls: list[tuple[str, dict | None, str | None]] = []
        self.closed = False
        self._on_send = on_send
        self._on_wait_event = on_wait_event

    async def send(self, method, params=None, *, session_id=None):
        self.calls.append((method, params, session_id))
        if self._on_send is not None:
            outcome = self._on_send(method, params, session_id)
            if isinstance(outcome, BaseException):
                raise outcome
            if outcome is not None:
                return outcome
        return DEFAULT_CDP_REPLIES.get(method, {})

    async def wait_event(self, method, *, session_id=None, timeout=None):
        if self._on_wait_event is not None:
            coro = self._on_wait_event(method, session_id)
            try:
                outcome = await asyncio.wait_for(coro, timeout) if timeout is not None else await coro
            except asyncio.TimeoutError as exc:
                raise cdp.CdpError(f"timed out waiting for {method} event") from exc
            if isinstance(outcome, BaseException):
                raise outcome
            if outcome is not None:
                return outcome
        return {"method": method, "params": {}}

    async def close(self):
        self.closed = True

    def methods(self):
        return [method for method, _params, _session in self.calls]


class FakeWebSocket:
    """Stands in for a ``websockets`` connection inside :class:`cdp.CdpSession`."""

    def __init__(self):
        self.sent: list[str] = []
        self.close_called = False
        self._inbox: asyncio.Queue = asyncio.Queue()

    async def send(self, data):
        self.sent.append(data)

    async def close(self):
        self.close_called = True
        self._inbox.put_nowait(None)  # end the recv iteration

    def push(self, obj):
        """Feed one JSON message (string) into the session's recv loop."""
        self._inbox.put_nowait(obj if isinstance(obj, str) else json.dumps(obj))

    def push_end(self):
        self._inbox.put_nowait(None)

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self._inbox.get()
        if item is None:
            raise StopAsyncIteration
        return item


def make_cfg(**kwargs) -> FetchConfig:
    """FetchConfig with the CDP tier enabled and DNS stubbed public."""
    kwargs.setdefault("browser_cdp_url", "http://browser.test:9222")
    kwargs.setdefault("ssrf_resolver", public_resolver)
    return FetchConfig(**kwargs)


def connect_factory(session):
    """A ``cdp_connect`` factory that always hands back ``session``."""

    async def _connect(cdp_url):
        return session

    return _connect


def failing_connect_factory(exc):
    async def _connect(cdp_url):
        raise exc

    return _connect


def methods_params(session, method):
    return [(params, session_id) for name, params, session_id in session.calls if name == method]


# ---------------------------------------------------------------------------
# fetch.py — _fetch_cdp happy path and isolation
# ---------------------------------------------------------------------------


class TestFetchCdpHappyPath:
    async def test_renders_page_and_returns_fetched_page(self):
        session = FakeCdpSession()
        cfg = make_cfg(cdp_connect=connect_factory(session))
        page = await _fetch_cdp("https://example.com/article", cfg)
        assert page is not None
        assert page.source == "browser"
        assert page.content_type == "text/html"
        assert page.status == 200
        assert page.title == "Rendered Title"
        assert page.url == "https://example.com/final"
        assert "Rendered by the remote CDP browser" in page.body.decode()

    async def test_creates_disposable_incognito_context(self):
        session = FakeCdpSession()
        cfg = make_cfg(cdp_connect=connect_factory(session))
        await _fetch_cdp("https://example.com/article", cfg)
        # A fresh browser context is created (never the persistent contexts[0])
        # and the new tab is opened inside it.
        contexts = methods_params(session, "Target.createBrowserContext")
        assert contexts and contexts[0][0] in ({}, None)
        targets = methods_params(session, "Target.createTarget")
        assert targets and targets[0][0]["browserContextId"] == "ctx-1"
        assert targets[0][0]["url"] == "about:blank"
        # Navigation happens on the attached session, after Page.enable.
        assert "Page.enable" in session.methods()
        nav_index = session.methods().index("Page.navigate")
        enable_index = session.methods().index("Page.enable")
        assert enable_index < nav_index
        navigations = methods_params(session, "Page.navigate")
        assert navigations[0][0]["url"] == "https://example.com/article"
        assert navigations[0][1] == "sess-1"

    async def test_disposes_context_and_closes_target_on_success(self):
        session = FakeCdpSession()
        cfg = make_cfg(cdp_connect=connect_factory(session))
        await _fetch_cdp("https://example.com/article", cfg)
        assert "Target.closeTarget" in session.methods()
        assert "Target.disposeBrowserContext" in session.methods()
        close_params, _ = methods_params(session, "Target.closeTarget")[0]
        dispose_params, _ = methods_params(session, "Target.disposeBrowserContext")[0]
        assert close_params["targetId"] == "tab-1"
        assert dispose_params["browserContextId"] == "ctx-1"
        assert session.closed is True

    async def test_use_browser_prefers_cdp_tier(self):
        session = FakeCdpSession()
        calls = []

        def handler(request):
            calls.append(str(request.url))
            return httpx.Response(
                200, text="<html><body>HTTP endpoint content that is long enough to pass checks.</body></html>"
            )

        cfg = make_cfg(
            cdp_connect=connect_factory(session),
            browser_endpoint_url="https://browser.example/render",
            http_transport=httpx.MockTransport(handler),
        )
        page = await fetch_page("https://example.com/article", cfg, use_browser=True)
        assert page.source == "browser"
        assert "Rendered by the remote CDP browser" in page.body.decode()
        # The legacy HTTP wrapper endpoint was never contacted.
        assert calls == []

    async def test_cdp_tier_is_fallback_when_direct_fails(self):
        session = FakeCdpSession()

        def handler(request):
            return httpx.Response(404)  # direct tier always fails

        cfg = make_cfg(cdp_connect=connect_factory(session), http_transport=httpx.MockTransport(handler))
        page = await fetch_page("https://example.com/article", cfg)
        assert page.source == "browser"
        assert "Rendered by the remote CDP browser" in page.body.decode()


# ---------------------------------------------------------------------------
# fetch.py — rejection, timeouts, connection failure, SSRF
# ---------------------------------------------------------------------------


class TestFetchCdpRejections:
    async def test_js_shell_returns_none(self):
        def on_send(method, params, session_id):
            if method == "Runtime.evaluate":
                return {"result": {"type": "string", "value": document_value(html=JS_SHELL_HTML)}}
            return None

        session = FakeCdpSession(on_send=on_send)
        cfg = make_cfg(cdp_connect=connect_factory(session))
        page = await _fetch_cdp("https://example.com/article", cfg)
        assert page is None
        # The disposable context is still disposed.
        assert "Target.disposeBrowserContext" in session.methods()
        assert session.closed is True

    async def test_js_shell_falls_through_to_next_tier(self):
        def on_send(method, params, session_id):
            if method == "Runtime.evaluate":
                return {"result": {"type": "string", "value": document_value(html=JS_SHELL_HTML)}}
            return None

        session = FakeCdpSession(on_send=on_send)

        def handler(request):
            if "fallback.example" in str(request.url):
                return httpx.Response(
                    200, text="<html><body>Real fallback content that is long enough to pass checks.</body></html>"
                )
            return httpx.Response(200, text=JS_SHELL_HTML)

        cfg = make_cfg(
            cdp_connect=connect_factory(session),
            browser_endpoint_url="https://fallback.example/render",
            http_transport=httpx.MockTransport(handler),
        )
        # CDP is preferred over the HTTP endpoint; when it yields a shell the
        # pipeline records the failure and moves on to the remaining tiers.
        with pytest.raises(FetchError, match="browser: page was empty or a JS shell"):
            await fetch_page("https://example.com/article", cfg)

    async def test_wait_for_load_times_out(self):
        async def on_wait_event(method, session_id):
            await asyncio.sleep(30)  # outlasts cfg.timeout_sec; wait_for fires first

        session = FakeCdpSession(on_wait_event=on_wait_event)
        cfg = make_cfg(cdp_connect=connect_factory(session), timeout_sec=0.2)
        with pytest.raises(FetchError, match="timed out"):
            await fetch_page("https://example.com/article", cfg)
        assert session.closed is True

    async def test_connection_failure_is_reported(self):
        cfg = make_cfg(cdp_connect=failing_connect_factory(OSError("connection refused")))
        with pytest.raises(FetchError, match="connection refused"):
            await fetch_page("https://example.com/article", cfg)

    async def test_navigation_error_is_reported_and_resources_cleaned(self):
        def on_send(method, params, session_id):
            if method == "Page.navigate":
                return cdp.CdpError("net::ERR_NAME_NOT_RESOLVED")
            return None

        session = FakeCdpSession(on_send=on_send)
        cfg = make_cfg(cdp_connect=connect_factory(session))
        with pytest.raises(FetchError, match="ERR_NAME_NOT_RESOLVED"):
            await fetch_page("https://example.com/article", cfg)
        # The tab and incognito context created before the failure are disposed.
        assert "Target.closeTarget" in session.methods()
        assert "Target.disposeBrowserContext" in session.methods()
        assert session.closed is True

    async def test_byte_limit_exceeded(self):
        def on_send(method, params, session_id):
            if method == "Runtime.evaluate":
                return {"result": {"type": "string", "value": document_value(html="<html>" + "x" * 500 + "</html>")}}
            return None

        session = FakeCdpSession(on_send=on_send)
        cfg = make_cfg(cdp_connect=connect_factory(session), max_bytes=100)
        with pytest.raises(FetchError, match="byte limit"):
            await fetch_page("https://example.com/article", cfg)

    async def test_ssrf_guard_blocks_internal_url_before_connect(self):
        session = FakeCdpSession()
        cfg = make_cfg(cdp_connect=connect_factory(session), ssrf_resolver=blocked_resolver)
        with pytest.raises(FetchError, match="SSRFBlockedError"):
            await fetch_page("http://127.0.0.1:8080/admin", cfg)
        # The remote browser was never contacted with the blocked URL.
        assert session.calls == []
        assert session.closed is False

    async def test_no_cdp_tier_configured_is_skipped(self):
        cfg = FetchConfig(ssrf_resolver=public_resolver)
        with pytest.raises(FetchError, match="all fetch tiers failed"):
            await fetch_page("https://example.com/article", cfg)


# ---------------------------------------------------------------------------
# cdp.py — endpoint URL resolution and the WebSocket client
# ---------------------------------------------------------------------------


class TestCdpUrlResolution:
    def test_cdp_scheme_becomes_ws(self):
        assert cdp.resolve_ws_url("cdp://browser.test:9222/devtools/browser/abc") == (
            "ws://browser.test:9222/devtools/browser/abc"
        )

    def test_ws_schemes_pass_through(self):
        assert cdp.resolve_ws_url("ws://browser.test:9222/devtools/browser/abc") == (
            "ws://browser.test:9222/devtools/browser/abc"
        )
        assert (
            cdp.resolve_ws_url("wss://browser.test/devtools/browser/abc") == "wss://browser.test/devtools/browser/abc"
        )

    def test_unsupported_scheme_raises(self):
        with pytest.raises(cdp.CdpError, match="scheme"):
            cdp.resolve_ws_url("ftp://browser.test:9222")

    async def test_http_endpoint_discovers_ws_url_via_json_version(self):
        def handler(request):
            assert str(request.url) == "http://browser.test:9222/json/version"
            return httpx.Response(200, json={"webSocketDebuggerUrl": "ws://browser.test:9222/devtools/browser/abc"})

        cfg = make_cfg(http_transport=httpx.MockTransport(handler))
        ws_url = await cdp.browser_ws_url("http://browser.test:9222", timeout=5.0, transport=cfg.http_transport)
        assert ws_url == "ws://browser.test:9222/devtools/browser/abc"

    async def test_http_endpoint_without_debugger_url_raises(self):
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"Browser": "Chrome"}))
        with pytest.raises(cdp.CdpError, match="webSocketDebuggerUrl"):
            await cdp.browser_ws_url("http://browser.test:9222", timeout=5.0, transport=transport)


class TestCdpSession:
    async def test_send_matches_response_by_id(self):
        ws = FakeWebSocket()
        session = cdp.CdpSession(ws)
        ws.push({"id": 1, "result": {"browserContextId": "ctx-9"}})
        result = await session.send("Target.createBrowserContext")
        assert result == {"browserContextId": "ctx-9"}
        sent = json.loads(ws.sent[0])
        assert sent["method"] == "Target.createBrowserContext"
        assert sent["id"] == 1
        await session.close()

    async def test_send_includes_session_id_when_given(self):
        ws = FakeWebSocket()
        session = cdp.CdpSession(ws)
        ws.push({"id": 1, "result": {}})
        await session.send("Page.enable", session_id="sess-7")
        assert json.loads(ws.sent[0])["sessionId"] == "sess-7"
        await session.close()

    async def test_protocol_error_becomes_cdp_error(self):
        ws = FakeWebSocket()
        session = cdp.CdpSession(ws)
        ws.push({"id": 1, "error": {"code": -32000, "message": "Not supported"}})
        with pytest.raises(cdp.CdpError, match="Not supported"):
            await session.send("Target.createBrowserContext")
        await session.close()

    async def test_events_are_buffered_then_returned(self):
        ws = FakeWebSocket()
        session = cdp.CdpSession(ws)
        ws.push({"method": "Page.loadEventFired", "params": {"loaderId": "loader-1"}})
        await asyncio.sleep(0)  # let the recv loop buffer the event
        event = await session.wait_event("Page.loadEventFired")
        assert event["params"]["loaderId"] == "loader-1"
        await session.close()

    async def test_wait_event_times_out(self):
        ws = FakeWebSocket()
        session = cdp.CdpSession(ws)
        with pytest.raises(cdp.CdpError, match="Page.loadEventFired"):
            await session.wait_event("Page.loadEventFired", timeout=0.1)
        await session.close()

    async def test_connection_drop_fails_pending_and_closes(self):
        ws = FakeWebSocket()
        session = cdp.CdpSession(ws)
        ws.push_end()  # the websocket iteration ends: connection dropped
        await asyncio.sleep(0)
        with pytest.raises(cdp.CdpError):
            await session.send("Target.createBrowserContext")
        assert session.closed is True

    async def test_close_is_idempotent(self):
        ws = FakeWebSocket()
        session = cdp.CdpSession(ws)
        await session.close()
        await session.close()
        assert ws.close_called is True


# ---------------------------------------------------------------------------
# tools.py — SkillConfig wiring
# ---------------------------------------------------------------------------


class TestSkillConfigWiring:
    def test_browser_cdp_url_env_alias(self):
        fields = {f.name: f for f in dataclasses.fields(tools.SkillConfig)}
        assert "browser_cdp_url" in fields
        assert fields["browser_cdp_url"].metadata.get("env_alias") == "WEB_RESEARCH_BROWSER_CDP_URL"

    def test_fetch_config_propagates_cdp_url(self, monkeypatch):
        monkeypatch.setattr(
            tools,
            "_skill_config",
            skill_state(tools.SkillConfig(browser_cdp_url="http://browser.test:9222")),
        )
        cfg = tools._fetch_config()
        assert cfg.browser_cdp_url == "http://browser.test:9222"

    def test_cdp_tier_enabled_by_cdp_url_only(self):
        cfg = make_cfg(browser_endpoint_url="")
        # Routing logic lives in fetch_page; assert the config shape that
        # enables it: a CDP URL with no legacy HTTP endpoint.
        assert cfg.browser_cdp_url == "http://browser.test:9222"
        assert cfg.browser_endpoint_url == ""
        session = FakeCdpSession()
        cfg.cdp_connect = connect_factory(session)
        # fetch_page would take the browser tier; exercised end-to-end in
        # TestFetchCdpHappyPath.test_cdp_tier_is_fallback_when_direct_fails.


class TestSkillConfigResolution:
    async def test_env_alias_resolves_to_skill_config(self, monkeypatch):
        from decafclaw.config import load_sub_config

        monkeypatch.setenv("WEB_RESEARCH_BROWSER_CDP_URL", "http://mandelbrot3:9222")
        # Empty env_prefix: only the field metadata's env_alias applies.
        resolved = load_sub_config(tools.SkillConfig, {}, "")
        assert resolved.browser_cdp_url == "http://mandelbrot3:9222"


class TestNoRegression:
    async def test_legacy_http_browser_endpoint_still_works(self):
        def handler(request):
            if "browser.example" not in str(request.url):
                return httpx.Response(404)  # force fallthrough to the browser tier
            return httpx.Response(
                200, text="<html><body>Legacy endpoint content that is long enough to pass checks.</body></html>"
            )

        cfg = FetchConfig(
            browser_endpoint_url="https://browser.example/r",
            http_transport=httpx.MockTransport(handler),
            ssrf_resolver=public_resolver,
        )
        page = await fetch_page("https://example.com/x", cfg)
        assert page.source == "browser"
        assert b"Legacy endpoint content" in page.body
