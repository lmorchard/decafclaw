"""Tests for ephemeral explanation-only side questions (issue #1141)."""

import asyncio
import base64
import json
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from decafclaw.archive import append_message, read_archive
from decafclaw.config_types import ModelConfig, ProviderConfig
from decafclaw.conversation_manager import (
    SIDE_QUESTION_SYSTEM_PROMPT,
    ConversationManager,
)
from decafclaw.events import EventBus
from decafclaw.http_server import create_app
from decafclaw.web.auth import create_token
from decafclaw.web.conversations import ConversationIndex


@pytest.fixture
def manager(config):
    bus = EventBus()
    return ConversationManager(config, bus)


@pytest.fixture
def http_config(config, monkeypatch, tmp_path):
    config.http.enabled = True
    config.http.secret = "test-secret"
    config.http.host = "127.0.0.1"
    config.http.port = 18881
    config.http.base_url = ""
    monkeypatch.chdir(tmp_path)
    config.agent.data_home = "data"
    config.agent_path.mkdir(parents=True, exist_ok=True)
    config.workspace_path.mkdir(parents=True, exist_ok=True)
    return config


@pytest.fixture
def app(http_config, manager):
    return create_app(http_config, manager.event_bus, manager=manager)


@pytest.fixture
async def client(app, http_config):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        token = create_token(http_config, "testuser")
        resp = await c.post("/api/auth/login", json={"token": token})
        c.cookies = resp.cookies
        yield c


@pytest.mark.asyncio
async def test_side_question_idle_conversation(manager, config):
    conv_id = "test-conv-idle"
    append_message(config, conv_id, {"role": "user", "content": "Initial user request"})
    append_message(config, conv_id, {"role": "assistant", "content": "Assistant completed response"})

    recorded_calls = []

    async def fake_streaming(cfg, messages, tools=None, on_chunk=None, cancel_event=None, model_name=None):
        recorded_calls.append(
            {
                "messages": messages,
                "tools": tools,
                "cancel_event": cancel_event,
                "model_name": model_name,
            }
        )
        if on_chunk:
            await on_chunk("text", "This is an explanation.")
        return {"role": "assistant", "content": "This is an explanation."}

    with patch("decafclaw.conversation_manager.call_llm_streaming", side_effect=fake_streaming):
        result = await manager.run_side_question(conv_id, "What does this mean?")

    assert result["content"] == "This is an explanation."
    assert len(recorded_calls) == 1
    call = recorded_calls[0]
    assert call["tools"] is None

    messages = call["messages"]
    assert messages[0]["role"] == "system"
    assert messages[0]["content"] == SIDE_QUESTION_SYSTEM_PROMPT
    assert messages[1] == {"role": "user", "content": "Initial user request"}
    assert messages[2] == {"role": "assistant", "content": "Assistant completed response"}
    assert messages[3] == {"role": "user", "content": "What does this mean?"}

    # Verify archive was NOT modified (ephemeral)
    archive = read_archive(config, conv_id)
    assert len(archive) == 2
    assert manager.get_activity_status(conv_id) == "idle"


@pytest.mark.asyncio
async def test_side_question_ignores_stale_partial_chunks_when_not_busy(manager, config):
    conv_id = "test-conv-stale-idle"
    state = manager._get_or_create(conv_id)
    state.busy = False
    state.history = [{"role": "user", "content": "Done task"}]
    state.partial_assistant_chunks = ["stale partial chunk"]

    captured_messages = []

    async def fake_streaming(cfg, messages, **kwargs):
        captured_messages.extend(messages)
        return {"role": "assistant", "content": "Clean explanation."}

    with patch("decafclaw.conversation_manager.call_llm_streaming", side_effect=fake_streaming):
        await manager.run_side_question(conv_id, "Explain")

    # Stale chunk must NOT appear in snapshot
    assistant_msgs = [m for m in captured_messages if m.get("role") == "assistant"]
    assert len(assistant_msgs) == 0


