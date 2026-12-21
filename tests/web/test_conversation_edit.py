"""In-place edit and resend for conversation turns (#2735).

Editing a user message replaces it and every later turn inside the same
conversation: the archive is truncated back to before the anchored turn,
the truncation is broadcast to the conversation's subscribers, and the
revised text runs as a normal turn. These tests cover the anchor guards
(user rows only, idle only, compacted-boundary refusal), the truncation
itself (tool-call boundaries, attachments, byte-identical refusal), and
the WebSocket handler's error and success frames.
"""

import pytest

from decafclaw.archive import (
    append_message,
    archive_path,
    read_archive,
    write_compacted_history,
)
from decafclaw.compaction import SUMMARY_PREFIX
from decafclaw.web.conversation_edit import (
    EditError,
    anchor_attachments,
    assert_outside_compaction,
    edit_and_resend,
    resolve_edit_cut,
    resolve_user_anchor,
)
from decafclaw.web.conversations import ConversationIndex


def _messages():
    return [
        {"role": "user", "content": "original", "timestamp": "t1"},
        {"role": "assistant", "content": "reply", "timestamp": "t2"},
        {"role": "user", "content": "follow-up", "timestamp": "t3"},
        {"role": "assistant", "content": "reply2", "timestamp": "t4"},
    ]


def _seed(config, messages=None):
    index = ConversationIndex(config)
    conv = index.create("testuser", "Editable")
    for message in messages if messages is not None else _messages():
        append_message(config, conv.conv_id, message)
    return index, conv


class _FakeState:
    """Stands in for ConversationState's busy/confirmation fields."""

    def __init__(self, busy=False, pending_confirmation=None):
        self.busy = busy
        self.pending_confirmation = pending_confirmation


class FakeManager:
    """Records emits and sends; serves a configurable state."""

    def __init__(self, state=None):
        self.state = _FakeState() if state is None else state
        self.emitted = []
        self.sent = []

    def get_state(self, conv_id):
        return self.state

    async def emit(self, conv_id, event):
        self.emitted.append({"conv_id": conv_id, **event})

    async def send_message(self, conv_id, text, **kwargs):
        self.sent.append({"conv_id": conv_id, "text": text, **kwargs})


# -- Anchor resolution ---------------------------------------------------------


def test_resolve_user_anchor_finds_the_user_row():
    messages = _messages()
    assert resolve_user_anchor(messages, "t3") == 2


def test_resolve_user_anchor_picks_the_last_match():
    messages = [
        {"role": "user", "content": "first", "timestamp": "same"},
        {"role": "user", "content": "second", "timestamp": "same"},
    ]
    assert resolve_user_anchor(messages, "same") == 1


def test_resolve_user_anchor_rejects_a_non_user_row():
    messages = _messages()
    with pytest.raises(EditError, match="user message"):
        resolve_user_anchor(messages, "t2")  # assistant row


def test_resolve_user_anchor_rejects_unknown_timestamp():
    with pytest.raises(EditError, match="not found"):
        resolve_user_anchor(_messages(), "nope")


def test_resolve_user_anchor_requires_a_timestamp():
    with pytest.raises(EditError):
        resolve_user_anchor(_messages(), "")


def test_resolve_user_anchor_rejects_empty_archive():
    with pytest.raises(EditError):
        resolve_user_anchor([], "t1")


# -- Tool-call boundary walk ---------------------------------------------------


def test_resolve_edit_cut_keeps_completed_turns():
    messages = [
        {"role": "user", "content": "a", "timestamp": "t1"},
        {"role": "assistant", "content": "b", "tool_calls": [{"id": "c1"}], "timestamp": "t2"},
        {"role": "tool", "tool_call_id": "c1", "content": "r", "timestamp": "t3"},
        {"role": "assistant", "content": "done", "timestamp": "t4"},
        {"role": "user", "content": "edit me", "timestamp": "t5"},
    ]
    # The anchor is the last row; the kept slice ends at the plain assistant.
    assert resolve_edit_cut(messages, 4) == 3


def test_resolve_edit_cut_drops_an_unanswered_tool_call():
    """A cancelled turn leaves an assistant row with unanswered tool_calls;
    truncating before the next user message must not keep it (#2735)."""
    messages = [
        {"role": "user", "content": "a", "timestamp": "t1"},
        {"role": "assistant", "content": "partial", "tool_calls": [{"id": "c1"}], "timestamp": "t2"},
        {"role": "user", "content": "edit me", "timestamp": "t3"},
    ]
    assert resolve_edit_cut(messages, 2) == 0


