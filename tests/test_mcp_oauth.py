"""OAuth for MCP HTTP servers (#36).

Covers the spec's test list: config parsing, token storage, provider wiring,
the needs_auth state and its notification, the authorize/callback web routes,
the restart-refresh SDK workaround, admin-tool refusal of the token store,
and mcp_status visibility. No network calls: the SDK's auth flow is driven
with hand-built httpx2 requests/responses, and the routes run against the
ASGI app with stubbed registry behavior.
"""

import asyncio
import contextlib
import json
import logging
import time

import pytest
from httpx import ASGITransport, AsyncClient
from mcp.client.auth import OAuthClientProvider
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

import decafclaw.mcp_client as mcp_client
from decafclaw import notifications
from decafclaw.events import EventBus
from decafclaw.mcp_client import (
    ConnState,
    MCPAuthorizationRequired,
    MCPRegistry,
    MCPServerConfig,
    MCPServerState,
    OAuthFlowOutcome,
    _InteractiveOAuthFlow,
    load_mcp_config,
)
from decafclaw.mcp_oauth import FileTokenStorage
from decafclaw.media import ToolResult
from decafclaw.web.auth import create_token

LINEAR_URL = "https://mcp.linear.app/mcp"


def _write_servers(config, servers: dict):
    config.agent_path.mkdir(parents=True, exist_ok=True)
    (config.agent_path / "mcp_servers.json").write_text(json.dumps({"mcpServers": servers}))


def _oauth_server(name: str = "linear", **kwargs) -> MCPServerConfig:
    kwargs.setdefault("type", "http")
    kwargs.setdefault("url", LINEAR_URL)
    return MCPServerConfig(name=name, auth="oauth", **kwargs)


def _http_config(config):
    config.http.enabled = True
    config.http.base_url = "https://decaf.example"
    return config


# -- 1. Config shape ------------------------------------------------------------


def test_load_mcp_config_reads_auth(config):
    _write_servers(
        config,
        {
            "linear": {"type": "http", "url": LINEAR_URL, "auth": "oauth"},
            "plain": {"type": "http", "url": "https://example.com/mcp"},
        },
    )
    configs = {c.name: c for c in load_mcp_config(config)}
    assert configs["linear"].auth == "oauth"
    assert configs["plain"].auth == ""


def test_load_mcp_config_skips_oauth_on_stdio(config, caplog):
    _write_servers(
        config,
        {"local": {"type": "stdio", "command": "echo", "auth": "oauth"}},
    )
    with caplog.at_level(logging.WARNING):
        configs = load_mcp_config(config)
    assert configs == []
    assert "oauth" in caplog.text


def test_load_mcp_config_unknown_auth_warns(config, caplog):
    _write_servers(config, {"srv": {"type": "http", "url": LINEAR_URL, "auth": "oauth2"}})
    with caplog.at_level(logging.WARNING):
        configs = load_mcp_config(config)
    assert [c.auth for c in configs] == [""]
    assert "unknown auth" in caplog.text


# -- 2. Token storage -----------------------------------------------------------


@pytest.mark.asyncio
async def test_file_token_storage_round_trip(config):
    storage = FileTokenStorage(config.agent_path, "linear")
    token = OAuthToken(access_token="acc", refresh_token="ref", expires_in=3600, scope="read")
    info = OAuthClientInformationFull(client_id="cid", client_secret="sec")

    await storage.set_tokens(token)
    await storage.set_client_info(info)

    path = config.agent_path / "mcp_oauth" / "linear.json"
    assert path.exists()
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert oct(path.parent.stat().st_mode & 0o777) == "0o700"

    loaded = await storage.get_tokens()
    assert loaded is not None
    assert loaded.access_token == "acc"
    assert loaded.refresh_token == "ref"
    loaded_info = await storage.get_client_info()
    assert loaded_info is not None
    assert loaded_info.client_id == "cid"
    assert loaded_info.client_secret == "sec"
    # The stored expiry backs the restart-refresh workaround.
    assert storage.token_expiry_time() is not None
    assert storage.token_expiry_time() > time.time()


