"""Attachment metadata survives the live user-message echo (#2149).

The web transcript's optimistic row carries the upload metadata. A second tab
(or a client that re-renders from the live echo instead of the archive) only
had the echoed text, and an overlapping ``conv_history`` row was discarded by
the client dedupe — so the rendered message lost its attachments.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from decafclaw.config import Config
from decafclaw.conversation_manager import ConversationManager
from decafclaw.events import EventBus
from decafclaw.web.message_types import WSMessageType
from decafclaw.web.websocket import _ConvEventContext, _forward_user_message, _StreamBuffer

ATTACHMENTS = [
    {"filename": "pic.png", "path": "sessions/conv-att/uploads/pic.png", "mime_type": "image/png"},
]


@pytest.fixture
def manager(tmp_path):
    config = Config()
    config.agent.data_home = str(tmp_path)
    config.agent.workspace_path = str(tmp_path / "workspace")
    return ConversationManager(config, EventBus())


@pytest.mark.asyncio
async def test_user_message_event_carries_attachments(manager):
    """The manager's multi-tab echo includes the upload metadata."""
    state = manager._get_or_create("conv-att")
    state.busy = True  # queue the turn so no agent runs
    received = []
    manager.subscribe("conv-att", received.append)

    await manager.send_message("conv-att", "look at this", user_id="alice", attachments=ATTACHMENTS)

    echoes = [e for e in received if e.get("type") == "user_message"]
    assert echoes
    assert echoes[-1]["attachments"] == ATTACHMENTS


@pytest.mark.asyncio
async def test_websocket_user_message_forwarder_keeps_attachments():
    """The forwarded frame carries attachments to other subscribers."""
    sent = []
    conv_ctx = _ConvEventContext(
        ws_send=AsyncMock(side_effect=lambda m: sent.append(m)),
        conv_id="conv-att",
        stream=_StreamBuffer(),
        config=MagicMock(),
        state={},
    )

    await _forward_user_message(
        conv_ctx,
        {
            "type": "user_message",
            "conv_id": "conv-att",
            "text": "look at this",
            "attachments": ATTACHMENTS,
        },
    )

    assert sent == [
        {
            "type": WSMessageType.USER_MESSAGE,
            "conv_id": "conv-att",
            "text": "look at this",
            "attachments": ATTACHMENTS,
        }
    ]
