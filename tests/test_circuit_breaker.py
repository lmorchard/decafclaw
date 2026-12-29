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

from decafclaw.circuit_breaker import (
    ToolCircuitBreaker,
    clear_breakers,
    forget_breaker,
    get_breaker,
    reset_for_user_turn,
)
from decafclaw.conversation_manager import ConversationManager, ConversationState
from decafclaw.events import EventBus
from decafclaw.media import ToolResult, ToolStatus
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


def test_forget_breaker_clears_counts_and_cooldown():
    """A forgotten conversation starts with no count and no cooldown in force
    (#2851)."""
    breaker = get_breaker("conv-forget")
    for _ in range(3):
        breaker.record_failure("kindle_sync_all")
    assert breaker.is_open("kindle_sync_all", 3, cooldown=60, now=1000.0)
    forget_breaker("conv-forget")
    fresh = get_breaker("conv-forget")
    assert fresh.count("kindle_sync_all") == 0
    assert not fresh.is_open("kindle_sync_all", 3, cooldown=60, now=1000.0)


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
    assert content == "[error: Tool flaky halted after 3 consecutive errors; retrying is allowed in 60s.]"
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
    assert content == "[error: Tool explode halted after 2 consecutive errors; retrying is allowed in 60s.]"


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
    assert "halted after" in await _run_tool(ctx, "flaky")  # flaky blocked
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


# -- Denial classification (#2395): a security denial must not move the count --
#
# A command denied by the guard is the guard working, not the tool breaking.
# Denials are classified ``ToolStatus.DENIED`` (media.derive_tool_status), which
# is neither ERROR nor SUCCESS, so the breaker's accounting (which counts ERROR
# and resets on SUCCESS) leaves the count untouched. Before this, three denied
# calls latched the tool for the life of the process.


def _set_tool_breaker_cooldown(ctx, cooldown: int) -> None:
    """Set AgentConfig.tool_breaker_cooldown_sec on ctx via dataclasses.replace."""
    ctx.config = dataclasses.replace(
        ctx.config,
        agent=dataclasses.replace(ctx.config.agent, tool_breaker_cooldown_sec=cooldown),
    )


@pytest.mark.asyncio
async def test_denied_call_does_not_move_breaker_count(ctx):
    """A denial leaves the consecutive-failure count alone (#2395)."""
    _set_tool_error_budget(ctx, 3)

    async def denied(ctx):
        return ToolResult(text="[error: command denied: chained commands are refused]")

    ctx.tools.extra["denied"] = denied
    breaker = get_breaker(ctx.key())
    for _ in range(10):
        content = await _run_tool(ctx, "denied")
        assert "temporarily unavailable" not in content  # never latches
    assert breaker.count("denied") == 0


@pytest.mark.asyncio
async def test_three_denials_do_not_open_the_breaker(ctx):
    """The reported bug: three consecutive denials used to latch the tool for
    the life of the process (#2395)."""
    _set_tool_error_budget(ctx, 3)
    executed = {"count": 0}

    async def denied(ctx):
        executed["count"] += 1
        return ToolResult(text="[error: command denied: path outside the workspace]")

    ctx.tools.extra["denied"] = denied
    for _ in range(3):
        await _run_tool(ctx, "denied")
    assert not get_breaker(ctx.key()).is_open("denied", 3)
    # ...and the tool still executes afterwards, rather than fast-failing.
    content = await _run_tool(ctx, "denied")
    assert "temporarily unavailable" not in content
    assert executed["count"] == 4


@pytest.mark.asyncio
async def test_denial_does_not_reset_the_count(ctx):
    """A denial is neither a failure nor a success: it must not reset a partial
    run of genuine failures either, which would mask them (#2395)."""
    _set_tool_error_budget(ctx, 3)
    mode = {"kind": "fail"}

    async def mixed(ctx):
        if mode["kind"] == "fail":
            return ToolResult(text="[error: simulated failure]")
        if mode["kind"] == "deny":
            return ToolResult(text="[error: approval was denied by user]")
        return ToolResult(text="ok")

    ctx.tools.extra["mixed"] = mixed
    await _run_tool(ctx, "mixed")  # failure 1
    assert get_breaker(ctx.key()).count("mixed") == 1
    mode["kind"] = "deny"
    await _run_tool(ctx, "mixed")  # denial: neither failure nor success
    assert get_breaker(ctx.key()).count("mixed") == 1  # unchanged
    mode["kind"] = "fail"
    await _run_tool(ctx, "mixed")  # failure 2
    assert get_breaker(ctx.key()).count("mixed") == 2


