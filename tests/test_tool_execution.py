"""Cancel-scope isolation for anyio-based tools (issue #324).

An anyio tool that cancels its own internal cancel scope cancels its host
task through anyio's asyncio backend (``task.cancel()``). When that
cancellation is delivered outside the scope — e.g. at the next checkpoint
after the ``with`` block — it escapes the tool and kills the tool task. Tool
execution must isolate that cancellation at the call boundary: convert it to
an error ``ToolResult``, log the failure, and let the agent turn and sibling
tool calls in the same batch survive.
"""

import asyncio
import json
from unittest.mock import patch

import anyio
import pytest

from decafclaw.tool_execution import _run_tool_call_isolated, execute_single_tool, execute_tool_calls


def _register_extra_tool(ctx, name: str, fn):
    """Register a test tool on ctx.tools.extra + extra_definitions."""
    ctx.tools.extra[name] = fn
    ctx.tools.extra_definitions.append(
        {
            "type": "function",
            "function": {
                "name": name,
                "description": f"Fake tool {name}",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    )


def _tool_call(call_id: str, name: str) -> dict:
    return {"id": call_id, "function": {"name": name, "arguments": json.dumps({})}}


async def _self_cancelling_anyio_tool(ctx):
    """An anyio tool that internally cancels its own cancel scope.

    anyio's asyncio backend delivers cancel-scope cancellations as asyncio
    task cancellations (``task.cancel()`` on the scope's host task). When a
    delivery lands outside the scope's absorption window — a cross-task
    scope reference, an MCP shared session, or an anyio version that
    delivers differently — the cancellation escapes the tool and kills the
    tool task, which historically corrupted the caller's scope tracking
    (MCP restart crashes, dev session 2026-03-15-1235).

    This tool cancels its own anyio cancel scope and then forces the
    escaping-delivery shape via the same primitive anyio's backend uses, so
    the test exercises the isolation boundary (#324) against a real
    cancellation that reaches the task boundary instead of being absorbed
    inside the scope.
    """
    with anyio.CancelScope() as scope:
        scope.cancel()  # cancel our own anyio cancel scope
        # Produce the escaping delivery: anyio's backend cancels the host
        # task to deliver a cancel-scope cancellation; here the delivery
        # lands after the scope exits instead of being absorbed inside it.
        asyncio.current_task().cancel()
    await anyio.sleep(0.05)  # the cancellation lands here — outside the scope
    return "this line must never be reached"


@pytest.mark.asyncio
async def test_anyio_cancel_scope_tool_returns_error_result(ctx):
    """A tool that cancels its own anyio scope yields an error ToolResult;
    the turn survives without an unhandled exception."""
    _register_extra_tool(ctx, "self_cancel", _self_cancelling_anyio_tool)
    tool_msg, end_turn = await execute_single_tool(
        ctx.fork_for_tool_call("tc-cancel"),
        _tool_call("tc-cancel", "self_cancel"),
        asyncio.Semaphore(1),
    )
    assert end_turn is False
    assert tool_msg["role"] == "tool"
    assert tool_msg["content"].startswith("[error")
    assert "cancelled internally" in tool_msg["content"]


@pytest.mark.asyncio
async def test_anyio_tool_cancellation_does_not_abort_siblings(ctx):
    """Concurrent sibling tool calls in the same batch complete normally when
    one call's anyio cancel scope leaks cancellation."""
    _register_extra_tool(ctx, "self_cancel", _self_cancelling_anyio_tool)

    completed: list[str] = []

    async def sibling(ctx):
        await asyncio.sleep(0)  # yield so the batch overlaps
        completed.append("sibling")
        return "sibling done"

    _register_extra_tool(ctx, "sibling_a", sibling)
    _register_extra_tool(ctx, "sibling_b", sibling)

    tool_calls = [
        _tool_call("tc-cancel", "self_cancel"),
        _tool_call("tc-a", "sibling_a"),
        _tool_call("tc-b", "sibling_b"),
    ]
    history: list = []
    messages: list = []
    cancelled, end_turn = await execute_tool_calls(ctx, tool_calls, history, messages)

    # The agent turn survives: no cancellation, no unhandled exception.
    assert cancelled is None
    assert end_turn is False
    # All three calls produced tool messages, in original order.
    assert [m["tool_call_id"] for m in history] == ["tc-cancel", "tc-a", "tc-b"]
    assert history[0]["content"].startswith("[error")
    assert "cancelled internally" in history[0]["content"]
    assert history[1]["content"] == "sibling done"
    assert history[2]["content"] == "sibling done"
    assert completed == ["sibling", "sibling"]


@pytest.mark.asyncio
async def test_isolation_converts_cancelled_tool_task_to_error(ctx):
    """Unit-level contract: a tool task that dies from cancellation (the shape
    an anyio cancel-scope leak produces) becomes an error ToolResult."""

    async def dying_tool(call_ctx, fn_name, fn_args):
        # Simulate anyio's asyncio backend cancelling the host task: the
        # cancellation lands at the next checkpoint and kills the task.
        asyncio.current_task().cancel()
        await asyncio.sleep(0.05)
        return "unreachable"

    with patch("decafclaw.tool_execution.execute_tool", side_effect=dying_tool):
        result = await _run_tool_call_isolated(ctx, "dying", {})
    assert result.text.startswith("[error")
    assert "dying" in result.text
    assert "cancelled internally" in result.text


@pytest.mark.asyncio
async def test_external_cancellation_still_propagates_through_isolation(ctx):
    """Isolation must not swallow legitimate cancellation of the calling task
    (turn cancel / steering): the cancellation must reach the existing
    `[cancelled: ...]` handling instead of being contained as an internal
    error result."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_tool(ctx):
        started.set()
        await release.wait()
        return "done"

    _register_extra_tool(ctx, "slow", slow_tool)
    call_ctx = ctx.fork_for_tool_call("tc-slow")
    task = asyncio.create_task(execute_single_tool(call_ctx, _tool_call("tc-slow", "slow"), asyncio.Semaphore(1)))
    await asyncio.wait_for(started.wait(), timeout=2.0)
    task.cancel()
    # The cancellation is delivered to the calling task; the existing
    # handler turns it into a "[cancelled: ...]" result — the isolation
    # boundary must not mask it as an internal error or hang.
    tool_msg, _ = await asyncio.wait_for(task, timeout=2.0)
    assert tool_msg["content"] == "[cancelled: slow]"
    assert not release.is_set()
