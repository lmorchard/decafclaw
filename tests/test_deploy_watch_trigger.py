"""Tests for the post-deploy health-watch trigger (#2334).

A forward deploy completes inside ``scripts/deploy_runner.py``, whose
post-start hooks may call ``scripts/deploy_watch.py`` — a stdlib-only
helper that POSTs to the authenticated local endpoint
``POST /api/ops/deploy-watch``. The endpoint creates a dedicated watch
conversation and schedules a delayed wake turn carrying the deployed
commit range and deploy timestamp, without blocking the runner or
altering rollback behavior.

These tests cover the endpoint half of that chain: authentication,
conversation creation with a provenance note, sidecar-persisted delayed
wake (surviving restart), delay validation, and the no-manager refusal.
The helper script itself is covered in ``tests/test_deploy_watch_script.py``
and the placeholder wiring in ``tests/test_deploy_runner.py``.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from decafclaw.archive import read_archive
from decafclaw.conversation_manager import ConversationManager, TurnKind
from decafclaw.events import EventBus
from decafclaw.http_server import create_app
from decafclaw.scheduled_wakes import ScheduledWakeManager, load_scheduled_wakes
from decafclaw.web.auth import create_token
from decafclaw.web.conversations import ConversationIndex

PREV_SHA = "a" * 40
NEW_SHA = "b" * 40


async def _no_sleep(_seconds):
    """Let wake timers fire immediately in tests; delay arithmetic is covered separately."""
    return


@pytest.fixture
def manager(config):
    bus = EventBus()
    return ConversationManager(config, bus)


@pytest.fixture
def http_config(config, monkeypatch, tmp_path):
    config.http.enabled = True
    config.http.secret = "test-secret"
    config.http.host = "127.0.0.1"
    config.http.port = 18881
    config.http.base_url = ""
    monkeypatch.chdir(tmp_path)
    config.agent.data_home = "data"
    config.agent_path.mkdir(parents=True, exist_ok=True)
    config.workspace_path.mkdir(parents=True, exist_ok=True)
    return config


@pytest.fixture
def app(http_config, manager):
    return create_app(http_config, manager.event_bus, manager=manager)


@pytest.fixture
async def client(app, http_config):
    """Client with a valid auth cookie, mirroring tests/web/conftest.py."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        token = create_token(http_config, "testuser")
        resp = await c.post("/api/auth/login", json={"token": token})
        c.cookies = resp.cookies
        yield c


async def _trigger(client, **overrides):
    body = {"prev_sha": PREV_SHA, "new_sha": NEW_SHA}
    body.update(overrides)
    resp = await client.post("/api/ops/deploy-watch", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_deploy_watch_requires_authentication(app, http_config):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.post("/api/ops/deploy-watch", json={"new_sha": NEW_SHA})
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_deploy_watch_creates_conversation_and_schedules_wake(client, manager, http_config):
    body = await _trigger(client, delay_seconds=200)

    conv_id = body["conv_id"]
    assert body["schedule_id"].startswith("wake_")
    assert body["delay_seconds"] == 200
    fire_at = datetime.fromisoformat(body["fire_at"])
    assert fire_at.tzinfo is not None
    # The wake fires ~200s out, not immediately.
    delta = (fire_at - datetime.now(timezone.utc)).total_seconds()
    assert 190 <= delta <= 210

    # A dedicated conversation exists, owned by the authenticated user,
    # titled with the deployed commit.
    conv = ConversationIndex(http_config).get(conv_id)
    assert conv is not None
    assert conv.user_id == "testuser"
    assert NEW_SHA[:12] in conv.title

    # The wake is durable in the conversation's sidecar, carrying the
    # deploy facts.
    schedules = load_scheduled_wakes(http_config, conv_id)
    assert len(schedules) == 1
    wake = schedules[0]
    assert wake.schedule_id == body["schedule_id"]
    assert wake.delay_seconds == 200
    assert wake.user_id == "testuser"
    facts = wake.metadata["deploy_watch"]
    assert facts["prev_sha"] == PREV_SHA
    assert facts["new_sha"] == NEW_SHA
    assert facts["deployed_at"]

    # Cleanup: drop the in-memory timer so the test loop has no pending task.
    await manager.scheduled_wakes.cancel_all_for_conversation(conv_id)


@pytest.mark.asyncio
async def test_deploy_watch_seeds_provenance_note(client, manager, http_config):
    body = await _trigger(client)
    conv_id = body["conv_id"]

    messages = read_archive(http_config, conv_id)
    notes = [m for m in messages if m.get("role") == "system"]
    assert notes, "expected a seeded system provenance note"
    text = notes[0]["content"]
    # The note carries the deploy facts, points at the skill, and gives the
    # conversation's own conv:// link for alert back-references.
    assert PREV_SHA in text
    assert NEW_SHA in text
    assert "deploy_watch" in text
    assert f"conv://{conv_id}" in text

    await manager.scheduled_wakes.cancel_all_for_conversation(conv_id)


@pytest.mark.asyncio
async def test_deploy_watch_default_delay_within_issue_window(client, manager, http_config):
    body = await _trigger(client)
    # The issue settles on a default of ~180-300s so a meaningful runtime
    # window exists before the wake inspects it.
    assert 180 <= body["delay_seconds"] <= 300
    await manager.scheduled_wakes.cancel_all_for_conversation(body["conv_id"])


@pytest.mark.asyncio
async def test_deploy_watch_rejects_invalid_delay(client):
    resp = await client.post("/api/ops/deploy-watch", json={"new_sha": NEW_SHA, "delay_seconds": 0})
    assert resp.status_code == 400
    resp = await client.post("/api/ops/deploy-watch", json={"new_sha": NEW_SHA, "delay_seconds": 10**9})
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_deploy_watch_wake_survives_restart(client, manager, http_config, config):
    """The wake persists via the sidecar and a restarted manager fires it."""
    body = await _trigger(client)
    conv_id = body["conv_id"]
    # A restart loses in-memory timers; cancel them the way shutdown would,
    # leaving only the sidecar behind.
    await manager.scheduled_wakes.cancel_all_for_conversation(conv_id)

    mock = MagicMock()
    mock.config = config
    mock.enqueue_turn = AsyncMock()
    restarted = ScheduledWakeManager(config, manager=mock, sleep=_no_sleep)
    recovered = await restarted.startup_scan_conversation(conv_id)
    assert recovered == 1

    # Let the recovered timer task run to completion.
    tasks = [t for t in restarted._tasks.values()]
    await asyncio.gather(*tasks, return_exceptions=True)

    mock.enqueue_turn.assert_awaited_once()
    kwargs = mock.enqueue_turn.await_args.kwargs
    assert kwargs["conv_id"] == conv_id
    assert kwargs["kind"] == TurnKind.WAKE
    # The wake prompt steers toward the skill and carries the commit range.
    assert "deploy_watch" in kwargs["prompt"]
    assert NEW_SHA[:12] in kwargs["prompt"]


@pytest.mark.asyncio
async def test_deploy_watch_without_manager_refuses(http_config):
    """Without a ConversationManager there is no wake scheduler: refuse, do not fake it."""
    app = create_app(http_config, EventBus())
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        token = create_token(http_config, "testuser")
        resp = await c.post("/api/auth/login", json={"token": token})
        c.cookies = resp.cookies
        resp = await c.post("/api/ops/deploy-watch", json={"new_sha": NEW_SHA})
    assert resp.status_code == 503
