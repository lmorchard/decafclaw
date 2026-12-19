"""Durable Mattermost thread-history fork (#1004).

A reply in the bot's thread runs as its own conversation (``conv_id ==
root_id``), distinct from the top-level channel conversation. The first
thread reply forks the channel's history into the thread conversation.
That fork must be durable: the seed history is written to the thread
archive so it survives a server restart, and a top-level mention (where
``conv_id == channel_id``) must never copy the channel archive into
itself.

These tests drive ``_seed_thread_history`` directly with a real
``ConversationManager`` — no live Mattermost client.
"""

import pytest

from decafclaw.archive import append_message, read_archive
from decafclaw.conversation_manager import ConversationManager
from decafclaw.events import EventBus
from decafclaw.mattermost import _seed_thread_history

CHANNEL = "channel-abc"
THREAD = "thread-def"


@pytest.fixture
def manager(config):
    return ConversationManager(config, EventBus())


def _msg(role: str, content: str, ts: str) -> dict:
    return {"role": role, "content": content, "timestamp": ts}


def test_fork_writes_seed_to_thread_archive(config, manager):
    """The fork copies the channel's in-memory history into the thread archive."""
    user = _msg("user", "hello bot", "2026-12-18T10:00:00+00:00")
    assistant = _msg("assistant", "hi!", "2026-12-18T10:00:05+00:00")
    manager.set_initial_history(CHANNEL, [user, assistant])

    _seed_thread_history(config, manager, THREAD, CHANNEL)

    archived = read_archive(config, THREAD)
    assert archived == [user, assistant]
    # Original timestamps are kept, so the copied turns keep their order and times.
    assert archived[0]["timestamp"] == "2026-12-18T10:00:00+00:00"
    assert archived[1]["timestamp"] == "2026-12-18T10:00:05+00:00"


def test_forked_history_survives_restart(config, manager):
    """After a restart the thread restores seed + its own messages, in order."""
    user = _msg("user", "hello bot", "2026-12-18T10:00:00+00:00")
    assistant = _msg("assistant", "hi!", "2026-12-18T10:00:05+00:00")
    manager.set_initial_history(CHANNEL, [user, assistant])
    _seed_thread_history(config, manager, THREAD, CHANNEL)

    # The thread lives on: two more turns land in its archive.
    append_message(config, THREAD, _msg("user", "thread reply", "2026-12-18T11:00:00+00:00"))
    append_message(config, THREAD, _msg("assistant", "thread answer", "2026-12-18T11:00:05+00:00"))

    # Simulate a restart: a fresh manager has no in-memory state.
    restarted = ConversationManager(config, EventBus())
    history = restarted.load_history(THREAD)
    assert [m["content"] for m in history] == [
        "hello bot",
        "hi!",
        "thread reply",
        "thread answer",
    ]


def test_fork_seeds_from_channel_archive_when_not_in_memory(config):
    """After a restart the channel has no in-memory state; seed from its archive."""
    append_message(config, CHANNEL, _msg("user", "channel q", "2026-12-18T09:00:00+00:00"))
    append_message(config, CHANNEL, _msg("assistant", "channel a", "2026-12-18T09:00:05+00:00"))

    # Fresh manager: no channel state in memory, only the archive on disk.
    restarted = ConversationManager(config, EventBus())
    assert restarted.get_state(CHANNEL) is None

    _seed_thread_history(config, restarted, THREAD, CHANNEL)

    archived = read_archive(config, THREAD)
    assert [m["content"] for m in archived] == ["channel q", "channel a"]
    # The in-memory history is seeded too, so the first thread turn sees it.
    state = restarted.get_state(THREAD)
    assert state is not None
    assert [m["content"] for m in state.history] == ["channel q", "channel a"]


def test_existing_thread_archive_is_not_reseeded(config, manager):
    """A thread that already has an archive is never reseeded or duplicated."""
    existing = _msg("user", "already here", "2026-12-18T08:00:00+00:00")
    append_message(config, THREAD, existing)
    # Channel history exists, so a naive fork would be tempting.
    manager.set_initial_history(CHANNEL, [_msg("user", "channel msg", "2026-12-18T10:00:00+00:00")])

    _seed_thread_history(config, manager, THREAD, CHANNEL)
    _seed_thread_history(config, manager, THREAD, CHANNEL)

    archived = read_archive(config, THREAD)
    assert len(archived) == 1
    assert archived[0]["content"] == "already here"


def test_top_level_mention_does_not_copy_into_itself(config, manager):
    """conv_id == channel_id: the channel archive must not gain duplicate lines."""
    original = _msg("user", "top-level mention", "2026-12-18T10:00:00+00:00")
    append_message(config, CHANNEL, original)

    _seed_thread_history(config, manager, CHANNEL, CHANNEL)

    archived = read_archive(config, CHANNEL)
    assert len(archived) == 1
    assert archived == [original]
