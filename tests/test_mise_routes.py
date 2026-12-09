"""Tests for /api/mise REST endpoints (#2165).

The Web UI's Mise en Place inspector reads a ``GET /api/mise`` snapshot:
the persisted ``workspace/mise.json`` when one exists, a live collection
when it does not, and always a live collection on ``?refresh=1``.
"""

import json

import pytest
from httpx import ASGITransport, AsyncClient

from decafclaw import mise as mise_mod
from decafclaw.events import EventBus
from decafclaw.http_server import create_app
from decafclaw.mise import MiseSection, MiseSnapshot, reset_default_registry, write_snapshot
from decafclaw.web.auth import create_token


@pytest.fixture
def http_config(config):
    config.http.enabled = True
    config.http.secret = "test-secret"
    config.http.host = "127.0.0.1"
    config.http.port = 18881
    config.http.base_url = ""
    config.agent_path.mkdir(parents=True, exist_ok=True)
    config.workspace_path.mkdir(parents=True, exist_ok=True)
    return config


@pytest.fixture
async def app(http_config):
    return create_app(http_config, EventBus())


@pytest.fixture
async def client(app, http_config):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        token = create_token(http_config, "testuser")
        resp = await c.post("/api/auth/login", json={"token": token})
        c.cookies = resp.cookies
        yield c


@pytest.fixture
def demo_registry():
    """Swap in a core-free registry with one deterministic probe.

    Returns the list of collect calls so tests can assert whether the
    endpoint collected live or served a persisted snapshot.
    """
    reset_default_registry()
    calls: list[int] = []

    async def demo_probe(ctx):
        calls.append(1)
        return MiseSection(
            name="demo",
            status="ripe",
            summary="2 new journal notes",
            attention_count=2,
            pointers=["https://example.com/issues/1"],
        )

    registry = mise_mod.MiseRegistry(include_core=False)
    registry.register("demo", demo_probe)
    mise_mod._default_registry = registry
    yield calls
    reset_default_registry()


@pytest.mark.asyncio
async def test_mise_collects_and_persists_when_no_snapshot_exists(client, http_config, demo_registry):
    resp = await client.get("/api/mise")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["attention_count"] == 2
    assert [section["name"] for section in data["sections"]] == ["demo"]
    assert data["sections"][0]["status"] == "ripe"
    assert data["sections"][0]["pointers"] == ["https://example.com/issues/1"]
    assert demo_registry  # the fake probe ran exactly once
    assert len(demo_registry) == 1
    # The live collection is persisted so the next read stays cheap.
    persisted = http_config.workspace_path / "mise.json"
    assert persisted.exists()
    assert json.loads(persisted.read_text())["sections"][0]["name"] == "demo"


@pytest.mark.asyncio
async def test_mise_serves_persisted_snapshot_without_collecting(client, http_config, demo_registry):
    stale = MiseSnapshot(
        sections=[MiseSection(name="stale", status="idle", summary="from disk")],
        generated_at="2026-01-01T00:00:00+00:00",
    )
    write_snapshot(stale, http_config.workspace_path / "mise.json")

    resp = await client.get("/api/mise")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert [section["name"] for section in data["sections"]] == ["stale"]
    assert data["generated_at"] == "2026-01-01T00:00:00+00:00"
    # No probe ran: the persisted snapshot answered the request.
    assert demo_registry == []


@pytest.mark.asyncio
async def test_mise_refresh_forces_live_collection(client, http_config, demo_registry):
    stale = MiseSnapshot(sections=[MiseSection(name="stale", status="idle")])
    write_snapshot(stale, http_config.workspace_path / "mise.json")

    resp = await client.get("/api/mise", params={"refresh": "1"})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert [section["name"] for section in data["sections"]] == ["demo"]
    assert len(demo_registry) == 1
    # The refreshed snapshot replaced the persisted one.
    persisted = json.loads((http_config.workspace_path / "mise.json").read_text())
    assert persisted["sections"][0]["name"] == "demo"


@pytest.mark.asyncio
async def test_mise_falls_back_to_collect_on_corrupt_persisted(client, http_config, demo_registry):
    (http_config.workspace_path / "mise.json").write_text("{not json")

    resp = await client.get("/api/mise")
    assert resp.status_code == 200, resp.text
    assert resp.json()["sections"][0]["name"] == "demo"
    assert len(demo_registry) == 1


@pytest.mark.asyncio
async def test_mise_requires_authentication(http_config, demo_registry):
    app = create_app(http_config, EventBus())
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.get("/api/mise")
    assert resp.status_code == 401
    assert demo_registry == []
