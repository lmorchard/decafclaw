"""Conversation fork from a message anchor (#1581)."""

import pytest
from httpx import ASGITransport, AsyncClient

from decafclaw.archive import append_message, read_archive
from decafclaw.web.conversation_fork import (
    ForkError,
    count_turns,
    fork_conversation,
    latest_model,
    resolve_anchor,
    turn_boundary,
)
from decafclaw.web.conversations import ConversationIndex

# -- Slice helpers -------------------------------------------------------------


def _messages():
    return [
        {"role": "user", "content": "hi", "timestamp": "t1"},
        {"role": "assistant", "content": "calling", "tool_calls": [{"id": "c1"}], "timestamp": "t2"},
        {"role": "tool", "tool_call_id": "c1", "content": "result", "timestamp": "t3"},
        {"role": "assistant", "content": "done", "timestamp": "t4"},
        {"role": "user", "content": "again", "timestamp": "t5"},
    ]


def test_resolve_anchor_by_index_and_timestamp():
    messages = _messages()
    assert resolve_anchor(messages, message_index=3, message_timestamp="") == 3
    assert resolve_anchor(messages, message_index=None, message_timestamp="t3") == 2


@pytest.mark.parametrize(
    "kwargs",
    [
        {"message_index": 9, "message_timestamp": ""},
        {"message_index": -1, "message_timestamp": ""},
        {"message_index": None, "message_timestamp": "missing"},
        {"message_index": None, "message_timestamp": ""},
        {"message_index": True, "message_timestamp": ""},
    ],
)
def test_resolve_anchor_rejects_bad_input(kwargs):
    with pytest.raises(ForkError):
        resolve_anchor(_messages(), **kwargs)


def test_resolve_anchor_rejects_empty_conversation():
    with pytest.raises(ForkError):
        resolve_anchor([], message_index=0, message_timestamp="")


def test_turn_boundary_keeps_plain_assistant():
    messages = _messages()
    assert turn_boundary(messages, 3) == 3


@pytest.mark.parametrize("anchor", [1, 2])
def test_turn_boundary_walks_back_over_tool_sequence(anchor):
    """An assistant with tool calls and its tool result are not safe endings."""
    messages = _messages()
    assert turn_boundary(messages, anchor) == 0


def test_turn_boundary_requires_a_complete_turn():
    messages = [{"role": "tool", "content": "orphan"}]
    with pytest.raises(ForkError):
        turn_boundary(messages, 0)


def test_count_turns_and_latest_model():
    messages = _messages()
    assert count_turns(messages) == 2
    assert latest_model(messages) == ""
    assert latest_model([{"role": "model", "content": "a"}, {"role": "model", "content": "b"}]) == "b"


def test_fork_conversation_slices_and_titles(config):
    config.agent_path.mkdir(parents=True, exist_ok=True)
    config.workspace_path.mkdir(parents=True, exist_ok=True)
    index = ConversationIndex(config)
    source = index.create("alice", "Original")
    for message in _messages():
        append_message(config, source.conv_id, message)
    append_message(config, source.conv_id, {"role": "model", "content": "some-model", "timestamp": "t6"})

    conv, model = fork_conversation(config, index, "alice", source.conv_id, message_timestamp="t4")

    assert conv.conv_id != source.conv_id
    assert conv.title == "Fork of Original (turn 1)"
    assert conv.custom_title is True
    assert model == ""
    forked = read_archive(config, conv.conv_id)
    assert [m["content"] for m in forked] == ["hi", "calling", "result", "done"]
    # Source archive is unchanged and the fork owns a separate file.
    assert len(read_archive(config, source.conv_id)) == 6


def test_fork_conversation_inherits_model_record(config):
    config.agent_path.mkdir(parents=True, exist_ok=True)
    config.workspace_path.mkdir(parents=True, exist_ok=True)
    index = ConversationIndex(config)
    source = index.create("alice", "Original")
    append_message(config, source.conv_id, {"role": "model", "content": "some-model", "timestamp": "t1"})
    append_message(config, source.conv_id, {"role": "user", "content": "hi", "timestamp": "t2"})

    conv, model = fork_conversation(config, index, "alice", source.conv_id, message_index=1)
    assert model == "some-model"
    assert [m["role"] for m in read_archive(config, conv.conv_id)] == ["model", "user"]


# -- REST route ----------------------------------------------------------------


def _seed(http_config, title="Original", messages=None):
    conv = ConversationIndex(http_config).create("testuser", title)
    for message in messages if messages is not None else _messages():
        append_message(http_config, conv.conv_id, message)
    return conv