@pytest.mark.asyncio
async def test_side_question_during_active_busy_turn(manager, config):
    conv_id = "test-conv-busy"
    state = manager._get_or_create(conv_id)
    state.busy = True
    state.agent_task = asyncio.create_task(asyncio.sleep(10))
    state.cancel_event = asyncio.Event()
    state.history = [{"role": "user", "content": "Long task running"}]

    recorded_calls = []

    async def fake_streaming(cfg, messages, tools=None, on_chunk=None, cancel_event=None, model_name=None):
        recorded_calls.append({"messages": messages, "tools": tools})
        return {"role": "assistant", "content": "The agent is executing step 1."}

    with patch("decafclaw.conversation_manager.call_llm_streaming", side_effect=fake_streaming):
        result = await manager.run_side_question(conv_id, "What are you doing?")

    assert result["content"] == "The agent is executing step 1."
    assert len(recorded_calls) == 1
    # Verify main task remains busy and running
    assert state.busy is True
    assert not state.agent_task.done()
    assert not state.cancel_event.is_set()

    # Clean up background task
    state.agent_task.cancel()
    try:
        await state.agent_task
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_side_question_includes_partial_assistant_streaming_chunks(manager, config):
    conv_id = "test-conv-partial"
    state = manager._get_or_create(conv_id)
    state.busy = True
    state.history = [{"role": "user", "content": "Run analysis"}]
    state.partial_assistant_chunks = ["I am reading ", "the data file now."]
    state.current_iteration_assistant_chunks = ["I am reading ", "the data file now."]

    captured_messages = []

    async def fake_streaming(cfg, messages, **kwargs):
        captured_messages.extend(messages)
        return {"role": "assistant", "content": "It is reading the data file."}

    with patch("decafclaw.conversation_manager.call_llm_streaming", side_effect=fake_streaming):
        await manager.run_side_question(conv_id, "What file?")

    # Verify partial assistant content is included in snapshot
    assistant_msgs = [m for m in captured_messages if m.get("role") == "assistant"]
    assert len(assistant_msgs) == 1
    assert assistant_msgs[0]["content"] == "I am reading the data file now."


@pytest.mark.asyncio
async def test_side_question_multi_iteration_turn_only_appends_uncommitted_chunks(manager, config):
    conv_id = "test-conv-multi-iter"
    state = manager._get_or_create(conv_id)
    state.busy = True
    # Committed from iteration 1:
    state.history = [
        {"role": "user", "content": "Analyze code"},
        {
            "role": "assistant",
            "content": "Analyzing...",
            "tool_calls": [{"function": {"name": "read_file", "arguments": '{"path": "foo.py"}'}}],
        },
        {"role": "tool", "name": "read_file", "content": "def foo(): pass"},
    ]
    # partial_assistant_chunks accumulated across the turn:
    state.partial_assistant_chunks = ["Analyzing...", "Now compiling."]
    # But current_iteration_assistant_chunks only has the uncommitted text:
    state.current_iteration_assistant_chunks = ["Now compiling."]

    captured_messages = []

    async def fake_streaming(cfg, messages, **kwargs):
        captured_messages.extend(messages)
        return {"role": "assistant", "content": "Compiling."}

    with patch("decafclaw.conversation_manager.call_llm_streaming", side_effect=fake_streaming):
        await manager.run_side_question(conv_id, "Status?")

    assistant_msgs = [m for m in captured_messages if m["role"] == "assistant"]
    assert len(assistant_msgs) == 2
    assert "Now compiling." in assistant_msgs[1]["content"]
    assert "Analyzing..." not in assistant_msgs[1]["content"]


