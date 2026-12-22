"""Unit tests for the conversation event stream buffer and dispatcher.

The WebSocket forwards manager events through a per-event-type registry
(``_CONV_EVENT_FORWARDERS``). Streamed chunks accumulate in one
``_StreamBuffer`` per subscription, and ``_flush_stream_buffer`` is the single
place that turns a pending segment into a MESSAGE_COMPLETE frame.
"""

import pytest

from decafclaw.config import Config
from decafclaw.web import websocket as ws_mod
from decafclaw.web.message_types import WSMessageType


def _make_ctx(sent, conv_id="conv-1"):
    async def ws_send(payload):
        sent.append(payload)

    return ws_mod._ConvEventContext(
        ws_send=ws_send,
        conv_id=conv_id,
        stream=ws_mod._StreamBuffer(),
        config=Config(),
        state={},
    )


class TestFlushStreamBuffer:
    @pytest.mark.asyncio
    async def test_flushes_text_and_thinking_as_one_complete_frame(self):
        sent = []
        ctx = _make_ctx(sent)
        ctx.stream.append("Hello ", "pondering")
        ctx.stream.append("world", " harder")

        flushed = await ws_mod._flush_stream_buffer(ctx.stream, ctx.ws_send, ctx.conv_id)

        assert flushed is True
        assert sent == [
            {
                "type": WSMessageType.MESSAGE_COMPLETE,
                "conv_id": "conv-1",
                "role": "assistant",
                "text": "Hello world",
                "thinking": "pondering harder",
            }
        ]
        assert ctx.stream.pending() is False

    @pytest.mark.asyncio
    async def test_empty_buffer_without_fallback_sends_nothing(self):
        sent = []
        ctx = _make_ctx(sent)

        flushed = await ws_mod._flush_stream_buffer(ctx.stream, ctx.ws_send, ctx.conv_id)

        assert flushed is False
        assert sent == []

    @pytest.mark.asyncio
    async def test_event_fallbacks_cover_an_empty_buffer(self):
        sent = []
        ctx = _make_ctx(sent)

        flushed = await ws_mod._flush_stream_buffer(
            ctx.stream,
            ctx.ws_send,
            ctx.conv_id,
            text="from event",
            thinking="event thought",
        )

        assert flushed is True
        assert sent[0]["text"] == "from event"
        assert sent[0]["thinking"] == "event thought"

    @pytest.mark.asyncio
    async def test_buffered_text_wins_and_missing_thinking_falls_back(self):
        sent = []
        ctx = _make_ctx(sent)
        ctx.stream.append("streamed", "")

        await ws_mod._flush_stream_buffer(
            ctx.stream,
            ctx.ws_send,
            ctx.conv_id,
            text="from event",
            thinking="event thought",
        )

        assert sent[0]["text"] == "streamed"
        assert sent[0]["thinking"] == "event thought"

    @pytest.mark.asyncio
    async def test_thinking_only_segment_keeps_empty_text_key(self):
        sent = []
        ctx = _make_ctx(sent)
        ctx.stream.append("", "only thinking")

        await ws_mod._flush_stream_buffer(ctx.stream, ctx.ws_send, ctx.conv_id)

        assert sent[0]["text"] == ""
        assert sent[0]["thinking"] == "only thinking"


