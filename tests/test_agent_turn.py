"""Tests for agent turn helpers and the core run_agent_turn loop."""

import asyncio
import json
import logging
from unittest.mock import AsyncMock, patch

import pytest

from decafclaw.agent import (
    TurnRunner,
    _archive,
    _call_llm_with_events,
    _check_cancelled,
    _Final,
    _handle_widget_input_pause,
    run_agent_turn,
)
from decafclaw.config_types import ReflectionConfig
from decafclaw.context import Context, TaskMode
from decafclaw.media import EndTurnConfirm, ToolResult, WidgetInputPause
from decafclaw.reflection import ReflectionResult
from decafclaw.tool_definitions import build_tool_list, refresh_dynamic_tools
from decafclaw.tool_execution import execute_tool_calls

pytestmark = pytest.mark.usefixtures("no_tail_notes")


# -- Helper tests --------------------------------------------------------------


def test_conv_id_from_conv_id(ctx):
    ctx.conv_id = "my-conv"
    assert ctx.key() == "my-conv"


def test_conv_id_falls_back_to_channel_id(ctx):
    ctx.conv_id = None
    ctx.channel_id = "my-channel"
    assert ctx.key() == "my-channel"


def test_conv_id_falls_back_to_unknown(config):
    """Context with neither conv_id nor channel_id returns 'unknown'."""
    from decafclaw.events import EventBus

    bare_ctx = Context(config=config, event_bus=EventBus())
    assert bare_ctx.key() == "unknown"


def test_archive_skipped_when_flag_set(ctx, config):
    """_archive should not write when ctx.skip_archive is True."""
    from decafclaw.archive import read_archive

    ctx.conv_id = "test-skip-archive"
    msg = {"role": "user", "content": "should not persist"}

    # Normal archive writes
    _archive(ctx, msg)
    assert len(read_archive(config, "test-skip-archive")) == 1

    # With skip_archive, nothing new is written
    ctx.skip_archive = True
    _archive(ctx, {"role": "assistant", "content": "also skipped"})
    assert len(read_archive(config, "test-skip-archive")) == 1


def test_check_cancelled_returns_none_when_not_cancelled(ctx):
    history = []
    assert _check_cancelled(ctx, history) is None
    assert len(history) == 0


def test_check_cancelled_returns_none_when_no_event(ctx):
    # No cancelled attribute at all
    history = []
    assert _check_cancelled(ctx, history) is None


@pytest.mark.asyncio
async def test_check_cancelled_returns_result_when_cancelled(ctx, config):
    """_check_cancelled appends an in-memory marker to history but no
    longer writes to the archive — the canonical cancel write happens
    in the manager's CancelledError handler (issue #491)."""
    ctx.cancelled = asyncio.Event()
    ctx.cancelled.set()
    history = []
    result = _check_cancelled(ctx, history)
    assert result is not None
    assert "cancelled" in result.text
    assert len(history) == 1
    assert history[0]["role"] == "assistant"
    # No archive write for the in-memory cancel marker.
    from decafclaw.archive import read_archive

    archived = read_archive(config, ctx.conv_id or ctx.channel_id)
    assert archived == []


def test_check_cancelled_not_set(ctx):
    ctx.cancelled = asyncio.Event()
    # Not set
    history = []
    assert _check_cancelled(ctx, history) is None


def test_build_tool_list_base_tools(ctx):
    tools, deferred_text, guidance_text = build_tool_list(ctx)
    # Should have some active tools and may defer some over the token budget
    assert len(tools) > 0
    names = [t["function"]["name"] for t in tools]
    # Core tools that are always-loaded should be present
    assert "current_time" in names


def test_build_tool_list_strips_summary_from_active_but_keeps_catalogue(ctx):
    """`summary` is catalogue-only: active schemas omit it, the deferred
    catalogue renders it (#1703)."""
    ctx.config.agent.tool_context_budget_pct = 0.001  # force deferral
    tools, deferred_text, _ = build_tool_list(ctx)
    assert tools
    assert all("summary" not in td for td in tools)
    assert deferred_text is not None
    assert "- workspace_list — List files and directories in the workspace." in deferred_text


def test_build_tool_list_with_extra_tools(ctx):
    extra_def = {
        "type": "function",
        "function": {"name": "custom_tool", "parameters": {}},
    }
    ctx.tools.extra_definitions = [extra_def]
    tools, _, _ = build_tool_list(ctx)
    names = [t["function"]["name"] for t in tools]
    assert "custom_tool" in names


def test_tool_search_present_under_restricted_allowlist(ctx):
    """`tool_search` must reach a turn whose tool list is narrowed (#2051).

    Reconstructs `schedule-meta-ingest-20261127-161531`: a tight allowlist
    defers nothing, and the exit from that state is `tool_search`. The tool was
    absent because the append lived inside the deferred branch.
    """
    ctx.tools.allowed = {"vault_read", "workspace_read", "tool_search"}
    ctx.config.agent.tool_context_budget_pct = 0.001  # ensure deferral is not the cause

    tools, _, _ = build_tool_list(ctx)
    names = {t["function"]["name"] for t in tools}

    assert "tool_search" in names
    assert names <= {"vault_read", "workspace_read", "tool_search"}


def test_tool_search_absent_from_unrestricted_undeferred_turn(ctx):
    """An unrestricted turn with nothing deferred pays no tokens for the hatch.

    The converse of #2051: widening the condition must not widen it to every
    interactive turn.
    """
    assert ctx.tools.allowed is None
    ctx.config.compaction.max_tokens = 300000
    ctx.config.agent.tool_context_budget_pct = 0.99
    # Ceiling off (#2381): this test needs a budget large enough to defer
    # nothing, and the default ceiling would cap it at 20k tokens.
    ctx.config.agent.tool_context_budget_max_tokens = 0

    tools, deferred_text, _ = build_tool_list(ctx)

    names = {t["function"]["name"] for t in tools}
    assert deferred_text is None
    assert "tool_search" not in names


def test_tool_search_blocked_when_disallowed(ctx):
    """Blocklist semantics win: a context that blocks tool_search does not get it."""
    ctx.tools.allowed = {"vault_read", "workspace_read"}
    ctx.tools.disallowed = {"tool_search"}

    tools, _, _ = build_tool_list(ctx)

    assert "tool_search" not in {t["function"]["name"] for t in tools}


def test_tool_search_not_advertised_when_allowlist_omits_it(ctx):
    """A restricted context that did not grant tool_search is not offered it.

    `execute_tool` refuses any name missing from `ctx.tools.allowed`. Appending
    the schema on "an allowlist exists" alone would advertise a tool that errors
    the moment the model calls it — the case for eval runners and delegated
    children, which narrow tools without granting search.
    """
    ctx.tools.allowed = {"vault_read", "workspace_read"}

    tools, _, _ = build_tool_list(ctx)

    assert "tool_search" not in {t["function"]["name"] for t in tools}


def test_tool_search_covers_deferral_when_allowlist_permits_it(ctx):
    """Under an allowlist, deferred tools stay reachable through the hatch.

    The allowlist filter narrows `deferred` as well as `active`, so a two-name
    allowlist is not enough to produce a deferral. Grant enough tools that some
    are deferred, then check the hatch is present to reach them.
    """
    ctx.tools.allowed = {
        "tool_search",
        "current_time",
        "workspace_read",
        "workspace_write",
        "workspace_search",
        "workspace_glob",
        "workspace_list",
        "notes_append",
        "notes_read",
        "web_fetch",
        "delegate_task",
        "checklist_create",
    }
    ctx.config.agent.tool_context_budget_pct = 0.001  # force real deferral

    tools, deferred_text, _ = build_tool_list(ctx)

    assert ctx.tools.deferred_pool, "expected some tools deferred under a tiny budget"
    assert "tool_search" in {t["function"]["name"] for t in tools}
    assert deferred_text is not None


# -- execute_tool_calls tests --------------------------------------------------


@pytest.mark.asyncio
async def test_execute_tool_calls_runs_tools(ctx):
    tool_calls = [
        {
            "id": "tc1",
            "function": {
                "name": "memory_recent",
                "arguments": json.dumps({"n": 3}),
            },
        }
    ]
    history = []
    messages = []
    cancelled, end_turn = await execute_tool_calls(ctx, tool_calls, history, messages)
    assert cancelled is None  # not cancelled
    assert end_turn is False
    assert len(history) == 1
    assert history[0]["role"] == "tool"
    assert history[0]["tool_call_id"] == "tc1"


@pytest.mark.asyncio
async def test_execute_tool_calls_handles_malformed_json(ctx):
    tool_calls = [
        {
            "id": "tc1",
            "function": {
                "name": "memory_recent",
                "arguments": "not valid json{{{",
            },
        }
    ]
    history = []
    messages = []

    # Should not raise — handles JSONDecodeError gracefully
    cancelled, _ = await execute_tool_calls(ctx, tool_calls, history, messages)
    assert cancelled is None
    assert len(history) == 1


@pytest.mark.asyncio
async def test_execute_tool_calls_cancellation(ctx):
    ctx.cancelled = asyncio.Event()
    ctx.cancelled.set()  # Already cancelled

    tool_calls = [
        {
            "id": "tc1",
            "function": {"name": "memory_recent", "arguments": "{}"},
        }
    ]
    history = []
    messages = []
    cancelled, _ = await execute_tool_calls(ctx, tool_calls, history, messages)
    assert cancelled is not None
    assert "cancelled" in cancelled.text


# -- Concurrent tool execution tests -------------------------------------------


@pytest.mark.asyncio
async def test_execute_tool_calls_concurrent(ctx):
    """Multiple tool calls run concurrently — verified via barrier synchronization."""
    barrier_reached = asyncio.Event()
    all_started = []

    async def _concurrent_tool(ctx_arg, name, args):
        all_started.append(ctx_arg.tools.current_call_id)
        if len(all_started) >= 3:
            barrier_reached.set()
        # Wait for all to start — proves they're running concurrently
        await asyncio.wait_for(barrier_reached.wait(), timeout=2.0)
        return ToolResult(text="done")

    tool_calls = [
        {
            # `web_fetch` resolves to a read-only (shared) policy, so the batch
            # is allowed to overlap — the fake tool stands in for a read-only call.
            "id": f"tc{i}",
            "function": {"name": "web_fetch", "arguments": "{}"},
        }
        for i in range(3)
    ]
    history = []
    messages = []

    with patch("decafclaw.tool_execution.execute_tool", side_effect=_concurrent_tool):
        cancelled, _ = await execute_tool_calls(ctx, tool_calls, history, messages)

    assert cancelled is None
    assert len(history) == 3
    # All 3 started before any completed — proves concurrency
    assert len(all_started) == 3


