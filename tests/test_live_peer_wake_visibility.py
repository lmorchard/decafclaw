"""Live visibility for a suppressed cross-session wake (#2744).

The defect: a cross-session ``session_send`` wake that ended with
``BACKGROUND_WAKE_OK`` ran correctly but was **invisible to an open tab**.
The dispatch layer was never broken — the turn enqueued, started, and
finished — but the live path dropped the one frame that would have shown it,
while the replay path reconstructed the row from the archive (#2286/#2342).
So "a wake ran and ended silently" and "a wake never arrived" were
byte-for-byte identical until a history reload.

These tests assert the **observable outcome** — a subscriber receives a frame
proving the wake ran and naming the sender — not a prompt string (PR #2454's
assertion, which passed while the bug persisted) and not a helper's return
value (dispatch was always correct).
"""

import pytest

from decafclaw.context import TokenUsage
from decafclaw.conversation_manager import (
    ConversationManager,
    TurnKind,
    _build_message_complete,
)
from decafclaw.events import EventBus
from decafclaw.web import websocket as ws_mod
from decafclaw.web.message_types import WSMessageType


def _tokens():
    return TokenUsage(total_prompt=100, total_completion=10, last_prompt=90)


def _make_ctx(sent, conv_id="conv-1"):
    async def ws_send(payload):
        sent.append(payload)

    return ws_mod._ConvEventContext(
        ws_send=ws_send,
        conv_id=conv_id,
        stream=ws_mod._StreamBuffer(),
        config=None,
        state={},
    )


class TestForwardSuppressedPeerWake:
    """The transport forwards a suppressed *peer* wake, silently."""

    @pytest.mark.asyncio
    async def test_suppressed_peer_wake_emits_an_attributed_frame(self):
        """The observable outcome: a subscriber sees the wake ran, and who sent it."""
        sent = []
        ctx = _make_ctx(sent)

        await ws_mod._dispatch_conv_event(
            ctx,
            {
                "type": "message_complete",
                "conv_id": "conv-1",
                "text": "",
                "final": True,
                "suppress_user_message": True,
                "source": "session_wake",
                "source_conv_id": "web-sender-abcdef",
                "source_title": "Machine Learning Lib / Dream Machines",
            },
        )

        assert len(sent) == 1, "a suppressed peer wake must still emit a frame"
        frame = sent[0]
        assert frame["type"] == WSMessageType.MESSAGE_COMPLETE
        assert frame["suppress_user_message"] is True
        assert frame["source"] == "session_wake"
        assert frame["source_conv_id"] == "web-sender-abcdef"
        assert frame["source_title"] == "Machine Learning Lib / Dream Machines"

    @pytest.mark.asyncio
    async def test_bare_suppressed_wake_still_emits_nothing(self):
        """Heartbeat / background completions keep the silent end unchanged."""
        sent = []
        ctx = _make_ctx(sent)

        await ws_mod._dispatch_conv_event(
            ctx,
            {
                "type": "message_complete",
                "conv_id": "conv-1",
                "text": "",
                "final": True,
                "suppress_user_message": True,
            },
        )

        assert sent == [], "an unattributed silent wake must not gain a fabricated row"

    @pytest.mark.asyncio
    async def test_ordinary_turn_is_unaffected(self):
        """A normal turn still forwards exactly as before."""
        sent = []
        ctx = _make_ctx(sent)

        await ws_mod._dispatch_conv_event(ctx, {"type": "message_complete", "conv_id": "conv-1", "text": "hi"})

        assert len(sent) == 1
        assert sent[0]["text"] == "hi"
        assert "suppress_user_message" not in sent[0]
        assert "source_conv_id" not in sent[0]

    @pytest.mark.asyncio
    async def test_suppressed_peer_frame_carries_no_text(self):
        """The forwarded peer row is a status row — it must not invent body text."""
        sent = []
        ctx = _make_ctx(sent)

        await ws_mod._dispatch_conv_event(
            ctx,
            {
                "type": "message_complete",
                "conv_id": "conv-1",
                "text": "",
                "final": True,
                "suppress_user_message": True,
                "source_conv_id": "web-sender-abcdef",
            },
        )

        assert sent[0]["text"] == ""


class TestManagerStampsPeerAttribution:
    """The manager attaches sender attribution to a delivered wake's payload.

    This is the producer side of the same outcome: the frame the transport
    forwards must already carry the sender, or the renderer has nothing to
    show. Driven through the real manager so the metadata plumbing (#2286)
    is exercised, not assumed.
    """

    @pytest.mark.asyncio
    async def test_delivered_wake_payload_carries_sender(self, config, monkeypatch):
        config.llm.streaming = False
        bus = EventBus()
        manager = ConversationManager(config, bus)
        conv_id = "web-target-1234"

        # Capture the live payloads the manager emits for the target conv.
        emitted = []

        async def capture(cid, event):
            if cid == conv_id:
                emitted.append(event)

        monkeypatch.setattr(manager, "emit", capture)

        async def fake_run_agent_turn(ctx, user_message, history, **kwargs):
            # The agent judged the message informational — the #2177 path.
            from decafclaw.media import ToolResult

            return ToolResult(text="BACKGROUND_WAKE_OK")

        monkeypatch.setattr("decafclaw.agent.run_agent_turn", fake_run_agent_turn)

        from decafclaw.session_messaging import deliver_session_message

        fut = await deliver_session_message(
            manager,
            conv_id,
            "web-sender-abcdef",
            "[Message from session 'Sender']\n\nhi",
            user_id="testuser",
            metadata_extra={"cross_session": True, "source_title": "Sender Session"},
        )
        await fut

        completes = [e for e in emitted if e.get("type") == "message_complete"]
        assert completes, "the suppressed wake must still emit a message_complete"
        payload = completes[-1]
        assert payload["suppress_user_message"] is True
        assert payload["source"] == "session_wake"
        assert payload["source_conv_id"] == "web-sender-abcdef"
        assert payload["source_title"] == "Sender Session"

    @pytest.mark.asyncio
    async def test_unattributed_wake_payload_has_no_sender(self, config, monkeypatch):
        """A non-peer wake gets no fabricated sender even when suppressed."""
        config.llm.streaming = False
        bus = EventBus()
        manager = ConversationManager(config, bus)
        conv_id = "web-target-5678"

        emitted = []

        async def capture(cid, event):
            if cid == conv_id:
                emitted.append(event)

        monkeypatch.setattr(manager, "emit", capture)

        async def fake_run_agent_turn(ctx, user_message, history, **kwargs):
            from decafclaw.media import ToolResult

            return ToolResult(text="BACKGROUND_WAKE_OK")

        monkeypatch.setattr("decafclaw.agent.run_agent_turn", fake_run_agent_turn)

        fut = await manager.enqueue_turn(
            conv_id,
            kind=TurnKind.WAKE,
            prompt="background check",
            metadata={"suppressible": True},
        )
        await fut

        completes = [e for e in emitted if e.get("type") == "message_complete"]
        assert completes, "the turn must still emit a message_complete"
        payload = completes[-1]
        assert payload["suppress_user_message"] is True
        assert "source" not in payload
        assert "source_conv_id" not in payload


def test_builder_shape_unchanged_when_no_attribution():
    """#1346 — the builder's baseline shape is untouched by #2744."""
    payload = _build_message_complete(
        "hello",
        [],
        suppress_user_message=False,
        tokens=_tokens(),
        context_limit=100_000,
    )
    assert "source" not in payload
    assert "source_conv_id" not in payload
