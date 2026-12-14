import asyncio
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from decafclaw.agent import TurnRunner, _Final, _is_context_length_exceeded
from decafclaw.archive import append_message, read_archive
from decafclaw.compaction import compact_history
from decafclaw.conversation_manager import ConversationManager, TurnKind
from decafclaw.events import EventBus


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


def test_is_context_length_exceeded_verbatim_vertex_error():
    # Verbatim Vertex error from issue #2200 evidence
    err = Exception(
        'Vertex API error (400): {"error":{"code":400,"message":'
        '"The input token count exceeds the maximum number of tokens allowed '
        '(1048576); input token count: 1049183.","status":"INVALID_ARGUMENT"}}'
    )
    assert _is_context_length_exceeded(err) is True


def test_is_context_length_exceeded_verbatim_llamacpp_ollama_error():
    # Verbatim llama.cpp / Ollama error from issue #2200 evidence
    err = Exception(
        'LLM API error (400): {"error":{"code":400,"message":'
        '"request (47023 tokens) exceeds the available context size (32768 tokens)"}}'
    )
    assert _is_context_length_exceeded(err) is True


def test_is_context_length_exceeded_httpx_status_error():
    req = httpx.Request("POST", "http://test")
    resp_vertex = httpx.Response(
        400,
        request=req,
        content=b'{"error":{"message":"The input token count exceeds the maximum number of tokens allowed (1048576); input token count: 1048905"}}',
    )
    assert _is_context_length_exceeded(httpx.HTTPStatusError("error", request=req, response=resp_vertex)) is True

    resp_ollama = httpx.Response(
        400,
        request=req,
        content=b'{"error":{"message":"request (47023 tokens) exceeds the available context size (32768 tokens)"}}',
    )
    assert _is_context_length_exceeded(httpx.HTTPStatusError("error", request=req, response=resp_ollama)) is True


def test_is_context_length_exceeded_unrelated_errors():
    assert _is_context_length_exceeded(Exception("Vertex API error (400): Invalid argument name")) is False
    assert _is_context_length_exceeded(Exception("Connection timeout")) is False
    assert _is_context_length_exceeded(Exception("500 Internal Server Error")) is False


@pytest.mark.asyncio
async def test_compact_history_floors_preserve_turns_when_budget_exceeded(ctx, config):
    """When budget is exceeded on a conversation with fewer turns than preserve_turns,
    preserve_turns is floored to 1 so older turns are compacted rather than silently vetoed (#2200)."""
    conv_id = "test-conv-few-turns"
    ctx.conv_id = conv_id
    config.compaction.preserve_turns = 5

    # Seed 3 turns: turn 0, turn 1, turn 2
    append_message(config, conv_id, {"role": "user", "content": "turn 0 user"})
    append_message(config, conv_id, {"role": "assistant", "content": "turn 0 assistant"})
    append_message(config, conv_id, {"role": "user", "content": "turn 1 user"})
    append_message(config, conv_id, {"role": "assistant", "content": "turn 1 assistant"})
    append_message(config, conv_id, {"role": "user", "content": "turn 2 user"})
    append_message(config, conv_id, {"role": "assistant", "content": "turn 2 assistant"})

    history = [
        {"role": "user", "content": "turn 0 user"},
        {"role": "assistant", "content": "turn 0 assistant"},
        {"role": "user", "content": "turn 1 user"},
        {"role": "assistant", "content": "turn 1 assistant"},
        {"role": "user", "content": "turn 2 user"},
        {"role": "assistant", "content": "turn 2 assistant"},
    ]

    mock_response = {
        "content": "Summary of turns 0 and 1",
        "tool_calls": None,
        "role": "assistant",
        "usage": None,
    }
    with patch("decafclaw.context.call_llm", new_callable=AsyncMock, return_value=mock_response):
        result = await compact_history(ctx, history)

    assert result is True
    # The history should now contain 1 summary message + recent turn 2 (2 messages)
    assert len(history) == 3
    assert "[Conversation summary]" in history[0]["content"]
    assert "Summary of turns 0 and 1" in history[0]["content"]
    assert history[1]["content"] == "turn 2 user"
    assert history[2]["content"] == "turn 2 assistant"


