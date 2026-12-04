"""Web history returns the persisted turn-error record (#2188).

A failed agent turn archives two rows: the model-facing `turn_aborted`
marker and the human-facing `turn_error` record carrying the provider
message. History must return the error record so the failure survives a
reload, and must not show the generic aborted banner next to it.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from decafclaw.archive import append_message
from decafclaw.config import Config
from decafclaw.conversation_manager import ConversationManager
from decafclaw.events import EventBus
from decafclaw.web.message_types import WSMessageType
from decafclaw.web.websocket import _handle_load_history

CONV_ID = "conv-turn-error"


@pytest.fixture
def ws_context(tmp_path):
    config = Config()
    config.agent.data_home = str(tmp_path)
    config.agent.workspace_path = str(tmp_path / "workspace")
    bus = EventBus()
    manager = ConversationManager(config, bus)
    sent = []
    state = {
        "config": config,
        "manager": manager,
        "event_bus": bus,
        "conv_subscriptions": {},
    }
    index = {CONV_ID: MagicMock(user_id="alice", conv_id=CONV_ID)}
    return state, index, sent, config


async def _load(state, index, sent, *, limit=50):
    ws_mock = AsyncMock(side_effect=lambda m: sent.append(m))
    state["ws_send"] = ws_mock
    await _handle_load_history(ws_mock, index, "alice", {"conv_id": CONV_ID, "limit": limit}, state)
    return [m for m in sent if m.get("type") == WSMessageType.CONV_HISTORY][-1]


@pytest.mark.asyncio
async def test_history_returns_the_turn_error_record(ws_context):
    state, index, sent, config = ws_context
    append_message(config, CONV_ID, {"role": "user", "content": "do the thing"})
    append_message(
        config,
        CONV_ID,
        {"role": "turn_error", "content": "Agent turn failed: LLM API error (400): context size exceeded"},
    )

    frame = await _load(state, index, sent)

    errors = [m for m in frame["messages"] if m.get("role") == "turn_error"]
    assert len(errors) == 1
    assert errors[0]["content"] == "Agent turn failed: LLM API error (400): context size exceeded"


@pytest.mark.asyncio
async def test_paired_turn_aborted_banner_is_hidden(ws_context):
    """The generic aborted banner would duplicate the error widget, so a
    turn_aborted row directly followed by its turn_error row is dropped
    from history (#2188)."""
    state, index, sent, config = ws_context
    append_message(config, CONV_ID, {"role": "user", "content": "do the thing"})
    append_message(config, CONV_ID, {"role": "turn_aborted", "content": "[Turn failed marker]"})
    append_message(config, CONV_ID, {"role": "turn_error", "content": "Agent turn failed: boom"})

    frame = await _load(state, index, sent)

    roles = [m.get("role") for m in frame["messages"]]
    assert roles == ["user", "turn_error"]


@pytest.mark.asyncio
async def test_unpaired_turn_aborted_banner_still_visible(ws_context):
    """Older archives (and legacy conversations) have the aborted banner
    without a turn_error row — it must keep rendering (#2188)."""
    state, index, sent, config = ws_context
    append_message(config, CONV_ID, {"role": "user", "content": "do the thing"})
    append_message(config, CONV_ID, {"role": "turn_aborted", "content": "[Turn failed marker]"})

    frame = await _load(state, index, sent)

    roles = [m.get("role") for m in frame["messages"]]
    assert roles == ["user", "turn_aborted"]
