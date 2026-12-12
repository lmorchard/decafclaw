"""WebSocket workflow-command intercept tests.

Regression coverage for #573 verification finding #2: the workflow-command
intercept in `_handle_send` enqueues a TurnKind.WORKFLOW turn but must also
archive the user's invocation as a `role: "user"` message, otherwise a
conversation reload shows zero messages for the entire workflow run.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest


@pytest.mark.asyncio
async def test_workflow_command_archives_user_invocation(config):
    """Sending `/interview` should write a role=user archive row with the
    typed text BEFORE enqueueing the WORKFLOW turn, so a conversation reload
    has something to render."""
    import decafclaw.workflow.workflows  # noqa: F401 — register interview
    from decafclaw.archive import read_archive
    from decafclaw.events import EventBus
    from decafclaw.web import websocket

    conv_id = "conv-wf-archive"

    enqueued: list[dict] = []

    class FakeManager:
        # `subscribe` is invoked by _subscribe_to_conv; return a sentinel id.
        def subscribe(self, conv_id, callback):
            return "sub-id"

        async def enqueue_turn(self, conv_id, **kw):
            enqueued.append({"conv_id": conv_id, **kw})

    async def ws_send(_msg):
        pass

    state = {
        "config": config,
        "event_bus": EventBus(),
        "manager": FakeManager(),
        "ws_send": ws_send,
    }
    index = MagicMock()
    conv = MagicMock()
    conv.user_id = "testuser"
    index.get.return_value = conv

    await websocket._handle_send(
        ws_send,
        index,
        "testuser",
        {"conv_id": conv_id, "text": "/interview"},
        state,
    )

    assert enqueued, "workflow intercept should enqueue a WORKFLOW turn"
    msgs = read_archive(config, conv_id)
    user_msgs = [m for m in msgs if m.get("role") == "user"]
    assert user_msgs, "expected a role=user archive row for the /interview invocation"
    assert user_msgs[0].get("content") == "/interview"


# -- conv_selected sidebar home (#2358) -----------------------------------------
#
# Selecting a chat must let the sidebar navigate to the chat's parent folder,
# from any selection avenue (search, notifications, deep links, links). That
# needs the `conv_selected` reply to name the conversation's sidebar home:
# `folder` (assigned folder path, '' for top level) and `section` ('' active,
# '_archived', '_system').


def _meta(conv_id, *, archived=False, user_id="testuser"):
    from decafclaw.web.conversations import ConversationMeta

    return ConversationMeta(
        conv_id=conv_id,
        user_id=user_id,
        title="Chat",
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
        archived=archived,
    )


async def _select_conv(config, convs, conv_id, username="testuser"):
    """Run `_handle_select_conv` against a fake index and return its one reply.

    `convs` maps conv_id → ConversationMeta for conversations the index knows;
    anything else must have an archive on disk to be selectable.
    """
    from decafclaw.events import EventBus
    from decafclaw.web import websocket
    from decafclaw.web.message_types import WSMessageType

    sent: list[dict] = []

    async def ws_send(msg):
        sent.append(msg)

    class FakeManager:
        def subscribe(self, conv_id, callback):
            return "sub-id"

        def unsubscribe(self, conv_id, sub_id):
            pass

        def get_state(self, conv_id):
            return None

    index = MagicMock()
    index.get.side_effect = lambda cid: convs.get(cid)
    state = {
        "config": config,
        "event_bus": EventBus(),
        "manager": FakeManager(),
        "ws_send": ws_send,
    }
    await websocket._handle_select_conv(ws_send, index, username, {"conv_id": conv_id}, state)
    assert len(sent) == 1, f"expected exactly one reply frame, got {sent}"
    assert sent[0]["type"] == WSMessageType.CONV_SELECTED or sent[0]["type"] == WSMessageType.ERROR
    return sent[0]


class TestConvSelectedSidebarHome:
    @pytest.mark.asyncio
    async def test_top_level_chat_in_folder_reports_folder_and_section(self, config):
        from decafclaw.web.conversation_folders import ConversationFolderIndex

        folder_index = ConversationFolderIndex(config, "testuser")
        await folder_index.create_folder("projects")
        await folder_index.set_folder("web-testuser-abc123", "projects")

        reply = await _select_conv(config, {"web-testuser-abc123": _meta("web-testuser-abc123")}, "web-testuser-abc123")
        assert reply["folder"] == "projects"
        assert reply["section"] == ""

    @pytest.mark.asyncio
    async def test_unassigned_top_level_chat_reports_empty_folder(self, config):
        reply = await _select_conv(config, {"web-testuser-abc123": _meta("web-testuser-abc123")}, "web-testuser-abc123")
        assert reply["folder"] == ""
        assert reply["section"] == ""

    @pytest.mark.asyncio
    async def test_archived_chat_reports_archived_section(self, config):
        from decafclaw.web.conversation_folders import ConversationFolderIndex

        folder_index = ConversationFolderIndex(config, "testuser")
        await folder_index.create_folder("old")
        await folder_index.set_folder("web-testuser-abc123", "old")

        reply = await _select_conv(
            config, {"web-testuser-abc123": _meta("web-testuser-abc123", archived=True)}, "web-testuser-abc123"
        )
        assert reply["section"] == "_archived"
        assert reply["folder"] == "old"

    @pytest.mark.asyncio
    async def test_child_subagent_resolves_folder_via_parent(self, config):
        from decafclaw.archive import write_archive
        from decafclaw.web.conversation_folders import ConversationFolderIndex

        folder_index = ConversationFolderIndex(config, "testuser")
        await folder_index.create_folder("projects")
        await folder_index.set_folder("web-testuser-root1", "projects")
        write_archive(config, "web-testuser-root1--child-abcd1234", [])

        # The child has no index entry of its own (manager-spawned children are
        # discovered from archives); its assignment lives on the root.
        reply = await _select_conv(
            config, {"web-testuser-root1": _meta("web-testuser-root1")}, "web-testuser-root1--child-abcd1234"
        )
        assert reply["folder"] == "projects"
        assert reply["section"] == ""
        assert reply.get("read_only") is True

    @pytest.mark.asyncio
    async def test_child_of_archived_root_reports_archived_section(self, config):
        from decafclaw.archive import write_archive
        from decafclaw.web.conversation_folders import ConversationFolderIndex

        folder_index = ConversationFolderIndex(config, "testuser")
        await folder_index.create_folder("old")
        await folder_index.set_folder("web-testuser-root1", "old")
        write_archive(config, "web-testuser-root1--child-abcd1234", [])

        reply = await _select_conv(
            config,
            {"web-testuser-root1": _meta("web-testuser-root1", archived=True)},
            "web-testuser-root1--child-abcd1234",
        )
        assert reply["section"] == "_archived"
        assert reply["folder"] == "old"

    @pytest.mark.asyncio
    async def test_system_schedule_chat_reports_system_section(self, config):
        from decafclaw.archive import write_archive

        write_archive(config, "schedule-daily-20261209-071748", [])
        reply = await _select_conv(config, {}, "schedule-daily-20261209-071748")
        assert reply["section"] == "_system"
        assert reply["folder"] == "schedule"

    @pytest.mark.asyncio
    async def test_legacy_heartbeat_chat_no_longer_reports_system_folder(self, config):
        from decafclaw.archive import write_archive

        write_archive(config, "heartbeat-20261209-071748-1", [])
        reply = await _select_conv(config, {}, "heartbeat-20261209-071748-1")
        # Heartbeat conv-ids are no longer system-classified (#2350); the
        # select reply carries no sidebar folder navigation for them.
        assert "folder" not in reply
        assert "section" not in reply

    @pytest.mark.asyncio
    async def test_child_of_unknown_root_reports_delegated_system_folder(self, config):
        from decafclaw.archive import write_archive

        # The root was deleted, so the child has no index entry to resolve
        # through; the system section still lists it under "delegated".
        write_archive(config, "web-testuser-orphan--child-abcd1234", [])
        reply = await _select_conv(config, {}, "web-testuser-orphan--child-abcd1234")
        assert reply["section"] == "_system"
        assert reply["folder"] == "delegated"

    @pytest.mark.asyncio
    async def test_unclassifiable_on_disk_conversation_omits_sidebar_home(self, config):
        from decafclaw.archive import write_archive

        # An archive with no recognized shape (legacy layout, another
        # user's non-web id): the reply omits folder/section so the client
        # keeps its current sidebar position instead of guessing.
        write_archive(config, "legacy-thing", [])
        reply = await _select_conv(config, {}, "legacy-thing")
        assert "folder" not in reply
        assert "section" not in reply