@pytest.mark.asyncio
async def test_genuine_failures_still_open_after_a_denial(ctx):
    """Denials must not mask real failures: after a denial leaves the count
    alone, a fresh run of genuine errors still trips the breaker normally."""
    _set_tool_error_budget(ctx, 2)
    mode = {"kind": "deny"}

    async def alternating(ctx):
        if mode["kind"] == "deny":
            return ToolResult(text="[error: command denied: refused by request]")
        return ToolResult(text="[error: simulated failure]")

    ctx.tools.extra["alternating"] = alternating
    await _run_tool(ctx, "alternating")  # denial moves nothing
    assert get_breaker(ctx.key()).count("alternating") == 0
    mode["kind"] = "fail"
    await _run_tool(ctx, "alternating")  # failure 1
    await _run_tool(ctx, "alternating")  # failure 2 → open
    assert get_breaker(ctx.key()).is_open("alternating", 2)


# -- Pre-flight refusals (#2472): a guard refusal is neither failure nor denial --
#
# The shell pre-flight guards (semicolon chaining, cd, transport, bash-only
# constructs) refuse deterministically before anything runs. They classify as
# ``ToolStatus.REFUSED``, which moves neither breaker counter: the guard fired,
# the tool did not break. Before this, three refusals in one conversation
# opened the breaker and every later call fast-failed as "repeated failures".


def test_remaining_cooldown_is_none_when_latched():
    breaker = ToolCircuitBreaker()
    breaker.record_failure("flaky")
    # cooldown <= 0 keeps the latch until a success: no retry time to name.
    assert breaker.remaining_cooldown("flaky", cooldown=0) is None


def test_remaining_cooldown_counts_down_from_the_open_instant():
    breaker = ToolCircuitBreaker()
    breaker.record_failure("flaky")
    assert breaker.is_open("flaky", 1, cooldown=60, now=1000.0)  # stamps t=1000
    assert breaker.remaining_cooldown("flaky", cooldown=60, now=1010.0) == 50.0
    assert breaker.remaining_cooldown("flaky", cooldown=60, now=2000.0) == 0.0


@pytest.mark.asyncio
async def test_refused_call_does_not_move_breaker_count(ctx):
    """A pre-flight refusal classifies ``ToolStatus.REFUSED`` and moves
    neither counter (#2472)."""
    _set_tool_error_budget(ctx, 3)

    async def refused(ctx):
        return ToolResult(text="[error: Shell commands must not use ';' chaining]", status=ToolStatus.REFUSED)

    ctx.tools.extra["refused"] = refused
    breaker = get_breaker(ctx.key())
    for _ in range(10):
        content = await _run_tool(ctx, "refused")
        assert "halted after" not in content  # never latches
    assert breaker.count("refused") == 0


@pytest.mark.asyncio
async def test_three_refusals_do_not_open_the_breaker(ctx):
    """The reported bug (#2472): three guard refusals used to open the
    breaker, fast-failing every later call with 'repeated failures' though
    nothing ever executed."""
    _set_tool_error_budget(ctx, 3)
    executed = {"count": 0}

    async def refused(ctx):
        executed["count"] += 1
        return ToolResult(text="[error: guard refusal]", status=ToolStatus.REFUSED)

    ctx.tools.extra["refused"] = refused
    for _ in range(3):
        await _run_tool(ctx, "refused")
    assert not get_breaker(ctx.key()).is_open("refused", 3)
    # ...and the tool is still reachable afterwards, rather than fast-failing.
    content = await _run_tool(ctx, "refused")
    assert "halted after" not in content
    assert executed["count"] == 4


@pytest.mark.asyncio
async def test_shell_guard_refusal_does_not_open_the_breaker(ctx):
    """End-to-end (#2472): three ';' chains through the real shell tool are
    refused before approval and the breaker stays closed."""
    from decafclaw.tools.shell_tools import tool_shell

    _set_tool_error_budget(ctx, 3)

    async def guarded(ctx):
        return await tool_shell(ctx, "rm -rf build; echo done")

    ctx.tools.extra["guarded"] = guarded
    for _ in range(3):
        content = await _run_tool(ctx, "guarded")
        assert "';' chaining" in content
    breaker = get_breaker(ctx.key())
    assert breaker.count("guarded") == 0
    assert not breaker.is_open("guarded", 3)
    # Still reachable afterwards rather than fast-failing.
    content = await _run_tool(ctx, "guarded")
    assert "';' chaining" in content
    assert "halted after" not in content