def test_resolve_edit_cut_first_anchor_keeps_nothing():
    messages = _messages()
    assert resolve_edit_cut(messages, 0) == -1


# -- Compaction guard ----------------------------------------------------------


def test_assert_outside_compaction_allows_no_sidecar():
    assert_outside_compaction(None, _messages(), 0)


def test_assert_outside_compaction_allows_an_anchor_after_the_boundary():
    messages = [
        {"role": "user", "content": "original", "timestamp": "2026-01-01T00:00:00+00:00"},
        {"role": "assistant", "content": "reply", "timestamp": "2026-01-02T00:00:00+00:00"},
        {"role": "user", "content": "follow-up", "timestamp": "2026-01-03T00:00:00+00:00"},
    ]
    compacted = [
        {"role": "user", "content": f"{SUMMARY_PREFIX}summary", "timestamp": "2026-01-02T00:00:00+00:00"},
        {"role": "assistant", "content": "reply", "timestamp": "2026-01-02T00:00:00+00:00"},
    ]
    # Anchor at index 2 is newer than the sidecar's last row: safe to truncate.
    assert_outside_compaction(compacted, messages, 2)


@pytest.mark.parametrize("anchor_ts", ["t1", "t2"])
def test_assert_outside_compaction_refuses_an_anchor_inside_the_boundary(anchor_ts):
    """Real-world timestamps: the guard compares parsed instants, and a
    fake-string timestamp ("t1") is unparseable and must skip the guard."""
    messages = _messages()
    compacted = [
        {"role": "user", "content": f"{SUMMARY_PREFIX}summary", "timestamp": "2026-01-02T00:00:00+00:00"},
        {"role": "assistant", "content": "reply", "timestamp": "2026-01-02T00:00:00+00:00"},
    ]
    anchored = [
        {**messages[0], "timestamp": "2026-01-01T00:00:00+00:00"},
        {**messages[1], "timestamp": "2026-01-02T00:00:00+00:00"},
        *messages[2:],
    ]
    anchor = 0 if anchor_ts == "t1" else 1
    with pytest.raises(EditError, match="compacted"):
        assert_outside_compaction(compacted, anchored, anchor)


def test_assert_outside_compaction_skips_unparseable_timestamps():
    messages = [{"role": "user", "content": "legacy", "timestamp": "t1"}]
    compacted = [{"role": "user", "content": "s", "timestamp": "not-a-date"}]
    assert_outside_compaction(compacted, messages, 0)


# -- Attachments ----------------------------------------------------------------


def test_anchor_attachments_returns_the_archived_list():
    attachments = [{"filename": "a.png", "path": "uploads/a.png", "mime_type": "image/png"}]
    messages = [{"role": "user", "content": "look", "attachments": attachments, "timestamp": "t1"}]
    assert anchor_attachments(messages, 0) == attachments


def test_anchor_attachments_none_when_absent_or_empty():
    assert anchor_attachments([{"role": "user", "content": "x", "timestamp": "t1"}], 0) is None
    assert anchor_attachments([{"role": "user", "content": "x", "attachments": [], "timestamp": "t1"}], 0) is None


# -- Orchestration --------------------------------------------------------------


@pytest.mark.asyncio
async def test_edit_and_resend_truncates_broadcasts_and_enqueues(config):
    index, conv = _seed(config)
    manager = FakeManager()

    await edit_and_resend(config, index, manager, "testuser", conv.conv_id, "t1", "revised")

    # The archive kept everything before the anchored turn...
    assert [m["content"] for m in read_archive(config, conv.conv_id)] == []
    # ...the truncation was broadcast with the safety notice...
    assert len(manager.emitted) == 1
    assert manager.emitted[0]["type"] == "conversation_truncated"
    assert manager.emitted[0]["conv_id"] == conv.conv_id
    assert "side effects" in manager.emitted[0]["notice"]
    # ...and the revised text runs as a normal turn.
    assert len(manager.sent) == 1
    assert manager.sent[0]["conv_id"] == conv.conv_id
    assert manager.sent[0]["text"] == "revised"
    assert manager.sent[0]["user_id"] == "testuser"