@pytest.mark.asyncio
async def test_fork_route_creates_independent_conversation(client, http_config):
    source = _seed(http_config)

    resp = await client.post(
        f"/api/conversations/{source.conv_id}/fork",
        json={"message_timestamp": "t4"},
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["conv_id"].startswith("web-testuser-")
    assert body["conv_id"] != source.conv_id
    assert body["title"] == "Fork of Original (turn 1)"

    history = await client.get(f"/api/conversations/{body['conv_id']}/history")
    assert history.status_code == 200
    assert [m["content"] for m in history.json()["messages"]] == ["hi", "calling", "result", "done"]

    source_history = await client.get(f"/api/conversations/{source.conv_id}/history")
    assert len(source_history.json()["messages"]) == 5


@pytest.mark.asyncio
async def test_fork_route_accepts_message_index(client, http_config):
    source = _seed(http_config)
    resp = await client.post(
        f"/api/conversations/{source.conv_id}/fork",
        json={"message_index": 4},
    )
    assert resp.status_code == 201
    assert resp.json()["title"] == "Fork of Original (turn 2)"


@pytest.mark.asyncio
async def test_fork_route_inherits_folder_and_model(client, http_config):
    source = ConversationIndex(http_config).create("testuser", "Original")
    # Model records are written when the conversation is created, before any
    # message, so the slice inherits the active model.
    append_message(http_config, source.conv_id, {"role": "model", "content": "some-model", "timestamp": "t0"})
    for message in _messages():
        append_message(http_config, source.conv_id, message)
    await client.post("/api/conversations/folders", json={"path": "Work"})
    await client.patch(f"/api/conversations/{source.conv_id}", json={"folder": "Work"})

    resp = await client.post(
        f"/api/conversations/{source.conv_id}/fork",
        json={"message_timestamp": "t4"},
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["folder"] == "Work"
    assert body["model"] == "some-model"

    listing = await client.get("/api/conversations", params={"folder": "Work"})
    assert body["conv_id"] in {c["conv_id"] for c in listing.json()["conversations"]}


@pytest.mark.asyncio
async def test_fork_route_rejects_unknown_anchor(client, http_config):
    source = _seed(http_config)
    resp = await client.post(
        f"/api/conversations/{source.conv_id}/fork",
        json={"message_timestamp": "nope"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"] == "message not found in conversation archive"


@pytest.mark.asyncio
async def test_fork_route_requires_an_anchor(client, http_config):
    source = _seed(http_config)
    resp = await client.post(f"/api/conversations/{source.conv_id}/fork", json={})
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_fork_route_hides_another_users_conversation(client, http_config):
    conv = ConversationIndex(http_config).create("someone-else", "Private")
    append_message(http_config, conv.conv_id, {"role": "user", "content": "secret", "timestamp": "t1"})
    resp = await client.post(
        f"/api/conversations/{conv.conv_id}/fork",
        json={"message_index": 0},
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_fork_route_requires_auth(app):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as anon:
        resp = await anon.post("/api/conversations/anything/fork", json={"message_index": 0})
    assert resp.status_code == 401


def test_fork_conversation_copies_attachment_files(config):
    from decafclaw.attachments import save_attachment

    config.agent_path.mkdir(parents=True, exist_ok=True)
    config.workspace_path.mkdir(parents=True, exist_ok=True)
    index = ConversationIndex(config)
    source = index.create("alice", "Original")
    attachment = save_attachment(config, source.conv_id, "photo.png", b"png-bytes", "image/png")
    append_message(
        config,
        source.conv_id,
        {"role": "user", "content": "look", "attachments": [attachment], "timestamp": "t1"},
    )

    conv, _ = fork_conversation(config, index, "alice", source.conv_id, message_index=0)

    forked = read_archive(config, conv.conv_id)
    copied = forked[0]["attachments"][0]
    assert copied["path"] != attachment["path"]
    assert conv.conv_id in copied["path"]
    assert (config.workspace_path / copied["path"]).read_bytes() == b"png-bytes"
    # The source keeps its own copy.
    assert (config.workspace_path / attachment["path"]).read_bytes() == b"png-bytes"


def test_fork_conversation_keeps_missing_attachment_path(config):
    config.agent_path.mkdir(parents=True, exist_ok=True)
    config.workspace_path.mkdir(parents=True, exist_ok=True)
    index = ConversationIndex(config)
    source = index.create("alice", "Original")
    missing = {"filename": "gone.png", "path": "sessions/elsewhere/gone.png", "mime_type": "image/png"}
    append_message(
        config,
        source.conv_id,
        {"role": "user", "content": "look", "attachments": [missing], "timestamp": "t1"},
    )

    conv, _ = fork_conversation(config, index, "alice", source.conv_id, message_index=0)
    assert read_archive(config, conv.conv_id)[0]["attachments"][0]["path"] == missing["path"]


# -- Dissect preset (#1570) ----------------------------------------------------


def test_resolve_tool_anchor_prefers_recorded_result():
    from decafclaw.web.conversation_fork import resolve_tool_anchor

    messages = _messages()
    assert resolve_tool_anchor(messages, "c1") == (2, True)


def test_resolve_tool_anchor_unanswered_call_walks_back():
    from decafclaw.web.conversation_fork import resolve_tool_anchor

    messages = [{"role": "user", "content": "hi"}, {"role": "assistant", "tool_calls": [{"id": "c1"}]}]
    assert resolve_tool_anchor(messages, "c1") == (1, False)


def test_resolve_tool_anchor_rejects_unknown_id():
    from decafclaw.web.conversation_fork import resolve_tool_anchor

    with pytest.raises(ForkError):
        resolve_tool_anchor(_messages(), "missing")


def test_fork_conversation_dissect_keeps_failing_result_and_seeds_instruction(config):
    from decafclaw.web.conversation_fork import DISSECT_INSTRUCTION

    config.agent_path.mkdir(parents=True, exist_ok=True)
    config.workspace_path.mkdir(parents=True, exist_ok=True)
    index = ConversationIndex(config)
    source = index.create("alice", "Original")
    for message in _messages():
        append_message(config, source.conv_id, message)

    conv, _ = fork_conversation(
        config,
        index,
        "alice",
        source.conv_id,
        tool_call_id="c1",
        instruction=DISSECT_INSTRUCTION,
        template="dissect",
    )

    assert conv.title == "Dissect: Original"
    assert conv.custom_title is True
    forked = read_archive(config, conv.conv_id)
    # Real transcript through the failing tool result, then one instruction.
    assert [m["content"] for m in forked[:-1]] == ["hi", "calling", "result"]
    assert forked[-1] == {"role": "user", "content": DISSECT_INSTRUCTION, "timestamp": forked[-1]["timestamp"]}


def test_fork_conversation_dissect_can_anchor_a_stale_failure(config):
    config.agent_path.mkdir(parents=True, exist_ok=True)
    config.workspace_path.mkdir(parents=True, exist_ok=True)
    index = ConversationIndex(config)
    source = index.create("alice", "Original")
    for message in _messages():
        append_message(config, source.conv_id, message)
    # A later exchange must not hide the explicit earlier failure.
    append_message(config, source.conv_id, {"role": "user", "content": "later", "timestamp": "t6"})
    append_message(config, source.conv_id, {"role": "assistant", "content": "ok", "timestamp": "t7"})

    conv, _ = fork_conversation(config, index, "alice", source.conv_id, tool_call_id="c1")
    assert [m["content"] for m in read_archive(config, conv.conv_id)] == ["hi", "calling", "result"]


@pytest.mark.asyncio
async def test_fork_route_dissect_seeds_child_and_leaves_parent_byte_identical(client, http_config):
    from decafclaw.archive import archive_path

    source = _seed(http_config)
    parent_before = archive_path(http_config, source.conv_id).read_bytes()

    resp = await client.post(
        f"/api/conversations/{source.conv_id}/fork",
        json={"tool_call_id": "c1", "template": "dissect"},
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["title"] == "Dissect: Original"

    history = await client.get(f"/api/conversations/{body['conv_id']}/history")
    rows = history.json()["messages"]
    assert [m["content"] for m in rows[:-1]] == ["hi", "calling", "result"]
    assert rows[-1]["role"] == "user"
    assert "Investigate this failure" in rows[-1]["content"]
    assert archive_path(http_config, source.conv_id).read_bytes() == parent_before


@pytest.mark.asyncio
async def test_fork_route_dissect_uses_custom_instruction(client, http_config):
    source = _seed(http_config)
    resp = await client.post(
        f"/api/conversations/{source.conv_id}/fork",
        json={"tool_call_id": "c1", "template": "dissect", "instruction": "Look at the timeout."},
    )
    assert resp.status_code == 201
    history = await client.get(f"/api/conversations/{resp.json()['conv_id']}/history")
    assert history.json()["messages"][-1]["content"] == "Look at the timeout."


@pytest.mark.asyncio
async def test_fork_route_rejects_unknown_tool_call(client, http_config):
    source = _seed(http_config)
    resp = await client.post(
        f"/api/conversations/{source.conv_id}/fork",
        json={"tool_call_id": "nope"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"] == "tool call not found in conversation archive"
