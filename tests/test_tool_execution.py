"""Tool-call argument parsing and JSON repair (issue #146).

Two layers are covered:

- ``decafclaw.json_repair.repair_json`` — deterministic, syntax-only repair
  of malformed LLM JSON, with an explicit failure mode when repair is not
  possible.
- ``decafclaw.tool_execution.execute_single_tool`` — valid arguments pass
  through ``json.loads`` unchanged, malformed arguments get one repair pass,
  and irreparable arguments produce an error ToolResult instead of silently
  executing the tool with empty arguments.
"""

import asyncio
import json
import logging
from unittest.mock import AsyncMock, patch

import pytest

from decafclaw.json_repair import JSONRepairError, repair_json
from decafclaw.media import ToolResult
from decafclaw.tool_execution import execute_single_tool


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