@pytest.mark.asyncio
async def test_edit_and_resend_preserves_attachment_references(config):
    attachments = [{"filename": "a.png", "path": "uploads/a.png", "mime_type": "image/png"}]
    index, conv = _seed(
        config,
        [
            {"role": "user", "content": "look", "attachments": attachments, "timestamp": "t1"},
            {"role": "assistant", "content": "nice", "timestamp": "t2"},
        ],
    )
    manager = FakeManager()

    # The anchored row's attachments ride along with the resent turn even
    # though the client never echoes them.
    await edit_and_resend(config, index, manager, "testuser", conv.conv_id, "t1", "look closer")

    assert manager.sent[0]["attachments"] == attachments


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state",
    [
        _FakeState(busy=True),
        _FakeState(pending_confirmation=object()),
    ],
    ids=["busy", "pending_confirmation"],
)
async def test_edit_and_resend_refuses_while_busy_or_waiting(config, state):
    index, conv = _seed(config)
    before = archive_path(config, conv.conv_id).read_bytes()
    manager = FakeManager(state)

    with pytest.raises(EditError, match="active"):
        await edit_and_resend(config, index, manager, "testuser", conv.conv_id, "t1", "revised")

    # A refusal changes nothing: the archive is byte-identical, nothing sent.
    assert archive_path(config, conv.conv_id).read_bytes() == before
    assert manager.sent == []
    assert manager.emitted == []


@pytest.mark.asyncio
async def test_edit_and_resend_refuses_empty_text(config):
    index, conv = _seed(config)
    before = archive_path(config, conv.conv_id).read_bytes()
    manager = FakeManager()

    with pytest.raises(EditError):
        await edit_and_resend(config, index, manager, "testuser", conv.conv_id, "t1", "   ")

    assert archive_path(config, conv.conv_id).read_bytes() == before
    assert manager.sent == []


@pytest.mark.asyncio
async def test_edit_and_resend_refuses_another_users_conversation(config):
    index = ConversationIndex(config)
    conv = index.create("someone-else", "Private")
    append_message(config, conv.conv_id, {"role": "user", "content": "secret", "timestamp": "t1"})
    manager = FakeManager()

    with pytest.raises(EditError, match="not found"):
        await edit_and_resend(config, index, manager, "testuser", conv.conv_id, "t1", "revised")

    assert manager.sent == []


@pytest.mark.asyncio
async def test_edit_and_resend_refuses_without_a_manager(config):
    index, conv = _seed(config)
    with pytest.raises(EditError, match="unavailable"):
        await edit_and_resend(config, index, None, "testuser", conv.conv_id, "t1", "revised")


@pytest.mark.asyncio
async def test_edit_and_resend_refuses_an_anchor_inside_compacted_history(config):
    index, conv = _seed(
        config,
        [
            {"role": "user", "content": "original", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"role": "assistant", "content": "reply", "timestamp": "2026-01-02T00:00:00+00:00"},
            {"role": "user", "content": "follow-up", "timestamp": "2026-01-03T00:00:00+00:00"},
        ],
    )
    archived = read_archive(config, conv.conv_id)
    write_compacted_history(
        config,
        conv.conv_id,
        [
            {"role": "user", "content": f"{SUMMARY_PREFIX}summary", "timestamp": archived[1]["timestamp"]},
            archived[1],
        ],
    )
    before = archive_path(config, conv.conv_id).read_bytes()
    manager = FakeManager()

    with pytest.raises(EditError, match="compacted"):
        await edit_and_resend(config, index, manager, "testuser", conv.conv_id, "2026-01-01T00:00:00+00:00", "revised")

    assert archive_path(config, conv.conv_id).read_bytes() == before
    assert manager.sent == []


@pytest.mark.asyncio
async def test_edit_and_resend_allows_an_anchor_after_the_compaction_boundary(config):
    index, conv = _seed(
        config,
        [
            {"role": "user", "content": "original", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"role": "assistant", "content": "reply", "timestamp": "2026-01-02T00:00:00+00:00"},
            {"role": "user", "content": "follow-up", "timestamp": "2026-01-03T00:00:00+00:00"},
        ],
    )
    archived = read_archive(config, conv.conv_id)
    # Sidecar summarizes through the reply; the follow-up anchor is newer
    # than the boundary, so truncation leaves the sidecar consistent.
    write_compacted_history(
        config,
        conv.conv_id,
        [
            {"role": "user", "content": f"{SUMMARY_PREFIX}summary", "timestamp": archived[1]["timestamp"]},
            archived[1],
        ],
    )
    manager = FakeManager()

    await edit_and_resend(config, index, manager, "testuser", conv.conv_id, "2026-01-03T00:00:00+00:00", "revised")

    assert [m["content"] for m in read_archive(config, conv.conv_id)] == ["original", "reply"]
    assert manager.sent[0]["text"] == "revised"


