"""Tests for circuit breakers.

Two distinct breakers are covered here:

- The ConversationManager turn-rate breaker (``_circuit_breaker_*``), which
  rate-limits user turns per conversation.
- The per-tool consecutive-failure breaker in ``decafclaw.circuit_breaker``
  (#325), which fails fast on a tool that keeps erroring within a
  conversation.
"""

import asyncio
import dataclasses
import json
import time

import pytest

from decafclaw.circuit_breaker import ToolCircuitBreaker, clear_breakers, get_breaker
from decafclaw.conversation_manager import ConversationManager, ConversationState
from decafclaw.events import EventBus
from decafclaw.media import ToolResult
from decafclaw.tool_execution import execute_single_tool


@pytest.fixture
def manager(config):
    bus = EventBus()
    return ConversationManager(config, bus)


def test_conversation_state_defaults():
    conv = ConversationState()
    assert conv.turn_times == []
    assert conv.paused_until == 0

    assert conv.busy is False


def test_conversation_state_independent_instances():
    """Verify mutable defaults aren't shared between instances."""
    a = ConversationState()
    b = ConversationState()
    a.inmemory_turn_data["test"] = "pending"
    assert len(b.inmemory_turn_data) == 0
    a.turn_times.append(1.0)
    assert len(b.inmemory_turn_data) == 0
    assert b.turn_times == []


def test_circuit_breaker_not_tripped_under_limit(manager):
    state = manager._get_or_create("conv-1")
    manager._circuit_breaker_record(state)
    manager._circuit_breaker_record(state)
    assert not manager._circuit_breaker_tripped(state)


def test_circuit_breaker_trips_at_limit(manager):
    # Default is 10 turns — set a low limit for testing
    manager._cb_max_turns = 3
    state = manager._get_or_create("conv-1")
    manager._circuit_breaker_record(state)
    manager._circuit_breaker_record(state)
    manager._circuit_breaker_record(state)
    assert manager._circuit_breaker_tripped(state)


def test_circuit_breaker_stays_tripped_during_pause(manager):
    manager._cb_max_turns = 2
    manager._cb_pause_sec = 100
    state = manager._get_or_create("conv-1")
    manager._circuit_breaker_record(state)
    manager._circuit_breaker_record(state)
    assert manager._circuit_breaker_tripped(state)
    assert manager._circuit_breaker_tripped(state)  # still paused


def test_circuit_breaker_recovers_after_pause(manager):
    manager._cb_max_turns = 2
    manager._cb_pause_sec = 0
    state = manager._get_or_create("conv-1")
    manager._circuit_breaker_record(state)
    manager._circuit_breaker_record(state)
    assert manager._circuit_breaker_tripped(state)
    # Clear turn_times to simulate window expiry
    state.turn_times = []
    assert not manager._circuit_breaker_tripped(state)


def test_circuit_breaker_cleans_expired_turns(manager):
    manager._cb_max_turns = 3
    state = manager._get_or_create("conv-1")
    old_time = time.monotonic() - 200
    state.turn_times = [old_time, old_time, old_time]
    assert not manager._circuit_breaker_tripped(state)
    assert len(state.turn_times) == 0


def test_circuit_breaker_record_turn(manager):
    state = manager._get_or_create("conv-1")
    assert len(state.turn_times) == 0
    manager._circuit_breaker_record(state)
    assert len(state.turn_times) == 1
    manager._circuit_breaker_record(state)
    assert len(state.turn_times) == 2


def test_circuit_breaker_sets_paused_until_on_trip(manager):
    manager._cb_max_turns = 1
    manager._cb_pause_sec = 30
    state = manager._get_or_create("conv-1")
    manager._circuit_breaker_record(state)
    before = time.monotonic()
    manager._circuit_breaker_tripped(state)
    after = time.monotonic()
    assert state.paused_until >= before + 30
    assert state.paused_until <= after + 30


@pytest.mark.asyncio
async def test_send_message_blocked_by_circuit_breaker(manager):
    """Messages should be dropped when circuit breaker is tripped."""
    manager._cb_max_turns = 1
    state = manager._get_or_create("conv-1")
    manager._circuit_breaker_record(state)

    # This should be dropped (circuit breaker tripped)
    await manager.send_message("conv-1", "should be dropped", user_id="user")

    # No pending messages or busy state — message was dropped
    assert len(__import__("decafclaw.inbox", fromlist=["_read_inbox"])._read_inbox(manager.config, "conv-1")) == 0
    assert not state.busy


