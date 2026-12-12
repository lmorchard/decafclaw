import asyncio
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from decafclaw.agent import TurnRunner, _Continue, _Final, _maybe_compact
from decafclaw.config_types import ModelConfig
from decafclaw.context_types import effective_compaction_threshold
from decafclaw.conversation_manager import ConversationManager, TurnKind
from decafclaw.events import EventBus
from decafclaw.llm.types import ContextLengthExceededError


@pytest.fixture
def manager(config):
    from decafclaw.extensions import (
        ExtensionManager,
        ensure_builtin_extension_types,
        get_default_enabled_extension_types,
        get_extension_type,
    )

    bus = EventBus()
    ensure_builtin_extension_types()
    extension_manager = ExtensionManager(bus, config)
    for name in get_default_enabled_extension_types():
        factory = get_extension_type(name)
        assert factory is not None
        extension_manager.register(name, factory({}, config))
        extension_manager.enable(name)
    return ConversationManager(config, bus, extension_manager=extension_manager)


@pytest.mark.asyncio
async def test_reactive_overflow_compaction(ctx, config, monkeypatch):
    config.compaction.max_tokens = 10000

    history = [{"role": "user", "content": "hello"}]

    runner = TurnRunner(
        ctx=ctx,
        config=config,
        history=history,
        user_message="hello",
        archive_text="",
        attachments=None,
    )

    # Mock compose
    runner._compose = AsyncMock()
    runner.composed = MagicMock()
    runner.composed.total_tokens_estimated = 12000
    runner.messages = history.copy()
    runner.history = history
    runner.composer = MagicMock()

    call_count = 0

    async def mock_call_llm_with_events(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            req = httpx.Request("POST", "http://test")
            resp = httpx.Response(400, request=req, content=b"context_length_exceeded")
            raise httpx.HTTPStatusError("error", request=req, response=resp)
        return {"content": "Hello after compaction", "role": "assistant"}

    monkeypatch.setattr("decafclaw.agent._call_llm_with_events", mock_call_llm_with_events)
    mock_compact = AsyncMock()
    monkeypatch.setattr("decafclaw.compaction.compact_history", mock_compact)

    outcome = await runner._run_iteration(0)

    # The iteration should have continued without crashing
    assert isinstance(outcome, _Continue)
    assert call_count == 1

    # We expect compact_history to have been called
    mock_compact.assert_called_once()

    # The shared config must remain unchanged
    assert config.compaction.max_tokens == 10000

    # The runner's local config should have the dynamically lowered threshold
    assert runner.config.compaction.max_tokens < 10000
    assert runner.ctx.config.compaction.max_tokens < 10000


@pytest.mark.asyncio
async def test_reactive_overflow_clears_compaction_estimate_on_next_usage(ctx, config, monkeypatch):
    """#1054 — after a reactive overflow compaction, the next LLM call's real
    usage must clear last_compaction_estimate so the meter (context_usage)
    tracks last_prompt instead of the post-compaction snapshot. The estimate
    is a one-shot fallback for turns where no LLM call succeeds after the
    compaction; a real usage record supersedes it."""
    config.compaction.max_tokens = 10000

    history = [{"role": "user", "content": "hello"}]
    runner = TurnRunner(
        ctx=ctx,
        config=config,
        history=history,
        user_message="hello",
        archive_text="",
        attachments=None,
    )

    # Mock compose
    runner._compose = AsyncMock()
    runner.composed = MagicMock()
    runner.composed.total_tokens_estimated = 12000
    runner.messages = history.copy()
    runner.history = history
    runner.composer = MagicMock()

    call_count = 0

    async def mock_call_llm_with_events(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            req = httpx.Request("POST", "http://test")
            resp = httpx.Response(400, request=req, content=b"context_length_exceeded")
            raise httpx.HTTPStatusError("error", request=req, response=resp)
        return {
            "content": "Hello after compaction",
            "role": "assistant",
            "usage": {"prompt_tokens": 4321, "completion_tokens": 12, "cached_tokens": 0},
        }

    monkeypatch.setattr("decafclaw.agent._call_llm_with_events", mock_call_llm_with_events)

    # Mirror compact_history's success behavior (compaction/__init__.py): record the
    # post-compaction estimate on ctx.tokens for the turn's message_complete.
    async def mock_compact(ctx_, history_):
        ctx_.tokens.last_compaction_estimate = 5000
        return True

    monkeypatch.setattr("decafclaw.compaction.compact_history", mock_compact)

    # Iteration 0: context-length error -> reactive compaction -> continue
    outcome = await runner._run_iteration(0)
    assert isinstance(outcome, _Continue)
    assert runner.ctx.tokens.last_compaction_estimate == 5000

    # Iteration 1: the call following the reactive compaction records real
    # usage and must clear the now-stale estimate.
    outcome = await runner._run_iteration(1)
    assert isinstance(outcome, _Final)
    assert runner.ctx.tokens.last_prompt == 4321
    assert runner.ctx.tokens.last_compaction_estimate is None


@pytest.mark.asyncio
async def test_message_complete_context_limit_uses_model_window(manager, monkeypatch):
    """A known model window is the meter's denominator, not the compaction cap (#1275)."""
    manager.config.compaction.max_tokens = 10000
    manager.config.model_configs["big"] = ModelConfig(provider="scripted", model="x", context_window_size=200_000)
    manager.config.default_model = "big"

    async def mock_call_llm_with_events(ctx, config, messages, tools, **kwargs):
        return {"content": "Hello", "role": "assistant"}

    monkeypatch.setattr("decafclaw.agent._call_llm_with_events", mock_call_llm_with_events)

    events = []
    manager.subscribe("c1", lambda e: events.append(e))
    fut = await manager.enqueue_turn(conv_id="c1", kind=TurnKind.USER, prompt="hi", history=[])
    await asyncio.wait_for(fut, timeout=5.0)

    complete = [e for e in events if e.get("type") == "message_complete"]
    assert complete
    assert complete[-1]["context_limit"] == 200_000
    assert complete[-1]["context_limit"] != manager.config.compaction.max_tokens


@pytest.mark.asyncio
async def test_reactive_overflow_does_not_affect_second_conversation(manager, monkeypatch):
    manager.config.compaction.max_tokens = 10000

    mock_compact = AsyncMock()
    monkeypatch.setattr("decafclaw.compaction.compact_history", mock_compact)

    call_count = 0

    async def mock_call_llm_with_events(ctx, config, messages, tools, **kwargs):
        nonlocal call_count
        call_count += 1
        if ctx.conv_id == "c1" and call_count == 1:
            req = httpx.Request("POST", "http://test")
            resp = httpx.Response(400, request=req, content=b"context_length_exceeded")
            raise httpx.HTTPStatusError("error", request=req, response=resp)
        return {"content": f"Hello from {ctx.conv_id}", "role": "assistant"}

    monkeypatch.setattr("decafclaw.agent._call_llm_with_events", mock_call_llm_with_events)

    events_c1 = []
    events_c2 = []
    manager.subscribe("c1", lambda e: events_c1.append(e))
    manager.subscribe("c2", lambda e: events_c2.append(e))

    fut1 = await manager.enqueue_turn(conv_id="c1", kind=TurnKind.USER, prompt="hi c1", history=[])
    await asyncio.wait_for(fut1, timeout=5.0)

    # After c1's reactive overflow, manager's shared config must still be intact
    assert manager.config.compaction.max_tokens == 10000

    fut2 = await manager.enqueue_turn(conv_id="c2", kind=TurnKind.USER, prompt="hi c2", history=[])
    await asyncio.wait_for(fut2, timeout=5.0)

    assert manager.config.compaction.max_tokens == 10000

    complete_c1 = [e for e in events_c1 if e.get("type") == "message_complete"]
    assert complete_c1
    assert complete_c1[-1].get("context_limit") == 10000

    complete_c2 = [e for e in events_c2 if e.get("type") == "message_complete"]
    assert complete_c2
    assert complete_c2[-1].get("context_limit") == 10000


# -- #1099: user-configurable auto-compaction threshold -----------------------


def test_effective_compaction_threshold_fixed_cap_fallback(ctx, config):
    """No ratio configured → historical fixed cap (default 100k)."""
    config.compaction.max_tokens = 100000
    config.compaction.threshold_ratio = None
    assert effective_compaction_threshold(config, ctx) == 100000


def test_effective_compaction_threshold_global_ratio_times_window(ctx, config):
    """Global ``compaction.threshold_ratio`` × model context window (#1099 success condition 1)."""
    config.compaction.max_tokens = 100000
    config.compaction.threshold_ratio = 0.4
    config.llm.context_window_size = 128000
    assert effective_compaction_threshold(config, ctx) == 51200


def test_effective_compaction_threshold_per_conv_absolute_override_wins(ctx, config):
    """Per-conversation absolute override beats the global ratio (#1099 success condition 2)."""
    config.compaction.max_tokens = 100000
    config.compaction.threshold_ratio = 0.4
    ctx.compaction_threshold_override = 25600
    assert effective_compaction_threshold(config, ctx) == 25600


def test_effective_compaction_threshold_per_conv_ratio_override_wins(ctx, config):
    """Per-conversation ratio override beats the global ratio."""
    config.compaction.max_tokens = 100000
    config.compaction.threshold_ratio = 0.4
    config.llm.context_window_size = 128000
    ctx.compaction_threshold_ratio_override = 0.8
    assert effective_compaction_threshold(config, ctx) == 102400


def test_effective_compaction_threshold_lowered_beats_ratio(ctx, config):
    """Turn-local reactive lowering beats a configured ratio for that turn."""
    config.compaction.max_tokens = 100000
    config.compaction.threshold_ratio = 0.4
    config.llm.context_window_size = 128000
    assert effective_compaction_threshold(config, ctx, lowered=51200) == 51200


@pytest.mark.asyncio
async def test_maybe_compact_clears_for_skip_mode_even_with_preserve(ctx, config, monkeypatch):
    """Non-interactive modes clear tool results even when interactive history is preserved."""
    from decafclaw.compaction.cleanup import ClearStats
    from decafclaw.context_types import ComposerMode, TaskMode

    mock_clear = MagicMock(return_value=ClearStats())
    monkeypatch.setattr("decafclaw.agent.clear_old_tool_results", mock_clear)
    monkeypatch.setattr("decafclaw.extensions.compaction.find_compaction_extension", lambda ctx: None)

    config.cleanup.preserve_prompt_cache = True
    ctx.task_mode = TaskMode.INTERACTIVE
    await _maybe_compact(ctx, config, [], prompt_tokens=0)
    mock_clear.assert_not_called()

    ctx.task_mode = TaskMode.UNATTENDED
    await _maybe_compact(ctx, config, [], prompt_tokens=0)
    mock_clear.assert_called_once()
    assert mock_clear.call_args.kwargs["mode"] is ComposerMode.UNATTENDED


@pytest.mark.asyncio
async def test_maybe_compact_fires_on_ratio_threshold(ctx, config, monkeypatch):
    """Compaction fires when prompt_tokens exceed the ratio-derived threshold."""
    mock_compact = AsyncMock()
    monkeypatch.setattr("decafclaw.compaction.compact_history", mock_compact)

    config.compaction.max_tokens = 100000
    config.compaction.threshold_ratio = 0.4
    config.llm.context_window_size = 128000

    await _maybe_compact(ctx, config, [], prompt_tokens=51200)
    mock_compact.assert_not_awaited()

    await _maybe_compact(ctx, config, [], prompt_tokens=51201)
    mock_compact.assert_awaited_once()
