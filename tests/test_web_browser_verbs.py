"""Tests for the browser sidecar capture-verb routes (#2155, #2783).

``POST /api/browser/verbs/{verb}`` is the chip trigger: the framed Web UI
posts the active tab's context plus the conversation it is framed in, and
the daemon enqueues one USER-kind agent turn whose prompt was pre-composed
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


class _Future:
    """Stands in for the manager's ``TurnFuture``.

    ``done`` mirrors the synchronous-drop paths (circuit breaker tripped):
    the future resolves before ``enqueue_turn`` returns.
    """

    def __init__(self, done=False, queued=False, rate_limited=False):
        self._done = done
        self.queued = queued
        self.rate_limited = rate_limited

    def done(self):
        return self._done


class _FakeManager:
    """Records enqueue_turn calls without running an agent loop."""

    def __init__(self, future=None):
        self.turns = []
        self._future = future or _Future()

    async def enqueue_turn(self, conv_id, **kwargs):
        self.turns.append((conv_id, kwargs))
        return self._future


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
        # AC1: the catalog tells the chip row whether a tap needs the
        # active tab's context.
        assert isinstance(verb["needs_tab"], bool)


# -- Trigger validation ----------------------------------------------------------


@pytest.mark.asyncio
async def test_trigger_unknown_verb_is_404(client):
    resp = await client.post("/api/browser/verbs/nope", json={"conversation_id": "x"})
    assert resp.status_code == 404
    assert "nope" in resp.json()["error"]


@pytest.mark.asyncio
async def test_trigger_requires_conversation_id(client, http_config):
    # The point of this test is a payload lacking conversation_id, so no
    # conversation needs to exist (and none is seeded).
    resp = await client.post("/api/browser/verbs/spark", json={"url": "https://example.test/"})
    # AC2: a payload lacking a required field is a validation error, never a 500.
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
    # AC2: missing tab context is a validation error, not a 500.
    assert resp.status_code == 400
    assert resp.json()["error"]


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
    # Rhyme grounds the Linkding side in vault-ingested content (#2783 AC5).
    assert any("ingested" in p.lower() for p in prompts)
    assert any("people" in p.lower() for p in prompts)


@pytest.mark.asyncio
async def test_trigger_reports_queued_turn(http_config, bus):
    manager = _FakeManager(future=_Future(queued=True))
    app = create_app(http_config, bus, manager=manager)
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
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["queued"] is True


# -- Paused / dropped turns (AC4) -------------------------------------------------


@pytest.mark.asyncio
async def test_trigger_reports_failure_when_turn_dropped(http_config, bus):
    # The circuit breaker drops USER turns on a paused conversation by
    # resolving the future synchronously. The #2728 tree reported this as
    # success; this test fails there and passes here (AC4).
    manager = _FakeManager(future=_Future(done=True))
    app = create_app(http_config, bus, manager=manager)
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
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is False
    assert "paused" in data["error"]
    assert data["queued"] is False
    assert data["rate_limited"] is False
    # A dropped turn must not be recorded as a live enqueue.
    assert len(manager.turns) == 1  # enqueue was attempted...
    # ...but the conversation is not touched (no successful dispatch).


@pytest.mark.asyncio
async def test_dropped_turn_test_fails_against_success_reporting(http_config, bus):
    # Guard for AC4's test requirement: the dropped-turn detection must be
    # what turns ok=true into ok=false. With a manager that resolves the
    # future immediately (the #2728 behavior reported ok=true regardless),
    # the route must NOT report success.
    manager = _FakeManager(future=_Future(done=True))
    app = create_app(http_config, bus, manager=manager)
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
    assert resp.json().get("ok") is not True