# ---------------------------------------------------------------------------
# Per-tool circuit breaker (issue #325): consecutive-failure error budget.
# ---------------------------------------------------------------------------


def _set_tool_error_budget(ctx, budget: int) -> None:
    """Set AgentConfig.tool_error_budget on ctx via dataclasses.replace."""
    ctx.config = dataclasses.replace(
        ctx.config,
        agent=dataclasses.replace(ctx.config.agent, tool_error_budget=budget),
    )


def _tool_call(name: str, arguments: dict | None = None) -> dict:
    """Build a tool-call dict shaped like an LLM function call."""
    return {"id": f"tc-{name}", "function": {"name": name, "arguments": json.dumps(arguments or {})}}


async def _run_tool(ctx, name: str) -> str:
    """Execute one tool call through the agent-loop path; return result text."""
    tool_msg, _end_turn = await execute_single_tool(ctx, _tool_call(name), asyncio.Semaphore(1))
    return tool_msg["content"]


# -- ToolCircuitBreaker unit behavior ---------------------------------------


def test_breaker_starts_closed():
    breaker = ToolCircuitBreaker()
    assert breaker.count("search") == 0
    assert not breaker.is_open("search", 3)


def test_opens_after_n_consecutive_failures():
    breaker = ToolCircuitBreaker()
    for _ in range(2):
        breaker.record_failure("search")
    assert not breaker.is_open("search", 3)  # 2 < 3
    breaker.record_failure("search")
    assert breaker.count("search") == 3
    assert breaker.is_open("search", 3)  # 3 >= 3 → open


def test_stays_open_on_additional_failures():
    breaker = ToolCircuitBreaker()
    for _ in range(5):
        breaker.record_failure("search")
    assert breaker.is_open("search", 3)


def test_success_resets_consecutive_failure_count():
    breaker = ToolCircuitBreaker()
    breaker.record_failure("search")
    breaker.record_failure("search")
    assert breaker.count("search") == 2
    breaker.record_success("search")
    assert breaker.count("search") == 0
    assert not breaker.is_open("search", 3)
    # It takes a fresh full budget of failures to trip again.
    breaker.record_failure("search")
    breaker.record_failure("search")
    assert not breaker.is_open("search", 3)
    breaker.record_failure("search")
    assert breaker.is_open("search", 3)


def test_budget_non_positive_disables_breaker():
    for budget in (0, -1):
        breaker = ToolCircuitBreaker()
        for _ in range(10):
            breaker.record_failure("search")
        # Counts accumulate but the breaker never opens when disabled.
        assert not breaker.is_open("search", budget)


def test_counts_are_tracked_per_tool():
    breaker = ToolCircuitBreaker()
    breaker.record_failure("search")
    breaker.record_failure("search")
    breaker.record_failure("search")
    assert breaker.is_open("search", 3)
    # A different tool is unaffected by search's failures.
    assert not breaker.is_open("fetch", 3)
    assert breaker.count("fetch") == 0


def test_get_breaker_is_stable_per_conversation_key():
    first = get_breaker("conv-a")
    assert get_breaker("conv-a") is first
    assert get_breaker("conv-b") is not first
    first.record_failure("search")
    assert get_breaker("conv-a").count("search") == 1
    assert get_breaker("conv-b").count("search") == 0


def test_clear_breakers_drops_state():
    get_breaker("conv-a").record_failure("search")
    clear_breakers()
    assert get_breaker("conv-a").count("search") == 0


# -- Integration through the agent-loop execution path ----------------------


@pytest.mark.asyncio
async def test_execute_trips_breaker_after_n_failures(ctx):
    """After `budget` consecutive failures, the next call fails fast without
    executing the tool (#325)."""
    _set_tool_error_budget(ctx, 3)
    executed = {"count": 0}

    async def flaky(ctx):
        executed["count"] += 1
        return ToolResult(text="[error: simulated failure]")

    ctx.tools.extra["flaky"] = flaky

    for _ in range(3):
        content = await _run_tool(ctx, "flaky")
        assert "temporarily unavailable" not in content  # still executing
    assert executed["count"] == 3

    # The breaker is now open: this call must fail fast without running flaky.
    content = await _run_tool(ctx, "flaky")
    assert content == "[error: Tool flaky is temporarily unavailable due to repeated failures.]"
    assert executed["count"] == 3  # the tool function was NOT executed