@pytest.mark.asyncio
async def test_compact_history_skips_when_only_one_turn(ctx, config):
    """When a conversation has only 1 turn, it cannot be partitioned and skips (#2200)."""
    conv_id = "test-conv-one-turn"
    ctx.conv_id = conv_id
    config.compaction.preserve_turns = 5

    append_message(config, conv_id, {"role": "user", "content": "only turn"})
    append_message(config, conv_id, {"role": "assistant", "content": "only reply"})

    history = [
        {"role": "user", "content": "only turn"},
        {"role": "assistant", "content": "only reply"},
    ]

    result = await compact_history(ctx, history)
    assert result is False


@pytest.mark.asyncio
async def test_pre_flight_budget_check_compacts_before_llm_call(ctx, config, monkeypatch):
    """A turn spanning tool calls whose output causes the request size to exceed
    the compaction threshold must trigger compaction pre-flight before sending
    the request to the LLM (#2200)."""
    config.reflection.enabled = False

    # Turn history has 2 turns
    conv_id = "preflight-conv"
    ctx.conv_id = conv_id
    config.compaction.preserve_turns = 5
    # The awaited sweep child (#2446) makes its own LLM call; this test is
    # about the pre-flight compaction path, not the sweep.
    config.compaction.memory_sweep_enabled = False

    append_message(config, conv_id, {"role": "user", "content": "turn 0"})
    append_message(config, conv_id, {"role": "assistant", "content": "turn 0 reply"})
    append_message(config, conv_id, {"role": "user", "content": "turn 1"})
    append_message(config, conv_id, {"role": "assistant", "content": "turn 1 reply"})

    history = [
        {"role": "user", "content": "turn 0"},
        {"role": "assistant", "content": "turn 0 reply"},
        {"role": "user", "content": "turn 1"},
        {"role": "assistant", "content": "turn 1 reply"},
    ]

    runner = TurnRunner(
        ctx=ctx,
        config=config,
        history=history,
        user_message="turn 2",
        archive_text="",
        attachments=None,
    )
    await runner._compose()

    base_estimate = runner._estimate_upcoming_request_tokens([])
    # Set compaction threshold slightly above the baseline composed tokens
    config.compaction.max_tokens = base_estimate + 2000

    # Pre-flight check before iteration 0: request tokens under threshold
    assert runner._estimate_upcoming_request_tokens([]) < config.compaction.max_tokens

    # Simulate tool iteration: tool output adds ~6000 tokens (> threshold)
    large_tool_output = "x" * 24000  # ~6000 tokens
    tool_msg = {"role": "tool", "content": large_tool_output, "tool_call_id": "call_1"}
    runner.messages.append(tool_msg)
    runner.history.append(tool_msg)
    append_message(config, conv_id, tool_msg)

    # Now estimated tokens exceeds threshold
    est = runner._estimate_upcoming_request_tokens([])
    assert est > config.compaction.max_tokens

    llm_called_with_messages = []

    async def mock_call_llm_with_events(ctx, config, messages, tools, **kwargs):
        llm_called_with_messages.append(list(messages))
        return {"content": "Final answer after compaction", "role": "assistant"}

    monkeypatch.setattr("decafclaw.agent._call_llm_with_events", mock_call_llm_with_events)

    mock_summary_response = {
        "content": "Compacted summary",
        "tool_calls": None,
        "role": "assistant",
        "usage": None,
    }
    with patch("decafclaw.context.call_llm", new_callable=AsyncMock, return_value=mock_summary_response):
        outcome = await runner._run_iteration(1)

    assert isinstance(outcome, _Final)
    # The LLM must have been called with the compacted history, not the oversized messages
    assert len(llm_called_with_messages) == 1
    # Check that compaction happened in history
    assert any("[Conversation summary]" in str(m.get("content")) for m in runner.history)


