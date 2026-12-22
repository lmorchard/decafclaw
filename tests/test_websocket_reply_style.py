"""``set_reply_style`` WebSocket flow (#1284).

Mirrors the ``set_thinking_level`` harness in ``tests/test_thinking_level.py``:
the handler validates the per-conversation reply style preference, persists
it through ``PersistedTurnState``, echoes ``reply_style_changed``, and the
next USER turn restores it onto ``ctx``.
"""

from types import SimpleNamespace

import pytest

from decafclaw.conversation_manager import ConversationManager
from decafclaw.events import EventBus
from decafclaw.web.conversations import ConversationIndex
from decafclaw.web.websocket import _handle_set_reply_style


@pytest.fixture
def ws_env(config):
    """A live manager + index + send-capture, wired like a real connection."""
    config.agent_path.mkdir(parents=True, exist_ok=True)
    bus = EventBus()
    manager = ConversationManager(config, bus)
    index = ConversationIndex(config)
    conv = index.create("testuser", title="Test")
    sent: list[dict] = []

    async def ws_send(msg):
        sent.append(msg)

    state = {
        "config": config,
        "event_bus": bus,
        "app_ctx": None,
        "websocket": None,
        "manager": manager,
        "ws_send": ws_send,
        "conv_subscriptions": {},
    }
    return SimpleNamespace(state=state, index=index, conv_id=conv.conv_id, sent=sent, manager=manager, send=ws_send)


class TestSetReplyStyle:
    @pytest.mark.asyncio
    async def test_voice_persists_and_echoes(self, ws_env):
        await _handle_set_reply_style(
            ws_env.send,
            ws_env.index,
            "testuser",
            {"conv_id": ws_env.conv_id, "reply_style": "voice"},
            ws_env.state,
        )
        msg = ws_env.sent[-1]
        assert msg["type"] == "reply_style_changed"
        assert msg["conv_id"] == ws_env.conv_id
        assert msg["reply_style"] == "voice"
        assert ws_env.manager.get_state(ws_env.conv_id).persisted.reply_style == "voice"

    @pytest.mark.asyncio
    async def test_empty_style_clears_override(self, ws_env):
        ws_env.manager.set_flag(ws_env.conv_id, "reply_style", "voice")
        await _handle_set_reply_style(
            ws_env.send,
            ws_env.index,
            "testuser",
            {"conv_id": ws_env.conv_id, "reply_style": ""},
            ws_env.state,
        )
        msg = ws_env.sent[-1]
        assert msg["type"] == "reply_style_changed"
        assert msg["reply_style"] == ""
        assert ws_env.manager.get_state(ws_env.conv_id).persisted.reply_style is None

    @pytest.mark.asyncio
    async def test_default_alias_clears_override(self, ws_env):
        ws_env.manager.set_flag(ws_env.conv_id, "reply_style", "voice")
        await _handle_set_reply_style(
            ws_env.send,
            ws_env.index,
            "testuser",
            {"conv_id": ws_env.conv_id, "reply_style": "default"},
            ws_env.state,
        )
        msg = ws_env.sent[-1]
        assert msg["type"] == "reply_style_changed"
        assert msg["reply_style"] == ""
        assert ws_env.manager.get_state(ws_env.conv_id).persisted.reply_style is None

    @pytest.mark.asyncio
    async def test_rejects_unknown_style(self, ws_env):
        await _handle_set_reply_style(
            ws_env.send,
            ws_env.index,
            "testuser",
            {"conv_id": ws_env.conv_id, "reply_style": "ultra"},
            ws_env.state,
        )
        assert ws_env.sent[-1]["type"] == "error"
        state = ws_env.manager.get_state(ws_env.conv_id)
        assert state is None or state.persisted.reply_style is None

    @pytest.mark.asyncio
    async def test_rejects_wrong_user(self, ws_env):
        await _handle_set_reply_style(
            ws_env.send,
            ws_env.index,
            "otheruser",
            {"conv_id": ws_env.conv_id, "reply_style": "voice"},
            ws_env.state,
        )
        assert ws_env.sent[-1]["type"] == "error"


class TestPersistedBinding:
    def test_restore_maps_reply_style_onto_ctx(self, ws_env):
        from decafclaw.context import Context

        ctx = Context(config=ws_env.state["config"], event_bus=ws_env.state["event_bus"])
        state = ws_env.manager._get_or_create(ws_env.conv_id)
        state.persisted.reply_style = "voice"
        ws_env.manager._restore_per_conv_state(state, ctx)
        assert ctx.reply_style == "voice"

    def test_ctx_default_survives_empty_persisted(self, ws_env):
        from decafclaw.context import Context

        ctx = Context(config=ws_env.state["config"], event_bus=ws_env.state["event_bus"])
        state = ws_env.manager._get_or_create(ws_env.conv_id)
        ws_env.manager._restore_per_conv_state(state, ctx)
        assert ctx.reply_style == ""
