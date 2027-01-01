"""Unit tests for streamed chunk coalescing in the web transport (#2710).

The forwarder buffers streamed chunk deltas and flushes them as one
CHUNK frame every ``config.http.stream_frame_interval_ms`` milliseconds,
so a single frame can carry many tokens and the client re-renders fewer
times. Turn boundaries (tool start, completion, cancel) resolve the
pending deltas immediately: their own frame carries the segment's full
text, so the unsent deltas are superseded, never sent late.
"""

import asyncio

import pytest

from decafclaw.config import Config
from decafclaw.events import EventBus
from decafclaw.web import websocket as ws_mod
from decafclaw.web.message_types import WSMessageType


def _make_config(interval_ms: int = 50) -> Config:
    config = Config()
    config.http.stream_frame_interval_ms = interval_ms
    return config


def _make_ctx(sent, conv_id="conv-1", interval_ms=50):
    async def ws_send(payload):
        sent.append(payload)

    return ws_mod._ConvEventContext(
        ws_send=ws_send,
        conv_id=conv_id,
        stream=ws_mod._StreamBuffer(),
        config=_make_config(interval_ms),
        state={},
    )


def _chunk_event(text="", thinking="", conv_id="conv-1"):
    event: dict = {"type": "chunk", "conv_id": conv_id}
    if text:
        event["text"] = text
    if thinking:
        event["thinking"] = thinking
    return event


class TestChunkCoalescing:
    @pytest.mark.asyncio
    async def test_many_chunks_collapse_into_one_frame_on_flush(self):
        """Feeding many chunk deltas yields a single frame when flushed."""
        sent = []
        ctx = _make_ctx(sent)

        for i in range(12):
            await ws_mod._dispatch_conv_event(ctx, _chunk_event(text=f"tok{i} "))

        # The deltas wait for the timer; no frame has been sent yet.
        assert sent == []
        assert ctx.stream.pending() is True

        flushed = await ws_mod._flush_chunk_deltas(ctx)

        assert flushed is True
        chunk_frames = [f for f in sent if f["type"] == WSMessageType.CHUNK]
        assert len(chunk_frames) == 1, "one frame must carry the text of many tokens"
        assert chunk_frames[0]["text"] == "".join(f"tok{i} " for i in range(12))
        # The flush consumed the deltas and the pending timer with them.
        assert ctx.chunk_text == ""
        assert ctx.chunk_thinking == ""
        assert ctx.chunk_task is None

    @pytest.mark.asyncio
    async def test_timer_flushes_pending_deltas_as_one_frame(self):
        """The coalescing interval alone produces the frame — no caller."""
        sent = []
        first_frame = asyncio.Event()

        async def ws_send(payload):
            sent.append(payload)
            first_frame.set()

        ctx = ws_mod._ConvEventContext(
            ws_send=ws_send,
            conv_id="conv-1",
            stream=ws_mod._StreamBuffer(),
            config=_make_config(interval_ms=5),
            state={},
        )

        for i in range(12):
            await ws_mod._dispatch_conv_event(ctx, _chunk_event(text=f"tok{i} "))
        assert sent == [], "the timer must not have fired during the synchronous feed"

        # Event-driven wait (no fixed sleep): the 5 ms timer fires while
        # we await, delivering every buffered delta in one frame.
        await asyncio.wait_for(first_frame.wait(), timeout=2.0)

        chunk_frames = [f for f in sent if f["type"] == WSMessageType.CHUNK]
        assert len(chunk_frames) == 1
        assert chunk_frames[0]["text"] == "".join(f"tok{i} " for i in range(12))

    @pytest.mark.asyncio
    async def test_thinking_and_text_deltas_coalesce_into_one_frame(self):
        sent = []
        ctx = _make_ctx(sent)

        await ws_mod._dispatch_conv_event(ctx, _chunk_event(thinking="ponder "))
        await ws_mod._dispatch_conv_event(ctx, _chunk_event(text="answer "))
        await ws_mod._dispatch_conv_event(ctx, _chunk_event(thinking="again "))

        await ws_mod._flush_chunk_deltas(ctx)

        chunk_frames = [f for f in sent if f["type"] == WSMessageType.CHUNK]
        assert len(chunk_frames) == 1
        assert chunk_frames[0]["text"] == "answer "
        assert chunk_frames[0]["thinking"] == "ponder again "

    @pytest.mark.asyncio
    async def test_interval_zero_sends_one_frame_per_chunk(self):
        """``stream_frame_interval_ms = 0`` disables coalescing (legacy)."""
        sent = []
        ctx = _make_ctx(sent, interval_ms=0)

        await ws_mod._dispatch_conv_event(ctx, _chunk_event(text="a"))
        await ws_mod._dispatch_conv_event(ctx, _chunk_event(text="b"))

        chunk_frames = [f for f in sent if f["type"] == WSMessageType.CHUNK]
        assert [f["text"] for f in chunk_frames] == ["a", "b"]
        assert ctx.chunk_task is None

    @pytest.mark.asyncio
    async def test_one_chunk_frame_per_flush_at_two_scales(self):
        """One CHUNK frame per flush at N=12 and 10N=120 deltas (#2835).

        Operation-count contract guarding #2710: the frame count must not
        grow with the number of deltas — one flush sends one frame whether
        twelve or a hundred twenty tokens are buffered.
        """
        from tests.perf_contracts import async_scale_invariant, counting_seam

        async def base_send(payload):
            pass

        seam, calls = counting_seam(base_send, matches=lambda payload: payload.get("type") == WSMessageType.CHUNK)

        async def run(scale):
            n = 12 * scale
            ctx = ws_mod._ConvEventContext(
                ws_send=seam,
                conv_id="conv-1",
                stream=ws_mod._StreamBuffer(),
                config=_make_config(interval_ms=60_000),
                state={},
            )
            before = len(calls)
            for i in range(n):
                await ws_mod._dispatch_conv_event(ctx, _chunk_event(text=f"tok{i} "))
            await ws_mod._flush_chunk_deltas(ctx)
            return len(calls) - before

        await async_scale_invariant(run, issue=2710, seam="ws_send CHUNK frames")


