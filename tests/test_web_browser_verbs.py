"""Tests for the browser sidecar capture-verb routes (#2155).

``POST /api/browser/verbs/{verb}`` is the chip trigger: the sidecar posts
the active tab's context plus the conversation it is framed in, and the
daemon enqueues one USER-kind agent turn whose prompt was pre-composed
from the verb registry (:mod:`decafclaw.capture_verbs`). ``GET
/api/browser/verbs`` serves the pre-composed chip catalog.
"""

import pytest
from httpx import ASGITransport, AsyncClient

from decafclaw.conversation_manager import TurnKind
from decafclaw.events import EventBus
from decafclaw.http_server import create_app
from decafclaw.web.auth import create_token
from decafclaw.web.conversations import ConversationIndex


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


class _FakeManager:
    """Records enqueue_turn calls without running an agent loop."""

    def __init__(self):
        self.turns = []

    async def enqueue_turn(self, conv_id, **kwargs):
        self.turns.append((conv_id, kwargs))

        class _Future:
            queued = False
            rate_limited = False

        return _Future()


@pytest.fixture
async def manager():
    return _FakeManager()


@pytest.fixture
async def client(http_config, bus, manager):
    app = create_app(http_config, bus, manager=manager)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        token = create_token(http_config, "testuser")
        login = await c.post("/api/auth/login", json={"token": token})
        c.cookies.update(login.cookies)
        yield c


@pytest.fixture
async def anon_client(http_config, bus, manager):
    app = create_app(http_config, bus, manager=manager)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _seed_conversation(config, user_id="testuser", title="Sidecar chat"):
    index = ConversationIndex(config)
    return index.create(user_id, title=title)


# -- Auth guards -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_catalog_requires_auth(anon_client):
    resp = await anon_client.get("/api/browser/verbs")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_trigger_requires_auth(anon_client):
    resp = await anon_client.post("/api/browser/verbs/spark", json={})
    assert resp.status_code == 401


# -- Chip catalog ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_catalog_lists_the_three_chips(client):
    resp = await client.get("/api/browser/verbs")
    assert resp.status_code == 200
    verbs = resp.json()["verbs"]
    assert [v["name"] for v in verbs] == ["rhyme", "spark", "who"]
    for verb in verbs:
        assert verb["label"]
        assert verb["question"]


# -- Trigger validation ----------------------------------------------------------


@pytest.mark.asyncio
async def test_trigger_unknown_verb_is_404(client):
    resp = await client.post("/api/browser/verbs/nope", json={"conversation_id": "x"})
    assert resp.status_code == 404
    assert "nope" in resp.json()["error"]


@pytest.mark.asyncio
async def test_trigger_requires_conversation_id(client, http_config):
    conv = _seed_conversation(http_config)
    resp = await client.post("/api/browser/verbs/spark", json={"url": "https://example.test/"})
    assert resp.status_code == 400
    assert "conversation_id" in resp.json()["error"]


@pytest.mark.asyncio
async def test_trigger_unknown_conversation_is_404(client):
    resp = await client.post(
        "/api/browser/verbs/spark",
        json={"conversation_id": "web-nope", "url": "https://example.test/"},
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_trigger_other_users_conversation_is_404(client, http_config):
    conv = _seed_conversation(http_config, user_id="otheruser")
    resp = await client.post(
        "/api/browser/verbs/spark",
        json={"conversation_id": conv.conv_id, "url": "https://example.test/"},
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_trigger_requires_some_tab_context(client, http_config):
    conv = _seed_conversation(http_config)
    resp = await client.post("/api/browser/verbs/spark", json={"conversation_id": conv.conv_id})
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_trigger_without_manager_is_503(http_config, bus):
    app = create_app(http_config, bus)  # no manager
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        token = create_token(http_config, "testuser")
        login = await c.post("/api/auth/login", json={"token": token})
        c.cookies.update(login.cookies)
        conv = _seed_conversation(http_config)
        resp = await c.post(
            "/api/browser/verbs/spark",
            json={"conversation_id": conv.conv_id, "url": "https://example.test/"},
        )
    assert resp.status_code == 503
    assert resp.json()["error"]


# -- Happy path ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_trigger_enqueues_user_turn_with_composed_prompt(client, http_config, manager):
    conv = _seed_conversation(http_config)
    resp = await client.post(
        "/api/browser/verbs/spark",
        json={
            "conversation_id": conv.conv_id,
            "url": "https://example.test/article",
            "title": "An Interesting Article",
            "byline": "Ada Byron",
            "selection": "Knowledge is a delta between two models.",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["conv_id"] == conv.conv_id

    assert len(manager.turns) == 1
    conv_id, kwargs = manager.turns[0]
    assert conv_id == conv.conv_id
    assert kwargs["kind"] is TurnKind.USER
    assert kwargs["user_id"] == "testuser"
    prompt = kwargs["prompt"]
    # The composed prompt carries the tab context and the verb's instruction.
    assert "https://example.test/article" in prompt
    assert "An Interesting Article" in prompt
    assert "Ada Byron" in prompt
    assert "Knowledge is a delta between two models." in prompt
    assert "#sparks" in prompt
    # Provenance metadata for audit/debug.
    meta = kwargs["metadata"]
    assert meta["capture_verb"] == "spark"
    assert meta["browser_sidecar"] is True
    assert meta["source_url"] == "https://example.test/article"


@pytest.mark.asyncio
async def test_trigger_each_verb_composes_its_own_prompt(client, http_config, manager):
    conv = _seed_conversation(http_config)
    for name in ("rhyme", "who"):
        resp = await client.post(
            f"/api/browser/verbs/{name}",
            json={"conversation_id": conv.conv_id, "url": "https://example.test/", "title": "T"},
        )
        assert resp.status_code == 200
    prompts = [kwargs["prompt"] for _, kwargs in manager.turns]
    assert len(prompts) == 2
    assert any("linkding" in p.lower() for p in prompts)
    assert any("people" in p.lower() for p in prompts)
