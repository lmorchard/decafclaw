"""Tests for the external triggers webhook endpoint (#2734).

``POST /api/triggers/{trigger_id}/webhook`` is authenticated with a
per-trigger bearer token. These tests cover the issue's success conditions
for the webhook surface:

- a valid secret enqueues the delivery (durable queue file),
- missing or invalid secrets return 401/403,
- oversized payloads return 413,
- a disabled trigger rejects deliveries without deleting its definition,
- the delivered turn goes through ``ConversationManager.enqueue_turn`` as
  ``TurnKind.WAKE`` (real-manager integration at the bottom of the file).
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from decafclaw import triggers
from decafclaw.conversation_manager import ConversationManager, TurnKind
from decafclaw.events import EventBus
from decafclaw.http_server import create_app
from decafclaw.triggers import TriggerDef

TOKEN = "whsec_test_token"
URL = "/api/triggers/alerts/webhook"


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
    config.agent_path.mkdir(parents=True, exist_ok=True)
    config.workspace_path.mkdir(parents=True, exist_ok=True)
    return config


@pytest.fixture
def app(http_config, manager):
    return create_app(http_config, manager.event_bus, manager=manager)


@pytest.fixture
async def client(app):
    """Plain client: the webhook authenticates with its own token, not a session cookie."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
def alert_trigger(http_config):
    """A webhook-enabled trigger bound to an existing conversation."""
    trigger_def = TriggerDef(id="alerts", conv_id="conv-alerts", webhook_token=TOKEN)
    triggers.save_trigger(http_config, trigger_def)
    return trigger_def


async def _post(client, body=b"hello from the webhook", **kwargs):
    headers = kwargs.pop("headers", {})
    headers.setdefault("Authorization", f"Bearer {TOKEN}")
    return await client.post(URL, content=body, headers=headers, **kwargs)


# -- Success conditions: auth ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_webhook_valid_token_enqueues_delivery(client, alert_trigger, http_config):
    resp = await _post(client)
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["trigger_id"] == "alerts"
    assert body["delivery_id"]

    # The delivery is durable on disk, ready for the dispatcher to claim.
    pending = list(triggers._queue_dir(http_config).glob("*.json"))
    assert len(pending) == 1
    data = json.loads(pending[0].read_text())
    assert data["trigger_id"] == "alerts"
    assert data["message"] == "hello from the webhook"
    assert data["source"] == "webhook"


@pytest.mark.asyncio
async def test_webhook_accepts_custom_token_header(client, alert_trigger):
    resp = await client.post(URL, content=b"via header", headers={"X-Webhook-Token": TOKEN})
    assert resp.status_code == 202, resp.text


@pytest.mark.asyncio
async def test_webhook_missing_token_returns_401(client, alert_trigger):
    resp = await client.post(URL, content=b"no auth here")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_webhook_invalid_token_returns_403(client, alert_trigger):
    resp = await _post(client, headers={"Authorization": "Bearer wrong-token"})
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_webhook_unknown_trigger_returns_404(client, http_config):
    resp = await client.post("/api/triggers/ghost/webhook", content=b"x", headers={"Authorization": f"Bearer {TOKEN}"})
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_webhook_without_configured_token_returns_403(client, http_config):
    triggers.save_trigger(http_config, TriggerDef(id="alerts", conv_id="conv-alerts"))  # no webhook_token
    resp = await _post(client)
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_webhook_disabled_trigger_rejects_and_keeps_definition(client, http_config):
    triggers.save_trigger(
        http_config, TriggerDef(id="alerts", conv_id="conv-alerts", webhook_token=TOKEN, enabled=False)
    )
    resp = await _post(client)
    assert resp.status_code == 403
    # The definition survives the rejection.
    assert triggers.load_trigger(http_config, "alerts") is not None
    assert list(triggers._queue_dir(http_config).glob("*.json")) == []


@pytest.mark.asyncio
async def test_webhook_triggers_disabled_returns_503(client, alert_trigger, http_config):
    http_config.triggers.enabled = False
    resp = await _post(client)
    assert resp.status_code == 503
    assert list(triggers._queue_dir(http_config).glob("*.json")) == []


# -- Success conditions: payload cap ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_webhook_oversized_payload_returns_413(client, http_config):
    triggers.save_trigger(
        http_config, TriggerDef(id="alerts", conv_id="conv-alerts", webhook_token=TOKEN, max_payload_bytes=32)
    )
    resp = await _post(client, body=b"x" * 100)
    assert resp.status_code == 413
    assert list(triggers._queue_dir(http_config).glob("*.json")) == []


@pytest.mark.asyncio
async def test_webhook_payload_at_cap_is_accepted(client, http_config):
    triggers.save_trigger(
        http_config, TriggerDef(id="alerts", conv_id="conv-alerts", webhook_token=TOKEN, max_payload_bytes=32)
    )
    resp = await _post(client, body=b"x" * 32)
    assert resp.status_code == 202, resp.text