@pytest.mark.asyncio
async def test_side_question_retains_streaming_text_during_tool_calls_prior_to_archive(manager, config):
    conv_id = "test-conv-tool-call-streaming"
    state = manager._get_or_create(conv_id)
    state.busy = True
    state.history = [{"role": "user", "content": "Search for files"}]

    # Simulate streaming text followed by tool_call_start
    # Note: on_stream_chunk appends to current_iteration_assistant_chunks
    # and tool_call_start does NOT clear it.
    state.current_iteration_assistant_chunks = ["Searching for matching files now."]

    captured_messages = []

    async def fake_streaming(cfg, messages, **kwargs):
        captured_messages.extend(messages)
        return {"role": "assistant", "content": "Explanation response"}

    with patch("decafclaw.conversation_manager.call_llm_streaming", side_effect=fake_streaming):
        await manager.run_side_question(conv_id, "What are you searching?")

    assistant_msgs = [m for m in captured_messages if m["role"] == "assistant"]
    assert len(assistant_msgs) == 1
    assert "Searching for matching files now." in assistant_msgs[0]["content"]

    # Now simulate committing the assistant message to history and archiving
    state.history.append({"role": "assistant", "content": "Searching for matching files now."})
    manager.note_assistant_archived(conv_id, has_content=True)

    # current_iteration_assistant_chunks should now be cleared
    assert state.current_iteration_assistant_chunks == []

    # And subsequent side questions see it from history without duplication
    captured_messages.clear()
    with patch("decafclaw.conversation_manager.call_llm_streaming", side_effect=fake_streaming):
        await manager.run_side_question(conv_id, "What are you searching?")

    assistant_msgs = [m for m in captured_messages if m["role"] == "assistant"]
    assert len(assistant_msgs) == 1
    assert "Searching for matching files now." in assistant_msgs[0]["content"]


@pytest.mark.asyncio
async def test_side_question_preserves_attachment_metadata(manager, config):
    conv_id = "test-conv-attachments"
    state = manager._get_or_create(conv_id)
    state.history = [
        {
            "role": "user",
            "content": "Look at this screenshot",
            "attachments": [
                {
                    "filename": "screenshot.png",
                    "path": "attachments/screenshot.png",
                    "mime_type": "image/png",
                }
            ],
        }
    ]

    captured_messages = []

    async def fake_streaming(cfg, messages, **kwargs):
        captured_messages.extend(messages)
        return {"role": "assistant", "content": "I see the screenshot."}

    with patch("decafclaw.conversation_manager.call_llm_streaming", side_effect=fake_streaming):
        await manager.run_side_question(conv_id, "What is in the image?")

    user_msgs = [m for m in captured_messages if m["role"] == "user"]
    assert len(user_msgs) == 2
    assert "attachments" in user_msgs[0] or "screenshot.png" in str(user_msgs[0])


@pytest.mark.asyncio
async def test_side_question_strips_tools_and_reformats_tool_calls(manager, config):
    conv_id = "test-conv-tools"
    state = manager._get_or_create(conv_id)
    state.history = [
        {"role": "user", "content": "Deploy app"},
        {
            "role": "assistant",
            "content": "Deploying now.",
            "tool_calls": [
                {
                    "function": {
                        "name": "run_shell_command",
                        "arguments": '{"command": "make deploy"}',
                    }
                }
            ],
        },
        {
            "role": "tool",
            "name": "run_shell_command",
            "tool_call_id": "call-1",
            "content": "Deployed version 1.2.3",
        },
        {"role": "vault_retrieval", "content": "Retrieved deployment notes"},
    ]

    captured_messages = []
    captured_tools = "not-none"

    async def fake_streaming(cfg, messages, tools=None, **kwargs):
        nonlocal captured_tools
        captured_messages.extend(messages)
        captured_tools = tools
        return {"role": "assistant", "content": "make deploy runs the deployment Makefile target."}

    with patch("decafclaw.conversation_manager.call_llm_streaming", side_effect=fake_streaming):
        await manager.run_side_question(conv_id, "What is make deploy?")

    assert captured_tools is None
    # No tool_calls or role="tool" in messages
    for msg in captured_messages:
        assert "tool_calls" not in msg
        assert msg["role"] in ("system", "user", "assistant")

    # Assistant message has the tool call formatted as readable text
    assistant_msgs = [m for m in captured_messages if m["role"] == "assistant"]
    assert "Deploying now." in assistant_msgs[0]["content"]
    assert "[Tool call: run_shell_command(" in assistant_msgs[0]["content"]

    # Tool message was converted to user message
    user_msgs = [m for m in captured_messages if m["role"] == "user"]
    assert any("[Tool result: run_shell_command]" in m["content"] for m in user_msgs)
    assert any("Deployed version 1.2.3" in m["content"] for m in user_msgs)