@pytest.mark.asyncio
async def test_e2e_turn_recovers_from_vertex_overflow_error(manager, config, monkeypatch):
    """When a provider returns a context-length exceeded error (such as Vertex's 1048576 error),
    the turn must catch the error, dynamically lower threshold, compact, and recover (#2200)."""
    conv_id = "test-e2e-overflow"
    config.reflection.enabled = False
    manager.config.reflection.enabled = False
    config.schedules.enabled = False
    manager.config.schedules.enabled = False
    config.compaction.memory_sweep_enabled = False
    manager.config.compaction.memory_sweep_enabled = False
    monkeypatch.setattr("decafclaw.schedules.run_schedule_task", AsyncMock())

    config.compaction.max_tokens = 50000
    manager.config.compaction.max_tokens = 50000

    # Seed some history so compaction has material to compact
    append_message(config, conv_id, {"role": "user", "content": "turn 0 text"})
    append_message(config, conv_id, {"role": "assistant", "content": "turn 0 answer"})
    append_message(config, conv_id, {"role": "user", "content": "turn 1 text"})
    append_message(config, conv_id, {"role": "assistant", "content": "turn 1 answer"})

    call_count = 0

    async def mock_call_llm_with_events(ctx, config, messages, tools, **kwargs):
        nonlocal call_count
        if ctx.conv_id != conv_id:
            return {"content": "ok", "role": "assistant"}
        call_count += 1
        if call_count == 1:
            # Vertex error verbatim
            raise Exception(
                'Vertex API error (400): {"error":{"code":400,"message":'
                '"The input token count exceeds the maximum number of tokens allowed '
                '(1048576); input token count: 1048905.","status":"INVALID_ARGUMENT"}}'
            )
        return {"content": "Recovered response after compaction", "role": "assistant"}

    monkeypatch.setattr("decafclaw.agent._call_llm_with_events", mock_call_llm_with_events)

    mock_summary = {
        "content": "Compacted summary of previous turns",
        "role": "assistant",
        "tool_calls": None,
        "usage": None,
    }
    with patch("decafclaw.context.call_llm", new_callable=AsyncMock, return_value=mock_summary):
        events = []
        manager.subscribe(conv_id, lambda e: events.append(e))
        fut = await manager.enqueue_turn(
            conv_id=conv_id,
            kind=TurnKind.USER,
            prompt="turn 2 request",
            history=[],
        )
        await asyncio.wait_for(fut, timeout=10.0)

    # Turn must recover and complete rather than aborting
    assert call_count == 2
    complete_events = [e for e in events if e.get("type") == "message_complete"]
    assert complete_events
    assert complete_events[-1].get("text") == "Recovered response after compaction"

    # User message must only be archived and delivered once (#2206)
    arch = read_archive(config, conv_id)
    user_msgs = [m for m in arch if m.get("role") == "user" and m.get("content") == "turn 2 request"]
    assert len(user_msgs) == 1


@pytest.mark.asyncio
async def test_over_threshold_turn_compacts_once_and_delivers_user_message_once(manager, config, monkeypatch):
    """An over-threshold turn spanning tool iterations compacts at most once
    and delivers/archives the user message exactly once (#2206)."""
    conv_id = "test-over-threshold-single-delivery"
    config.reflection.enabled = False
    manager.config.reflection.enabled = False
    config.schedules.enabled = False
    manager.config.schedules.enabled = False
    config.compaction.memory_sweep_enabled = False
    manager.config.compaction.memory_sweep_enabled = False
    config.compaction.preserve_turns = 5
    manager.config.compaction.preserve_turns = 5
    config.compaction.max_tokens = 5000
    manager.config.compaction.max_tokens = 5000
    monkeypatch.setattr("decafclaw.schedules.run_schedule_task", AsyncMock())

    # Pre-seed history with 2 prior turns
    append_message(config, conv_id, {"role": "user", "content": "turn 0"})
    append_message(config, conv_id, {"role": "assistant", "content": "turn 0 reply"})
    append_message(config, conv_id, {"role": "user", "content": "turn 1"})
    append_message(config, conv_id, {"role": "assistant", "content": "turn 1 reply"})

    iteration_count = 0

    async def mock_call_llm_with_events(ctx, config, messages, tools, **kwargs):
        nonlocal iteration_count
        if ctx.conv_id != conv_id:
            return {"content": "ok", "role": "assistant"}
        iteration_count += 1
        if iteration_count == 1:
            # Emit tool call that will generate large output exceeding threshold
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "test_tool", "arguments": "{}"}}],
                "usage": {"prompt_tokens": 6000, "completion_tokens": 30, "cached_tokens": 0},
            }
        elif iteration_count == 2:
            # Another tool call
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "test_tool", "arguments": "{}"}}],
                "usage": {"prompt_tokens": 8000, "completion_tokens": 30, "cached_tokens": 0},
            }
        else:
            return {
                "content": "Final answer after iterations",
                "role": "assistant",
                "usage": {"prompt_tokens": 9000, "completion_tokens": 30, "cached_tokens": 0},
            }

    async def mock_execute_tool_calls(ctx, tool_calls, history, messages):
        # Append large tool output (>5000 tokens)
        large_content = "y" * 24000
        for tc in tool_calls:
            t_msg = {"role": "tool", "tool_call_id": tc["id"], "content": large_content}
            history.append(t_msg)
            messages.append(t_msg)
            append_message(config, conv_id, t_msg)
        return None, None

    monkeypatch.setattr("decafclaw.agent._call_llm_with_events", mock_call_llm_with_events)
    monkeypatch.setattr("decafclaw.agent.execute_tool_calls", mock_execute_tool_calls)

    mock_summary = {
        "content": "Compacted summary of prior turns",
        "role": "assistant",
        "tool_calls": None,
        "usage": None,
    }
    with patch("decafclaw.context.call_llm", new_callable=AsyncMock, return_value=mock_summary):
        events = []
        manager.subscribe(conv_id, lambda e: events.append(e))
        fut = await manager.enqueue_turn(
            conv_id=conv_id,
            kind=TurnKind.USER,
            prompt="turn 2 user message",
            history=[],
        )
        await asyncio.wait_for(fut, timeout=10.0)

    # Validate that compaction ran once, user message archived once, final message received
    arch = read_archive(config, conv_id)
    compaction_msgs = [m for m in arch if m.get("role") == "compaction"]
    user_msgs = [m for m in arch if m.get("role") == "user" and m.get("content") == "turn 2 user message"]
    assert len(compaction_msgs) == 1
    assert len(user_msgs) == 1
    complete_events = [e for e in events if e.get("type") == "message_complete"]
    assert len(complete_events) == 1
    assert complete_events[0].get("text") == "Final answer after iterations"