class TestChunkCoalescingBoundaries:
    @pytest.mark.asyncio
    async def test_tool_boundary_flushes_pending_text_before_the_tool_frame(self):
        sent = []
        ctx = _make_ctx(sent)

        await ws_mod._dispatch_conv_event(ctx, _chunk_event(text="before tool ", thinking="pondering "))
        await ws_mod._dispatch_conv_event(
            ctx,
            {"type": "text_before_tools", "conv_id": "conv-1", "text": "before tool ", "thinking": "pondering "},
        )
        await ws_mod._dispatch_conv_event(
            ctx, {"type": "tool_start", "conv_id": "conv-1", "tool": "shell", "tool_call_id": "call-1"}
        )

        assert [f["type"] for f in sent] == [WSMessageType.MESSAGE_COMPLETE, WSMessageType.TOOL_START]
        assert sent[0]["text"] == "before tool "
        assert sent[0]["thinking"] == "pondering "
        assert ctx.chunk_task is None, "the boundary must not leave a timer armed"

    @pytest.mark.asyncio
    async def test_llm_start_iteration_two_flushes_pending_text(self):
        sent = []
        ctx = _make_ctx(sent)

        await ws_mod._dispatch_conv_event(ctx, _chunk_event(text="segment one "))
        await ws_mod._dispatch_conv_event(ctx, {"type": "llm_start", "conv_id": "conv-1", "iteration": 2})

        assert [f["type"] for f in sent] == [WSMessageType.MESSAGE_COMPLETE]
        assert sent[0]["text"] == "segment one "

    @pytest.mark.asyncio
    async def test_confirmation_request_flushes_pending_text_first(self):
        sent = []
        ctx = _make_ctx(sent)

        await ws_mod._dispatch_conv_event(ctx, _chunk_event(text="hold on "))
        await ws_mod._dispatch_conv_event(
            ctx,
            {
                "type": "confirmation_request",
                "conv_id": "conv-1",
                "action_type": "run_shell_command",
                "confirmation_id": "req-1",
                "message": "Run the command?",
            },
        )

        types = [f["type"] for f in sent]
        assert types[0] == WSMessageType.MESSAGE_COMPLETE
        assert sent[0]["text"] == "hold on "
        assert WSMessageType.CONFIRM_REQUEST in types
        assert types.index(WSMessageType.MESSAGE_COMPLETE) < types.index(WSMessageType.CONFIRM_REQUEST)

    @pytest.mark.asyncio
    async def test_final_message_supersedes_pending_deltas_without_loss_or_duplication(self):
        """The turn's final text is complete, in order, and sent exactly once."""
        sent = []
        ctx = _make_ctx(sent)
        pieces = ["The ", "answer ", "is ", "42."]

        for piece in pieces:
            await ws_mod._dispatch_conv_event(ctx, _chunk_event(text=piece))
        await ws_mod._dispatch_conv_event(
            ctx, {"type": "message_complete", "conv_id": "conv-1", "text": "".join(pieces), "final": True}
        )

        complete = [f for f in sent if f["type"] == WSMessageType.MESSAGE_COMPLETE]
        assert len(complete) == 1
        assert complete[0]["text"] == "The answer is 42."
        # No CHUNK frame may arrive after (or instead of) the final frame.
        assert [f["type"] for f in sent] == [WSMessageType.MESSAGE_COMPLETE]
        assert ctx.chunk_task is None, "a late timer would resurrect a ghost streaming bubble"

    @pytest.mark.asyncio
    async def test_turn_complete_cancels_the_pending_timer(self, tmp_path):
        sent = []
        config = _make_config()
        config.agent.data_home = str(tmp_path)

        async def ws_send(payload):
            sent.append(payload)

        ctx = ws_mod._ConvEventContext(
            ws_send=ws_send,
            conv_id="conv-1",
            stream=ws_mod._StreamBuffer(),
            config=config,
            state={"event_bus": EventBus()},
        )

        await ws_mod._dispatch_conv_event(ctx, _chunk_event(text="partial "))
        await ws_mod._dispatch_conv_event(ctx, {"type": "turn_complete", "conv_id": "conv-1", "reason": "cancelled"})

        assert ctx.chunk_task is None
        assert [f["type"] for f in sent] == [WSMessageType.TURN_COMPLETE], "turn end must not emit a stray chunk frame"

    @pytest.mark.asyncio
    async def test_cancelled_turn_keeps_streamed_text_out_of_late_frames(self, tmp_path):
        """Cancel emits the final ``[cancelled]`` frame; pending deltas die with it."""
        sent = []
        config = _make_config()
        config.agent.data_home = str(tmp_path)

        async def ws_send(payload):
            sent.append(payload)

        ctx = ws_mod._ConvEventContext(
            ws_send=ws_send,
            conv_id="conv-1",
            stream=ws_mod._StreamBuffer(),
            config=config,
            state={"event_bus": EventBus()},
        )

        await ws_mod._dispatch_conv_event(ctx, _chunk_event(text="streamed so far "))
        await ws_mod._dispatch_conv_event(
            ctx,
            {"type": "message_complete", "conv_id": "conv-1", "text": "[cancelled]", "final": True},
        )
        await ws_mod._dispatch_conv_event(ctx, {"type": "turn_complete", "conv_id": "conv-1", "reason": "cancelled"})

        assert [f["type"] for f in sent] == [WSMessageType.MESSAGE_COMPLETE, WSMessageType.TURN_COMPLETE]
        assert sent[0]["text"] == "[cancelled]"
