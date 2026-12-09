"""#1144 — bounded recovery policy tests."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from decafclaw.agent import TurnRunner, _Continue, _Final
from decafclaw.archive import read_archive
from decafclaw.llm.types import LLMRetryExhaustedError
from decafclaw.media import ToolResult
from decafclaw.recovery import (
    RECOVERY_CONTINUE,
    RECOVERY_RETRY,
    RECOVERY_STOP,
    RecoveryState,
    decide_recovery_retry,
)

# -- Policy unit tests ---------------------------------------------------------


def test_recovery_retry_when_nothing_committed():
    assert decide_recovery_retry(RecoveryState(phase="pre_output")) == RECOVERY_RETRY


def test_recovery_stop_when_retry_budget_exhausted_pre_output():
    """A bounded provider retry budget spent with nothing committed settles as
    an explicit uncertain outcome (stop) — never a blind re-enter of the retry
    path on a turn that already burned its attempts."""
    assert decide_recovery_retry(RecoveryState(phase="pre_output", retry_exhausted=True)) == RECOVERY_STOP


def test_recovery_continue_when_partial_text_committed():
    assert decide_recovery_retry(RecoveryState(phase="partial_text", committed_output=True)) == RECOVERY_CONTINUE


def test_recovery_stop_when_uncertain():
    assert decide_recovery_retry(RecoveryState(phase="uncertain")) == RECOVERY_STOP


def test_recovery_stop_when_cancelled_even_with_partial_output():
    assert (
        decide_recovery_retry(RecoveryState(phase="partial_text", committed_output=True), cancelled=True)
        == RECOVERY_STOP
    )


def test_recovery_stop_when_partial_text_not_committed():
    assert decide_recovery_retry(RecoveryState(phase="partial_text", committed_output=False)) == RECOVERY_STOP


# -- Agent loop integration -----------------------------------------------------


@pytest.mark.asyncio
async def test_agent_recovery_continues_on_committed_partial_output(ctx, config, monkeypatch):
    """A stream failure with committed partial text resumes via _Continue
    (bounded continuation) instead of blindly replaying the request."""
    history = [{"role": "user", "content": "hello"}]
    runner = TurnRunner(
        ctx=ctx,
        config=config,
        history=history,
        user_message="hello",
        archive_text="",
        attachments=None,
    )
    runner._compose = AsyncMock()
    runner.composed = MagicMock()
    runner.composed.total_tokens_estimated = 0
    runner.messages = history.copy()
    runner.history = history
    runner.composer = MagicMock()
    runner.accumulated_text_parts = ["partial answer"]

    async def mock_call_llm_with_events(*args, **kwargs):
        raise RuntimeError("stream exploded mid-text")

    monkeypatch.setattr("decafclaw.agent._call_llm_with_events", mock_call_llm_with_events)

    outcome = await runner._run_iteration(0)
    assert isinstance(outcome, _Continue)


@pytest.mark.asyncio
async def test_agent_recovery_stops_when_cancelled(ctx, config, monkeypatch):
    """User cancellation during the failed LLM call settles as _Final, not a
    later automatic resume."""
    history = [{"role": "user", "content": "hello"}]
    runner = TurnRunner(
        ctx=ctx,
        config=config,
        history=history,
        user_message="hello",
        archive_text="",
        attachments=None,
    )
    runner._compose = AsyncMock()
    runner.composed = MagicMock()
    runner.composed.total_tokens_estimated = 0
    runner.messages = history.copy()
    runner.history = history
    runner.composer = MagicMock()
    runner.accumulated_text_parts = ["partial answer"]
    ctx.cancelled = asyncio.Event()
    ctx.cancelled.set()

    async def mock_call_llm_with_events(*args, **kwargs):
        raise RuntimeError("stream exploded mid-text")

    monkeypatch.setattr("decafclaw.agent._call_llm_with_events", mock_call_llm_with_events)

    outcome = await runner._run_iteration(0)
    assert isinstance(outcome, _Final)
    assert isinstance(outcome.result, ToolResult)


@pytest.mark.asyncio
async def test_agent_recovery_stops_when_continuation_budget_exhausted(ctx, config, monkeypatch):
    """Two bounded partial-text continuations are allowed; the third failure
    settles as failed instead of issuing an unbounded follow-up completion."""
    history = [{"role": "user", "content": "hello"}]
    runner = TurnRunner(
        ctx=ctx,
        config=config,
        history=history,
        user_message="hello",
        archive_text="",
        attachments=None,
    )
    runner._compose = AsyncMock()
    runner.composed = MagicMock()
    runner.composed.total_tokens_estimated = 0
    runner.messages = history.copy()
    runner.history = history
    runner.composer = MagicMock()
    runner.accumulated_text_parts = ["partial answer"]

    calls = {"n": 0}

    async def mock_call_llm_with_events(*args, **kwargs):
        calls["n"] += 1
        raise LLMRetryExhaustedError("LLM failed after 3 retries (status 503): rate limited")

    monkeypatch.setattr("decafclaw.agent._call_llm_with_events", mock_call_llm_with_events)

    outcome = await runner._run_iteration(0)
    assert isinstance(outcome, _Continue)

    runner.accumulated_text_parts = ["partial answer"]
    outcome = await runner._run_iteration(1)
    assert isinstance(outcome, _Continue)

    runner.accumulated_text_parts = ["partial answer"]
    outcome = await runner._run_iteration(2)
    assert isinstance(outcome, _Final)
    assert isinstance(outcome.result, ToolResult)
    assert "continuation budget exhausted" in outcome.result.text
    assert "503" in outcome.result.text

    archived = read_archive(config, ctx.conv_id)
    last = archived[-1]
    assert last["role"] == "assistant"
    assert "continuation budget exhausted" in last["content"]
    assert "503" in last["content"]
    assert last["is_error"] is True


@pytest.mark.asyncio
async def test_agent_recovery_publishes_decision_event(ctx, config, monkeypatch):
    """The bounded policy decision is surfaced on the event bus as a
    recovery_decision event (consumed by the WebSocket/TUI forwarders)."""
    history = [{"role": "user", "content": "hello"}]
    runner = TurnRunner(
        ctx=ctx,
        config=config,
        history=history,
        user_message="hello",
        archive_text="",
        attachments=None,
    )
    runner._compose = AsyncMock()
    runner.composed = MagicMock()
    runner.composed.total_tokens_estimated = 0
    runner.messages = history.copy()
    runner.history = history
    runner.composer = MagicMock()
    runner.accumulated_text_parts = []

    events = []
    ctx.event_bus.subscribe(lambda e: events.append(e))

    async def mock_call_llm_with_events(*args, **kwargs):
        raise LLMRetryExhaustedError("LLM failed after 3 retries (status 503): rate limited")

    monkeypatch.setattr("decafclaw.agent._call_llm_with_events", mock_call_llm_with_events)

    outcome = await runner._run_iteration(0)
    assert isinstance(outcome, _Final)

    decisions = [e for e in events if e.get("type") == "recovery_decision"]
    assert decisions, "expected a recovery_decision event"
    assert decisions[0]["action"] == "stop"
    assert decisions[0]["phase"] == "pre_output"
    assert decisions[0]["committed_output"] is False


@pytest.mark.asyncio
async def test_agent_recovery_stops_when_retry_budget_exhausted(ctx, config, monkeypatch):
    """A typed retry-exhausted provider failure with nothing committed settles
    the turn as failed (uncertain outcome) and archives a clear error with the
    underlying HTTP status instead of resuming or returning only a generic
    string (#2336)."""
    history = [{"role": "user", "content": "hello"}]
    runner = TurnRunner(
        ctx=ctx,
        config=config,
        history=history,
        user_message="hello",
        archive_text="",
        attachments=None,
    )
    runner._compose = AsyncMock()
    runner.composed = MagicMock()
    runner.composed.total_tokens_estimated = 0
    runner.messages = history.copy()
    runner.history = history
    runner.composer = MagicMock()
    runner.accumulated_text_parts = []

    async def mock_call_llm_with_events(*args, **kwargs):
        raise LLMRetryExhaustedError(
            "LLM failed after 3 retries",
            status=502,
            body="upstream gateway failed",
        )

    monkeypatch.setattr("decafclaw.agent._call_llm_with_events", mock_call_llm_with_events)

    outcome = await runner._run_iteration(0)
    assert isinstance(outcome, _Final)
    assert isinstance(outcome.result, ToolResult)
    assert "agent recovery stopped" in outcome.result.text
    assert "502" in outcome.result.text
    assert "upstream gateway failed" in outcome.result.text

    archived = read_archive(config, ctx.conv_id)
    last = archived[-1]
    assert last["role"] == "assistant"
    assert last["content"] == outcome.result.text
    assert "agent recovery stopped" in last["content"]
    assert "502" in last["content"]
    assert "upstream gateway failed" in last["content"]
    assert last["is_error"] is True
