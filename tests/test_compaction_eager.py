"""Tests for eager background compaction (#2662).

Covers the four acceptance-criteria behaviors: out-of-band snapshot creation
above the watermark, adoption with delta-turn preservation, stale-snapshot
invalidation with clean fallback, and fail-open error/timeout handling.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from decafclaw.archive import append_message, read_archive, read_compacted_history
from decafclaw.compaction import SUMMARY_PREFIX
from decafclaw.compaction import eager as compaction_eager
from decafclaw.compaction.eager import StagedCompaction, validate_staged
from decafclaw.extensions.compaction import CompactionExtension

LIFECYCLE = "decafclaw.context.call_llm"


def _summary_response() -> dict:
    return {"content": "Eager summary of earlier conversation.", "tool_calls": None, "role": "assistant", "usage": None}


def _make_history(turns: int = 4) -> list[dict]:
    history: list[dict] = []
    for i in range(turns):
        history.append({"role": "user", "content": f"user message {i}"})
        history.append({"role": "assistant", "content": f"assistant response {i}"})
    return history


async def _settle_and_stage(ext: CompactionExtension, ctx) -> StagedCompaction:
    """Run the settle hook and await its background staging task."""
    await ext.on_turn_settle_hook(ctx, [])
    task = ext._eager_tasks.get(ctx.key())
    assert task is not None, "settle hook did not start a staging task"
    await task
    staged = ext._staged.get(ctx.key())
    assert staged is not None, "staging produced no candidate"
    return staged


@pytest.fixture
def eager_ext(config, ctx):
    """A CompactionExtension with eager staging enabled at a 0.5 watermark."""
    ctx.config.compaction.max_tokens = 1000
    ctx.config.compaction.eager_threshold_ratio = 0.5
    ctx.config.compaction.memory_sweep_enabled = False
    ctx.history = _make_history()
    ctx.tokens.last_prompt = 700  # inside the (500, 1000) staging band
    return CompactionExtension({}, ctx.config)


class TestSnapshotCreation:
    async def test_settling_above_watermark_stages_summary(self, config, ctx, eager_ext):
        with patch(LIFECYCLE, new_callable=AsyncMock, return_value=_summary_response()):
            staged = await _settle_and_stage(eager_ext, ctx)

        assert staged.summary == "Eager summary of earlier conversation."
        assert staged.boundary == len(ctx.history)
        assert staged.head == tuple(ctx.history)

    async def test_staging_does_not_mutate_history_or_transcript_files(self, config, ctx, eager_ext):
        before = list(ctx.history)
        with patch(LIFECYCLE, new_callable=AsyncMock, return_value=_summary_response()):
            await _settle_and_stage(eager_ext, ctx)

        assert ctx.history == before
        assert all(a is b for a, b in zip(ctx.history, before))
        # No sidecar and no archive writes: staging is read-only.
        assert read_compacted_history(config, "test-conv") is None
        assert read_archive(config, "test-conv") == []

    async def test_summarizer_receives_the_settled_history(self, config, ctx, eager_ext):
        with patch(LIFECYCLE, new_callable=AsyncMock, return_value=_summary_response()) as call_llm:
            await _settle_and_stage(eager_ext, ctx)

        call_llm.assert_awaited_once()
        messages = call_llm.await_args.args[1]
        user_text = messages[-1]["content"]
        # The whole settled history — including the most recent turn — is
        # summarized, so adoption can replace it without re-running the LLM.
        assert "user message 3" in user_text
        assert "assistant response 0" in user_text

    @pytest.mark.parametrize(
        "last_prompt,expect_staged",
        [
            (400, False),  # below the 500-token watermark
            (500, False),  # exactly at the watermark: not above it
            (700, True),  # inside the band
            (999, True),  # still below the hard threshold
            (1000, False),  # at the hard threshold: sync path owns it
            (1500, False),  # above the hard threshold: sync path owns it
        ],
    )
    async def test_watermark_band_gates_staging(self, config, ctx, eager_ext, last_prompt, expect_staged):
        ctx.tokens.last_prompt = last_prompt
        with patch(LIFECYCLE, new_callable=AsyncMock, return_value=_summary_response()):
            await eager_ext.on_turn_settle_hook(ctx, [])
            task = eager_ext._eager_tasks.get(ctx.key())
            if task is not None:
                await task
        assert (ctx.key() in eager_ext._staged) is expect_staged

    @pytest.mark.parametrize("ratio", [None, 0.0, -0.5, 1.5])
    async def test_invalid_or_disabled_ratio_never_stages(self, config, ctx, eager_ext, ratio):
        ctx.config.compaction.eager_threshold_ratio = ratio
        with patch(LIFECYCLE, new_callable=AsyncMock, return_value=_summary_response()):
            await eager_ext.on_turn_settle_hook(ctx, [])
            task = eager_ext._eager_tasks.get(ctx.key())
            assert task is None
        assert eager_ext._staged == {}

    async def test_option_overrides_missing_config_ratio(self, config, ctx):
        ctx.config.compaction.max_tokens = 1000
        ctx.config.compaction.eager_threshold_ratio = None
        ctx.history = _make_history()
        ctx.tokens.last_prompt = 700
        ext = CompactionExtension({"eager_threshold_ratio": 0.5}, ctx.config)
        with patch(LIFECYCLE, new_callable=AsyncMock, return_value=_summary_response()):
            staged = await _settle_and_stage(ext, ctx)
        assert staged.boundary == len(ctx.history)

    async def test_empty_summarizer_output_stages_nothing(self, config, ctx, eager_ext):
        empty = {"content": "", "tool_calls": None, "role": "assistant", "usage": None}
        with patch(LIFECYCLE, new_callable=AsyncMock, return_value=empty):
            await eager_ext.on_turn_settle_hook(ctx, [])
            task = eager_ext._eager_tasks.get(ctx.key())
            assert task is not None
            await task
        assert eager_ext._staged == {}

    async def test_single_turn_history_is_not_staged(self, config, ctx, eager_ext):
        ctx.history = [{"role": "user", "content": "only one turn"}]
        with patch(LIFECYCLE, new_callable=AsyncMock, return_value=_summary_response()):
            await eager_ext.on_turn_settle_hook(ctx, [])
            task = eager_ext._eager_tasks.get(ctx.key())
            assert task is not None
            await task
        assert eager_ext._staged == {}

    async def test_concurrent_settle_for_same_conv_is_not_duplicated(self, config, ctx, eager_ext):
        gate = asyncio.Event()

        async def slow_summarize(*args, **kwargs):
            await gate.wait()
            return _summary_response()

        with patch(LIFECYCLE, side_effect=slow_summarize):
            await eager_ext.on_turn_settle_hook(ctx, [])
            await eager_ext.on_turn_settle_hook(ctx, [])  # second settle while first is in flight
            task = eager_ext._eager_tasks.get(ctx.key())
            assert task is not None
            gate.set()
            await task
        assert ctx.key() in eager_ext._staged


class TestAdoption:
    async def test_adoption_preserves_delta_turns_without_re_summarizing(self, config, ctx, eager_ext):
        with patch(LIFECYCLE, new_callable=AsyncMock, return_value=_summary_response()):
            staged = await _settle_and_stage(eager_ext, ctx)

        # Delta turns appended after the snapshot boundary.
        ctx.history.append({"role": "user", "content": "delta user turn"})
        ctx.history.append({"role": "assistant", "content": "delta assistant turn"})

        with patch(LIFECYCLE, new_callable=AsyncMock) as call_llm:
            result = await eager_ext.maybe_compact(ctx, ctx.history, 1500)

        assert result is True
        # The staged summary was adopted; the summarizer did not run again.
        call_llm.assert_not_awaited()
        assert ctx.history[0]["role"] == "user"
        assert ctx.history[0]["content"].startswith(SUMMARY_PREFIX)
        assert "Eager summary of earlier conversation." in ctx.history[0]["content"]
        # Delta turns are preserved verbatim after the summary.
        assert {"role": "user", "content": "delta user turn"} in ctx.history
        assert {"role": "assistant", "content": "delta assistant turn"} in ctx.history
        # The rebuild is persisted like any other compaction.
        compacted = read_compacted_history(config, "test-conv")
        assert compacted is not None
        assert compacted[0]["content"].startswith(SUMMARY_PREFIX)
        assert any(m.get("role") == "user" and m.get("content") == "delta user turn" for m in compacted)
        # Token bookkeeping matches the synchronous path.
        assert ctx.tokens.compaction_count_this_turn == 1
        assert ctx.tokens.post_compaction_estimate is not None
        assert eager_ext._staged == {}
        assert staged.boundary == 8

    async def test_adoption_without_staged_candidate_falls_back_to_sync(self, config, ctx, eager_ext):
        with patch("decafclaw.compaction.compact_history", new_callable=AsyncMock, return_value=True) as compact:
            result = await eager_ext.maybe_compact(ctx, ctx.history, 1500)
        assert result is True
        compact.assert_awaited_once()

    async def test_diverged_history_invalidates_and_falls_back(self, config, ctx, eager_ext):
        with patch(LIFECYCLE, new_callable=AsyncMock, return_value=_summary_response()):
            await _settle_and_stage(eager_ext, ctx)

        # Simulate a manual compact / restore / fork: the head objects are
        # replaced, so the staged snapshot no longer matches.
        ctx.history.clear()
        ctx.history.extend(_make_history(turns=2))

        with patch("decafclaw.compaction.compact_history", new_callable=AsyncMock, return_value=True) as compact:
            with patch(LIFECYCLE, new_callable=AsyncMock) as call_llm:
                result = await eager_ext.maybe_compact(ctx, ctx.history, 1500)
        assert result is True
        compact.assert_awaited_once()  # synchronous fallback ran
        call_llm.assert_not_awaited()
        assert eager_ext._staged == {}

    async def test_shrunk_history_invalidates_snapshot(self, config, ctx, eager_ext):
        with patch(LIFECYCLE, new_callable=AsyncMock, return_value=_summary_response()):
            await _settle_and_stage(eager_ext, ctx)

        ctx.history.clear()  # fewer messages than the staged boundary
        assert not validate_staged(eager_ext._staged[ctx.key()], ctx.history)
        with patch("decafclaw.compaction.compact_history", new_callable=AsyncMock, return_value=True) as compact:
            result = await eager_ext.maybe_compact(ctx, ctx.history, 1500)
        assert result is True
        compact.assert_awaited_once()

    async def test_tool_result_clearing_does_not_invalidate_snapshot(self, config, ctx, eager_ext):
        with patch(LIFECYCLE, new_callable=AsyncMock, return_value=_summary_response()):
            await _settle_and_stage(eager_ext, ctx)

        # The lightweight cleanup tier mutates tool messages in place; the
        # message objects keep their identity, so adoption still works.
        ctx.history.append({"role": "tool", "tool_call_id": "tc1", "content": "x" * 5000})
        ctx.history[1]["content"] = "[cleared stub]"
        with patch(LIFECYCLE, new_callable=AsyncMock) as call_llm:
            result = await eager_ext.maybe_compact(ctx, ctx.history, 1500)
        assert result is True
        call_llm.assert_not_awaited()

    async def test_apply_failure_falls_back_and_leaves_history_intact(self, config, ctx, eager_ext):
        with patch(LIFECYCLE, new_callable=AsyncMock, return_value=_summary_response()):
            await _settle_and_stage(eager_ext, ctx)
        before = list(ctx.history)

        with patch("decafclaw.compaction.write_compacted_history", side_effect=RuntimeError("disk full")):
            with patch("decafclaw.compaction.compact_history", new_callable=AsyncMock, return_value=True) as compact:
                result = await eager_ext.maybe_compact(ctx, ctx.history, 1500)

        assert result is True
        compact.assert_awaited_once()
        # The failed apply left the live history untouched; the sync path
        # (mocked here) decided the outcome.
        assert ctx.history == before


class TestFailOpen:
    async def test_staging_error_is_swallowed(self, config, ctx, eager_ext):
        with patch.object(compaction_eager, "stage_compaction_summary", new_callable=AsyncMock) as stage:
            stage.side_effect = RuntimeError("llm down")
            await eager_ext.on_turn_settle_hook(ctx, [])
            task = eager_ext._eager_tasks.get(ctx.key())
            assert task is not None
            await task  # must not raise

        assert eager_ext._staged == {}
        assert eager_ext._eager_tasks == {}

    async def test_staging_timeout_discards_candidate(self, config, ctx, eager_ext, monkeypatch):
        monkeypatch.setattr(compaction_eager, "EAGER_STAGE_TIMEOUT_SEC", 0.05)

        async def slow_stage(*args, **kwargs):
            await asyncio.sleep(1.0)
            return StagedCompaction(summary="too late", boundary=1, head=())

        with patch.object(compaction_eager, "stage_compaction_summary", new=slow_stage):
            await eager_ext.on_turn_settle_hook(ctx, [])
            task = eager_ext._eager_tasks.get(ctx.key())
            assert task is not None
            await task  # must not raise despite the timeout

        assert eager_ext._staged == {}

    async def test_settle_hook_never_raises(self, config, ctx, eager_ext):
        # A ctx without history/tokens data must not break the hook.
        ctx.history = None
        ctx.tokens.last_prompt = 0
        await eager_ext.on_turn_settle_hook(ctx, [])
        assert eager_ext._staged == {}


class TestValidateStaged:
    def test_identity_semantics(self):
        head = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]
        staged = StagedCompaction(summary="s", boundary=2, head=tuple(head))
        assert validate_staged(staged, list(head)) is True
        # Appended delta turns keep the prefix intact.
        assert validate_staged(staged, [*head, {"role": "user", "content": "c"}]) is True
        # Replaced objects (rewrite/restore/fork) invalidate.
        assert validate_staged(staged, [dict(head[0]), dict(head[1])]) is False
        # Shrunk history invalidates.
        assert validate_staged(staged, head[:1]) is False
        assert validate_staged(None, head) is False


class TestExtensionIntegration:
    async def test_enabled_extension_subscribes_settle_hook(self, config, ctx):
        from decafclaw.events import TurnLifecycle

        ext = CompactionExtension({}, config)
        subs = ext.enable(ctx.event_bus)
        assert subs
        hooks = ctx.get_interceptors(TurnLifecycle.ON_TURN_SETTLE)
        assert ext.on_turn_settle_hook in hooks
        ext.disable(ctx.event_bus)
        assert ext.on_turn_settle_hook not in ctx.get_interceptors(TurnLifecycle.ON_TURN_SETTLE)

    async def test_append_message_path_unaffected(self, config, ctx):
        # Sanity: the shared archive helpers still behave for eager tests.
        append_message(config, "test-conv", {"role": "user", "content": "hello"})
        assert len(read_archive(config, "test-conv")) == 1