@pytest.mark.asyncio
async def test_file_token_storage_corrupt_reads_empty(config):
    path = config.agent_path / "mcp_oauth" / "linear.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json at all")

    storage = FileTokenStorage(config.agent_path, "linear")
    assert await storage.get_tokens() is None
    assert await storage.get_client_info() is None
    assert storage.token_expiry_time() is None


@pytest.mark.asyncio
async def test_file_token_storage_token_without_expiry(config):
    storage = FileTokenStorage(config.agent_path, "srv")
    await storage.set_tokens(OAuthToken(access_token="acc"))
    assert storage.token_expiry_time() is None
    loaded = await storage.get_tokens()
    assert loaded is not None and loaded.access_token == "acc"


# -- 3. _connect_http wiring ----------------------------------------------------


@pytest.mark.asyncio
async def test_connect_http_passes_oauth_provider(config, monkeypatch):
    _http_config(config)
    captured: dict = {}

    @contextlib.asynccontextmanager
    async def fake_open(server_config, message_handler, *, modern, auth=None):
        captured["auth"] = auth
        captured["headers"] = server_config.headers
        yield type("Session", (), {"server_capabilities": None})()

    monkeypatch.setattr(mcp_client, "_open_http_session", fake_open)
    registry = MCPRegistry(config=config)

    stack = contextlib.AsyncExitStack()
    await registry._connect_http(stack, _oauth_server())
    auth = captured["auth"]
    assert isinstance(auth, OAuthClientProvider)
    assert auth.context.client_metadata.client_name == "DecafClaw"
    redirect_uris = [str(uri) for uri in auth.context.client_metadata.redirect_uris]
    assert redirect_uris == ["https://decaf.example/api/mcp/oauth/callback"]
    await stack.aclose()

    # A headers-only server behaves as before: no auth on the client.
    stack2 = contextlib.AsyncExitStack()
    await registry._connect_http(
        stack2,
        MCPServerConfig(name="plain", type="http", url=LINEAR_URL, headers={"X-Key": "v"}),
    )
    assert captured["auth"] is None
    await stack2.aclose()


@pytest.mark.asyncio
async def test_connect_http_oauth_without_http_server_parks_needs_auth(config):
    # http.enabled stays False: OAuth cannot run here. The real guard in
    # _oauth_auth_for raises, connect_server parks the server in needs_auth,
    # and no notification is sent (the authorize link would be dead).
    registry = MCPRegistry(config=config)
    await registry.connect_server(_oauth_server())
    assert registry.servers["linear"].status == ConnState.NEEDS_AUTH
    records, _ = notifications.read_inbox(config)
    assert records == []


@pytest.mark.asyncio
async def test_noninteractive_redirect_handler_raises(config):
    _http_config(config)
    registry = MCPRegistry(config=config)
    provider = registry._oauth_auth_for(_oauth_server())
    with pytest.raises(MCPAuthorizationRequired):
        await provider.context.redirect_handler("https://mcp.linear.app/authorize?state=abc")


# -- 4. needs_auth state, notification, no auto-retry ---------------------------


@pytest.mark.asyncio
async def test_noninteractive_401_sets_needs_auth_and_notifies(config):
    _http_config(config)
    attempts: list[str] = []
    registry = MCPRegistry(event_bus=EventBus(), config=config)

    async def fake_connect_http(exit_stack, server_config, message_handler=None):
        attempts.append(server_config.name)
        raise MCPAuthorizationRequired("server returned 401")

    registry._connect_http = fake_connect_http

    await registry.connect_server(_oauth_server())

    state = registry.servers["linear"]
    assert state.status == ConnState.NEEDS_AUTH
    assert "401" in (state.error or "")

    # Exactly one notification, category mcp, absolute authorize link.
    records, _ = notifications.read_inbox(config)
    mcp_records = [r for r in records if r.category == "mcp"]
    assert len(mcp_records) == 1
    assert mcp_records[0].link == "https://decaf.example/api/mcp/oauth/linear/authorize"

    # Auto-reconnect must not retry a needs_auth server.
    assert await registry._maybe_reconnect("linear") is False
    assert attempts == ["linear"]

    # A tool call points at the authorize URL instead of pretending to reconnect.
    caller = registry._make_tool_caller("linear", "some_tool", 30000)
    result = await caller({})
    assert isinstance(result, ToolResult)
    assert "needs authorization" in result.text
    assert "https://decaf.example/api/mcp/oauth/linear/authorize" in result.text


