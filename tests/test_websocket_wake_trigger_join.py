"""Web history joins the wake trigger reason onto the silent wake row (#2342).

The ``wake_trigger`` archive row records *why* a background wake fired, but
it is hidden metadata: it must never render as a transcript row of its own.
The ``wake · silent`` chip renders from the adjacent assistant row, whose
``<details>`` expansion used to be empty. History must attach the trigger
text (and the turn's tool-call count) to that assistant row while keeping
``wake_trigger`` itself out of the rendered rows.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from decafclaw.archive import append_message
from decafclaw.config import Config
from decafclaw.conversation_manager import ConversationManager
from decafclaw.events import EventBus
from decafclaw.web.message_types import WSMessageType
from decafclaw.web.websocket import _handle_load_history

CONV_ID = "conv-wake-join"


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


def _silent_wake(frame):
    return next(m for m in frame["messages"] if m.get("suppress_user_message"))


@pytest.mark.asyncio
async def test_wake_trigger_text_joined_onto_silent_wake_row(ws_context):
    """The hidden wake_trigger row's content rides onto the adjacent silent
    wake assistant row, and wake_trigger itself stays out of the frame."""
    state, index, sent, config = ws_context
    append_message(config, CONV_ID, {"role": "wake_trigger", "content": "Scheduled wake triggered: inbox check"})
    append_message(config, CONV_ID, {"role": "assistant", "content": "", "suppress_user_message": True})

    frame = await _load(state, index, sent)

    roles = [m.get("role") for m in frame["messages"]]
    assert "wake_trigger" not in roles
    assert _silent_wake(frame)["wake_trigger_text"] == "Scheduled wake triggered: inbox check"


@pytest.mark.asyncio
async def test_wake_tool_call_count_joined(ws_context):
    """Tool results inside the wake turn window are counted and attached so
    the disclosure can say what the wake did."""
    state, index, sent, config = ws_context
    append_message(config, CONV_ID, {"role": "wake_trigger", "content": "job finished"})
    append_message(
        config,
        CONV_ID,
        {"role": "assistant", "content": "", "tool_calls": [{"id": "tc-1", "function": {"name": "shell"}}]},
    )
    append_message(config, CONV_ID, {"role": "tool", "tool_call_id": "tc-1", "content": "ok"})
    append_message(config, CONV_ID, {"role": "tool", "tool_call_id": "tc-2", "content": "ok"})
    append_message(config, CONV_ID, {"role": "assistant", "content": "", "suppress_user_message": True})

    frame = await _load(state, index, sent)

    assert _silent_wake(frame)["wake_tool_call_count"] == 2


@pytest.mark.asyncio
async def test_silent_wake_without_trigger_row_gets_no_metadata(ws_context):
    """Legacy archives predate the wake_trigger row; the wake row must stay
    un-annotated so the chip falls back to its quiet behavior instead of
    rendering a new empty expansion."""
    state, index, sent, config = ws_context
    append_message(config, CONV_ID, {"role": "assistant", "content": "", "suppress_user_message": True})

    frame = await _load(state, index, sent)

    assert "wake_trigger_text" not in _silent_wake(frame)
    assert "wake_tool_call_count" not in _silent_wake(frame)


@pytest.mark.asyncio
async def test_empty_wake_trigger_content_attaches_nothing(ws_context):
    """A wake_trigger row with no content is not a reason; the wake row
    falls back to the quiet chip."""
    state, index, sent, config = ws_context
    append_message(config, CONV_ID, {"role": "wake_trigger", "content": "   "})
    append_message(config, CONV_ID, {"role": "assistant", "content": "", "suppress_user_message": True})

    frame = await _load(state, index, sent)

    assert "wake_trigger_text" not in _silent_wake(frame)


@pytest.mark.asyncio
async def test_wake_metadata_does_not_leak_past_the_wake_turn(ws_context):
    """The join is scoped to the wake turn window: a user row closes the
    window, so the next ordinary assistant row gets no wake metadata."""
    state, index, sent, config = ws_context
    append_message(config, CONV_ID, {"role": "wake_trigger", "content": "scheduled: nightly report"})
    append_message(config, CONV_ID, {"role": "assistant", "content": "", "suppress_user_message": True})
    append_message(config, CONV_ID, {"role": "user", "content": "hello?"})
    append_message(config, CONV_ID, {"role": "assistant", "content": "hi!"})

    frame = await _load(state, index, sent)

    wake = _silent_wake(frame)
    assert wake["wake_trigger_text"] == "scheduled: nightly report"
    ordinary = next(m for m in frame["messages"] if m.get("content") == "hi!")
    assert "wake_trigger_text" not in ordinary


@pytest.mark.asyncio
async def test_second_wake_trigger_wins_for_its_own_wake_row(ws_context):
    """Two consecutive wake turns each carry their own trigger; the join
    tracks the window, so each wake row gets its own reason."""
    state, index, sent, config = ws_context
    append_message(config, CONV_ID, {"role": "wake_trigger", "content": "scheduled: inbox check"})
    append_message(config, CONV_ID, {"role": "assistant", "content": "", "suppress_user_message": True})
    append_message(config, CONV_ID, {"role": "wake_trigger", "content": "scheduled: log rotation"})
    append_message(config, CONV_ID, {"role": "assistant", "content": "", "suppress_user_message": True})

    frame = await _load(state, index, sent)

    wakes = [m for m in frame["messages"] if m.get("suppress_user_message")]
    assert [w["wake_trigger_text"] for w in wakes] == ["scheduled: inbox check", "scheduled: log rotation"]