@pytest.mark.asyncio
async def test_execute_tool_calls_semaphore_limits(ctx):
    """With max_concurrent_tools=1, execution is effectively sequential."""
    ctx.config.agent.max_concurrent_tools = 1
    concurrency_high_water = 0
    current_concurrency = 0

    async def _tracked_tool(ctx_arg, name, args):
        nonlocal current_concurrency, concurrency_high_water
        current_concurrency += 1
        concurrency_high_water = max(concurrency_high_water, current_concurrency)
        await asyncio.sleep(0.01)
        current_concurrency -= 1
        return ToolResult(text="done")

    # `web_fetch` resolves to a shared policy, so the batch is allowed to
    # overlap — only the semaphore (max_concurrent_tools=1) keeps it sequential.
    tool_calls = [{"id": f"tc{i}", "function": {"name": "web_fetch", "arguments": "{}"}} for i in range(3)]
    history = []
    messages = []

    with patch("decafclaw.tool_execution.execute_tool", side_effect=_tracked_tool):
        await execute_tool_calls(ctx, tool_calls, history, messages)

    # With semaphore=1, max concurrency should be exactly 1
    assert concurrency_high_water == 1


@pytest.mark.asyncio
async def test_execute_tool_calls_one_fails_others_succeed(ctx):
    """One tool failing doesn't prevent others from completing."""

    async def _maybe_fail(ctx_arg, name, args):
        # Fail based on tool_call_id, not execution order
        if ctx_arg.tools.current_call_id == "tc1":
            raise RuntimeError("boom")
        return ToolResult(text=f"ok-{ctx_arg.tools.current_call_id}")

    tool_calls = [{"id": f"tc{i}", "function": {"name": "tool", "arguments": "{}"}} for i in range(3)]
    history = []
    messages = []

    with patch("decafclaw.tool_execution.execute_tool", side_effect=_maybe_fail):
        cancelled, _ = await execute_tool_calls(ctx, tool_calls, history, messages)

    assert cancelled is None
    assert len(history) == 3
    # Results in call order: tc0 succeeded, tc1 failed, tc2 succeeded
    assert "ok-tc0" in history[0]["content"]
    assert "error" in history[1]["content"]
    assert "ok-tc2" in history[2]["content"]


@pytest.mark.asyncio
async def test_execute_tool_calls_preserves_order(ctx):
    """Results are returned in call order, not completion order."""

    async def _variable_speed(ctx_arg, name, args):
        return ToolResult(text=f"result-{ctx_arg.tools.current_call_id}")

    tool_calls = [{"id": f"tc{i}", "function": {"name": "tool", "arguments": "{}"}} for i in range(3)]
    history = []
    messages = []

    with patch("decafclaw.tool_execution.execute_tool", side_effect=_variable_speed):
        await execute_tool_calls(ctx, tool_calls, history, messages)

    assert history[0]["tool_call_id"] == "tc0"
    assert history[1]["tool_call_id"] == "tc1"
    assert history[2]["tool_call_id"] == "tc2"


@pytest.mark.asyncio
async def test_execute_tool_calls_shared_calls_overlap(ctx):
    """Two independent shared calls overlap within the configured limit (#1124)."""
    barrier_reached = asyncio.Event()
    all_started = []

    async def _shared_fetch(ctx_arg, name, args):
        all_started.append(ctx_arg.tools.current_call_id)
        if len(all_started) >= 2:
            barrier_reached.set()
        # Wait for both to start — proves they ran concurrently
        await asyncio.wait_for(barrier_reached.wait(), timeout=2.0)
        return ToolResult(text="fetched")

    tool_calls = [
        {"id": "tc0", "function": {"name": "web_fetch", "arguments": "{}"}},
        {"id": "tc1", "function": {"name": "web_fetch", "arguments": "{}"}},
    ]
    history = []
    messages = []
    ctx.config.agent.max_concurrent_tools = 2

    with patch("decafclaw.tool_execution.execute_tool", side_effect=_shared_fetch):
        cancelled, _ = await execute_tool_calls(ctx, tool_calls, history, messages)

    assert cancelled is None
    assert len(all_started) == 2


# -- #1240: workspace mutation tools resolve to shared batch policy -------------


@pytest.mark.parametrize(
    "tool_name",
    [
        "workspace_write",
        "workspace_append",
        "workspace_edit",
        "workspace_insert",
        "workspace_replace_lines",
        "workspace_move",
        "workspace_mkdir",
        "workspace_copy",
        "workspace_delete",
        "file_share",
    ],
)
def test_workspace_mutation_tools_resolve_to_shared(ctx, tool_name):
    """#1240: workspace file-mutation tools resolve to the shared batch policy.

    The per-file mutation locks in workspace_tools / file_locks already serialize
    same-file contention, so the writes-derived exclusive default is redundant for
    cross-file batches — the explicit ``execution: shared`` declaration overrides it.
    """
    from decafclaw.tool_execution import _resolve_execution_policy

    assert _resolve_execution_policy(ctx, tool_name) == "shared"


def test_workspace_mutation_tool_defs_declare_shared_execution(ctx):
    """#1240: the workspace mutation tool definitions carry execution=shared."""
    from decafclaw.tools import TOOL_DEFINITIONS

    names = (
        "workspace_write",
        "workspace_append",
        "workspace_edit",
        "workspace_insert",
        "workspace_replace_lines",
        "workspace_move",
        "workspace_mkdir",
        "workspace_copy",
        "workspace_delete",
        "file_share",
    )
    for tool_name in names:
        td = next(t for t in TOOL_DEFINITIONS if t.get("function", {}).get("name") == tool_name)
        assert td.get("execution") == "shared"


@pytest.mark.asyncio
async def test_execute_tool_calls_exclusive_waits_for_preceding_and_blocks_later(ctx):
    """Exclusive call waits for preceding calls; later calls wait for the exclusive call (#1124)."""
    order: list[str] = []
    slow_started = asyncio.Event()
    slow_release = asyncio.Event()

    async def _batch_tool(ctx_arg, name, args):
        call_id = ctx_arg.tools.current_call_id
        if call_id == "tc0":
            order.append("web_fetch")
            slow_started.set()
            await slow_release.wait()
            return ToolResult(text="fetch-done")
        if call_id == "tc1":
            # `shell` resolves to a mutating (exclusive) policy — it must wait
            # for the preceding shared call to complete before running.
            order.append("shell")
            return ToolResult(text="shell-done")
        order.append("web_fetch-2")
        # Trailing shared call must wait for the exclusive call to complete.
        return ToolResult(text="fetch-done-2")

    tool_calls = [
        {"id": "tc0", "function": {"name": "web_fetch", "arguments": "{}"}},
        {"id": "tc1", "function": {"name": "shell", "arguments": "{}"}},
        {"id": "tc2", "function": {"name": "web_fetch", "arguments": "{}"}},
    ]
    history = []
    messages = []
    with patch("decafclaw.tool_execution.execute_tool", side_effect=_batch_tool):
        task = asyncio.create_task(execute_tool_calls(ctx, tool_calls, history, messages))
        await slow_started.wait()
        slow_release.set()
        cancelled, _ = await asyncio.wait_for(task, timeout=15)
    assert cancelled is None
    assert order == ["web_fetch", "shell", "web_fetch-2"]


@pytest.mark.asyncio
async def test_execute_tool_calls_exception_releases_scheduling_barrier(ctx):
    """An exclusive call that fails must release later calls without hanging (#1124)."""

    async def _maybe_fail(ctx_arg, name, args):
        call_id = ctx_arg.tools.current_call_id
        if call_id == "tc0":
            raise RuntimeError("boom")
        return ToolResult(text=f"ok-{call_id}")

    tool_calls = [
        {"id": "tc0", "function": {"name": "shell", "arguments": "{}"}},
        {"id": "tc1", "function": {"name": "web_fetch", "arguments": "{}"}},
    ]
    history = []
    messages = []
    with patch("decafclaw.tool_execution.execute_tool", side_effect=_maybe_fail):
        cancelled, _ = await execute_tool_calls(ctx, tool_calls, history, messages)

    assert cancelled is None
    assert len(history) == 2
    # The failing exclusive call produced an error result and the later call
    # still ran — the scheduling barrier was released instead of hanging.
    assert "error" in history[0]["content"]
    assert "ok-tc1" in history[1]["content"]


@pytest.mark.asyncio
async def test_execute_tool_calls_cancellation_releases_scheduling_barrier(ctx):
    """Mid-batch cancellation releases scheduling barriers without hanging (#1124)."""
    slow_started = asyncio.Event()

    async def _slow_tool(ctx_arg, name, args):
        call_id = ctx_arg.tools.current_call_id
        if call_id == "tc0":
            # Simulate a long-running exclusive call: block on an event that is
            # never set, so only cancellation can release it.
            slow_started.set()
            await asyncio.Event().wait()
        return ToolResult(text=f"ok-{call_id}")

    tool_calls = [
        {"id": "tc0", "function": {"name": "shell", "arguments": "{}"}},
        {"id": "tc1", "function": {"name": "web_fetch", "arguments": "{}"}},
    ]
    history = []
    messages = []
    ctx.cancelled = asyncio.Event()

    with patch("decafclaw.tool_execution.execute_tool", side_effect=_slow_tool):
        task = asyncio.create_task(execute_tool_calls(ctx, tool_calls, history, messages))
        await slow_started.wait()
        # Cancel mid-batch: tc1 is still waiting on the exclusive barrier.
        ctx.cancelled.set()
        cancelled, _ = await asyncio.wait_for(task, timeout=15)

    assert cancelled is not None
    assert "cancelled" in cancelled.text


@pytest.mark.asyncio
async def test_execute_tool_calls_policy_resolution_failure_falls_back_to_serial(ctx):
    """Unresolvable tool names fall back to serial batch execution (#1124)."""

    async def _track(ctx_arg, name, args):
        return ToolResult(text=f"ok-{ctx_arg.tools.current_call_id}")

    tool_calls = [{"id": f"tc{i}", "function": {"name": "no_such_tool_xyz", "arguments": "{}"}} for i in range(3)]
    history = []
    messages = []
    with patch("decafclaw.tool_execution.execute_tool", side_effect=_track):
        cancelled, _ = await execute_tool_calls(ctx, tool_calls, history, messages)

    assert cancelled is None
    assert len(history) == 3
    # Policy resolution failed for every call → serial fallback → order kept.
    assert [m["tool_call_id"] for m in history] == ["tc0", "tc1", "tc2"]


