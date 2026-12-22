"""Bearer-token auth for the framed Web UI and /ws/chat (#2781).

Inside a ``chrome-extension://`` panel the iframe of ``http://127.0.0.1`` is
a cross-site subresource, so the ``SameSite=Lax`` session cookie is not sent
and ``SameSite=None`` does not survive third-party cookie blocking. One
resolver therefore accepts the ``dfc_`` token as an ``Authorization: Bearer``
header on ``/api`` and as a ``?token=`` query parameter on ``/ws/chat``,
while ordinary tabs keep the cookie exactly as before.
"""

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from decafclaw.events import EventBus
from decafclaw.http_server import create_app
from decafclaw.web.auth import create_token


@pytest.fixture
def http_config(config):
    config.http.enabled = True
    config.http.secret = "test-secret"
    config.http.host = "127.0.0.1"
    config.http.port = 18882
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
async def client(app):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


# -- Criterion 1: Authorization: Bearer header on /api --------------------------


@pytest.mark.asyncio
async def test_bearer_header_authenticates_without_cookie(client, http_config):
    """A valid bearer header authenticates an ``_authenticated`` route with
    no session cookie present, and creates no session (no Set-Cookie)."""
    token = create_token(http_config, "testuser")
    resp = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    assert resp.json() == {"username": "testuser"}
    assert "set-cookie" not in resp.headers


@pytest.mark.asyncio
async def test_bearer_header_authenticates_other_gated_routes(client, http_config):
    """The resolver sits behind the shared ``_authenticated`` decorator, so
    every gated route accepts the header, not just ``/api/auth/me``."""
    token = create_token(http_config, "testuser")
    resp = await client.get("/api/conversations", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_invalid_bearer_header_fails_401_without_session(client):
    """An invalid bearer token fails 401 and creates no session."""
    resp = await client.get("/api/auth/me", headers={"Authorization": "Bearer dfc_not_a_real_token"})
    assert resp.status_code == 401
    assert resp.json() == {"error": "not authenticated"}
    assert "set-cookie" not in resp.headers


@pytest.mark.asyncio
async def test_missing_authorization_still_401(client):
    """No credential at all keeps the existing uniform 401."""
    resp = await client.get("/api/auth/me")
    assert resp.status_code == 401
    assert resp.json() == {"error": "not authenticated"}


# -- Criterion 3: ordinary tabs keep the cookie behaviour -----------------------


@pytest.mark.asyncio
async def test_cookie_login_flow_unchanged(client, http_config):
    """Login still sets the ``SameSite=Lax`` cookie and the cookie alone
    authenticates subsequent requests — with no bearer header involved."""
    token = create_token(http_config, "testuser")
    login = await client.post("/api/auth/login", json={"token": token})
    assert login.status_code == 200
    cookie = login.headers["set-cookie"]
    assert "SameSite=lax" in cookie
    assert "HttpOnly" in cookie
    client.cookies.update(login.cookies)
    resp = await client.get("/api/auth/me")
    assert resp.status_code == 200
    assert resp.json() == {"username": "testuser"}


# -- Criterion 2: /ws/chat?token= ------------------------------------------------


def test_ws_chat_accepts_token_query_param(app, http_config):
    """``/ws/chat?token=dfc_…`` authenticates like ``/ws/browser`` already
    does: the socket is accepted (no 4001 close)."""
    client = TestClient(app)
    token = create_token(http_config, "les")
    with client.websocket_connect(f"/ws/chat?token={token}"):
        pass


def test_ws_chat_rejects_bad_token_query_param(app):
    """A bad query token still closes with code 4001 before accept."""
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/chat?token=dfc_not_a_real_token"):
            pass
    assert exc_info.value.code == 4001


def test_ws_chat_accepts_cookie(app, http_config):
    """The cookie path on /ws/chat is unchanged for ordinary tabs."""
    client = TestClient(app)
    client.cookies.set("decafclaw_session", create_token(http_config, "les"))
    with client.websocket_connect("/ws/chat"):
        pass


def test_ws_chat_rejects_missing_credentials(app):
    """No token and no cookie still closes with 4001."""
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/chat"):
            pass
    assert exc_info.value.code == 4001