# -- WebSocket handler ----------------------------------------------------------


def _ws_state(config, manager):
    return {
        "config": config,
        "manager": manager,
        "event_bus": None,
        "ws_send": None,
    }


@pytest.mark.asyncio
async def test_handle_edit_message_succeeds_without_an_error_frame(config):
    from decafclaw.web import websocket

    index, conv = _seed(config)
    manager = FakeManager()
    sent = []

    async def ws_send(msg):
        sent.append(msg)

    await websocket._handle_edit_message(
        ws_send,
        index,
        "testuser",
        {"conv_id": conv.conv_id, "message_timestamp": "t1", "text": "revised"},
        _ws_state(config, manager),
    )

    assert [m for m in sent if m.get("type") == "error"] == []
    assert manager.sent[0]["text"] == "revised"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state",
    [
        _FakeState(busy=True),
        _FakeState(pending_confirmation=object()),
    ],
    ids=["busy", "pending_confirmation"],
)
async def test_handle_edit_message_rejects_with_an_explicit_error(config, state):
    from decafclaw.web import websocket

    index, conv = _seed(config)
    manager = FakeManager(state)
    sent = []

    async def ws_send(msg):
        sent.append(msg)

    await websocket._handle_edit_message(
        ws_send,
        index,
        "testuser",
        {"conv_id": conv.conv_id, "message_timestamp": "t1", "text": "revised"},
        _ws_state(config, manager),
    )

    errors = [m for m in sent if m.get("type") == "error"]
    assert len(errors) == 1
    assert errors[0]["kind"] == "edit_rejected"
    assert errors[0]["conv_id"] == conv.conv_id
    assert errors[0]["message"]
    assert manager.sent == []


@pytest.mark.asyncio
async def test_handle_edit_message_rejects_unknown_conversation(config):
    from decafclaw.web import websocket

    manager = FakeManager()
    sent = []

    async def ws_send(msg):
        sent.append(msg)

    await websocket._handle_edit_message(
        ws_send,
        ConversationIndex(config),
        "testuser",
        {"conv_id": "missing", "message_timestamp": "t1", "text": "revised"},
        _ws_state(config, manager),
    )

    errors = [m for m in sent if m.get("type") == "error"]
    assert len(errors) == 1
    assert errors[0]["kind"] == "edit_rejected"


@pytest.mark.asyncio
async def test_handle_edit_message_is_registered(config):
    from decafclaw.web import websocket
    from decafclaw.web.message_types import WSMessageType

    assert WSMessageType.EDIT_MESSAGE in websocket._HANDLERS
    assert websocket._HANDLERS[WSMessageType.EDIT_MESSAGE] is websocket._handle_edit_message


@pytest.mark.asyncio
async def test_conversation_truncated_has_a_conv_event_forwarder(config):
    from decafclaw.web import websocket
    from decafclaw.web.message_types import WSMessageType

    # The forwarder map keys on the wire type string the manager emits.
    assert "conversation_truncated" in websocket._CONV_EVENT_FORWARDERS


@pytest.mark.asyncio
async def test_forwarder_shape_for_conversation_truncated():
    """The forwarder emits the wire frame every tab needs to reload."""
    from dataclasses import dataclass

    from decafclaw.web import websocket

    sent = []

    async def ws_send(msg):
        sent.append(msg)

    @dataclass
    class _Ctx:
        ws_send: object
        conv_id: str = "c1"

    ctx = _Ctx(ws_send=ws_send)
    await websocket._CONV_EVENT_FORWARDERS["conversation_truncated"](
        ctx,
        {"type": "conversation_truncated", "conv_id": "c1", "notice": "side effects remain"},
    )
    assert sent == [
        {
            "type": "conversation_truncated",
            "conv_id": "c1",
            "notice": "side effects remain",
        }
    ]


def test_edit_notice_mentions_side_effects(config):
    from decafclaw.web.conversation_edit import EDIT_NOTICE

    assert "side effects" in EDIT_NOTICE
    assert "disk" in EDIT_NOTICE