# -- Steering interrupt tests (issue #1125) -------------------------------------


@pytest.mark.asyncio
async def test_execute_tool_calls_steer_interrupts_running_wait(ctx):
    """Steering must interrupt an in-flight `wait` with a synthetic tool result.

    Before the fix, the batch only watched `ctx.cancelled`; a steering event
    left the blocking wait running to completion and the agent loop never
    noticed before the tool result came back.
    """
    ctx.steer_event = asyncio.Event()

    wait_started = asyncio.Event()
    wait_release = asyncio.Event()

    async def _wait_tool(ctx_arg, name, args):
        wait_started.set()
        await wait_release.wait()
        return ToolResult(text="Waited 30 seconds.")

    tool_calls = [
        {
            "id": "tc1",
            "function": {
                "name": "wait",
                "arguments": json.dumps({"seconds": 30}),
            },
        }
    ]
    history = []
    messages = []

    with patch("decafclaw.tool_execution.execute_tool", side_effect=_wait_tool):
        task = asyncio.create_task(execute_tool_calls(ctx, tool_calls, history, messages))
        await asyncio.wait_for(wait_started.wait(), 5.0)
        ctx.steer_event.set()
        cancelled, end_turn = await asyncio.wait_for(task, timeout=10)

    assert cancelled is None
    assert end_turn is False
    assert len(history) == 1
    assert history[0]["tool_call_id"] == "tc1"
    assert history[0]["content"] == "[interrupted by steering message]"


@pytest.mark.asyncio
async def test_execute_tool_calls_steer_skips_pending_wait_after_exclusive_blocker(ctx):
    """Steering skips a pending interruptible call queued behind a blocking exclusive call.

    The blocking `shell` call runs to completion; the `wait` queued behind it
    is skipped when steering arrives, and every call still gets a result.
    """
    ctx.steer_event = asyncio.Event()
    blocker_started = asyncio.Event()
    blocker_release = asyncio.Event()

    async def _shell_tool(ctx_arg, name, args):
        blocker_started.set()
        await blocker_release.wait()
        return ToolResult(text="shell-done")

    tool_calls = [
        {"id": "tc0", "function": {"name": "shell", "arguments": "{}"}},
        {"id": "tc1", "function": {"name": "wait", "arguments": json.dumps({"seconds": 30})}},
    ]
    history = []
    messages = []

    # Force the `wait` call into the exclusive policy so it queues behind the
    # blocking `shell` call instead of running concurrently.
    ctx.tools.extra_definitions = [
        {"type": "function", "function": {"name": "wait", "execution": "exclusive"}},
    ]

    with patch("decafclaw.tool_execution.execute_tool", side_effect=_shell_tool):
        task = asyncio.create_task(execute_tool_calls(ctx, tool_calls, history, messages))
        await asyncio.wait_for(blocker_started.wait(), 5.0)
        ctx.steer_event.set()
        blocker_release.set()
        cancelled, end_turn = await asyncio.wait_for(task, timeout=15)

    assert cancelled is None
    assert end_turn is False
    assert [m["tool_call_id"] for m in history] == ["tc0", "tc1"]
    # The non-interruptible call ran to completion...
    assert history[0]["content"] == "shell-done"
    # ...and the pending interruptible call was skipped, not executed.
    assert history[1]["content"] == "[skipped: interrupted by steering message]"


@pytest.mark.asyncio
async def test_run_agent_turn_steering_delivers_no_duplicate_recap(ctx):
    """A watched turn interrupted by steering must not re-deliver every preamble.

    Each iteration's preamble was already published as `text_before_tools`
    and archived by `_handle_tool_calls`, so returning the accumulated join
    from the steering interrupt produced a final assistant bubble that
    recapitulated the whole turn (#1798).
    """
    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "You are a test bot."
    ctx.steer_event = asyncio.Event()

    preambles = ["Let me look at the journal.", "That grep was too broad; narrowing."]
    responses = [
        _mock_llm_response(
            content=preambles[i],
            tool_calls=[
                {
                    "id": f"tc{i}",
                    "function": {"name": "memory_recent", "arguments": json.dumps({"n": 1})},
                }
            ],
        )
        for i in range(2)
    ]
    batches = 0

    async def steer_on_second_batch(ctx_arg, tool_calls, history, messages):
        nonlocal batches
        batches += 1
        history.append({"role": "tool", "tool_call_id": tool_calls[0]["id"], "content": "ok"})
        if batches == 2:
            ctx_arg.steer_event.set()
        return None, False

    history = []
    with (
        patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm,
        patch("decafclaw.agent.execute_tool_calls", side_effect=steer_on_second_batch),
    ):
        mock_llm.side_effect = responses
        result = await run_agent_turn(ctx, "investigate", history)

    assert result.text == ""
    # Both preambles remain in history — only delivery is suppressed.
    contents = [m.get("content") for m in history if m.get("role") == "assistant"]
    assert contents == preambles


@pytest.mark.asyncio
async def test_run_agent_turn_steering_delivers_recap_to_unwatched_child(ctx):
    """A child agent has no live subscriber, so its steering recap is its only channel."""
    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "You are a test bot."
    ctx.is_child = True
    ctx.steer_event = asyncio.Event()

    responses = [
        _mock_llm_response(
            content=text,
            tool_calls=[
                {
                    "id": f"tc{i}",
                    "function": {"name": "memory_recent", "arguments": json.dumps({"n": 1})},
                }
            ],
        )
        for i, text in enumerate(["first", "second"])
    ]
    batches = 0

    async def steer_on_second_batch(ctx_arg, tool_calls, history, messages):
        nonlocal batches
        batches += 1
        history.append({"role": "tool", "tool_call_id": tool_calls[0]["id"], "content": "ok"})
        if batches == 2:
            ctx_arg.steer_event.set()
        return None, False

    with (
        patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm,
        patch("decafclaw.agent.execute_tool_calls", side_effect=steer_on_second_batch),
    ):
        mock_llm.side_effect = responses
        result = await run_agent_turn(ctx, "investigate", [])

    assert result.text == "first\n\nsecond"


# -- end_turn tests ------------------------------------------------------------


@pytest.mark.asyncio
async def test_execute_tool_calls_end_turn_signal(ctx):
    """A tool returning end_turn=True propagates through the batch."""

    async def _end_turn_tool(ctx_arg, name, args):
        return ToolResult(text="spec written", end_turn=True)

    tool_calls = [{"id": "tc0", "function": {"name": "tool", "arguments": "{}"}}]
    history = []
    messages = []

    with patch("decafclaw.tool_execution.execute_tool", side_effect=_end_turn_tool):
        cancelled, end_turn = await execute_tool_calls(ctx, tool_calls, history, messages)

    assert cancelled is None
    assert end_turn is True
    assert len(history) == 1


@pytest.mark.asyncio
async def test_execute_tool_calls_end_turn_in_parallel_batch(ctx):
    """If one tool in a parallel batch signals end_turn, all still execute."""

    async def _mixed_tools(ctx_arg, name, args):
        call_id = ctx_arg.tools.current_call_id
        if call_id == "tc1":
            return ToolResult(text="end here", end_turn=True)
        return ToolResult(text=f"normal-{call_id}")

    tool_calls = [{"id": f"tc{i}", "function": {"name": "tool", "arguments": "{}"}} for i in range(3)]
    history = []
    messages = []

    with patch("decafclaw.tool_execution.execute_tool", side_effect=_mixed_tools):
        cancelled, end_turn = await execute_tool_calls(ctx, tool_calls, history, messages)

    assert cancelled is None
    assert end_turn is True
    # All 3 tools executed
    assert len(history) == 3
    assert "normal-tc0" in history[0]["content"]
    assert "end here" in history[1]["content"]
    assert "normal-tc2" in history[2]["content"]


@pytest.mark.asyncio
async def test_execute_tool_calls_no_end_turn_for_bare_strings(ctx):
    """Tools returning bare strings don't trigger end_turn."""

    async def _string_tool(ctx_arg, name, args):
        return "just a string"

    tool_calls = [{"id": "tc0", "function": {"name": "tool", "arguments": "{}"}}]
    history = []
    messages = []

    with patch("decafclaw.tool_execution.execute_tool", side_effect=_string_tool):
        cancelled, end_turn = await execute_tool_calls(ctx, tool_calls, history, messages)

    assert cancelled is None
    assert end_turn is False


@pytest.mark.asyncio
async def test_execute_tool_calls_end_turn_confirm(ctx):
    """EndTurnConfirm propagates through the batch."""
    action = EndTurnConfirm(message="Review spec", approve_label="OK", deny_label="No")

    async def _confirm_tool(ctx_arg, name, args):
        return ToolResult(text="spec ready", end_turn=action)

    tool_calls = [{"id": "tc0", "function": {"name": "tool", "arguments": "{}"}}]
    history = []
    messages = []

    with patch("decafclaw.tool_execution.execute_tool", side_effect=_confirm_tool):
        cancelled, end_turn_signal = await execute_tool_calls(ctx, tool_calls, history, messages)

    assert cancelled is None
    assert isinstance(end_turn_signal, EndTurnConfirm)
    assert end_turn_signal.message == "Review spec"


@pytest.mark.asyncio
async def test_execute_tool_calls_end_turn_confirm_takes_priority(ctx):
    """EndTurnConfirm takes priority over end_turn=True in a batch."""

    async def _mixed_tools(ctx_arg, name, args):
        call_id = ctx_arg.tools.current_call_id
        if call_id == "tc0":
            return ToolResult(text="simple end", end_turn=True)
        return ToolResult(text="confirm", end_turn=EndTurnConfirm(message="review"))

    tool_calls = [
        {"id": "tc0", "function": {"name": "tool", "arguments": "{}"}},
        {"id": "tc1", "function": {"name": "tool", "arguments": "{}"}},
    ]
    history = []
    messages = []

    with patch("decafclaw.tool_execution.execute_tool", side_effect=_mixed_tools):
        cancelled, end_turn_signal = await execute_tool_calls(ctx, tool_calls, history, messages)

    assert cancelled is None
    assert isinstance(end_turn_signal, EndTurnConfirm)


