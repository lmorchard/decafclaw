"""Tests for the browser ambient-ember HTTP surface (#2153).

Covers ``POST /api/browser/tab`` (the extension's debounced fingerprint
ingest), the ``POST /api/asides/{id}/stash`` journal action, duplicate
suppression, evaporation on navigation, and the shared snooze/rate gates.
"""

import time

import pytest
from httpx import ASGITransport, AsyncClient

from decafclaw import asides, embers
from decafclaw.config_types import ExtensionConfig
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
async def authed_client(app, http_config):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        token = create_token(http_config, "testuser")
        login = await c.post("/api/auth/login", json={"token": token})
        c.cookies.update(login.cookies)
        yield c


@pytest.fixture
async def anon_client(app):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
def published(bus):
    events: list[dict] = []

    async def _record(event):
        events.append(event)

    bus.subscribe(_record)
    return events


def _enable_embers(config, **options):
    config.extensions = {"ember_observer": ExtensionConfig(options=options)}


async def _stub_match(config, fp, **kwargs):
    return embers.EmberMatch(kind="person", entity="Jane Doe", source="people-card", score=0.95)


def _seed_pending_ember(config) -> dict:
    record = asides.new_aside(origin_conv_id="", topic="Jane Doe", prompt="touches Jane Doe.")
    record.update({"kind": "ember", "ember_kind": "person", "entity": "Jane Doe", "source": "people-card"})
    asides.append_aside(config, record)
    return record


# -- Auth --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tab_requires_auth(anon_client):
    resp = await anon_client.post("/api/browser/tab", json={"url": "https://example.org"})
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_stash_requires_auth(anon_client):
    resp = await anon_client.post("/api/asides/x/stash")
    assert resp.status_code == 401


# -- Ingest gate -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disabled_without_config_entry(authed_client, http_config):
    resp = await authed_client.post("/api/browser/tab", json={"url": "https://example.org", "title": "hi"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["disabled"] is True
    assert data["ember"] is None


@pytest.mark.asyncio
async def test_snooze_silences_embers(authed_client, http_config, monkeypatch):
    _enable_embers(http_config)
    asides.write_snooze(http_config, 3600)
    monkeypatch.setattr(embers, "evaluate_fingerprint", _stub_match)
    resp = await authed_client.post("/api/browser/tab", json={"url": "https://example.org", "title": "Jane Doe"})
    assert resp.status_code == 200
    assert resp.json()["ember"] is None
    assert asides.read_asides(http_config) == []


@pytest.mark.asyncio
async def test_rate_gate_blocks_burst(authed_client, http_config, monkeypatch):
    _enable_embers(http_config, min_interval_seconds=999999)
    # A recent emission engages the minimum interval.
    emitters = embers.emissions_path(http_config)
    emitters.parent.mkdir(parents=True, exist_ok=True)
    emitters.write_text(f"[{time.time()}]\n", encoding="utf-8")
    monkeypatch.setattr(embers, "evaluate_fingerprint", _stub_match)
    resp = await authed_client.post("/api/browser/tab", json={"url": "https://example.org", "title": "Jane Doe"})
    assert resp.status_code == 200
    assert resp.json()["ember"] is None


# -- Emission ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tab_emits_ember(authed_client, http_config, monkeypatch, published):
    _enable_embers(http_config)
    monkeypatch.setattr(embers, "evaluate_fingerprint", _stub_match)
    resp = await authed_client.post(
        "/api/browser/tab",
        json={"url": "https://example.org/jane", "title": "Jane Doe today", "description": "a plotter interview"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["ember"] is not None
    ember = data["ember"]
    assert ember["kind"] == "ember"
    assert ember["ember_kind"] == "person"
    assert ember["entity"] == "Jane Doe"
    assert ember["tab_title"] == "Jane Doe today"
    # The record is durable in the asides store and pushed on the bus.
    stored = asides.read_asides(http_config)
    assert len(stored) == 1
    assert stored[0]["id"] == ember["id"]
    assert any(e.get("type") == "aside_created" and e.get("aside", {}).get("id") == ember["id"] for e in published)


@pytest.mark.asyncio
async def test_duplicate_url_is_suppressed(authed_client, http_config, monkeypatch):
    _enable_embers(http_config)
    calls = []

    async def _counting(config, fp, **kwargs):
        calls.append(fp.url)
        return await _stub_match(config, fp, **kwargs)

    monkeypatch.setattr(embers, "evaluate_fingerprint", _counting)
    body = {"url": "https://example.org/jane/", "title": "Jane Doe today"}
    first = await authed_client.post("/api/browser/tab", json=body)
    assert first.json()["ember"] is not None
    second = await authed_client.post("/api/browser/tab", json=body)
    assert second.json()["duplicate"] is True
    assert second.json()["ember"] is None
    # Only the first fingerprint was evaluated; only one aside exists.
    assert len(calls) == 1
    assert len(asides.read_asides(http_config)) == 1


# -- Evaporation on navigation -------------------------------------------------------


@pytest.mark.asyncio
async def test_navigation_evaporates_pending_ember(authed_client, http_config, monkeypatch, published):
    _enable_embers(http_config)
    stale = _seed_pending_ember(http_config)
    monkeypatch.setattr(embers, "evaluate_fingerprint", _stub_match)

    resp = await authed_client.post(
        "/api/browser/tab", json={"url": "https://other.example.org/x", "title": "Jane Doe"}
    )
    assert resp.status_code == 200
    assert resp.json()["evaporated"] == [stale["id"]]
    assert asides.get_aside(http_config, stale["id"])["status"] == "evaporated"
    assert any(
        e.get("type") == "aside_resolved" and e.get("id") == stale["id"] and e.get("status") == "evaporated"
        for e in published
    )


@pytest.mark.asyncio
async def test_same_url_does_not_evaporate(authed_client, http_config, monkeypatch):
    _enable_embers(http_config)
    monkeypatch.setattr(embers, "evaluate_fingerprint", _stub_match)
    body = {"url": "https://example.org/jane", "title": "Jane Doe today"}
    await authed_client.post("/api/browser/tab", json=body)
    stale = _seed_pending_ember(http_config)
    resp = await authed_client.post("/api/browser/tab", json=body)
    assert resp.json().get("evaporated") == []
    assert asides.get_aside(http_config, stale["id"])["status"] == "pending"


# -- Stash to journal ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_stash_journals_and_closes(authed_client, http_config, published):
    record = _seed_pending_ember(http_config)

    resp = await authed_client.post(f"/api/asides/{record['id']}/stash")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["aside"]["status"] == "stashed"
    files = list(http_config.vault_agent_journal_dir.rglob("*.md"))
    assert len(files) == 1
    assert "Jane Doe" in files[0].read_text(encoding="utf-8")
    assert any(e.get("type") == "aside_resolved" and e.get("status") == "stashed" for e in published)


@pytest.mark.asyncio
async def test_stash_unknown_is_404(authed_client):
    resp = await authed_client.post("/api/asides/nope/stash")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_stash_resolved_is_409(authed_client, http_config):
    record = _seed_pending_ember(http_config)
    asides.resolve_aside(http_config, record["id"], "dismissed")
    resp = await authed_client.post(f"/api/asides/{record['id']}/stash")
    assert resp.status_code == 409