@pytest.mark.asyncio
async def test_pre_flight_estimate_reconciles_with_history_tokens_before(ctx, config, caplog):
    """The pre-flight estimate and history_tokens_before are reconciled for synthetic history,
    and both prompt_tokens and history_tokens are logged at the compaction check (#2206)."""
    from decafclaw.compaction import estimate_history_tokens
    from decafclaw.extensions.compaction import CompactionExtension
    from decafclaw.tools.tool_registry import estimate_tool_tokens

    history = [
        {"role": "user", "content": "turn 0 user text with some words"},
        {
            "role": "assistant",
            "content": "turn 0 response",
            "tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "read", "arguments": '{"path": "a"}'}}
            ],
        },
        {"role": "tool", "content": "file contents line 1\nline 2", "tool_call_id": "t1"},
        {"role": "user", "content": "turn 1 user text"},
        {"role": "assistant", "content": "turn 1 response"},
    ]

    user_message = "turn 2 user query text"
    runner = TurnRunner(
        ctx=ctx,
        config=config,
        history=history,
        user_message=user_message,
        archive_text="",
        attachments=None,
    )
    await runner._compose()

    tools = []
    pre_flight_estimate = runner._estimate_upcoming_request_tokens(tools)
    history_tokens_before = estimate_history_tokens(runner.history)

    # Non-system, non-transient messages in runner.messages match runner.history
    non_system_non_transient = [
        m
        for m in runner.messages
        if m.get("role") in ("user", "assistant", "tool")
        and not (isinstance(m.get("content"), str) and m.get("content", "").startswith("<working_memory>"))
    ]
    assert estimate_history_tokens(non_system_non_transient) == history_tokens_before

    # Overhead breakdown: system prompt, tool definitions, user message, and transient working memory
    system_msgs = [m for m in runner.messages if m.get("role") == "system"]
    system_tokens = estimate_history_tokens(system_msgs)
    tool_tokens = estimate_tool_tokens(tools)
    expected_estimate = history_tokens_before + system_tokens + tool_tokens
    assert abs(pre_flight_estimate - expected_estimate) <= 50

    # Compaction check logs both prompt_tokens and history_tokens at the same moment
    ext = CompactionExtension({}, config)
    with caplog.at_level("INFO"):
        await ext.maybe_compact(ctx, runner.history, pre_flight_estimate)

    assert f"prompt_tokens={pre_flight_estimate}" in caplog.text
    assert f"history_tokens={history_tokens_before}" in caplog.text