# -- _refresh_dynamic_tools tests ----------------------------------------------


def test_refresh_dynamic_tools_updates_extra(ctx):
    """Dynamic provider replaces skill tools each call."""
    # Seed initial tools
    ctx.tools.extra = {"tool_a": lambda: None, "other_tool": lambda: None}
    ctx.tools.extra_definitions = [
        {"function": {"name": "tool_a"}},
        {"function": {"name": "other_tool"}},
    ]

    call_count = 0

    def get_tools(c):
        nonlocal call_count
        call_count += 1
        # Return only tool_b this turn (tool_a removed)
        return (
            {"tool_b": lambda: None},
            [{"function": {"name": "tool_b"}}],
        )

    ctx.tools.dynamic_providers = {"my_skill": get_tools}
    # Simulate previous turn having tool_a
    ctx.tools.dynamic_provider_names = {"my_skill": {"tool_a"}}

    refresh_dynamic_tools(ctx)

    assert call_count == 1
    # tool_a removed, tool_b added, other_tool unchanged
    assert "tool_b" in ctx.tools.extra
    assert "tool_a" not in ctx.tools.extra
    assert "other_tool" in ctx.tools.extra
    # Definitions updated
    def_names = {td["function"]["name"] for td in ctx.tools.extra_definitions}
    assert "tool_b" in def_names
    assert "tool_a" not in def_names
    assert "other_tool" in def_names


def test_refresh_dynamic_tools_noop_without_providers(ctx):
    """No providers means no changes."""
    ctx.tools.extra = {"existing": lambda: None}
    refresh_dynamic_tools(ctx)
    assert "existing" in ctx.tools.extra


def test_refresh_dynamic_tools_tracks_provider_names(ctx):
    """Provider names are tracked for stale removal on next call."""

    def get_tools(c):
        return (
            {"t1": lambda: None, "t2": lambda: None},
            [{"function": {"name": "t1"}}, {"function": {"name": "t2"}}],
        )

    ctx.tools.dynamic_providers = {"skill": get_tools}
    refresh_dynamic_tools(ctx)
    assert ctx.tools.dynamic_provider_names["skill"] == {"t1", "t2"}


def test_refresh_dynamic_tools_handles_provider_error(ctx):
    """A failing provider doesn't crash and clears its tracked names."""

    def bad_provider(c):
        raise RuntimeError("boom")

    ctx.tools.dynamic_providers = {"bad": bad_provider}
    ctx.tools.dynamic_provider_names = {"bad": {"old_tool"}}
    ctx.tools.extra = {"old_tool": lambda: None}
    ctx.tools.extra_definitions = [{"function": {"name": "old_tool"}}]

    refresh_dynamic_tools(ctx)

    # Old tool removed, provider names cleared
    assert "old_tool" not in ctx.tools.extra
    assert ctx.tools.dynamic_provider_names["bad"] == set()


# -- run_agent_turn integration tests ------------------------------------------


def _mock_llm_response(content="Hello!", tool_calls=None, usage=None, finish_reason=None):
    """Build a mock LLM response dict."""
    res = {
        "content": content,
        "tool_calls": tool_calls,
        "role": "assistant",
        "usage": usage or {"prompt_tokens": 100, "completion_tokens": 50},
    }
    if finish_reason is not None:
        res["finish_reason"] = finish_reason
    return res


@pytest.mark.asyncio
async def test_run_agent_turn_simple_response(ctx):
    """LLM returns a simple text response with no tool calls."""
    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "You are a test bot."

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.return_value = _mock_llm_response("Hello world!")
        history = []
        result = await run_agent_turn(ctx, "hi", history)

    assert result.text == "Hello world!"
    assert len(history) == 2  # user msg + assistant msg
    assert history[0]["role"] == "user"
    assert history[0]["content"] == "hi"
    assert history[1]["role"] == "assistant"
    assert history[1]["content"] == "Hello world!"


@pytest.mark.asyncio
async def test_run_agent_turn_with_tool_call(ctx):
    """LLM calls a tool, gets result, then responds."""
    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "You are a test bot."

    tool_call_response = _mock_llm_response(
        content=None,
        tool_calls=[
            {
                "id": "tc1",
                "function": {
                    "name": "memory_recent",
                    "arguments": json.dumps({"n": 1}),
                },
            }
        ],
    )
    final_response = _mock_llm_response("Here are your memories.")

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.side_effect = [tool_call_response, final_response]
        history = []
        result = await run_agent_turn(ctx, "show memories", history)

    assert result.text == "Here are your memories."
    # history: user, assistant (tool call), tool result, assistant (final)
    assert len(history) == 4
    assert history[0]["role"] == "user"
    assert history[1]["role"] == "assistant"
    assert "tool_calls" in history[1]
    assert history[2]["role"] == "tool"
    assert history[3]["role"] == "assistant"


@pytest.mark.asyncio
async def test_run_agent_turn_end_turn_summary_directive(ctx):
    """When a tool signals end_turn=True, a summary prompt is injected into final_messages,
    yielding a summary assistant response, without polluting history or archive (#1092)."""
    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "You are a test bot."

    tool_call_response = _mock_llm_response(
        content=None,
        tool_calls=[
            {
                "id": "tc1",
                "function": {
                    "name": "checklist_step_done",
                    "arguments": "{}",
                },
            }
        ],
    )
    final_response = _mock_llm_response("Here is the summary of what was accomplished.")

    captured_calls = []

    async def fake_call_llm(conf, messages, tools, **kwargs):
        captured_calls.append(list(messages))
        if len(captured_calls) == 1:
            return tool_call_response
        return final_response

    async def fake_execute_tool(call_ctx, name, args):
        return ToolResult(text="All 3 checklist steps are complete.", end_turn=True)

    with (
        patch("decafclaw.agent.call_llm", side_effect=fake_call_llm),
        patch("decafclaw.tool_execution.execute_tool", side_effect=fake_execute_tool),
    ):
        history = []
        result = await run_agent_turn(ctx, "finish checklist", history)

    assert result.text == "Here is the summary of what was accomplished."
    # Final call messages must include the synthetic summary directive
    assert len(captured_calls) == 2
    final_call_messages = captured_calls[1]
    assert final_call_messages[-1]["role"] == "user"
    assert (
        "Please provide a concise summary of what was accomplished, any relevant results, and any outstanding input"
        in final_call_messages[-1]["content"]
    )
    assert "All steps are complete" not in final_call_messages[-1]["content"]

    # History and archive must NOT include the synthetic directive
    assert all("Please provide a concise summary" not in (m.get("content") or "") for m in history)
    assert len(history) == 4
    from decafclaw.archive import restore_history

    restored = restore_history(ctx.config, ctx.conv_id)
    assert all("Please provide a concise summary" not in (m.get("content") or "") for m in restored)


@pytest.mark.asyncio
async def test_run_agent_turn_end_turn_confirm_denied_no_summary_directive(ctx):
    """When EndTurnConfirm is denied, the denial instruction is passed to the final LLM call
    without injecting the 'All steps are complete' summary directive (#1092)."""
    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "You are a test bot."

    action = EndTurnConfirm(message="Review plan", approve_label="OK", deny_label="Change plan")

    # Every request in the turn must reach BEFORE_LLM_CALL observers (the
    # diagnostics sidecar depends on it): iteration, presentation, final.
    from decafclaw.context import TurnLifecycle

    hook_calls = []
    ctx.add_interceptor(
        TurnLifecycle.BEFORE_LLM_CALL,
        lambda _ctx, messages, _tools: hook_calls.append(list(messages)),
    )

    tool_call_response = _mock_llm_response(
        content=None,
        tool_calls=[
            {
                "id": "tc1",
                "function": {
                    "name": "project_submit_plan",
                    "arguments": "{}",
                },
            }
        ],
    )
    presentation_response = _mock_llm_response("Here is the plan for review.")
    final_response = _mock_llm_response("What would you like changed?")

    captured_calls = []

    async def fake_call_llm(conf, messages, tools, **kwargs):
        captured_calls.append(list(messages))
        if len(captured_calls) == 1:
            return tool_call_response
        elif len(captured_calls) == 2:
            return presentation_response
        return final_response

    async def fake_execute_tool(call_ctx, name, args):
        return ToolResult(text="Plan submitted.", end_turn=action)

    with (
        patch("decafclaw.agent.call_llm", side_effect=fake_call_llm),
        patch("decafclaw.tool_execution.execute_tool", side_effect=fake_execute_tool),
        patch("decafclaw.agent._handle_end_turn_confirm", new_callable=AsyncMock, return_value=False),
    ):
        history = []
        result = await run_agent_turn(ctx, "submit plan", history)

    assert result.text == "What would you like changed?"
    # Final call (3rd) must NOT contain "All steps are complete"
    assert len(captured_calls) == 3
    final_call_messages = captured_calls[2]
    assert all("All steps are complete" not in (m.get("content") or "") for m in final_call_messages)
    assert all("Please provide a concise summary" not in (m.get("content") or "") for m in final_call_messages)
    assert any("[User selected 'Change plan'" in (m.get("content") or "") for m in final_call_messages)
    # The BEFORE_LLM_CALL interceptor ran for all three requests: the tool-loop
    # iteration, the EndTurnConfirm presentation call, and the final call.
    assert len(hook_calls) == 3
    assert any("[User selected 'Change plan'" in (m.get("content") or "") for m in hook_calls[2])