@pytest.mark.asyncio
async def test_side_question_side_history_followup(manager, config):
    conv_id = "test-conv-followup"
    state = manager._get_or_create(conv_id)
    state.history = [{"role": "user", "content": "Main prompt"}]

    captured_messages = []

    async def fake_streaming(cfg, messages, **kwargs):
        captured_messages.extend(messages)
        return {"role": "assistant", "content": "Second answer"}

    side_history = [
        {"role": "user", "content": "Side Q1"},
        {"role": "assistant", "content": "Side A1"},
    ]

    with patch("decafclaw.conversation_manager.call_llm_streaming", side_effect=fake_streaming):
        await manager.run_side_question(
            conv_id,
            "Side Q2 follow-up",
            side_history=side_history,
        )

    # Check side history and question order
    assert captured_messages[-3] == {"role": "user", "content": "Side Q1"}
    assert captured_messages[-2] == {"role": "assistant", "content": "Side A1"}
    assert captured_messages[-1] == {"role": "user", "content": "Side Q2 follow-up"}


@pytest.mark.asyncio
async def test_independent_cancellation(manager, config):
    conv_id = "test-conv-cancel"
    state = manager._get_or_create(conv_id)
    state.busy = True
    main_cancel = asyncio.Event()
    state.cancel_event = main_cancel
    state.agent_task = asyncio.create_task(asyncio.sleep(10))

    side_cancel = asyncio.Event()

    async def fake_streaming(cfg, messages, cancel_event=None, **kwargs):
        assert cancel_event is side_cancel
        # Simulate cancellation during streaming
        side_cancel.set()
        return {"role": "assistant", "content": "Partial"}

    with patch("decafclaw.conversation_manager.call_llm_streaming", side_effect=fake_streaming):
        await manager.run_side_question(conv_id, "Question", cancel_event=side_cancel)

    # Side question cancellation does NOT cancel main task
    assert not main_cancel.is_set()
    assert state.busy is True
    assert not state.agent_task.done()

    # Cancelling main task does NOT touch side question
    another_side_cancel = asyncio.Event()
    await manager.cancel_turn(conv_id)
    assert main_cancel.is_set()
    assert not another_side_cancel.is_set()

    # Clean up
    state.agent_task.cancel()
    try:
        await state.agent_task
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_side_question_http_endpoint_sse(client, http_config, manager):
    index = ConversationIndex(http_config)
    conv = index.create("testuser", title="Test Conversation")
    conv_id = conv.conv_id

    async def fake_streaming(cfg, messages, on_chunk=None, **kwargs):
        if on_chunk:
            await on_chunk("text", "Chunk 1 ")
            await on_chunk("text", "Chunk 2")
        return {"role": "assistant", "content": "Chunk 1 Chunk 2"}

    with patch("decafclaw.conversation_manager.call_llm_streaming", side_effect=fake_streaming):
        response = await client.post(
            f"/api/conversations/{conv_id}/side-question",
            json={"question": "Explain this test"},
        )

    assert response.status_code == 200
    assert "text/event-stream" in response.headers.get("content-type", "")

    # Parse SSE text
    lines = response.text.split("\n")
    events = []
    current_event = None
    for line in lines:
        if line.startswith("event:"):
            current_event = line.split(":", 1)[1].strip()
        elif line.startswith("data:") and current_event:
            data = json.loads(line.split(":", 1)[1].strip())
            events.append((current_event, data))
            current_event = None

    chunk_events = [e for e in events if e[0] == "chunk"]
    done_events = [e for e in events if e[0] == "done"]

    assert len(chunk_events) >= 1
    assert len(done_events) == 1
    assert done_events[0][1]["text"] == "Chunk 1 Chunk 2"