# -- Success conditions: payload normalization -------------------------------------------------------


@pytest.mark.asyncio
async def test_webhook_json_message_field_normalized(client, alert_trigger, http_config):
    resp = await _post(
        client,
        body=json.dumps({"message": "json payload"}).encode(),
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 202, resp.text
    pending = list(triggers._queue_dir(http_config).glob("*.json"))
    assert json.loads(pending[0].read_text())["message"] == "json payload"


@pytest.mark.asyncio
async def test_webhook_json_text_key_normalized(client, alert_trigger, http_config):
    resp = await _post(client, body=json.dumps({"text": "alt key"}).encode())
    assert resp.status_code == 202, resp.text
    pending = list(triggers._queue_dir(http_config).glob("*.json"))
    assert json.loads(pending[0].read_text())["message"] == "alt key"


@pytest.mark.asyncio
async def test_webhook_plain_text_body_normalized(client, alert_trigger, http_config):
    resp = await _post(client, body=b"plain text payload")
    assert resp.status_code == 202, resp.text
    pending = list(triggers._queue_dir(http_config).glob("*.json"))
    assert json.loads(pending[0].read_text())["message"] == "plain text payload"


@pytest.mark.asyncio
async def test_webhook_json_without_message_returns_400(client, alert_trigger):
    resp = await _post(client, body=json.dumps({"other": "field"}).encode())
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_webhook_empty_body_returns_400(client, alert_trigger):
    resp = await _post(client, body=b"   ")
    assert resp.status_code == 400


# -- Integration: ConversationManager.enqueue_turn -----------------------------------------------------


@pytest.mark.asyncio
async def test_webhook_delivery_runs_wake_turn_through_manager(
    client, manager, alert_trigger, http_config, monkeypatch
):
    """The queued delivery becomes a real TurnKind.WAKE turn on the linked conversation."""
    from decafclaw.triggers import TriggerDispatcher

    captured = []

    async def fake_run_agent_turn(ctx_arg, user_message, history, **kwargs):
        captured.append(
            {
                "conv_id": ctx_arg.conv_id,
                "user_message": user_message,
                "task_mode": getattr(ctx_arg, "task_mode", None),
            }
        )
        from decafclaw.media import ToolResult

        return ToolResult(text="BACKGROUND_WAKE_OK")

    monkeypatch.setattr("decafclaw.agent.run_agent_turn", fake_run_agent_turn)

    resp = await _post(client)
    assert resp.status_code == 202, resp.text

    dispatcher = TriggerDispatcher(http_config, manager)
    claimed = await dispatcher.drain_once()
    assert claimed == 1
    await dispatcher.wait_deliveries(timeout=10.0)

    assert len(captured) == 1
    assert captured[0]["conv_id"] == "conv-alerts"
    assert "hello from the webhook" in captured[0]["user_message"]

    # The run audit recorded the acceptance against the real conversation.
    records = triggers.list_runs(http_config)
    assert len(records) == 1
    assert records[0]["outcome"] == "accepted"
    assert records[0]["conv_id"] == "conv-alerts"


@pytest.mark.asyncio
async def test_dispatcher_busy_conversation_queues_durable_turn(
    client, manager, alert_trigger, http_config, monkeypatch
):
    """A busy conversation defers the wake into the manager's durable inbox (#1353 path)."""
    from decafclaw.triggers import TriggerDispatcher

    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_run_agent_turn(ctx_arg, user_message, history, **kwargs):
        from decafclaw.media import ToolResult

        started.set()
        await release.wait()
        return ToolResult(text="ok")

    monkeypatch.setattr("decafclaw.agent.run_agent_turn", fake_run_agent_turn)

    # Occupy the conversation with a first turn that we hold open.
    first_future = await manager.enqueue_turn(
        conv_id="conv-alerts",
        kind=TurnKind.WAKE,
        prompt="occupying turn",
    )
    await asyncio.wait_for(started.wait(), timeout=5.0)

    resp = await _post(client)
    assert resp.status_code == 202, resp.text

    dispatcher = TriggerDispatcher(http_config, manager)
    await dispatcher.drain_once()
    await dispatcher.wait_deliveries(timeout=5.0)

    # The wake was accepted but queued behind the busy turn: it landed in the
    # conversation's durable inbox rather than starting a concurrent turn.
    from decafclaw.inbox import _read_inbox

    inbox = _read_inbox(http_config, "conv-alerts")
    assert len(inbox) == 1
    assert inbox[0]["kind"] == TurnKind.WAKE.value
    assert "hello from the webhook" in inbox[0]["text"]

    release.set()
    await asyncio.wait_for(first_future, timeout=10.0)