class TestLastCallPerformance:
    """#2253 — the turn's last llm_end payload rides the final frame."""

    @pytest.mark.asyncio
    async def test_llm_end_payload_rides_the_message_complete_frame(self):
        sent = []
        ctx = _make_ctx(sent)

        await ws_mod._dispatch_conv_event(
            ctx,
            {"type": "llm_end", "conv_id": "conv-1", "ttft_ms": 320.0, "completion_tps": 45.0, "model": "m"},
        )
        assert sent == [], "llm_end has no frame of its own"

        await ws_mod._dispatch_conv_event(ctx, {"type": "message_complete", "conv_id": "conv-1", "text": "hi"})

        assert sent[-1]["type"] == WSMessageType.MESSAGE_COMPLETE
        assert sent[-1]["last_call"] == {"ttft_ms": 320.0, "completion_tps": 45.0, "model": "m", "fallback": False}

    @pytest.mark.asyncio
    async def test_the_last_llm_end_of_the_turn_wins(self):
        sent = []
        ctx = _make_ctx(sent)

        await ws_mod._dispatch_conv_event(
            ctx, {"type": "llm_end", "conv_id": "conv-1", "ttft_ms": 100.0, "completion_tps": 10.0, "model": "early"}
        )
        await ws_mod._dispatch_conv_event(
            ctx, {"type": "llm_end", "conv_id": "conv-1", "ttft_ms": 320.0, "completion_tps": 45.0, "model": "late"}
        )
        await ws_mod._dispatch_conv_event(ctx, {"type": "message_complete", "conv_id": "conv-1", "text": "hi"})

        assert sent[-1]["last_call"] == {"ttft_ms": 320.0, "completion_tps": 45.0, "model": "late", "fallback": False}

    @pytest.mark.asyncio
    async def test_fallback_flag_rides_the_message_complete_frame(self):
        # #2737 — a reply produced by a fallback model is labeled so the
        # client never presents it as the selected model's answer.
        sent = []
        ctx = _make_ctx(sent)

        await ws_mod._dispatch_conv_event(
            ctx,
            {
                "type": "llm_end",
                "conv_id": "conv-1",
                "ttft_ms": 320.0,
                "completion_tps": 45.0,
                "model": "backup",
                "fallback": True,
            },
        )
        await ws_mod._dispatch_conv_event(ctx, {"type": "message_complete", "conv_id": "conv-1", "text": "hi"})

        assert sent[-1]["last_call"] == {"ttft_ms": 320.0, "completion_tps": 45.0, "model": "backup", "fallback": True}

    @pytest.mark.asyncio
    async def test_turn_start_resets_the_tracker(self):
        sent = []
        ctx = _make_ctx(sent)

        await ws_mod._dispatch_conv_event(
            ctx, {"type": "llm_end", "conv_id": "conv-1", "ttft_ms": 100.0, "completion_tps": 10.0, "model": "m"}
        )
        await ws_mod._dispatch_conv_event(ctx, {"type": "turn_start", "conv_id": "conv-1"})
        await ws_mod._dispatch_conv_event(ctx, {"type": "message_complete", "conv_id": "conv-1", "text": "hi"})

        assert "last_call" not in sent[-1], "a new turn must not inherit the prior turn's numbers"

    @pytest.mark.asyncio
    async def test_event_supplied_last_call_is_not_overwritten(self):
        sent = []
        ctx = _make_ctx(sent)

        await ws_mod._dispatch_conv_event(
            ctx, {"type": "llm_end", "conv_id": "conv-1", "ttft_ms": 100.0, "completion_tps": 10.0, "model": "m"}
        )
        await ws_mod._dispatch_conv_event(
            ctx,
            {
                "type": "message_complete",
                "conv_id": "conv-1",
                "text": "hi",
                "last_call": {"ttft_ms": 1.0, "completion_tps": 2.0, "model": "explicit"},
            },
        )

        assert sent[-1]["last_call"] == {"ttft_ms": 1.0, "completion_tps": 2.0, "model": "explicit"}

    @pytest.mark.asyncio
    async def test_message_complete_without_llm_end_has_no_last_call(self):
        sent = []
        ctx = _make_ctx(sent)

        await ws_mod._dispatch_conv_event(ctx, {"type": "message_complete", "conv_id": "conv-1", "text": "hi"})

        assert "last_call" not in sent[-1]


class TestConvEventDispatch:
    @pytest.mark.asyncio
    async def test_unknown_event_type_is_ignored(self):
        sent = []
        ctx = _make_ctx(sent)

        await ws_mod._dispatch_conv_event(ctx, {"type": "not_a_real_event", "conv_id": "conv-1"})

        assert sent == []

    @pytest.mark.asyncio
    async def test_llm_start_flushes_the_buffer_after_the_first_iteration(self):
        sent = []
        ctx = _make_ctx(sent)
        await ws_mod._dispatch_conv_event(ctx, {"type": "chunk", "conv_id": "conv-1", "text": "partial"})
        # #2710 — chunk deltas coalesce into timed frames, so a chunk
        # event alone emits no frame; the stream buffer still accumulates.
        assert sent == []
        assert ctx.stream.pending() is True

        await ws_mod._dispatch_conv_event(ctx, {"type": "llm_start", "conv_id": "conv-1", "iteration": 2})
        assert sent[0] == {
            "type": WSMessageType.MESSAGE_COMPLETE,
            "conv_id": "conv-1",
            "role": "assistant",
            "text": "partial",
        }
        assert ctx.stream.pending() is False

    @pytest.mark.asyncio
    async def test_canvas_update_for_another_conversation_is_dropped(self):
        sent = []
        ctx = _make_ctx(sent, conv_id="conv-1")

        await ws_mod._dispatch_conv_event(
            ctx,
            {"type": "canvas_update", "conv_id": "conv-2", "kind": "set", "active_tab": None, "tab": None},
        )

        assert sent == []