@pytest.mark.asyncio
async def test_run_agent_turn_unanswered_widget_summary_directive(ctx):
    """When a tool emits an input widget that is unanswered (e.g. no confirmation handler),
    the final LLM call receives the neutral summary directive without falsely asserting
    'All steps are complete' (#1092)."""
    from decafclaw.media import WidgetInputPause

    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "You are a test bot."

    pause_signal = WidgetInputPause(tool_call_id="tc1", widget_payload={"widget_type": "text_input"})

    tool_call_response = _mock_llm_response(
        content=None,
        tool_calls=[
            {
                "id": "tc1",
                "function": {
                    "name": "ask_user",
                    "arguments": "{}",
                },
            }
        ],
    )
    final_response = _mock_llm_response("Input is needed to continue.")

    captured_calls = []

    async def fake_call_llm(conf, messages, tools, **kwargs):
        captured_calls.append(list(messages))
        if len(captured_calls) == 1:
            return tool_call_response
        return final_response

    async def fake_execute_tool(call_ctx, name, args):
        return ToolResult(text="Please answer prompt.", end_turn=pause_signal)

    with (
        patch("decafclaw.agent.call_llm", side_effect=fake_call_llm),
        patch("decafclaw.tool_execution.execute_tool", side_effect=fake_execute_tool),
        patch("decafclaw.agent._handle_widget_input_pause", new_callable=AsyncMock, return_value=None),
    ):
        history = []
        result = await run_agent_turn(ctx, "ask user", history)

    assert result.text == "Input is needed to continue."
    assert len(captured_calls) == 2
    final_call_messages = captured_calls[1]
    assert final_call_messages[-1]["role"] == "user"
    assert (
        "Please provide a concise summary of what was accomplished, any relevant results, and any outstanding input."
        == final_call_messages[-1]["content"]
    )
    assert "All steps are complete" not in final_call_messages[-1]["content"]

    # History and archive must NOT contain the synthetic directive
    assert all("Please provide a concise summary" not in (m.get("content") or "") for m in history)
    from decafclaw.archive import restore_history

    restored = restore_history(ctx.config, ctx.conv_id)
    assert all("Please provide a concise summary" not in (m.get("content") or "") for m in restored)


@pytest.mark.asyncio
async def test_run_agent_turn_writes_last_request_sidecar_via_extension(ctx, monkeypatch):
    """The diagnostics extension captures each LLM call and writes the last one at settle."""
    from decafclaw.config_types import ExtensionConfig
    from decafclaw.context_sidecars import read_last_request_sidecar
    from decafclaw.extensions import init_extensions

    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "You are a test bot."
    ctx.conv_id = "test-conv-last-req"
    ctx.config.extensions["diagnostics_and_telemetry"] = ExtensionConfig(
        enabled=True, type="diagnostics_and_telemetry", options={}
    )
    manager = init_extensions(ctx.config, ctx.event_bus)
    assert manager.is_enabled("diagnostics_and_telemetry")

    # ON_TURN_SETTLE hooks are dispatched as unawaited tasks; keep their
    # handles so the assertion does not race the background write.
    settle_tasks = []
    real_create_task = asyncio.create_task

    def capture_create_task(coro, **kwargs):
        task = real_create_task(coro, **kwargs)
        settle_tasks.append(task)
        return task

    monkeypatch.setattr("decafclaw.agent.asyncio.create_task", capture_create_task)

    tool_call_response = _mock_llm_response(
        content=None,
        tool_calls=[
            {
                "id": "tc1",
                "function": {
                    "name": "memory_recent",
                    "arguments": json.dumps({"n": 1}),
                },
            }
        ],
    )
    final_response = _mock_llm_response("Here are your memories.")

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.side_effect = [tool_call_response, final_response]
        history = []
        result = await run_agent_turn(ctx, "show memories", history)

    assert result.text == "Here are your memories."
    await asyncio.gather(*settle_tasks, return_exceptions=True)
    last_req = read_last_request_sidecar(ctx.config, ctx.conv_id)
    assert last_req is not None
    assert last_req["model"] == ctx.config.llm.model
    # The last request sent to the provider included the tool result
    assert any(m.get("role") == "tool" for m in last_req["messages"])


@pytest.mark.asyncio
async def test_run_agent_turn_sidecar_tracks_grace_call(ctx, monkeypatch):
    """The sidecar snapshot follows the grace call, not the last tool iteration."""
    from decafclaw.config_types import ExtensionConfig
    from decafclaw.context_sidecars import read_last_request_sidecar
    from decafclaw.extensions import init_extensions

    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "You are a test bot."
    ctx.conv_id = "test-conv-grace-sidecar"
    ctx.config.agent.max_tool_iterations = 1
    ctx.config.extensions["diagnostics_and_telemetry"] = ExtensionConfig(
        enabled=True, type="diagnostics_and_telemetry", options={}
    )
    init_extensions(ctx.config, ctx.event_bus)

    settle_tasks = []
    real_create_task = asyncio.create_task

    def capture_create_task(coro, **kwargs):
        task = real_create_task(coro, **kwargs)
        settle_tasks.append(task)
        return task

    monkeypatch.setattr("decafclaw.agent.asyncio.create_task", capture_create_task)

    tool_call_response = _mock_llm_response(
        content=None,
        tool_calls=[
            {
                "id": "tc1",
                "function": {"name": "memory_recent", "arguments": "{}"},
            }
        ],
    )
    grace_response = _mock_llm_response("Wrapping up.")

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.side_effect = [tool_call_response, grace_response]
        await run_agent_turn(ctx, "loop forever", [])

    await asyncio.gather(*settle_tasks, return_exceptions=True)
    last_req = read_last_request_sidecar(ctx.config, ctx.conv_id)
    assert last_req is not None
    assert last_req["tools"] == []
    assert any("[iteration_limit]" in (m.get("content") or "") for m in last_req["messages"])


@pytest.mark.asyncio
async def test_run_agent_turn_cancellation(ctx):
    """Turn is cancelled before LLM is called."""
    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "You are a test bot."
    ctx.cancelled = asyncio.Event()
    ctx.cancelled.set()

    history = []
    result = await run_agent_turn(ctx, "hi", history)
    assert "cancelled" in result.text


@pytest.mark.asyncio
async def test_run_agent_turn_max_iterations_grace_turn(ctx):
    """When budget exhausts, one grace LLM call (tools=[]) produces the final response."""
    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "You are a test bot."
    ctx.config.agent.max_tool_iterations = 2

    tool_call_response = _mock_llm_response(
        content=None,
        tool_calls=[
            {
                "id": "tc1",
                "function": {
                    "name": "memory_recent",
                    "arguments": "{}",
                },
            }
        ],
    )
    grace_response = _mock_llm_response(
        content="I ran out of iterations. Here's where I am.",
    )

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        # First two calls: tool-call responses (budget=2). Third: grace-turn final.
        mock_llm.side_effect = [tool_call_response, tool_call_response, grace_response]
        history = []
        result = await run_agent_turn(ctx, "loop forever", history)

    assert "I ran out of iterations" in result.text
    # Grace turn succeeded, so the fallback notice should NOT appear.
    assert "max tool iterations" not in result.text
    # Last LLM call should have tools=[] (the grace call). call_llm is invoked
    # as `call_llm(config, messages, tools=tools, ...)` in
    # agent.py:_call_llm_with_events, so tools is a keyword arg.
    last_call = mock_llm.call_args_list[-1]
    assert last_call.kwargs.get("tools") == []


@pytest.mark.asyncio
async def test_child_grace_turn_requests_structured_handoff(ctx):
    """A child at max iterations is asked for findings/unresolved/next_action (#1828)."""
    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "You are a test bot."
    ctx.config.agent.max_tool_iterations = 2
    ctx.is_child = True
    ctx.task_mode = TaskMode.CHILD_AGENT

    tool_call_response = _mock_llm_response(
        content=None,
        tool_calls=[
            {
                "id": "tc1",
                "function": {"name": "memory_recent", "arguments": "{}"},
            }
        ],
    )
    grace_response = _mock_llm_response(
        content="Findings:\n- source A\nUnresolved:\n- B\nNext action: fetch B",
    )

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.side_effect = [tool_call_response, tool_call_response, grace_response]
        result = await run_agent_turn(ctx, "research the topic", [])

    assert "Findings" in result.text
    last_messages = mock_llm.call_args_list[-1].args[1]
    instruction = last_messages[-1]["content"]
    assert "structured handoff" in instruction
    assert "next_action" in instruction
    assert "closing message" not in instruction


@pytest.mark.asyncio
async def test_run_agent_turn_grace_turn_bumps_current_iteration(ctx):
    """The grace turn must use a fresh iteration number so llm_start /
    llm_end events don't collide with the last tool-enabled iteration."""
    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "You are a test bot."
    ctx.config.agent.max_tool_iterations = 2

    tool_call_response = _mock_llm_response(
        content=None,
        tool_calls=[
            {
                "id": "tc1",
                "function": {
                    "name": "memory_recent",
                    "arguments": "{}",
                },
            }
        ],
    )
    grace_response = _mock_llm_response(content="Wrapping up.")

    # Capture ctx._current_iteration at the moment of each LLM call so we
    # can assert the grace turn used a higher number than the last normal
    # iteration.
    seen_iterations: list[int] = []

    async def capture_iteration(*args, **kwargs):
        seen_iterations.append(ctx._current_iteration)
        # Return one of the queued responses by index.
        responses = [tool_call_response, tool_call_response, grace_response]
        return responses[len(seen_iterations) - 1]

    with patch("decafclaw.agent.call_llm", new=capture_iteration):
        history = []
        await run_agent_turn(ctx, "loop forever", history)

    assert len(seen_iterations) == 3
    # First two calls used iterations 1 and 2 (1-indexed in agent.py:_run_iteration).
    assert seen_iterations[0] == 1
    assert seen_iterations[1] == 2
    # Grace turn must have advanced past 2.
    assert seen_iterations[2] > seen_iterations[1], (
        f"Grace turn reused iteration {seen_iterations[2]} (last was "
        f"{seen_iterations[1]}); event consumers would see duplicate "
        f"iteration numbers in llm_start/llm_end."
    )


@pytest.mark.asyncio
async def test_run_agent_turn_empty_retry_refunds_budget(ctx):
    """Empty-response retry refunds the budget so the retry doesn't exhaust it."""
    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "You are a test bot."
    ctx.config.agent.max_tool_iterations = 1  # budget of exactly one iteration

    empty_response = _mock_llm_response(content="")
    final_response = _mock_llm_response(content="Hello after retry.")

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        # First call: empty (triggers refund + retry).
        # Second call: final response.
        # Without refund, budget=1 would be exhausted after the empty call
        # and the retry would never happen as a normal iteration — the grace
        # turn would fire instead, with content "Hello after retry." but with
        # the grace system note appended to messages.
        mock_llm.side_effect = [empty_response, final_response]
        history = []
        result = await run_agent_turn(ctx, "hi", history)

    assert result.text == "Hello after retry."
    # No grace-turn fallback notice should appear — the retry succeeded as
    # a real iteration.
    assert "max tool iterations" not in result.text
    # Exactly two LLM calls.
    assert mock_llm.call_count == 2
    # The second call must be a normal iteration (tools non-empty), NOT the
    # grace turn (tools=[]). This is what refund() buys us — without it,
    # budget=1 would be exhausted after the empty call and the second LLM
    # call would have tools=[] with the grace system note appended.
    last_call = mock_llm.call_args_list[-1]
    assert last_call.kwargs.get("tools") != [], (
        "Second call should have tools (normal iteration); empty list "
        "means refund() did not happen and grace turn ran instead."
    )


