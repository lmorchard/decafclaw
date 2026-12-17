"""Repetition guard for degenerate local-model output (#2436).

Local MoE models (notably qwen4 on llama.cpp gateways) can enter
token-repetition loops. These tests pin the guard's detection thresholds
(positive on periodic/line loops, negative on legitimate tables/code),
the stream-abort contract (``StreamRepetitionGuard.feed`` raises
``StreamRepetitionAbort``; ``StreamState.emit`` propagates it so the
provider stops consuming the stream), and the agent wiring: a response
that crossed the threshold is replaced by an explicit notice instead of
archiving the looped text into history.
"""

import dataclasses
from unittest.mock import patch

import pytest

from decafclaw.agent import _call_llm_with_events
from decafclaw.llm.repetition_guard import (
    REPETITION_NOTICE,
    StreamRepetitionAbort,
    StreamRepetitionGuard,
    is_repetition_dominated,
    is_runaway_repetition,
)
from decafclaw.llm.stream_state import StreamState

# A >60-char verbatim unit — the shape degenerate loops take.
LOOP_SENTENCE = (
    "The quick brown fox jumps over the lazy dog while the moon sets over the dark and quiet valley beyond the hills. "
)

LINE_LOOP_BLOCK = (
    "ALPHA LINE OF THE DEGENERATE REPEATING BLOCK THAT KEEPS GOING AND GOING\n"
    "BETA LINE OF THE DEGENERATE REPEATING BLOCK THAT KEEPS GOING AND GOING\n"
    "GAMMA LINE OF THE DEGENERATE REPEATING BLOCK THAT KEEPS GOING AND GOING\n"
)

TABLE_TEXT = (
    "| name | value |\n"
    "|------|-------|\n"
    "| alpha | 1 |\n"
    "| beta | 2 |\n"
    "| gamma | 3 |\n"
    "| delta | 4 |\n"
    "| epsilon | 5 |\n"
    "| zeta | 6 |\n"
    "| eta | 7 |\n"
    "| theta | 8 |\n"
    "| iota | 9 |\n"
    "| kappa | 10 |\n"
    "| lambda | 11 |\n"
    "| mu | 12 |\n"
    "| nu | 13 |\n"
    "| xi | 14 |\n"
    "| omicron | 15 |\n"
)

CODE_TEXT = (
    "```python\n"
    "def handle_alpha(event):\n"
    "    return process(event, mode=ALPHA)\n"
    "\n"
    "def handle_beta(event):\n"
    "    return process(event, mode=BETA)\n"
    "\n"
    "def handle_gamma(event):\n"
    "    return process(event, mode=GAMMA)\n"
    "\n"
    "def handle_delta(event):\n"
    "    return process(event, mode=DELTA)\n"
    "\n"
    "def handle_epsilon(event):\n"
    "    return process(event, mode=EPSILON)\n"
    "```\n"
)

VARIED_PROSE = " ".join(
    [
        "The deployment finished at dawn while the on-call engineer slept.",
        "Each release candidate carries a changelog entry written by hand.",
        "Reviewers requested clearer error messages before the merge window.",
        "The cache warmed slowly because the embedding index had been pruned.",
        "A stray migration left behind an orphaned column in the archive table.",
        "Tests ran in parallel across four workers without a single failure.",
        "The documentation index gained a page for the notification channels.",
        "Backups completed overnight and were verified against a fresh restore.",
        "The scheduler polled every minute and found nothing due until noon.",
        "Reflection judged the previous answer acceptable and moved on quietly.",
    ]
    * 3
)


def _looped(repeats: int) -> str:
    return LOOP_SENTENCE * repeats


def _chunks(text: str, size: int = 10):
    return [text[i : i + size] for i in range(0, len(text), size)]


class TestDetection:
    def test_periodic_paragraph_loop_detected(self):
        assert is_repetition_dominated(_looped(8))
        assert is_runaway_repetition(_looped(8))

    def test_line_block_loop_detected(self):
        assert is_repetition_dominated(LINE_LOOP_BLOCK * 6)
        assert is_runaway_repetition(LINE_LOOP_BLOCK * 6)

    def test_legitimate_table_not_flagged(self):
        assert len(TABLE_TEXT) >= 240
        assert not is_repetition_dominated(TABLE_TEXT)

    def test_legitimate_code_block_not_flagged(self):
        assert len(CODE_TEXT) >= 240
        assert not is_repetition_dominated(CODE_TEXT)

    def test_varied_prose_not_flagged(self):
        assert len(VARIED_PROSE) >= 1000
        assert not is_repetition_dominated(VARIED_PROSE)

    def test_short_text_never_flagged(self):
        # Below the minimum length the guard stays silent even on repeats.
        assert not is_repetition_dominated(_looped(2))

    def test_empty_text_not_flagged(self):
        assert not is_repetition_dominated("")


class TestStreamRepetitionGuard:
    def test_feed_trips_on_loop(self):
        guard = StreamRepetitionGuard()
        loop = _looped(8)
        with pytest.raises(StreamRepetitionAbort):
            for chunk in _chunks(loop):
                guard.feed(chunk)
        assert guard.tripped

    def test_feed_accepts_normal_text(self):
        guard = StreamRepetitionGuard()
        for chunk in _chunks(TABLE_TEXT + "\n" + CODE_TEXT + "\n" + VARIED_PROSE):
            guard.feed(chunk)
        assert not guard.tripped

    def test_feed_after_trip_is_noop(self):
        guard = StreamRepetitionGuard()
        loop = _looped(8)
        with pytest.raises(StreamRepetitionAbort):
            for chunk in _chunks(loop):
                guard.feed(chunk)
        # Further feeds must not raise again.
        guard.feed("more text")
        guard.feed(_looped(8))
        assert guard.tripped

    def test_empty_chunks_never_trip(self):
        guard = StreamRepetitionGuard()
        for _ in range(50):
            guard.feed("")
        assert not guard.tripped