@pytest.mark.asyncio
async def test_side_question_http_endpoint_auth_and_validation(client, http_config):
    # Missing conversation
    resp = await client.post("/api/conversations/nonexistent/side-question", json={"question": "hello"})
    assert resp.status_code == 404

    # Existing conversation belonging to user
    index = ConversationIndex(http_config)
    conv = index.create("testuser", title="Test")

    # Missing question
    resp = await client.post(f"/api/conversations/{conv.conv_id}/side-question", json={})
    assert resp.status_code == 400

    # Unknown model
    resp = await client.post(
        f"/api/conversations/{conv.conv_id}/side-question",
        json={"question": "hello", "model": "nonexistent-model-xyz"},
    )
    assert resp.status_code == 400

    # Non-dict json body (Finding 3)
    resp = await client.post(
        f"/api/conversations/{conv.conv_id}/side-question",
        json=["not", "a", "dict"],
    )
    assert resp.status_code == 400
    # Invalid non-list side_history type
    resp = await client.post(
        f"/api/conversations/{conv.conv_id}/side-question",
        json={"question": "hello", "side_history": "invalid-string"},
    )
    assert resp.status_code == 400

    # Invalid side_history item type
    resp = await client.post(
        f"/api/conversations/{conv.conv_id}/side-question",
        json={"question": "hello", "side_history": [123]},
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_side_question_http_endpoint_cancel(client, http_config, manager):
    index = ConversationIndex(http_config)
    conv = index.create("testuser", title="Test")
    conv_id = conv.conv_id

    state = manager._get_or_create(conv_id)
    side_cancel = asyncio.Event()
    state.active_side_questions.add(side_cancel)

    resp = await client.post(f"/api/conversations/{conv_id}/side-question/cancel")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert side_cancel.is_set()

    # Cancel for nonexistent conversation returns 404
    resp_nonexistent = await client.post("/api/conversations/nonexistent/side-question/cancel")
    assert resp_nonexistent.status_code == 404


# -- Spawn a conversation from a side exchange (#2196) -------------------------


@pytest.mark.asyncio
async def test_spawn_side_question_seeds_exchange_with_provenance(client, http_config):
    from decafclaw.web.conversation_spawn import side_question_provenance_note

    index = ConversationIndex(http_config)
    conv = index.create("testuser", title="Parent Conversation")
    append_message(http_config, conv.conv_id, {"role": "user", "content": "parent question"})
    append_message(http_config, conv.conv_id, {"role": "assistant", "content": "parent answer"})

    resp = await client.post(
        f"/api/conversations/{conv.conv_id}/side-question/spawn",
        json={"question": "What does this mean?", "answer": "It means this."},
    )
    assert resp.status_code == 201
    body = resp.json()
    new_id = body["conv_id"]
    assert new_id and new_id != conv.conv_id

    # The new conversation is seeded with exactly the side exchange plus the
    # provenance note citing the parent (issue #2196, option 1).
    archive = read_archive(http_config, new_id)
    assert [m["role"] for m in archive] == ["system", "user", "assistant"]
    assert archive[0]["content"] == side_question_provenance_note(conv.conv_id)
    assert f"conv://{conv.conv_id}" in archive[0]["content"]
    assert archive[1]["content"] == "What does this mean?"
    assert archive[2]["content"] == "It means this."

    # The parent conversation is untouched (spawning is not a fork).
    assert len(read_archive(http_config, conv.conv_id)) == 2


@pytest.mark.asyncio
async def test_spawn_side_question_seeds_full_side_history(client, http_config):
    """#2318: a multi-turn side_history seeds every exchange, in order.

    The drawer clicks "Start new conversation" on one assistant answer, but
    the spawned conversation must carry the whole side thread up to that
    answer — not just the last question/answer pair.
    """
    from decafclaw.web.conversation_spawn import side_question_provenance_note

    index = ConversationIndex(http_config)
    conv = index.create("testuser", title="Parent Conversation")
    append_message(http_config, conv.conv_id, {"role": "user", "content": "parent question"})
    append_message(http_config, conv.conv_id, {"role": "assistant", "content": "parent answer"})

    resp = await client.post(
        f"/api/conversations/{conv.conv_id}/side-question/spawn",
        json={
            "side_history": [
                {"role": "user", "content": "Side Q1"},
                {"role": "assistant", "content": "Side A1"},
                {"role": "user", "content": "Side Q2"},
                {"role": "assistant", "content": "Side A2"},
            ]
        },
    )
    assert resp.status_code == 201
    new_id = resp.json()["conv_id"]

    archive = read_archive(http_config, new_id)
    assert [m["role"] for m in archive] == ["system", "user", "assistant", "user", "assistant"]
    assert archive[0]["content"] == side_question_provenance_note(conv.conv_id)
    assert [m["content"] for m in archive[1:]] == ["Side Q1", "Side A1", "Side Q2", "Side A2"]

    # The lightweight #2196 boundary holds: parent archive messages are not copied.
    parent_archive = read_archive(http_config, conv.conv_id)
    assert [m["content"] for m in parent_archive] == ["parent question", "parent answer"]

    # The title falls back to the latest user question in the seeded history.
    meta = ConversationIndex(http_config).get(new_id)
    assert meta is not None
    assert meta.title == "Side Q2"


@pytest.mark.asyncio
async def test_spawn_side_question_records_parent_link_metadata(client, http_config):
    """#2318: the provenance note carries parent_conv_id metadata so the
    spawned conversation can render a visible, clickable return link."""
    index = ConversationIndex(http_config)
    conv = index.create("testuser", title="Parent")

    resp = await client.post(
        f"/api/conversations/{conv.conv_id}/side-question/spawn",
        json={"question": "Seed me", "answer": "Done."},
    )
    assert resp.status_code == 201
    archive = read_archive(http_config, resp.json()["conv_id"])
    assert archive[0]["role"] == "system"
    assert archive[0]["parent_conv_id"] == conv.conv_id
    assert f"conv://{conv.conv_id}" in archive[0]["content"]


@pytest.mark.asyncio
async def test_spawn_side_question_question_and_answer_still_backward_compatible(client, http_config):
    """#2318: direct API callers keeping the single {question, answer} shape
    seed exactly the legacy exchange."""
    from decafclaw.web.conversation_spawn import side_question_provenance_note

    index = ConversationIndex(http_config)
    conv = index.create("testuser", title="Parent")

    resp = await client.post(
        f"/api/conversations/{conv.conv_id}/side-question/spawn",
        json={"question": "Legacy call", "answer": "Legacy answer"},
    )
    assert resp.status_code == 201
    archive = read_archive(http_config, resp.json()["conv_id"])
    assert [m["role"] for m in archive] == ["system", "user", "assistant"]
    assert archive[0]["content"] == side_question_provenance_note(conv.conv_id)
    assert archive[1]["content"] == "Legacy call"
    assert archive[2]["content"] == "Legacy answer"


@pytest.mark.asyncio
async def test_spawn_side_question_rejects_history_without_question(client, http_config):
    """#2318: neither a question nor a non-empty side_history is still a 400,
    and malformed side_history entries are rejected like SideQuestionRequest's."""
    index = ConversationIndex(http_config)
    conv = index.create("testuser", title="Parent")
    url = f"/api/conversations/{conv.conv_id}/side-question/spawn"

    resp = await client.post(url, json={"side_history": []})
    assert resp.status_code == 400

    resp = await client.post(url, json={"side_history": [{"role": "tool", "content": "x"}], "question": ""})
    assert resp.status_code == 400

    resp = await client.post(url, json={"side_history": [123]})
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_spawn_side_question_answer_optional(client, http_config):
    index = ConversationIndex(http_config)
    conv = index.create("testuser", title="Parent")

    resp = await client.post(
        f"/api/conversations/{conv.conv_id}/side-question/spawn",
        json={"question": "Only a question so far"},
    )
    assert resp.status_code == 201
    archive = read_archive(http_config, resp.json()["conv_id"])
    assert [m["role"] for m in archive] == ["system", "user"]
    assert archive[1]["content"] == "Only a question so far"


@pytest.mark.asyncio
async def test_spawn_side_question_title_defaults_to_question(client, http_config):
    index = ConversationIndex(http_config)
    conv = index.create("testuser", title="Parent")

    resp = await client.post(
        f"/api/conversations/{conv.conv_id}/side-question/spawn",
        json={"question": "  What   does\nthis mean?  ", "answer": "Sure."},
    )
    assert resp.status_code == 201
    meta = ConversationIndex(http_config).get(resp.json()["conv_id"])
    assert meta is not None
    # Whitespace collapsed, like the websocket transport's first-message titling.
    assert meta.title == "What does this mean?"


@pytest.mark.asyncio
async def test_spawn_side_question_inherits_parent_folder(client, http_config):
    from decafclaw.web.conversation_folders import ConversationFolderIndex

    index = ConversationIndex(http_config)
    conv = index.create("testuser", title="Parent")
    folder_index = ConversationFolderIndex(http_config, "testuser")
    ok, _err = await folder_index.create_folder("Spawned Work")
    assert ok
    ok, _err = await folder_index.set_folder(conv.conv_id, "Spawned Work")
    assert ok

    resp = await client.post(
        f"/api/conversations/{conv.conv_id}/side-question/spawn",
        json={"question": "Seed me next to the parent", "answer": "Done."},
    )
    assert resp.status_code == 201
    assert resp.json().get("folder") == "Spawned Work"
    assert await folder_index.get_folder(resp.json()["conv_id"]) == "Spawned Work"


@pytest.mark.asyncio
async def test_spawn_side_question_auth_and_validation(client, http_config):
    # Unknown or unreadable parent conversation
    resp = await client.post(
        "/api/conversations/nonexistent/side-question/spawn",
        json={"question": "hello"},
    )
    assert resp.status_code == 404

    index = ConversationIndex(http_config)
    conv = index.create("testuser", title="Test")

    # Missing question
    resp = await client.post(f"/api/conversations/{conv.conv_id}/side-question/spawn", json={})
    assert resp.status_code == 400

    # Blank question
    resp = await client.post(
        f"/api/conversations/{conv.conv_id}/side-question/spawn",
        json={"question": "   "},
    )
    assert resp.status_code == 400

    # Non-dict json body
    resp = await client.post(
        f"/api/conversations/{conv.conv_id}/side-question/spawn",
        json=["not", "a", "dict"],
    )
    assert resp.status_code == 400

    # Wrong field types
    resp = await client.post(
        f"/api/conversations/{conv.conv_id}/side-question/spawn",
        json={"question": 42},
    )
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Tool-result images on side questions (#2742)
# ---------------------------------------------------------------------------

PNG_HEADER = b"\x89PNG\r\n\x1a\n"
PNG_DATA = PNG_HEADER + b"fake screenshot bytes"


def _vision_config(config, *, supports_vision: bool = True):
    """Give the test config a vision (or non-vision) model so ``apply_image_budget``
    resolves provider limits and ``supports_vision`` instead of failing open."""
    config.providers = {"v": ProviderConfig(type="vertex", project="p")}
    config.model_configs = {
        "m": ModelConfig(provider="v", model="gemini-2.5-flash", supports_vision=supports_vision),
    }
    config.default_model = "m"
    return config


def _write_tool_png(config, name: str) -> str:
    """Write a PNG into the agent workspace and return its relative path."""
    rel = f"sessions/test-conv/uploads/{name}"
    path = config.workspace_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(PNG_DATA)
    return rel


def _tool_image_row(call_id: str, name: str, text: str, rel: str, filename: str) -> dict:
    return {
        "role": "tool",
        "tool_call_id": call_id,
        "name": name,
        "content": text,
        "media": [
            {
                "type": "image",
                "filename": filename,
                "content_type": "image/png",
                "path": rel,
                "size": len(PNG_DATA),
            }
        ],
    }


def _image_parts(message: dict) -> list[dict]:
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [p for p in content if isinstance(p, dict) and p.get("type") == "image_url"]


def _notice_texts(message: dict) -> list[str]:
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [
        p["text"]
        for p in content
        if isinstance(p, dict) and p.get("type") == "text" and p.get("text", "").startswith("[image omitted:")
    ]


async def _capture_side_question(manager, conv_id: str, question: str) -> list[dict]:
    """Run a side question with the LLM call stubbed; return the outbound messages."""
    captured: list[dict] = []

    async def fake_streaming(cfg, messages, **kwargs):
        captured.extend(messages)
        return {"role": "assistant", "content": "I see the screenshot."}

    with patch("decafclaw.conversation_manager.call_llm_streaming", side_effect=fake_streaming):
        await manager.run_side_question(conv_id, question)
    return captured


@pytest.mark.asyncio
async def test_side_question_forwards_tool_result_image(manager, config):
    """#2742 — a tool-result image archived on ``media`` reaches the model on a
    side question as inline image bytes, on a provider-safe user row."""
    _vision_config(config)
    conv_id = "test-conv-tool-image"
    state = manager._get_or_create(conv_id)
    rel = _write_tool_png(config, "shot-1.png")
    state.history = [
        {"role": "user", "content": "Take a screenshot"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "screenshot", "arguments": "{}"}}],
        },
        _tool_image_row("call_1", "screenshot", "Screenshot taken.", rel, "shot-1.png"),
    ]

    captured = await _capture_side_question(manager, conv_id, "What do you see?")

    # No orphan tool rows or archive-only keys reach the provider.
    for msg in captured:
        assert msg["role"] in ("system", "user", "assistant")
        assert "media" not in msg
        assert "tool_call_id" not in msg

    # The tool result becomes a user row carrying the image inline.
    multimodal = [m for m in captured if m["role"] == "user" and isinstance(m.get("content"), list)]
    assert len(multimodal) == 1
    parts = multimodal[0]["content"]
    assert any(p.get("type") == "text" and p["text"] == "[Tool result: screenshot]: Screenshot taken." for p in parts)
    images = _image_parts(multimodal[0])
    assert len(images) == 1
    url = images[0]["image_url"]["url"]
    assert url.startswith("data:image/png;base64,")
    assert base64.b64decode(url.split(",", 1)[1]) == PNG_DATA