@pytest.mark.asyncio
async def test_run_agent_turn_grace_turn_fallback_on_empty_content(ctx):
    """When the grace LLM call succeeds but returns empty content, fall back
    to the notice alone (always-something contract) — not accumulated text
    joined with the notice. Each iteration's preamble ("Working on it...")
    was already published as text_before_tools and rendered live by every
    transport, then archived as it happened; re-delivering it here would
    duplicate the whole turn (#707), same reasoning as
    test_loop_break_delivers_and_archives_only_the_note."""
    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "You are a test bot."
    ctx.config.agent.max_tool_iterations = 2

    tool_call_response = _mock_llm_response(
        content="Working on it...",
        tool_calls=[
            {
                "id": "tc1",
                "function": {
                    "name": "memory_recent",
                    "arguments": "{}",
                },
            }
        ],
    )
    empty_grace_response = _mock_llm_response(content="")

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.side_effect = [
            tool_call_response,
            tool_call_response,
            empty_grace_response,
        ]
        history = []
        result = await run_agent_turn(ctx, "loop forever", history)

    # Falls back to the notice only — accumulated text was already delivered
    # live by the transport, so it must not be re-delivered here (#707).
    assert "Working on it..." not in result.text
    assert "max tool iterations" in result.text


@pytest.mark.asyncio
async def test_run_agent_turn_grace_turn_fallback_on_exception(ctx):
    """When the grace LLM call raises, fall back to the notice alone — not
    accumulated text joined with the notice. Each iteration's preamble ("Let
    me check that for you.") was already published as text_before_tools and
    rendered live by every transport, then archived as it happened;
    re-delivering it here would duplicate the whole turn (#707), same
    reasoning as test_loop_break_delivers_and_archives_only_the_note."""
    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "You are a test bot."
    ctx.config.agent.max_tool_iterations = 2

    tool_call_response = _mock_llm_response(
        content="Let me check that for you.",
        tool_calls=[
            {
                "id": "tc1",
                "function": {
                    "name": "memory_recent",
                    "arguments": "{}",
                },
            }
        ],
    )

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        # Two tool-call responses, then grace call raises.
        mock_llm.side_effect = [
            tool_call_response,
            tool_call_response,
            RuntimeError("simulated LLM failure on grace turn"),
        ]
        history = []
        result = await run_agent_turn(ctx, "loop forever", history)

    # Falls back to the notice only — accumulated text was already delivered
    # live by the transport, so it must not be re-delivered here (#707).
    assert "Let me check that for you." not in result.text
    assert "max tool iterations" in result.text


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_reason", ["malformed_response", "error"])
async def test_run_agent_turn_empty_response_after_retry_surfaces_error(ctx, config, finish_reason):
    """A second unusable completion archives and returns an explicit error naming
    the provider's finish_reason instead of a blank assistant row (#2336)."""
    from decafclaw.archive import read_archive

    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "You are a test bot."
    ctx.conv_id = f"test-empty-{finish_reason}"

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.return_value = _mock_llm_response(content="", finish_reason=finish_reason)
        history = []
        result = await run_agent_turn(ctx, "hi", history)

    assert mock_llm.call_count == 2
    assert result.text.startswith("[error:")
    assert finish_reason in result.text
    assert "no usable output after retry" in result.text
    assert history[-1]["content"] == result.text

    archived = read_archive(config, ctx.conv_id)
    assistant = next(m for m in archived if m.get("role") == "assistant")
    assert assistant["content"] == result.text
    assert finish_reason in assistant["content"]
    assert assistant["is_error"] is True


@pytest.mark.asyncio
async def test_run_agent_turn_empty_response_after_cancel_keeps_cancel_path(ctx, config):
    """Cancellation is checked before the empty-completion error path, so a
    cancelled turn keeps the existing #491 behavior (no error row)."""
    from decafclaw.archive import read_archive

    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "You are a test bot."
    ctx.conv_id = "test-empty-cancelled"
    ctx.cancelled = asyncio.Event()
    ctx.cancelled.set()

    runner = TurnRunner(
        ctx=ctx,
        config=ctx.config,
        history=[],
        user_message="hi",
        archive_text="",
        attachments=None,
    )

    outcome = await runner._handle_no_tool_calls({"content": "", "finish_reason": "malformed_response"})

    assert isinstance(outcome, _Final)
    assert outcome.result.text == ""
    assert not read_archive(config, ctx.conv_id)


@pytest.mark.asyncio
async def test_run_agent_turn_tracks_token_usage(ctx):
    """Token usage from LLM response is accumulated on context."""
    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "You are a test bot."

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.return_value = _mock_llm_response("hi", usage={"prompt_tokens": 200, "completion_tokens": 50})
        history = []
        await run_agent_turn(ctx, "hi", history)

    assert ctx.tokens.total_prompt == 200
    assert ctx.tokens.total_completion == 50


@pytest.mark.asyncio
async def test_run_agent_turn_tracks_cached_prompt_tokens(ctx):
    """Cached-prompt-token count from provider usage accumulates on context (#480)."""
    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "You are a test bot."

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.return_value = _mock_llm_response(
            "hi", usage={"prompt_tokens": 200, "completion_tokens": 50, "cached_tokens": 160}
        )
        history = []
        await run_agent_turn(ctx, "hi", history)

    assert ctx.tokens.total_cached_prompt == 160
    assert ctx.tokens.last_cached_prompt == 160


@pytest.mark.asyncio
async def test_run_agent_turn_splits_first_vs_repeat_call_prompt_tokens(ctx):
    """#2283 — across a multi-step tool-calling turn, the first call's prompt
    tokens are recorded separately from repeat calls', cached and uncached,
    so the fixed-prefix rent is measurable per turn."""
    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "You are a test bot."

    responses = [
        _mock_llm_response(
            tool_calls=[{"id": "tc0", "function": {"name": "memory_recent", "arguments": "{}"}}],
            usage={"prompt_tokens": 300, "completion_tokens": 10, "cached_tokens": 250},
        ),
        _mock_llm_response("done", usage={"prompt_tokens": 350, "completion_tokens": 20, "cached_tokens": 300}),
    ]

    async def fake_execute(ctx_arg, tool_calls, history, messages):
        for tc in tool_calls:
            msg = {"role": "tool", "tool_call_id": tc["id"], "content": "ok"}
            history.append(msg)
            messages.append(msg)
        return None, False

    with (
        patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm,
        patch("decafclaw.agent.execute_tool_calls", side_effect=fake_execute),
    ):
        mock_llm.side_effect = responses
        await run_agent_turn(ctx, "work", [])

    assert ctx.tokens.llm_calls_recorded == 2
    assert ctx.tokens.first_call_prompt == 300
    assert ctx.tokens.first_call_cached_prompt == 250
    assert ctx.tokens.repeat_call_prompt == 350
    assert ctx.tokens.repeat_call_cached_prompt == 300
    # Totals still accumulate across calls.
    assert ctx.tokens.total_prompt == 650
    assert ctx.tokens.total_cached_prompt == 550


@pytest.mark.asyncio
async def test_run_agent_turn_archives_messages(ctx):
    """Messages are archived during the turn."""
    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "You are a test bot."

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.return_value = _mock_llm_response("response")
        history = []
        await run_agent_turn(ctx, "hi", history)

    # Check archive file was written
    from decafclaw.archive import read_archive

    archived = read_archive(ctx.config, "test-conv")
    assert len(archived) == 2
    assert archived[0]["role"] == "user"
    assert archived[1]["role"] == "assistant"


# -- Reflection integration tests --------------------------------------------


@pytest.fixture
def refl_ctx(ctx):
    """``ctx`` with the reflection extension explicitly mounted.

    #2580 retired reflection from the default-enabled seed set, so the
    shared ``ctx`` fixture no longer mounts it. These tests exercise the
    judge path, which is now an explicit opt-in (an ``extensions.reflection``
    entry plus ``reflection.enabled: true``).
    """
    from decafclaw.extensions.reflection import ReflectionExtension

    ctx.extension_manager.register("reflection", ReflectionExtension({}, ctx.config))
    ctx.extension_manager.enable("reflection")
    return ctx


@pytest.mark.asyncio
async def test_reflection_pass_delivers_normally(refl_ctx):
    """When the judge passes, the response is delivered as-is."""
    refl_ctx.config.llm.streaming = False
    refl_ctx.config.system_prompt = "test"
    refl_ctx.config.reflection = ReflectionConfig(enabled=True)

    with (
        patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm,
        patch("decafclaw.reflection.evaluate_response", new_callable=AsyncMock) as mock_eval,
    ):
        mock_llm.return_value = _mock_llm_response("Good answer")
        mock_eval.return_value = ReflectionResult(passed=True)

        history = []
        result = await run_agent_turn(refl_ctx, "question", history)

    assert result.text == "Good answer"
    assert len(history) == 2  # user + assistant
    mock_eval.assert_called_once()