@pytest.mark.asyncio
async def test_needs_auth_recognized_inside_exception_group(config):
    _http_config(config)
    registry = MCPRegistry(config=config)

    async def fake_connect_http(exit_stack, server_config, message_handler=None):
        raise BaseExceptionGroup("task group", [MCPAuthorizationRequired("server returned 401")])

    registry._connect_http = fake_connect_http
    await registry.connect_server(_oauth_server())
    assert registry.servers["linear"].status == ConnState.NEEDS_AUTH


# -- 5/6. Web routes ------------------------------------------------------------


@pytest.fixture
def app(config):
    from decafclaw.http_server import create_app

    return create_app(config, EventBus())


async def _login(app, config, username: str) -> AsyncClient:
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    token = create_token(config, username)
    response = await client.post("/api/auth/login", json={"token": token})
    assert response.status_code == 200
    client.cookies = response.cookies
    return client


@pytest.fixture
async def oauth_client(app, config):
    registry = MCPRegistry(config=config)
    registry.servers["linear"] = MCPServerState(config=_oauth_server(), status=ConnState.NEEDS_AUTH)
    registry.servers["plain"] = MCPServerState(
        config=MCPServerConfig(name="plain", type="http", url=LINEAR_URL),
        status=ConnState.CONNECTED,
    )
    monkeypatched = mcp_client._registry
    mcp_client._registry = registry
    try:
        client = await _login(app, config, "testuser")
        try:
            yield client
        finally:
            await client.aclose()
    finally:
        mcp_client._registry = monkeypatched


