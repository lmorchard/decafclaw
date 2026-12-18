"""Tool-call argument parsing, JSON repair, and cancel-scope isolation.

Two layers are covered:

- ``decafclaw.json_repair.repair_json`` — deterministic, syntax-only repair
  of malformed LLM JSON, with an explicit failure mode when repair is not
  possible.
- ``decafclaw.tool_execution.execute_single_tool`` — valid arguments pass
  through ``json.loads`` unchanged, malformed arguments get one repair pass,
  and irreparable arguments produce an error ToolResult instead of silently
  executing the tool with empty arguments.

Cancel-scope isolation for anyio-based tools (issue #324):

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
import logging
from unittest.mock import AsyncMock, patch

import anyio
import pytest

from decafclaw.json_repair import JSONRepairError, repair_json
from decafclaw.media import ToolResult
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


def _tc(arguments, name="test_tool", call_id="call_repair"):
    return {"id": call_id, "function": {"name": name, "arguments": arguments}}


# --- repair_json: valid JSON passes through -------------------------------


def test_valid_json_passes_through_unchanged():
    raw = '{"query": "hello", "limit": 5}'
    assert repair_json(raw) == json.loads(raw)


def test_valid_json_with_apostrophe_is_untouched():
    # An apostrophe inside a double-quoted string must not trigger the
    # single-quote repair path.
    raw = '{"text": "it\'s here"}'
    assert repair_json(raw) == {"text": "it's here"}


# --- repair_json: trailing commas -----------------------------------------


def test_repair_trailing_comma_in_object():
    assert repair_json('{"query": "hello", "limit": 5,}') == {"query": "hello", "limit": 5}


def test_repair_trailing_comma_in_array():
    assert repair_json('["a", "b",]') == ["a", "b"]


def test_repair_trailing_comma_with_whitespace_before_closer():
    assert repair_json('{"query": "hello",\n  }') == {"query": "hello"}


# --- repair_json: single quotes -------------------------------------------


def test_repair_single_quotes():
    assert repair_json("{'query': 'hello'}") == {"query": "hello"}


def test_repair_single_quoted_string_containing_double_quotes():
    assert repair_json("""{'text': 'say "hi"'""") == {"text": 'say "hi"'}


def test_repair_single_quoted_escaped_apostrophe():
    assert repair_json(r"{'text': 'it\'s here'}") == {"text": "it's here"}


def test_repair_single_quoted_windows_path_keeps_backslashes():
    # A lone backslash is not a valid JSON escape; repair must keep the
    # content parseable instead of dropping or failing on it.
    assert repair_json(r"{'path': 'C:\Users\test'}") == {"path": r"C:\Users\test"}


# --- repair_json: unescaped control characters ----------------------------


def test_repair_raw_newline_inside_string():
    raw = '{"text": "line1\nline2"}'
    assert repair_json(raw) == {"text": "line1\nline2"}


def test_repair_raw_tab_inside_string():
    raw = '{"text": "col1\tcol2"}'
    assert repair_json(raw) == {"text": "col1\tcol2"}


# --- repair_json: missing closing brackets/braces -------------------------


def test_repair_unclosed_brace():
    assert repair_json('{"query": "hello"') == {"query": "hello"}


def test_repair_unclosed_nested_brackets():
    assert repair_json('{"args": ["a", "b"') == {"args": ["a", "b"]}


def test_repair_bare_open_brace():
    assert repair_json("{") == {}


def test_repair_truncated_string_is_closed_not_invented():
    # Closing an unterminated string is a syntax fix only: the body stays
    # truncated, never semantically reconstructed.
    assert repair_json('{"command": "echo hel') == {"command": "echo hel"}


# --- repair_json: irreparable input ---------------------------------------


def test_repair_irreparable_plain_text_raises():
    with pytest.raises(JSONRepairError):
        repair_json("not json at all")


def test_repair_irreparable_missing_value_raises():
    with pytest.raises(JSONRepairError):
        repair_json('{"query": }')


def test_repair_irreparable_is_value_error_subclass():
    # Callers catch ValueError; JSONRepairError must not escape as anything else.
    assert issubclass(JSONRepairError, ValueError)


# --- execute_single_tool: argument parsing boundary ------------------------


async def test_valid_arguments_reach_execute_tool_unchanged(ctx):
    tc = _tc('{"query": "hello", "limit": 5}')
    mock_result = ToolResult(text="ok")
    with patch("decafclaw.tool_execution.execute_tool", new_callable=AsyncMock, return_value=mock_result) as mock_exec:
        tool_msg, _ = await execute_single_tool(ctx, tc, asyncio.Semaphore(1))
    mock_exec.assert_awaited_once()
    assert mock_exec.await_args.args[1] == "test_tool"
    assert mock_exec.await_args.args[2] == {"query": "hello", "limit": 5}
    assert tool_msg["content"] == "ok"


async def test_trailing_comma_arguments_repaired_and_executed(ctx):
    tc = _tc('{"query": "hello",}')
    mock_result = ToolResult(text="ok")
    with patch("decafclaw.tool_execution.execute_tool", new_callable=AsyncMock, return_value=mock_result) as mock_exec:
        tool_msg, _ = await execute_single_tool(ctx, tc, asyncio.Semaphore(1))
    assert mock_exec.await_args.args[2] == {"query": "hello"}
    assert tool_msg["content"] == "ok"


async def test_single_quote_arguments_repaired_and_executed(ctx):
    tc = _tc("{'query': 'hello'}")
    mock_result = ToolResult(text="ok")
    with patch("decafclaw.tool_execution.execute_tool", new_callable=AsyncMock, return_value=mock_result) as mock_exec:
        await execute_single_tool(ctx, tc, asyncio.Semaphore(1))
    assert mock_exec.await_args.args[2] == {"query": "hello"}


async def test_unclosed_brace_arguments_repaired_and_executed(ctx):
    tc = _tc('{"query": "hello"')
    mock_result = ToolResult(text="ok")
    with patch("decafclaw.tool_execution.execute_tool", new_callable=AsyncMock, return_value=mock_result) as mock_exec:
        await execute_single_tool(ctx, tc, asyncio.Semaphore(1))
    assert mock_exec.await_args.args[2] == {"query": "hello"}


async def test_repair_success_logs_debug(ctx, caplog):
    tc = _tc('{"query": "hello",}')
    mock_result = ToolResult(text="ok")
    with caplog.at_level(logging.DEBUG, logger="decafclaw.tool_execution"):
        with patch("decafclaw.tool_execution.execute_tool", new_callable=AsyncMock, return_value=mock_result):
            await execute_single_tool(ctx, tc, asyncio.Semaphore(1))
    assert any("epaired" in r.getMessage() for r in caplog.records), "expected a DEBUG log about repaired arguments"


async def test_irreparable_arguments_return_error_and_skip_execution(ctx):
    tc = _tc("not json at all")
    with patch("decafclaw.tool_execution.execute_tool", new_callable=AsyncMock) as mock_exec:
        tool_msg, _ = await execute_single_tool(ctx, tc, asyncio.Semaphore(1))
    mock_exec.assert_not_awaited()
    assert tool_msg["content"].startswith("[error: malformed JSON arguments for tool test_tool")
    assert tool_msg["is_error"] is True


async def test_repair_failure_logs_error(ctx, caplog):
    tc = _tc("not json at all")
    with caplog.at_level(logging.DEBUG, logger="decafclaw.tool_execution"):
        with patch("decafclaw.tool_execution.execute_tool", new_callable=AsyncMock):
            await execute_single_tool(ctx, tc, asyncio.Semaphore(1))
    assert any(r.levelno >= logging.ERROR and "test_tool" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_tool_result_hook_runs_before_capture_and_archive(ctx):
    """TOOL_RESULT redactions reach context, spill captures, and the archive."""
    from decafclaw.archive import read_archive
    from decafclaw.conversation_paths import conversation_dir
    from decafclaw.events import TurnLifecycle

    secret = "sk-abcdefghijklmnopqrstuvwxyz012345"
    body = ("prefix " * 80) + secret

    async def leaky(_ctx):
        return body

    _register_extra_tool(ctx, "leaky", leaky)
    ctx.config.max_tool_output_bytes = 200

    seen: list[str] = []

    def redact(_ctx, result):
        seen.append(result.text)
        result.text = result.text.replace(secret, "<redacted>")
        return result

    ctx.add_interceptor(TurnLifecycle.TOOL_RESULT, redact)

    tool_msg, _ = await execute_single_tool(
        ctx.fork_for_tool_call("tc-guard"),
        _tool_call("tc-guard", "leaky"),
        asyncio.Semaphore(1),
    )

    assert seen and secret in seen[0]
    assert secret not in tool_msg["content"]

    artifact = conversation_dir(ctx.config, ctx.conv_id) / "tool_outputs" / "tc-guard.txt"
    assert artifact.exists()
    artifact_text = artifact.read_text()
    assert secret not in artifact_text
    assert "<redacted>" in artifact_text

    archived = read_archive(ctx.config, ctx.conv_id)
    assert archived
    assert all(secret not in str(message.get("content", "")) for message in archived)


# --- pre-write safety judge (#530) ------------------------------------------
#
# Opt-in (``reflection.pre_write_safety_judge``): write tools are evaluated
# by a judge model before execution. An ``abort`` verdict returns a synthetic
# error with the critique instead of mutating disk; judge errors fail open.


def _judge_llm_response(verdict: str, critique: str = "") -> dict:
    """A ``call_llm`` response shape carrying a pre-write verdict."""
    return {
        "content": json.dumps({"verdict": verdict, "critique": critique}),
        "usage": {"prompt_tokens": 11, "completion_tokens": 7},
    }


def _workspace_write_tc(content: str = "new content", path: str = "notes.txt", call_id: str = "tc-pw") -> dict:
    return {
        "id": call_id,
        "function": {
            "name": "workspace_write",
            "arguments": json.dumps({"path": path, "content": content}),
        },
    }


async def test_pre_write_judge_proceed_lets_write_execute(ctx):
    """A proceed verdict runs the write tool unchanged (#530)."""
    ctx.config.reflection.pre_write_safety_judge = True
    target = ctx.config.workspace_path / "notes.txt"
    with patch(
        "decafclaw.pre_write_safety.call_llm", new_callable=AsyncMock, return_value=_judge_llm_response("proceed")
    ) as mock_llm:
        tool_msg, end_turn = await execute_single_tool(
            ctx.fork_for_tool_call("tc-pw"), _workspace_write_tc(), asyncio.Semaphore(1)
        )
    mock_llm.assert_awaited_once()
    assert end_turn is False
    assert target.exists()
    assert target.read_text() == "new content"
    assert tool_msg["content"].startswith("Wrote")


async def test_pre_write_judge_abort_blocks_write_before_disk_mutation(ctx):
    """An abort verdict returns the critique as an error and leaves disk untouched."""
    ctx.config.reflection.pre_write_safety_judge = True
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    target = ctx.config.workspace_path / "notes.txt"
    target.write_text("original content")
    critique = "the user asked to edit notes.txt, not overwrite it"
    with patch(
        "decafclaw.pre_write_safety.call_llm",
        new_callable=AsyncMock,
        return_value=_judge_llm_response("abort", critique),
    ) as mock_llm:
        tool_msg, _ = await execute_single_tool(
            ctx.fork_for_tool_call("tc-pw"), _workspace_write_tc(content="clobbered"), asyncio.Semaphore(1)
        )
    mock_llm.assert_awaited_once()
    assert tool_msg["content"].startswith("[error")
    assert "pre-write safety judge" in tool_msg["content"]
    assert critique in tool_msg["content"]
    # The write never reached disk: the pre-existing content survived.
    assert target.read_text() == "original content"


async def test_pre_write_judge_abort_classifies_as_denied_not_error(ctx):
    """A judge abort is a guard denial, not a tool failure (#2395).

    The abort text keeps its legacy ``[error:`` prefix, which would derive
    to ERROR; the explicit ``ToolStatus.DENIED`` on the result is the
    contract consumers read, so telemetry/audit do not count a working
    guard as a broken tool.
    """
    ctx.config.reflection.pre_write_safety_judge = True
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    events: list[dict] = []

    async def _capture(ev):
        events.append(ev)

    ctx.event_bus.subscribe(_capture)
    with patch(
        "decafclaw.pre_write_safety.call_llm",
        new_callable=AsyncMock,
        return_value=_judge_llm_response("abort", "wrong target file"),
    ):
        await execute_single_tool(ctx.fork_for_tool_call("tc-pw"), _workspace_write_tc(), asyncio.Semaphore(1))
    end = next(e for e in events if e.get("type") == "tool_end")
    assert end["status"] == "denied"


async def test_pre_write_judge_fail_open_when_judge_call_raises(ctx):
    """A judge exception must not block the write (fail-open)."""
    ctx.config.reflection.pre_write_safety_judge = True
    target = ctx.config.workspace_path / "notes.txt"
    with patch(
        "decafclaw.pre_write_safety.call_llm", new_callable=AsyncMock, side_effect=RuntimeError("judge unreachable")
    ):
        tool_msg, _ = await execute_single_tool(
            ctx.fork_for_tool_call("tc-pw"), _workspace_write_tc(), asyncio.Semaphore(1)
        )
    assert target.exists()
    assert target.read_text() == "new content"
    assert not tool_msg["content"].startswith("[error")


async def test_pre_write_judge_off_by_default_never_calls_judge(ctx):
    """Without the opt-in flag the write runs and no judge call is made."""
    target = ctx.config.workspace_path / "notes.txt"
    with patch("decafclaw.pre_write_safety.call_llm", new_callable=AsyncMock) as mock_llm:
        tool_msg, _ = await execute_single_tool(
            ctx.fork_for_tool_call("tc-pw"), _workspace_write_tc(), asyncio.Semaphore(1)
        )
    mock_llm.assert_not_awaited()
    assert target.exists()
    assert not tool_msg["content"].startswith("[error")


async def test_pre_write_judge_unparseable_verdict_fails_open(ctx):
    """Unparseable judge output fails open like a judge error does."""
    ctx.config.reflection.pre_write_safety_judge = True
    target = ctx.config.workspace_path / "notes.txt"
    with patch(
        "decafclaw.pre_write_safety.call_llm",
        new_callable=AsyncMock,
        return_value={"content": "I think this is fine?", "usage": {}},
    ):
        tool_msg, _ = await execute_single_tool(
            ctx.fork_for_tool_call("tc-pw"), _workspace_write_tc(), asyncio.Semaphore(1)
        )
    assert target.exists()
    assert not tool_msg["content"].startswith("[error")


async def test_pre_write_judge_confirm_verdict_executes(ctx):
    """confirm executes in this slice — interactive dialogs are out of scope (#530)."""
    ctx.config.reflection.pre_write_safety_judge = True
    target = ctx.config.workspace_path / "notes.txt"
    with patch(
        "decafclaw.pre_write_safety.call_llm",
        new_callable=AsyncMock,
        return_value=_judge_llm_response("confirm", "looks destructive; worth a second look"),
    ):
        tool_msg, _ = await execute_single_tool(
            ctx.fork_for_tool_call("tc-pw"), _workspace_write_tc(), asyncio.Semaphore(1)
        )
    assert target.exists()
    assert not tool_msg["content"].startswith("[error")


async def test_pre_write_judge_prompt_carries_content_and_user_message(ctx):
    """The judge receives the file's current content and the user's latest message."""
    ctx.config.reflection.pre_write_safety_judge = True
    ctx.history = [{"role": "user", "content": "please overwrite the draft file"}]
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    (ctx.config.workspace_path / "notes.txt").write_text("DRAFT: do not ship")
    with patch(
        "decafclaw.pre_write_safety.call_llm", new_callable=AsyncMock, return_value=_judge_llm_response("proceed")
    ) as mock_llm:
        await execute_single_tool(
            ctx.fork_for_tool_call("tc-pw"), _workspace_write_tc(content="shipped"), asyncio.Semaphore(1)
        )
    prompt = mock_llm.await_args.args[1][0]["content"]
    assert "please overwrite the draft file" in prompt
    assert "DRAFT: do not ship" in prompt
    assert "workspace_write" in prompt
    assert "shipped" in prompt


async def test_pre_write_judge_abort_blocks_vault_write(ctx):
    """vault_write is gated too: an abort verdict leaves the page uncreated."""
    from decafclaw.skills.vault.tools import tool_vault_write

    ctx.config.reflection.pre_write_safety_judge = True
    ctx.tools.extra["vault_write"] = tool_vault_write
    page_path = ctx.config.vault_root / "agent" / "Draft.md"
    with patch(
        "decafclaw.pre_write_safety.call_llm",
        new_callable=AsyncMock,
        return_value=_judge_llm_response("abort", "the user asked to update 'Notes', not create 'Draft'"),
    ):
        tc = {
            "id": "tc-vw",
            "function": {
                "name": "vault_write",
                "arguments": json.dumps({"page": "agent/Draft", "content": "# Draft\n\nbody"}),
            },
        }
        tool_msg, _ = await execute_single_tool(ctx.fork_for_tool_call("tc-vw"), tc, asyncio.Semaphore(1))
    assert tool_msg["content"].startswith("[error")
    assert "pre-write safety judge" in tool_msg["content"]
    assert not page_path.exists()