@pytest.mark.asyncio
async def test_reflection_fail_retries(refl_ctx):
    """When the judge fails, critique is injected and agent retries."""
    refl_ctx.config.llm.streaming = False
    refl_ctx.config.system_prompt = "test"
    refl_ctx.config.reflection = ReflectionConfig(enabled=True, max_retries=2)

    call_count = 0

    async def mock_llm_side_effect(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return _mock_llm_response("Bad answer")
        return _mock_llm_response("Better answer")

    eval_count = 0

    async def mock_eval_side_effect(*args, **kwargs):
        nonlocal eval_count
        eval_count += 1
        if eval_count == 1:
            return ReflectionResult(passed=False, critique="You missed the point")
        return ReflectionResult(passed=True)

    with (
        patch("decafclaw.agent.call_llm", new_callable=AsyncMock, side_effect=mock_llm_side_effect),
        patch("decafclaw.reflection.evaluate_response", new_callable=AsyncMock, side_effect=mock_eval_side_effect),
    ):
        history = []
        result = await run_agent_turn(refl_ctx, "question", history)

    assert result.text == "Better answer"
    # History: user, failed assistant, critique (user), final assistant
    assert len(history) == 4
    assert history[1]["content"] == "Bad answer"
    assert "[reflection]" in history[2]["content"]
    assert history[3]["content"] == "Better answer"


@pytest.mark.asyncio
async def test_reflection_max_retries_delivers_last(refl_ctx):
    """After max retries, deliver the last response regardless."""
    refl_ctx.config.llm.streaming = False
    refl_ctx.config.system_prompt = "test"
    refl_ctx.config.reflection = ReflectionConfig(enabled=True, max_retries=1)

    with (
        patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm,
        patch("decafclaw.reflection.evaluate_response", new_callable=AsyncMock) as mock_eval,
    ):
        mock_llm.return_value = _mock_llm_response("Mediocre answer")
        # Always fails
        mock_eval.return_value = ReflectionResult(passed=False, critique="Still not great")

        history = []
        result = await run_agent_turn(refl_ctx, "question", history)

    # After 1 retry (max_retries=1), delivers whatever it has (plus escalation nudge)
    assert "Mediocre answer" in result.text
    assert "model picker" in result.text  # escalation nudge appended
    # Judge called once (first attempt), then retry delivers without reflection
    assert mock_eval.call_count == 1


@pytest.mark.asyncio
async def test_reflection_disabled_skips(refl_ctx):
    """Reflection disabled means no judge call."""
    refl_ctx.config.llm.streaming = False
    refl_ctx.config.system_prompt = "test"
    refl_ctx.config.reflection = ReflectionConfig(enabled=False)

    with (
        patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm,
        patch("decafclaw.reflection.evaluate_response", new_callable=AsyncMock) as mock_eval,
    ):
        mock_llm.return_value = _mock_llm_response("response")
        history = []
        await run_agent_turn(refl_ctx, "hi", history)

    mock_eval.assert_not_called()


@pytest.mark.asyncio
async def test_reflection_child_skips(refl_ctx):
    """Child agents skip reflection (via skip_reflection flag)."""
    refl_ctx.config.llm.streaming = False
    refl_ctx.config.system_prompt = "test"
    refl_ctx.config.reflection = ReflectionConfig(enabled=True)
    refl_ctx.skip_reflection = True

    with (
        patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm,
        patch("decafclaw.reflection.evaluate_response", new_callable=AsyncMock) as mock_eval,
    ):
        mock_llm.return_value = _mock_llm_response("child response")
        history = []
        await run_agent_turn(refl_ctx, "task", history)

    mock_eval.assert_not_called()


@pytest.mark.asyncio
async def test_reflection_error_delivers_response(refl_ctx):
    """If the judge errors, deliver the response as-is."""
    refl_ctx.config.llm.streaming = False
    refl_ctx.config.system_prompt = "test"
    refl_ctx.config.reflection = ReflectionConfig(enabled=True)

    with (
        patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm,
        patch("decafclaw.reflection.evaluate_response", new_callable=AsyncMock) as mock_eval,
    ):
        mock_llm.return_value = _mock_llm_response("response")
        mock_eval.return_value = ReflectionResult(passed=True, error="connection timeout")

        history = []
        result = await run_agent_turn(refl_ctx, "hi", history)

    assert result.text == "response"
    assert len(history) == 2  # no retry


@pytest.mark.asyncio
async def test_reflection_sees_text_emitted_alongside_tool_calls(refl_ctx):
    """Regression: when the model emits user-visible text alongside tool calls
    (e.g. the postmortem skill's report + vault_write), reflection should
    evaluate the full visible response, not just the trailing no-tools message.

    Before the fix, `evaluate_response` saw only the final-iteration trailer
    ("I have delivered the report"), so the judge failed — it couldn't see the
    report itself — and burned through reflection retries in a loop.
    """
    refl_ctx.config.llm.streaming = False
    refl_ctx.config.system_prompt = "test"
    refl_ctx.config.reflection = ReflectionConfig(enabled=True)

    report_text = "Here is the full postmortem report. Anomaly: ..."
    trailer_text = "I have delivered the report and saved it to the vault."

    report_plus_tool = _mock_llm_response(
        content=report_text,
        tool_calls=[
            {
                "id": "tc1",
                "function": {
                    "name": "memory_recent",
                    "arguments": json.dumps({"n": 1}),
                },
            }
        ],
    )
    trailer_only = _mock_llm_response(trailer_text)

    with (
        patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm,
        patch("decafclaw.reflection.evaluate_response", new_callable=AsyncMock) as mock_eval,
    ):
        mock_llm.side_effect = [report_plus_tool, trailer_only]
        mock_eval.return_value = ReflectionResult(passed=True)

        history = []
        await run_agent_turn(refl_ctx, "/postmortem", history)

    mock_eval.assert_called_once()
    # agent_response is the 3rd positional arg to evaluate_response
    # (see agent.py _handle_reflection: evaluate_response(config, judge_user_message, final_text, ...))
    agent_response_arg = mock_eval.call_args.args[2]
    assert report_text in agent_response_arg, (
        f"Reflection judge should see text emitted alongside tool calls, but agent_response was: {agent_response_arg!r}"
    )
    assert trailer_text in agent_response_arg


# -- reflection telemetry (#409) ----------------------------------------------


def _collect_reflection_turns(ctx):
    """Subscribe a collector for reflection_turn events. Returns the list."""
    events: list[dict] = []

    def _on(event):
        if event.get("type") == "reflection_turn":
            events.append(event)

    ctx.event_bus.subscribe(_on)
    return events


@pytest.mark.asyncio
async def test_reflection_turn_emitted_passed_first(refl_ctx):
    """A first-pass turn emits one passed_first row with judge token cost."""
    refl_ctx.config.llm.streaming = False
    refl_ctx.config.system_prompt = "test"
    refl_ctx.config.reflection = ReflectionConfig(enabled=True)
    events = _collect_reflection_turns(refl_ctx)

    with (
        patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm,
        patch("decafclaw.reflection.evaluate_response", new_callable=AsyncMock) as mock_eval,
    ):
        mock_llm.return_value = _mock_llm_response("Good answer")
        mock_eval.return_value = ReflectionResult(passed=True, prompt_tokens=150, completion_tokens=8)
        await run_agent_turn(refl_ctx, "question", [])

    assert len(events) == 1
    assert events[0]["outcome"] == "passed_first"
    assert events[0]["retry_count"] == 0
    assert events[0]["judge_prompt_tokens"] == 150
    assert events[0]["judge_completion_tokens"] == 8
    assert events[0]["overlap_ratio"] == 1.0  # first == final
    assert events[0]["char_delta"] == 0


@pytest.mark.asyncio
async def test_reflection_turn_emitted_passed_after_retry(refl_ctx):
    """A retried-then-passed turn emits passed_after_retry with a real delta
    between the first and final response, and summed judge tokens."""
    refl_ctx.config.llm.streaming = False
    refl_ctx.config.system_prompt = "test"
    refl_ctx.config.reflection = ReflectionConfig(enabled=True, max_retries=2)
    events = _collect_reflection_turns(refl_ctx)

    llm_calls = 0

    async def llm_side(*a, **k):
        nonlocal llm_calls
        llm_calls += 1
        return _mock_llm_response("Bad answer" if llm_calls == 1 else "Better fuller answer")

    eval_calls = 0

    async def eval_side(*a, **k):
        nonlocal eval_calls
        eval_calls += 1
        if eval_calls == 1:
            return ReflectionResult(
                passed=False, critique="You missed the point", prompt_tokens=200, completion_tokens=15
            )
        return ReflectionResult(passed=True, prompt_tokens=210, completion_tokens=5)

    with (
        patch("decafclaw.agent.call_llm", new_callable=AsyncMock, side_effect=llm_side),
        patch("decafclaw.reflection.evaluate_response", new_callable=AsyncMock, side_effect=eval_side),
    ):
        await run_agent_turn(refl_ctx, "question", [])

    assert len(events) == 1
    e = events[0]
    assert e["outcome"] == "passed_after_retry"
    assert e["retry_count"] == 1
    assert e["judge_prompt_tokens"] == 410  # summed across rounds
    assert e["judge_completion_tokens"] == 20
    assert e["overlap_ratio"] < 1.0  # first differs from final
    assert e["critique_fingerprint"].startswith("You missed the point")


@pytest.mark.asyncio
async def test_reflection_turn_emitted_loop_exhausted(refl_ctx):
    """An always-failing judge exhausts retries and emits loop_exhausted even
    though last_reflection is nulled on the skip path."""
    refl_ctx.config.llm.streaming = False
    refl_ctx.config.system_prompt = "test"
    refl_ctx.config.reflection = ReflectionConfig(enabled=True, max_retries=1)
    events = _collect_reflection_turns(refl_ctx)

    with (
        patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm,
        patch("decafclaw.reflection.evaluate_response", new_callable=AsyncMock) as mock_eval,
    ):
        mock_llm.return_value = _mock_llm_response("Mediocre answer")
        mock_eval.return_value = ReflectionResult(passed=False, critique="Still not great", prompt_tokens=180)
        await run_agent_turn(refl_ctx, "question", [])

    assert len(events) == 1
    assert events[0]["outcome"] == "loop_exhausted"


@pytest.mark.asyncio
async def test_reflection_turn_not_emitted_for_child_agent(refl_ctx):
    """Child agents (skip_reflection) emit no reflection_turn row."""
    refl_ctx.config.llm.streaming = False
    refl_ctx.config.system_prompt = "test"
    refl_ctx.config.reflection = ReflectionConfig(enabled=True)
    refl_ctx.skip_reflection = True
    events = _collect_reflection_turns(refl_ctx)

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.return_value = _mock_llm_response("child response")
        await run_agent_turn(refl_ctx, "question", [])

    assert events == []


@pytest.mark.asyncio
async def test_wake_turn_archives_nudge_as_wake_trigger_not_user(ctx, config):
    """A wake turn (TaskMode.BACKGROUND_WAKE) archives the trigger prompt under
    'wake_trigger' role, not 'user', so the web UI doesn't render it as a real
    user message on conversation reload."""
    from decafclaw.archive import read_archive

    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "test"
    ctx.task_mode = TaskMode.BACKGROUND_WAKE
    ctx.conv_id = "test-wake-trigger-archive"

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.return_value = _mock_llm_response("Noted, job done.")
        history = []
        await run_agent_turn(ctx, "A background job you started has completed.", history)

    all_msgs = read_archive(config, "test-wake-trigger-archive")
    user_msgs = [m for m in all_msgs if m.get("role") == "user"]
    assert not user_msgs, f"Expected no 'user' role records for wake turn, got: {user_msgs}"
    wake_trigger_msgs = [m for m in all_msgs if m.get("role") == "wake_trigger"]
    assert len(wake_trigger_msgs) == 1
    assert "background job" in wake_trigger_msgs[0]["content"].lower()


@pytest.mark.asyncio
async def test_silent_wake_archives_flag_and_strips_sentinel(ctx, config):
    """A silent wake persists the suppression fact and a replay-safe body (#1852)."""
    from decafclaw.archive import read_archive

    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "test"
    ctx.task_mode = TaskMode.BACKGROUND_WAKE
    ctx.conv_id = "test-silent-wake-archive"

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.return_value = _mock_llm_response("BACKGROUND_WAKE_OK — log rotation completed.")
        result = await run_agent_turn(ctx, "A background job you started has completed.", [])

    # The live manager still needs the raw sentinel to suppress the event.
    assert result.text.startswith("BACKGROUND_WAKE_OK")

    all_msgs = read_archive(config, "test-silent-wake-archive")
    assistant = next(m for m in all_msgs if m.get("role") == "assistant")
    assert assistant["content"] == "log rotation completed."
    assert assistant["suppress_user_message"] is True
    assert "BACKGROUND_WAKE_OK" not in assistant["content"]


@pytest.mark.asyncio
async def test_normal_turn_does_not_strip_sentinel_text(ctx, config):
    """The persisted marker is a wake decision, not a global text filter (#1852)."""
    from decafclaw.archive import read_archive

    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "test"
    ctx.task_mode = TaskMode.INTERACTIVE
    ctx.conv_id = "test-normal-sentinel-archive"

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.return_value = _mock_llm_response("BACKGROUND_WAKE_OK is the wake sentinel.")
        await run_agent_turn(ctx, "What is the sentinel?", [])

    all_msgs = read_archive(config, "test-normal-sentinel-archive")
    assistant = next(m for m in all_msgs if m.get("role") == "assistant")
    assert assistant["content"] == "BACKGROUND_WAKE_OK is the wake sentinel."
    assert "suppress_user_message" not in assistant


@pytest.mark.asyncio
async def test_wake_with_real_output_archives_full_text(ctx, config):
    """A wake that produced real output keeps its text and no suppression flag."""
    from decafclaw.archive import read_archive

    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "test"
    ctx.task_mode = TaskMode.BACKGROUND_WAKE
    ctx.conv_id = "test-real-wake-archive"

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.return_value = _mock_llm_response("The build failed on the lint step.")
        await run_agent_turn(ctx, "A background job you started has completed.", [])

    all_msgs = read_archive(config, "test-real-wake-archive")
    assistant = next(m for m in all_msgs if m.get("role") == "assistant")
    assert assistant["content"] == "The build failed on the lint step."
    assert "suppress_user_message" not in assistant


# -- Delivered peer message attribution (#2286) --------------------------------


@pytest.mark.asyncio
async def test_silent_wake_archives_sender_attribution(ctx, config):
    """A delivered peer message that closes silently still names its sender.

    This is the #2286 regression: the row carried ``suppress_user_message``
    and nothing else, so a correctly-handled delivery rendered identically to
    anonymous housekeeping and read as a silent drop.
    """
    from decafclaw.archive import read_archive

    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "test"
    ctx.task_mode = TaskMode.BACKGROUND_WAKE
    ctx.conv_id = "test-peer-wake-attribution"
    ctx.turn_metadata = {
        "source_conv_id": "web-testuser-09671d1f",
        "source_title": "Debugging Stale Container and Log Permissions",
        "session_message": True,
        "cross_session": True,
    }

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.return_value = _mock_llm_response("BACKGROUND_WAKE_OK")
        await run_agent_turn(ctx, "[Message from session 'other'] the debug build crashes", [])

    all_msgs = read_archive(config, "test-peer-wake-attribution")
    assistant = next(m for m in all_msgs if m.get("role") == "assistant")
    assert assistant["suppress_user_message"] is True
    assert assistant["source"] == "session_wake"
    assert assistant["source_conv_id"] == "web-testuser-09671d1f"
    assert assistant["source_title"] == "Debugging Stale Container and Log Permissions"


@pytest.mark.asyncio
async def test_wake_without_sender_archives_no_attribution(ctx, config):
    """An unattended/background wake must not gain a fabricated sender (#2286)."""
    from decafclaw.archive import read_archive

    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "test"
    ctx.task_mode = TaskMode.BACKGROUND_WAKE
    ctx.conv_id = "test-anonymous-wake"
    ctx.turn_metadata = {}

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.return_value = _mock_llm_response("BACKGROUND_WAKE_OK")
        await run_agent_turn(ctx, "A background job you started has completed.", [])

    all_msgs = read_archive(config, "test-anonymous-wake")
    assistant = next(m for m in all_msgs if m.get("role") == "assistant")
    assert assistant["suppress_user_message"] is True
    assert "source" not in assistant
    assert "source_conv_id" not in assistant
    assert "source_title" not in assistant


@pytest.mark.asyncio
async def test_visible_peer_wake_archives_attribution(ctx, config):
    """A peer message the target answers at length is attributed too."""
    from decafclaw.archive import read_archive

    ctx.config.llm.streaming = False
    ctx.config.system_prompt = "test"
    ctx.task_mode = TaskMode.BACKGROUND_WAKE
    ctx.conv_id = "test-visible-peer-wake"
    ctx.turn_metadata = {
        "source_conv_id": "web-testuser-09671d1f",
        "source_title": "Neighbor session",
    }

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.return_value = _mock_llm_response("Confirmed the crash; patching the pref.")
        await run_agent_turn(ctx, "[Message from session 'other'] the debug build crashes", [])

    all_msgs = read_archive(config, "test-visible-peer-wake")
    assistant = next(m for m in all_msgs if m.get("role") == "assistant")
    assert assistant["source"] == "session_wake"
    assert assistant["source_conv_id"] == "web-testuser-09671d1f"
    assert assistant["source_title"] == "Neighbor session"
    # A substantive answer is not suppressed; attribution rides independently.
    assert "suppress_user_message" not in assistant


# -- Tightened exception handling (#164) ----------------------------------------


@pytest.mark.asyncio
async def test_call_llm_with_events_cancel_suppresses_cancelled_error(ctx, caplog):
    """When the turn is cancelled while the LLM call is in flight, the LLM
    task's CancelledError is suppressed and the caller gets the standard
    'cancelled' response — no error is logged for the expected path."""
    ctx.config.llm.streaming = False
    ctx.cancelled = asyncio.Event()
    ctx.cancelled.set()

    async def blocking_llm(*args, **kwargs):
        await asyncio.Event().wait()  # never completes until cancelled

    with (
        patch("decafclaw.agent.call_llm", new=blocking_llm),
        caplog.at_level(logging.DEBUG, logger="decafclaw.agent"),
    ):
        response = await _call_llm_with_events(ctx, ctx.config, [], [])

    assert response["finish_reason"] == "cancelled"
    assert response["content"] == ""
    records = [r for r in caplog.records if r.name == "decafclaw.agent"]
    assert not [r for r in records if r.levelno >= logging.ERROR], (
        "Cancelling the in-flight LLM task is the expected path and must not produce error logs."
    )


@pytest.mark.asyncio
async def test_call_llm_with_events_unexpected_llm_task_exception_logs_error(ctx, caplog):
    """An unexpected (non-CancelledError) failure from the LLM task is logged
    at ERROR with a full traceback instead of being silently swallowed (#164).
    The turn still yields the 'cancelled' response — the failure is surfaced
    in the log, not to the user."""
    ctx.config.llm.streaming = False
    ctx.cancelled = asyncio.Event()
    ctx.cancelled.set()

    async def blowing_llm(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise RuntimeError("simulated LLM failure")

    with (
        patch("decafclaw.agent.call_llm", new=blowing_llm),
        caplog.at_level(logging.DEBUG, logger="decafclaw.agent"),
    ):
        response = await _call_llm_with_events(ctx, ctx.config, [], [])

    assert response["finish_reason"] == "cancelled"
    errors = [r for r in caplog.records if r.name == "decafclaw.agent" and r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "LLM task failed while being cancelled" in errors[0].getMessage()
    # The record must carry the traceback (exc_info), not just the message.
    assert errors[0].exc_info is not None
    assert "simulated LLM failure" in caplog.text


@pytest.mark.asyncio
async def test_handle_widget_input_pause_cancel_suppresses_cancelled_error(ctx):
    """When the turn is cancelled while a widget input is pending, the
    confirm task's CancelledError is suppressed and the pause returns None
    so the outer loop ends the turn cleanly."""
    ctx.cancelled = asyncio.Event()
    ctx.cancelled.set()
    signal = WidgetInputPause(tool_call_id="tc-widget", widget_payload={"widget_type": "test"})

    async def blocking_confirmation(request):
        await asyncio.Event().wait()  # never responds until cancelled

    ctx.request_confirmation = blocking_confirmation

    result = await _handle_widget_input_pause(ctx, signal)
    assert result is None


@pytest.mark.asyncio
async def test_handle_widget_input_pause_unexpected_confirmation_failure_propagates(ctx):
    """A non-CancelledError failure from the confirm task is no longer
    swallowed — the narrow suppress around confirm_task only covers
    asyncio.CancelledError (#164). Before the fix, the broad
    suppress(CancelledError, Exception) here returned None and hid the bug."""
    ctx.cancelled = asyncio.Event()
    ctx.cancelled.set()
    signal = WidgetInputPause(tool_call_id="tc-widget", widget_payload={"widget_type": "test"})

    async def blowing_confirmation(request):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise RuntimeError("simulated confirmation failure")

    ctx.request_confirmation = blowing_confirmation

    with pytest.raises(RuntimeError, match="simulated confirmation failure"):
        await _handle_widget_input_pause(ctx, signal)


# -- Public surface contract test ----------------------------------------------


def test_run_agent_turn_public_surface_unchanged():
    """Lock the public signature so future refactors don't drift the
    contract callers depend on (conversation_manager.py, eval/runner,
    etc.)."""
    import inspect

    sig = inspect.signature(run_agent_turn)
    params = sig.parameters

    assert list(params.keys()) == [
        "ctx",
        "user_message",
        "history",
        "archive_text",
        "attachments",
    ], "Positional/keyword arg order changed"
    assert params["archive_text"].default == "", "archive_text default changed"
    assert params["attachments"].default is None, "attachments default changed"
    assert inspect.iscoroutinefunction(run_agent_turn), "run_agent_turn must remain async"