@pytest.mark.asyncio
async def test_execute_fast_fail_is_tagged_as_error(ctx):
    """The fast-fail result carries the structured error outcome (#1331/#1569)."""
    _set_tool_error_budget(ctx, 1)

    async def flaky(ctx):
        return ToolResult(text="[error: simulated failure]")

    ctx.tools.extra["flaky"] = flaky
    await _run_tool(ctx, "flaky")  # trips the breaker (budget=1)

    events: list[dict] = []

    async def _capture(ev):
        events.append(ev)

    ctx.event_bus.subscribe(_capture)
    tool_msg, _ = await execute_single_tool(ctx, _tool_call("flaky"), asyncio.Semaphore(1))
    end = next(e for e in events if e.get("type") == "tool_end")
    assert end.get("is_error") is True
    assert tool_msg.get("is_error") is True


@pytest.mark.asyncio
async def test_execute_raising_tool_counts_as_failure(ctx):
    """A tool that raises is an execution error and moves the breaker."""
    _set_tool_error_budget(ctx, 2)

    async def explode(ctx):
        raise RuntimeError("boom")

    ctx.tools.extra["explode"] = explode
    await _run_tool(ctx, "explode")  # failure 1
    await _run_tool(ctx, "explode")  # failure 2 → breaker open
    content = await _run_tool(ctx, "explode")
    assert content == "[error: Tool explode is temporarily unavailable due to repeated failures.]"


@pytest.mark.asyncio
async def test_execute_success_resets_counter(ctx):
    """A successful call resets the consecutive failure count, so the breaker
    does not trip even though earlier failures accumulated (#325)."""
    _set_tool_error_budget(ctx, 2)
    mode = {"fail": True}
    executed = {"count": 0}

    async def toggle(ctx):
        executed["count"] += 1
        if mode["fail"]:
            return ToolResult(text="[error: simulated failure]")
        return ToolResult(text="ok")

    ctx.tools.extra["toggle"] = toggle

    # One failure, then a success resets the count to zero...
    assert await _run_tool(ctx, "toggle") != "ok"
    mode["fail"] = False
    assert await _run_tool(ctx, "toggle") == "ok"
    # ...so a single later failure (count=1 < 2) does not trip the breaker.
    mode["fail"] = True
    content = await _run_tool(ctx, "toggle")
    assert "temporarily unavailable" not in content
    assert executed["count"] == 3  # every call actually ran


@pytest.mark.asyncio
async def test_execute_other_tools_continue_normally(ctx):
    """An open breaker for one tool does not affect other tools (#325)."""
    _set_tool_error_budget(ctx, 1)

    async def flaky(ctx):
        return ToolResult(text="[error: simulated failure]")

    async def healthy(ctx):
        return ToolResult(text="all good")

    ctx.tools.extra["flaky"] = flaky
    ctx.tools.extra["healthy"] = healthy

    await _run_tool(ctx, "flaky")  # trips flaky's breaker
    assert "temporarily unavailable" in await _run_tool(ctx, "flaky")  # flaky blocked
    assert await _run_tool(ctx, "healthy") == "all good"  # healthy unaffected
    assert await _run_tool(ctx, "healthy") == "all good"


@pytest.mark.asyncio
async def test_execute_disabled_budget_never_trips(ctx):
    """tool_error_budget <= 0 disables the breaker: repeated failures keep
    executing the tool (#325)."""
    for budget in (0, -1):
        clear_breakers()
        _set_tool_error_budget(ctx, budget)
        executed = {"count": 0}

        async def flaky(ctx):
            executed["count"] += 1
            return ToolResult(text="[error: simulated failure]")

        ctx.tools.extra["flaky"] = flaky
        for _ in range(5):
            content = await _run_tool(ctx, "flaky")
            assert "temporarily unavailable" not in content
        assert executed["count"] == 5