class TestStreamStateAbortPropagation:
    @pytest.mark.asyncio
    async def test_emit_propagates_repetition_abort(self):
        def boom(chunk_type, data):
            raise StreamRepetitionAbort("loop detected")

        state = StreamState(on_chunk=boom)
        with pytest.raises(StreamRepetitionAbort):
            await state.emit("text", "x")

    @pytest.mark.asyncio
    async def test_emit_still_swallows_other_callback_errors(self):
        def boom(chunk_type, data):
            raise ValueError("callback bug")

        state = StreamState(on_chunk=boom)
        await state.emit("text", "x")  # must not raise


class TestProviderStreamAbort:
    # Runs the real provider streaming path with the transport stubbed
    # below (same contract as tests/test_llm_sampler_overrides.py).
    pytestmark = pytest.mark.live_llm

    @pytest.mark.asyncio
    async def test_openai_compat_stream_stops_early_and_keeps_partial(self):
        """StreamRepetitionAbort is a non-retryable stream error: the
        provider stops consuming (no looping to max tokens) and finalize
        keeps the partial content — replacing it with the notice is the
        agent layer's job (#2436)."""
        from decafclaw.llm.providers.openai_compat import OpenAICompatProvider

        provider = OpenAICompatProvider(url="https://test")
        messages = [{"role": "user", "content": "hi"}]
        loop = _looped(8)
        fed: list[int] = []

        async def fake_attempt(url, body, timeout, cancel_event, state):
            for i in range(0, len(loop), 10):
                fed.append(i)
                await state.process_chunk({"choices": [{"delta": {"content": loop[i : i + 10]}}]})

        provider._stream_one_attempt = fake_attempt  # type: ignore[method-assign]

        tripped = {"value": False}

        def trip(chunk_type, data):
            # Mirrors the real guard: raises once on trip, then no-ops
            # (so finalize's closing "done" emit passes through).
            if not tripped["value"]:
                tripped["value"] = True
                raise StreamRepetitionAbort("loop")

        response = await provider.complete("m", messages, streaming=True, on_chunk=trip)

        # Stopped early: not every chunk was consumed.
        assert len(fed) < len(_chunks(loop))
        # Partial content kept and finish_reason marked errored.
        assert response["content"] == loop[: len(fed) * 10]
        assert response["finish_reason"] == "error"


class TestAgentWiring:
    """``_call_llm_with_events`` replaces looped responses with the notice."""

    @pytest.mark.asyncio
    async def test_streaming_trip_replaces_content_with_notice(self, ctx, config):
        from decafclaw import llm as llm_module

        async def fake_streaming(config_, messages, *, tools=None, on_chunk=None, cancel_event=None, **kw):
            loop = _looped(8)
            for chunk in _chunks(loop):
                on_chunk("text", chunk)
            return {
                "content": loop,
                "thinking": None,
                "tool_calls": None,
                "role": "assistant",
                "usage": {},
                "finish_reason": "stop",
            }

        with patch.object(llm_module, "call_llm_streaming", fake_streaming):
            response = await _call_llm_with_events(ctx, config, [{"role": "user", "content": "hi"}], None)

        assert response["content"] == REPETITION_NOTICE
        assert response["finish_reason"] == "interrupted"
        assert response["tool_calls"] is None

    @pytest.mark.asyncio
    async def test_nonstreaming_loop_replaced_with_notice(self, ctx, config):
        from decafclaw import agent as agent_module

        cfg = dataclasses.replace(config, llm=dataclasses.replace(config.llm, streaming=False))
        loop = _looped(8)

        async def fake_call(config_, messages, *, tools=None, **kw):
            return {
                "content": loop,
                "thinking": None,
                "tool_calls": None,
                "role": "assistant",
                "usage": {},
                "finish_reason": "stop",
            }

        with patch.object(agent_module, "call_llm", fake_call):
            response = await _call_llm_with_events(ctx, cfg, [{"role": "user", "content": "hi"}], None)

        assert response["content"] == REPETITION_NOTICE
        assert response["finish_reason"] == "interrupted"
        assert response["tool_calls"] is None

    @pytest.mark.asyncio
    async def test_normal_streaming_response_passes_through(self, ctx, config):
        from decafclaw import llm as llm_module

        async def fake_streaming(config_, messages, *, tools=None, on_chunk=None, cancel_event=None, **kw):
            if on_chunk is not None:
                on_chunk("text", "All done.")
            return {
                "content": "All done.",
                "thinking": None,
                "tool_calls": None,
                "role": "assistant",
                "usage": {},
                "finish_reason": "stop",
            }

        with patch.object(llm_module, "call_llm_streaming", fake_streaming):
            response = await _call_llm_with_events(ctx, config, [{"role": "user", "content": "hi"}], None)

        assert response["content"] == "All done."
        assert response["finish_reason"] == "stop"

    @pytest.mark.asyncio
    async def test_abort_raised_with_no_partial_output_still_yields_notice(self, ctx, config):
        """If the provider re-raises the abort with nothing kept, the call
        site must still produce the notice rather than propagate."""
        from decafclaw import llm as llm_module

        async def fake_streaming(config_, messages, *, tools=None, on_chunk=None, cancel_event=None, **kw):
            raise StreamRepetitionAbort("nothing was kept")

        with patch.object(llm_module, "call_llm_streaming", fake_streaming):
            response = await _call_llm_with_events(ctx, config, [{"role": "user", "content": "hi"}], None)

        assert response["content"] == REPETITION_NOTICE
