"""CORS tests for the ``/actions/*`` notification callback routes (#1795).

The ntfy desktop web client runs at ``https://ntfy.lmorchard.com`` and
``fetch``es the Approve/Deny action URLs from a browser document. Unless the
callback server answers cross-origin preflights from the page's origin —
including Chrome's Private Network Access probe, which a public page
reaching a private tailnet address triggers — the browser blocks the
request before it reaches the server. The web UI itself is same-origin, so
CORS must apply only to ``/actions/*``.
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from decafclaw.events import EventBus
from decafclaw.http_server import create_app

PAGE_ORIGIN = "https://ntfy.example"
OTHER_ORIGIN = "https://evil.example"


def _http_config(config, allowed_origins):
    config.http.enabled = True
    config.http.secret = "test-secret"
    config.http.allowed_origins = list(allowed_origins)
    return config


def _preflight(origin: str, *, method: str = "POST", private_network: bool = False) -> dict[str, str]:
    headers = {"Origin": origin, "Access-Control-Request-Method": method}
    if private_network:
        headers["Access-Control-Request-Private-Network"] = "true"
    return headers


async def _request(config, method: str, path: str, **kwargs):
    app = create_app(config, EventBus())
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, path, **kwargs)


# -- Preflight from allowed origins ---------------------------------------------


@pytest.mark.asyncio
async def test_preflight_from_allowed_origin_returns_cors_headers(config):
    _http_config(config, [PAGE_ORIGIN])
    resp = await _request(config, "OPTIONS", "/actions/confirm", headers=_preflight(PAGE_ORIGIN))
    assert resp.status_code == 200
    assert resp.headers["access-control-allow-origin"] == PAGE_ORIGIN
    assert "POST" in resp.headers["access-control-allow-methods"]


@pytest.mark.asyncio
async def test_preflight_answers_private_network_probe(config):
    """Chrome requires ``Access-Control-Allow-Private-Network`` when a public
    page (ntfy.lmorchard.com) reaches a private tailnet address."""
    _http_config(config, [PAGE_ORIGIN])
    resp = await _request(config, "OPTIONS", "/actions/confirm", headers=_preflight(PAGE_ORIGIN, private_network=True))
    assert resp.status_code == 200
    assert resp.headers["access-control-allow-private-network"] == "true"


@pytest.mark.asyncio
async def test_cancel_route_also_answers_preflight(config):
    _http_config(config, [PAGE_ORIGIN])
    resp = await _request(config, "OPTIONS", "/actions/cancel", headers=_preflight(PAGE_ORIGIN))
    assert resp.status_code == 200
    assert resp.headers["access-control-allow-origin"] == PAGE_ORIGIN


# -- Disallowed / unchanged behavior --------------------------------------------


@pytest.mark.asyncio
async def test_preflight_from_disallowed_origin_gets_no_allow_origin(config):
    _http_config(config, [PAGE_ORIGIN])
    resp = await _request(config, "OPTIONS", "/actions/confirm", headers=_preflight(OTHER_ORIGIN))
    assert "access-control-allow-origin" not in resp.headers


@pytest.mark.asyncio
async def test_empty_allowlist_emits_no_cors_headers(config):
    """Default (empty) allowlist keeps today's behavior: no CORS headers."""
    _http_config(config, [])
    resp = await _request(config, "OPTIONS", "/actions/confirm", headers=_preflight(PAGE_ORIGIN, private_network=True))
    assert not [name for name in resp.headers if name.lower().startswith("access-control-")]


@pytest.mark.asyncio
async def test_non_action_routes_stay_same_origin(config):
    """The web UI is same-origin; CORS headers must not leak onto other routes."""
    _http_config(config, [PAGE_ORIGIN])
    resp = await _request(config, "GET", "/health", headers={"Origin": PAGE_ORIGIN})
    assert resp.status_code == 200
    assert "access-control-allow-origin" not in resp.headers


# -- Actual (simple) requests -----------------------------------------------------


@pytest.mark.asyncio
async def test_post_from_allowed_origin_is_readable_by_the_page(config):
    """ntfy's action buttons POST without a preflight; the response must carry
    the allow-origin header or the browser hides it from the page."""
    _http_config(config, [PAGE_ORIGIN])
    resp = await _request(config, "POST", "/actions/confirm?secret=test-secret", headers={"Origin": PAGE_ORIGIN})
    assert resp.status_code == 200
    assert resp.headers["access-control-allow-origin"] == PAGE_ORIGIN