# -- Half-open recovery (#2395): the latch must break without a restart --------
#
# Independently of classification, ANY `budget` genuine failures latched a tool
# for the life of the process: a fast-fail is not an execution, so it never
# moves the count and only a success resets it — and nothing can succeed while
# the breaker is open. After a cooldown the breaker lets one call through as a
# probe; a success closes it, another failure re-opens and restarts the clock.


def test_half_open_lets_one_probe_through_after_cooldown():
    breaker = ToolCircuitBreaker()
    for _ in range(3):
        breaker.record_failure("search")
    # First check after opening: the cooldown starts here.
    assert breaker.is_open("search", 3, cooldown=60, now=1000.0)
    # Still inside the cooldown → keeps failing fast.
    assert breaker.is_open("search", 3, cooldown=60, now=1030.0)
    # Cooldown elapsed → closed, so exactly one probe executes.
    assert not breaker.is_open("search", 3, cooldown=60, now=1061.0)


def test_failed_probe_reopens_and_restarts_the_cooldown():
    breaker = ToolCircuitBreaker()
    for _ in range(3):
        breaker.record_failure("search")
    assert breaker.is_open("search", 3, cooldown=60, now=1000.0)  # opens, clock starts
    assert not breaker.is_open("search", 3, cooldown=60, now=1061.0)  # probe runs
    breaker.record_failure("search")  # ...and fails
    # Count is still >= budget: open again, and a fresh cooldown has started.
    assert breaker.is_open("search", 3, cooldown=60, now=1062.0)
    assert breaker.is_open("search", 3, cooldown=60, now=1120.0)
    assert not breaker.is_open("search", 3, cooldown=60, now=1123.0)


def test_successful_probe_closes_the_breaker():
    breaker = ToolCircuitBreaker()
    for _ in range(3):
        breaker.record_failure("search")
    assert breaker.is_open("search", 3, cooldown=60, now=1000.0)
    assert not breaker.is_open("search", 3, cooldown=60, now=1061.0)  # probe
    breaker.record_success("search")
    assert not breaker.is_open("search", 3, cooldown=60, now=2000.0)


def test_cooldown_zero_latches_forever():
    """cooldown <= 0 keeps the old permanent-latch behaviour (opt-out)."""
    breaker = ToolCircuitBreaker()
    for _ in range(3):
        breaker.record_failure("search")
    assert breaker.is_open("search", 3, cooldown=0, now=1e12)
    assert breaker.is_open("search", 3, cooldown=-1, now=1e12)


def test_budget_zero_disables_even_with_cooldown():
    breaker = ToolCircuitBreaker()
    for _ in range(5):
        breaker.record_failure("search")
    assert not breaker.is_open("search", 0, cooldown=60, now=1e12)


@pytest.mark.asyncio
async def test_breaker_recovers_after_cooldown_without_restart(ctx, monkeypatch):
    """The latch fix (#2395): once the breaker has been open for the cooldown,
    a call is allowed through again — no daemon restart required."""
    import decafclaw.circuit_breaker as cb

    clock = {"now": 5000.0}
    monkeypatch.setattr(cb.time, "monotonic", lambda: clock["now"])
    _set_tool_error_budget(ctx, 2)
    _set_tool_breaker_cooldown(ctx, 60)
    mode = {"fail": True}

    async def flaky(ctx):
        if mode["fail"]:
            return ToolResult(text="[error: simulated failure]")
        return ToolResult(text="ok")

    ctx.tools.extra["flaky"] = flaky
    # Trip the breaker with two genuine failures.
    await _run_tool(ctx, "flaky")
    await _run_tool(ctx, "flaky")
    # The next call fails fast (and starts the cooldown at t=5000).
    assert "halted after" in await _run_tool(ctx, "flaky")

    # Advance past the cooldown: the next call runs as a probe and succeeds.
    clock["now"] = 5061.0
    mode["fail"] = False
    assert await _run_tool(ctx, "flaky") == "ok"
    assert not get_breaker(ctx.key()).is_open("flaky", 2)