@pytest.mark.asyncio
async def test_side_question_tool_image_vision_unsupported_becomes_notice(manager, config):
    """#2742 — a model without vision support gets an omission notice, not image bytes."""
    _vision_config(config, supports_vision=False)
    conv_id = "test-conv-tool-image-novision"
    state = manager._get_or_create(conv_id)
    rel = _write_tool_png(config, "shot-1.png")
    state.history = [
        {"role": "user", "content": "Take a screenshot"},
        _tool_image_row("call_1", "screenshot", "Screenshot taken.", rel, "shot-1.png"),
    ]

    captured = await _capture_side_question(manager, conv_id, "What do you see?")

    multimodal = [m for m in captured if m["role"] == "user" and isinstance(m.get("content"), list)]
    assert len(multimodal) == 1
    assert _image_parts(multimodal[0]) == []
    notices = _notice_texts(multimodal[0])
    assert len(notices) == 1
    assert notices[0].startswith("[image omitted:")


@pytest.mark.asyncio
async def test_side_question_tool_image_retention_applies(manager, config):
    """#2742 — ``image_budget.tool_result_max_images`` retention applies to side
    questions: only the newest tool frame is inlined, older ones become notices."""
    _vision_config(config)
    config.image_budget.tool_result_max_images = 1
    conv_id = "test-conv-tool-image-retention"
    state = manager._get_or_create(conv_id)
    rel0 = _write_tool_png(config, "shot-0.png")
    rel1 = _write_tool_png(config, "shot-1.png")
    state.history = [
        {"role": "user", "content": "Take two screenshots"},
        _tool_image_row("call_0", "screenshot", "Screenshot 0.", rel0, "shot-0.png"),
        _tool_image_row("call_1", "screenshot", "Screenshot 1.", rel1, "shot-1.png"),
    ]

    captured = await _capture_side_question(manager, conv_id, "What do you see?")

    multimodal = [m for m in captured if m["role"] == "user" and isinstance(m.get("content"), list)]
    assert len(multimodal) == 2
    # Oldest frame evicted with the retention notice; newest frame kept.
    assert _notice_texts(multimodal[0]) == ["[image omitted: tool-result retention (shot-0.png)]"]
    assert _image_parts(multimodal[0]) == []
    images = _image_parts(multimodal[1])
    assert len(images) == 1
    assert images[0]["image_url"]["url"].startswith("data:image/png;base64,")
