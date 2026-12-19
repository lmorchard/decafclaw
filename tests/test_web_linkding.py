"""Tests for the sidecar Linkding save route (#2154)."""

import json

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from decafclaw import linkding
from decafclaw.events import EventBus
from decafclaw.http_server import create_app
from decafclaw.web.auth import create_token

LD_URL = "https://ld.example.test"
LD_TOKEN = "ld-token-123"


@pytest.fixture
def http_config(config):
    config.http.enabled = True
    config.http.secret = "test-secret"
    config.http.host = "127.0.0.1"
    config.http.port = 18891
    config.http.base_url = ""
    config.agent_path.mkdir(parents=True, exist_ok=True)
    config.vault_root.mkdir(parents=True, exist_ok=True)
    config.vault_agent_pages_dir.mkdir(parents=True, exist_ok=True)
    return config


@pytest.fixture
def app(http_config):
    return create_app(http_config, EventBus())


@pytest.fixture
async def client(app, http_config):
    """Authenticated client (valid session cookie)."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        token = create_token(http_config, "testuser")
        resp = await c.post("/api/auth/login", json={"token": token})
        c.cookies = resp.cookies
        yield c


@pytest.fixture
async def anon_client(app):
    """Client without any auth cookie."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
def ld_requests():
    return []


@pytest.fixture
def mock_linkding(monkeypatch, ld_requests):
    def _make_client(timeout: float) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            ld_requests.append(request)
            return httpx.Response(201, json={"id": 7, "url": str(request.url)})

        return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=timeout)

    monkeypatch.setattr(linkding, "_make_client", _make_client)
    return ld_requests


@pytest.fixture
def index_calls(monkeypatch):
    calls = {"indexed": []}

    async def fake_index_entry(config, file_path, entry_text, source_type="memory", **kwargs):
        calls["indexed"].append({"path": file_path, "text": entry_text, "source_type": source_type})
        return True

    def fake_delete_entries(config, file_path, source_type=None):
        pass

    monkeypatch.setattr(linkding, "index_entry", fake_index_entry)
    monkeypatch.setattr(linkding, "delete_entries", fake_delete_entries)
    return calls


async def test_linkding_save_requires_auth(anon_client):
    resp = await anon_client.post("/api/browser/linkding/save", json={"url": "https://example.test/x"})
    assert resp.status_code == 401


async def test_linkding_save_happy_path(client, http_config, mock_linkding, index_calls):
    http_config.linkding.url = LD_URL
    http_config.linkding.token = LD_TOKEN
    resp = await client.post(
        "/api/browser/linkding/save",
        json={
            "url": "https://example.test/article",
            "title": "An Article",
            "description": "About things",
            "content": "warm readability text",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["vault_note"] is not None
    assert body["vault_note"]["created"] is True
    assert body["vault_note"]["indexed"] is True

    # The Linkding API saw the bookmark create call, with scraping disabled.
    assert len(mock_linkding) == 1
    payload = json.loads(mock_linkding[0].content)
    assert payload["url"] == "https://example.test/article"
    assert mock_linkding[0].url.params["disable_scraping"] == "true"
    assert mock_linkding[0].headers["Authorization"] == f"Token {LD_TOKEN}"

    # The vault note exists and was indexed immediately.
    note_path = http_config.vault_root / body["vault_note"]["path"]
    assert note_path.exists()
    assert "warm readability text" in note_path.read_text()
    assert len(index_calls["indexed"]) == 1


async def test_linkding_save_unconfigured_returns_502(client, http_config, mock_linkding):
    # No linkding credentials on http_config.
    resp = await client.post("/api/browser/linkding/save", json={"url": "https://example.test/x"})
    assert resp.status_code == 502
    body = resp.json()
    assert body["ok"] is False
    assert "not configured" in body["error"]


async def test_linkding_save_missing_url_returns_502(client, http_config, mock_linkding):
    http_config.linkding.url = LD_URL
    http_config.linkding.token = LD_TOKEN
    resp = await client.post("/api/browser/linkding/save", json={})
    assert resp.status_code == 502
    assert resp.json()["ok"] is False


async def test_linkding_save_auto_suggests_tags(client, http_config, mock_linkding, index_calls):
    http_config.linkding.url = LD_URL
    http_config.linkding.token = LD_TOKEN
    pages = http_config.vault_agent_pages_dir
    (pages / "Python Notes.md").write_text("---\ntags: [python]\n---\n\n# Python Notes\n")
    resp = await client.post(
        "/api/browser/linkding/save",
        json={"url": "https://example.test/python-thing", "title": "Python thing"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert "python" in [str(t).lower() for t in body["suggested_tags"]]
    payload = json.loads(mock_linkding[0].content)
    assert payload["tag_names"] == body["suggested_tags"]
    # No warm content supplied: bookmark only, no vault note.
    assert body["vault_note"] is None


async def test_linkding_save_publishes_vault_changed(client, app, http_config, mock_linkding, index_calls):
    http_config.linkding.url = LD_URL
    http_config.linkding.token = LD_TOKEN
    events: list[dict] = []

    async def capture(event):
        if event.get("type") == "vault_changed":
            events.append(event)

    app.state.event_bus.subscribe(capture)
    resp = await client.post(
        "/api/browser/linkding/save",
        json={"url": "https://example.test/article", "title": "An Article", "content": "warm text"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert events == [{"type": "vault_changed", "kind": "create", "path": body["vault_note"]["path"]}]