@pytest.mark.asyncio
async def test_authorize_route_requires_session(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/mcp/oauth/linear/authorize")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_authorize_route_404_unknown_or_non_oauth(oauth_client):
    response = await oauth_client.get("/api/mcp/oauth/nope/authorize")
    assert response.status_code == 404

    response = await oauth_client.get("/api/mcp/oauth/plain/authorize")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_authorize_route_302_to_provider(oauth_client, monkeypatch):
    registry = mcp_client._registry

    async def fake_authorize(name, username):
        assert username == "testuser"
        return OAuthFlowOutcome(authorize_url="https://mcp.linear.app/authorize?state=xyz")

    monkeypatch.setattr(registry, "authorize_server", fake_authorize)
    response = await oauth_client.get("/api/mcp/oauth/linear/authorize", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "https://mcp.linear.app/authorize?state=xyz"


def _seed_flow(registry, state_token: str, username: str) -> _InteractiveOAuthFlow:
    """Register a pending interactive flow as if the provider had asked for it."""
    flow = _InteractiveOAuthFlow.create("linear", username)
    registry._oauth_flows[state_token] = flow
    return flow


@pytest.mark.asyncio
async def test_authorize_server_runs_interactive_flow(config):
    """authorize_server delivers the provider URL, then the callback completes the connect."""
    _http_config(config)
    registry = MCPRegistry(config=config)
    registry.servers["linear"] = MCPServerState(config=_oauth_server(), status=ConnState.NEEDS_AUTH)

    async def fake_connect_http(exit_stack, server_config, message_handler=None):
        # Stand in for the SDK's 401: build the provider, let its redirect
        # handler fire, wait for the callback the way a real connect would.
        from unittest.mock import AsyncMock, MagicMock

        provider = registry._oauth_auth_for(server_config)
        await provider.context.redirect_handler("https://mcp.linear.app/authorize?state=tok-e2e")
        result = await provider.context.callback_handler()
        assert result.code == "code-123"
        assert result.state == "tok-e2e"
        session = MagicMock()
        session.server_capabilities = None
        session.list_tools = AsyncMock(return_value=MagicMock(tools=[]))
        return session

    registry._connect_http = fake_connect_http

    outcome = await registry.authorize_server("linear", "testuser")
    assert outcome.authorize_url == "https://mcp.linear.app/authorize?state=tok-e2e"

    # The flow is pending; delivering the code lets the connect finish.
    flow = registry.complete_oauth_flow("tok-e2e", "testuser", "code-123")
    assert flow is not None
    await asyncio.wait_for(registry.servers["linear"].settled_event.wait(), timeout=5)
    assert registry.servers["linear"].status == ConnState.CONNECTED


@pytest.mark.asyncio
async def test_callback_timeout_parks_needs_auth(config, monkeypatch):
    """An abandoned browser flow times out and parks the server in needs_auth."""
    _http_config(config)
    monkeypatch.setattr(mcp_client, "_OAUTH_CALLBACK_TIMEOUT_S", 0.05)
    registry = MCPRegistry(config=config)
    registry.servers["linear"] = MCPServerState(config=_oauth_server(), status=ConnState.NEEDS_AUTH)

    async def fake_connect_http(exit_stack, server_config, message_handler=None):
        provider = registry._oauth_auth_for(server_config)
        await provider.context.redirect_handler("https://mcp.linear.app/authorize?state=tok-slow")
        # Never resolved by a browser: the callback handler must time out.
        await provider.context.callback_handler()
        raise AssertionError("callback_handler should not have completed")

    registry._connect_http = fake_connect_http

    outcome = await registry.authorize_server("linear", "testuser")
    assert outcome.authorize_url == "https://mcp.linear.app/authorize?state=tok-slow"

    await asyncio.wait_for(registry.servers["linear"].settled_event.wait(), timeout=5)
    state = registry.servers["linear"]
    assert state.status == ConnState.NEEDS_AUTH
    assert "not completed" in (state.error or "")
    # The user gets the link again, exactly once.
    records, _ = notifications.read_inbox(config)
    assert len([r for r in records if r.category == "mcp"]) == 1


@pytest.mark.asyncio
async def test_callback_route_unknown_state_400(oauth_client):
    response = await oauth_client.get("/api/mcp/oauth/callback?code=abc&state=nope")
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_callback_route_other_user_400(oauth_client, app, config):
    registry = mcp_client._registry
    flow = _seed_flow(registry, "tok-alice", "alice")

    # A second web user tries to complete Alice's flow.
    bob = await _login(app, config, "bob")
    try:
        response = await bob.get("/api/mcp/oauth/callback?code=abc&state=tok-alice")
    finally:
        await bob.aclose()

    assert response.status_code == 400
    assert not flow.callback_future.done()


@pytest.mark.asyncio
async def test_callback_route_valid_resolves_flow(oauth_client):
    registry = mcp_client._registry
    flow = _seed_flow(registry, "tok-good", "testuser")
    state = registry.servers["linear"]

    async def settle_connected():
        await asyncio.wait_for(flow.callback_future, timeout=5)
        state.status = ConnState.CONNECTED
        state.settled_event.set()

    task = asyncio.create_task(settle_connected())
    try:
        response = await oauth_client.get("/api/mcp/oauth/callback?code=abc&state=tok-good")
    finally:
        await task

    assert response.status_code == 200
    assert "Connected" in response.text
    assert flow.callback_future.done()
    result = flow.callback_future.result()
    assert result.code == "abc"
    assert result.state == "tok-good"


@pytest.mark.asyncio
async def test_callback_route_error_ends_flow(oauth_client):
    registry = mcp_client._registry
    flow = _seed_flow(registry, "tok-denied", "testuser")

    response = await oauth_client.get("/api/mcp/oauth/callback?error=access_denied&state=tok-denied")
    assert response.status_code == 200
    assert "access_denied" in response.text
    assert flow.callback_future.done()
    # Consume the exception the flow was failed with, as the SDK would.
    with pytest.raises(MCPAuthorizationRequired):
        await flow.callback_future


# -- 7. Restart refresh (SDK workaround pin) ------------------------------------


@pytest.mark.asyncio
async def test_restart_with_expired_token_refreshes_without_user(config):
    import httpx2

    _http_config(config)
    storage = FileTokenStorage(config.agent_path, "linear")
    # Simulate a previous run's store: an EXPIRED access token, a refresh
    # token, and registered client info.
    storage.path.parent.mkdir(parents=True, exist_ok=True)
    storage.path.write_text(
        json.dumps(
            {
                "tokens": {
                    "access_token": "expired-access",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "refresh_token": "refresh-me",
                },
                "token_expires_at": time.time() - 100,
                "client_info": {"client_id": "client-1"},
            }
        )
    )

    registry = MCPRegistry(config=config)
    provider = registry._oauth_auth_for(_oauth_server())
    redirect_calls: list[str] = []

    async def spy_redirect(url):
        redirect_calls.append(url)

    provider.context.redirect_handler = spy_redirect

    # Drive the SDK's auth flow the way httpx2 would: first yielded request,
    # then the response we hand back in.
    request = httpx2.Request("GET", LINEAR_URL)
    flow = provider.async_auth_flow(request)
    first = await flow.__anext__()

    # The stored expiry was restored, so the expired token is not valid: the
    # provider refreshes instead of calling the redirect handler.
    assert redirect_calls == []
    assert str(first.url) == "https://mcp.linear.app/token"
    body = first.content
    assert b"grant_type=refresh_token" in body
    assert b"refresh_token=refresh-me" in body

    refresh_response = httpx2.Response(
        status_code=200,
        json={
            "access_token": "fresh-access",
            "token_type": "Bearer",
            "expires_in": 3600,
            "refresh_token": "refresh-me",
        },
        request=first,
    )
    retried = await flow.asend(refresh_response)
    assert retried.headers["Authorization"] == "Bearer fresh-access"
    await flow.aclose()

    # The fresh token persisted for the next restart.
    stored = await storage.get_tokens()
    assert stored is not None
    assert stored.access_token == "fresh-access"
    assert storage.token_expiry_time() is not None
    assert storage.token_expiry_time() > time.time()


# -- 8. Admin tools refuse the token store --------------------------------------


@pytest.mark.asyncio
async def test_admin_tools_refuse_mcp_oauth(config, ctx):
    from decafclaw.tools.admin_tools import (
        tool_admin_append,
        tool_admin_delete,
        tool_admin_edit,
        tool_admin_list,
        tool_admin_read,
        tool_admin_replace_lines,
        tool_admin_write,
    )

    token_path = config.agent_path / "mcp_oauth" / "linear.json"
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(json.dumps({"tokens": {"access_token": "secret"}}))

    import inspect

    async def refused(result):
        if inspect.isawaitable(result):
            result = await result
        assert isinstance(result, ToolResult), f"expected refusal, got {result!r}"
        assert "protected secret" in result.text

    await refused(tool_admin_read(ctx, "mcp_oauth/linear.json"))
    await refused(tool_admin_list(ctx, "mcp_oauth"))
    await refused(tool_admin_write(ctx, "mcp_oauth/linear.json", "evil"))
    await refused(tool_admin_append(ctx, "mcp_oauth/linear.json", "evil"))
    await refused(tool_admin_replace_lines(ctx, "mcp_oauth/linear.json", 1, 2))
    await refused(tool_admin_edit(ctx, "mcp_oauth/linear.json", "old", "new"))
    await refused(tool_admin_delete(ctx, "mcp_oauth/linear.json"))

    # The file itself is untouched.
    assert json.loads(token_path.read_text())["tokens"]["access_token"] == "secret"


# -- 9. mcp_status visibility ----------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_status_shows_needs_auth_and_authorize_url(config, ctx, monkeypatch):
    from decafclaw.skills.mcp.tools import tool_mcp_status

    _http_config(config)
    registry = MCPRegistry(config=config)
    registry.servers["linear"] = MCPServerState(config=_oauth_server(), status=ConnState.NEEDS_AUTH)
    monkeypatch.setattr(mcp_client, "_registry", registry)

    result = await tool_mcp_status(ctx)
    assert isinstance(result, str)
    assert "needs_auth" in result
    assert "https://decaf.example/api/mcp/oauth/linear/authorize" in result


@pytest.mark.asyncio
async def test_mcp_status_shows_needs_auth_for_on_demand_server(config, ctx, monkeypatch):
    """An on_demand OAuth server in needs_auth must not read as on-demand (#2575).

    The connection state takes precedence over the on-demand display override:
    otherwise the user sees 'on-demand (tools not loaded)' for a server that
    actually needs a browser authorization, hiding the problem and the link.
    """
    from decafclaw.skills.mcp.tools import tool_mcp_status

    _http_config(config)
    registry = MCPRegistry(config=config)
    registry.servers["linear"] = MCPServerState(config=_oauth_server(mode="on_demand"), status=ConnState.NEEDS_AUTH)
    monkeypatch.setattr(mcp_client, "_registry", registry)

    result = await tool_mcp_status(ctx)
    assert isinstance(result, str)
    assert "needs_auth" in result
    assert "on-demand (tools not loaded" not in result
    assert "https://decaf.example/api/mcp/oauth/linear/authorize" in result


@pytest.mark.asyncio
async def test_mcp_status_shows_failed_for_on_demand_server(config, ctx, monkeypatch):
    """A failed on_demand server must surface 'failed', not the on-demand label."""
    from decafclaw.skills.mcp.tools import tool_mcp_status

    _http_config(config)
    registry = MCPRegistry(config=config)
    registry.servers["linear"] = MCPServerState(config=_oauth_server(mode="on_demand"), status=ConnState.FAILED)
    monkeypatch.setattr(mcp_client, "_registry", registry)

    result = await tool_mcp_status(ctx)
    assert isinstance(result, str)
    assert "failed" in result
    assert "on-demand (tools not loaded" not in result


@pytest.mark.asyncio
async def test_mcp_status_keeps_on_demand_label_when_healthy(config, ctx, monkeypatch):
    """A healthy on_demand server still shows the on-demand label (regression guard)."""
    from decafclaw.skills.mcp.tools import tool_mcp_status

    _http_config(config)
    registry = MCPRegistry(config=config)
    registry.servers["linear"] = MCPServerState(config=_oauth_server(mode="on_demand"))
    monkeypatch.setattr(mcp_client, "_registry", registry)

    result = await tool_mcp_status(ctx)
    assert "on-demand (tools not loaded" in result


# -- 10. RFC 6749 §2.3.1 Basic-auth fix (#2575) ---------------------------------


def _seed_basic_auth_client(config, *, token_endpoint_auth_method: str = "client_secret_basic"):
    """Seed a stored registration + tokens for the given auth method."""
    storage = FileTokenStorage(config.agent_path, "linear")
    storage.path.parent.mkdir(parents=True, exist_ok=True)
    storage.path.write_text(
        json.dumps(
            {
                "tokens": {
                    "access_token": "expired-access",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "refresh_token": "refresh-me",
                },
                "token_expires_at": time.time() - 100,
                "client_info": {
                    "client_id": "client-1",
                    "client_secret": "shh-secret",
                    "token_endpoint_auth_method": token_endpoint_auth_method,
                },
            }
        )
    )
    return storage


@pytest.mark.asyncio
async def test_oauth_auth_for_uses_basic_auth_fixed_provider(config):
    """The registry builds the subclass provider whose context applies the fix."""
    from decafclaw.mcp_oauth import DecafClawOAuthClientProvider, _BasicAuthFixedContext

    _http_config(config)
    registry = MCPRegistry(config=config)
    provider = registry._oauth_auth_for(_oauth_server())
    assert isinstance(provider, DecafClawOAuthClientProvider)
    assert isinstance(provider.context, _BasicAuthFixedContext)


@pytest.mark.asyncio
async def test_refresh_with_basic_auth_omits_client_id_from_body(config):
    """A client_secret_basic refresh sends Basic auth with no client_id in the body.

    This is the exact shape Linear rejects ('Client must not use multiple
    authentication methods'): Authorization: Basic AND client_id in the form.
    """
    import httpx2

    _http_config(config)
    storage = _seed_basic_auth_client(config)

    registry = MCPRegistry(config=config)
    provider = registry._oauth_auth_for(_oauth_server())
    provider.context.token_expiry_time = storage.token_expiry_time()

    request = httpx2.Request("GET", LINEAR_URL)
    flow = provider.async_auth_flow(request)
    first = await flow.__anext__()

    # The token request authenticates with HTTP Basic ...
    assert first.headers["Authorization"].startswith("Basic ")
    # ... and carries neither client_id nor client_secret in the form body.
    body = first.content.decode()
    assert "grant_type=refresh_token" in body
    assert "refresh_token=refresh-me" in body
    assert "client_id" not in body
    assert "client_secret" not in body
    await flow.aclose()


@pytest.mark.asyncio
async def test_token_exchange_with_basic_auth_omits_client_id_from_body(config):
    """The authorization-code exchange (not just refresh) omits client_id too."""
    import httpx2

    _http_config(config)
    registry = MCPRegistry(config=config)
    provider = registry._oauth_auth_for(_oauth_server())

    from mcp.shared.auth import OAuthClientInformationFull

    provider.context.client_info = OAuthClientInformationFull(
        client_id="client-1",
        client_secret="shh-secret",
        token_endpoint_auth_method="client_secret_basic",
    )
    provider.context.oauth_metadata = None  # force the /token fallback URL

    request = await provider._exchange_token_authorization_code("code-1", "verifier-1")
    assert isinstance(request, httpx2.Request)
    assert request.headers["Authorization"].startswith("Basic ")
    body = request.content.decode()
    assert "grant_type=authorization_code" in body
    assert "code=code-1" in body
    assert "client_id" not in body
    assert "client_secret" not in body


@pytest.mark.asyncio
async def test_client_secret_post_keeps_client_id_in_body(config):
    """The fix must not touch client_secret_post: client_id stays in the body there."""
    _http_config(config)
    registry = MCPRegistry(config=config)
    provider = registry._oauth_auth_for(_oauth_server())

    from mcp.shared.auth import OAuthClientInformationFull

    provider.context.client_info = OAuthClientInformationFull(
        client_id="client-1",
        client_secret="shh-secret",
        token_endpoint_auth_method="client_secret_post",
    )

    data, headers = provider.context.prepare_token_auth(
        {"grant_type": "refresh_token", "refresh_token": "r", "client_id": "client-1"},
        {"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert "Authorization" not in headers
    assert data["client_id"] == "client-1"
    assert data["client_secret"] == "shh-secret"


@pytest.mark.asyncio
async def test_basic_auth_fix_skips_when_no_client_secret(config):
    """A 'none'-method client (no secret, no Basic header) leaves client_id alone."""
    _http_config(config)
    registry = MCPRegistry(config=config)
    provider = registry._oauth_auth_for(_oauth_server())

    from mcp.shared.auth import OAuthClientInformationFull

    provider.context.client_info = OAuthClientInformationFull(client_id="client-1", token_endpoint_auth_method="none")
    data, headers = provider.context.prepare_token_auth({"grant_type": "refresh_token", "client_id": "client-1"}, {})
    assert "Authorization" not in headers
    assert data["client_id"] == "client-1"
