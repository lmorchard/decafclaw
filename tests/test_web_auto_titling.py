"""Tests for periodic auto-titling of web UI conversations (#1072).

Covers the cadence/trigger logic, the guard order (cheap index lookups
before any archive read), the custom-title guard, the "material change"
rule, the turn-count exclusion of widget-response synthetics, the
conv_renamed bus event, cross-tab dedup, and the websocket post-turn hook
that fires the background task.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from decafclaw.archive import append_message
from decafclaw.events import EventBus
from decafclaw.web import auto_titling, websocket
from decafclaw.web.auto_titling import _clean_title, maybe_auto_title, retitle_conversation
from decafclaw.web.conversations import ConversationIndex


@pytest.fixture(autouse=True)
def _reset_dedup():
    auto_titling._attempted.clear()
    auto_titling._exhausted.clear()
    auto_titling._latest_cadence.clear()
    yield
    auto_titling._attempted.clear()
    auto_titling._exhausted.clear()
    auto_titling._latest_cadence.clear()


def _seed(config, conv_id: str, user_turns: int) -> None:
    """Seed `user_turns` user/assistant pairs into the archive."""
    for i in range(user_turns):
        append_message(config, conv_id, {"role": "user", "content": f"user turn {i}"})
        append_message(config, conv_id, {"role": "assistant", "content": f"assistant turn {i}"})


def _bus_with_recorder() -> tuple[EventBus, list]:
    events: list = []
    bus = EventBus()
    bus.subscribe(events.append)
    return bus, events


def _spy_archive_reads(monkeypatch) -> list:
    """Record every archive read the titling path performs."""
    calls: list = []
    real = auto_titling.read_archive

    def spy(config, conv_id):
        calls.append(conv_id)
        return real(config, conv_id)

    monkeypatch.setattr(auto_titling, "read_archive", spy)
    return calls


# -- cadence and guards --------------------------------------------------------


@pytest.mark.asyncio
async def test_no_attempt_before_cadence(config, stub_llm):
    index = ConversationIndex(config)
    conv = index.create("alice", "Opening scaffolding message")
    _seed(config, conv.conv_id, 1)

    await maybe_auto_title(config, conv.conv_id, EventBus())

    assert stub_llm == []
    assert index.get(conv.conv_id).title == "Opening scaffolding message"


@pytest.mark.asyncio
async def test_titles_at_turn_2_and_publishes_event(config, stub_llm):
    index = ConversationIndex(config)
    conv = index.create("alice", "Opening scaffolding message")
    _seed(config, conv.conv_id, 2)
    stub_llm.response = {"content": '  "Refined conversation title."  '}
    bus, events = _bus_with_recorder()

    await maybe_auto_title(config, conv.conv_id, bus)

    assert len(stub_llm) == 1
    updated = index.get(conv.conv_id)
    assert updated.title == "Refined conversation title"
    assert updated.custom_title is False
    assert events == [
        {
            "type": "conv_renamed",
            "conv_id": conv.conv_id,
            "title": "Refined conversation title",
            "updated_at": updated.updated_at,
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("turns", [3, 4, 6, 7, 21])
async def test_no_attempt_off_cadence(config, stub_llm, turns):
    index = ConversationIndex(config)
    conv = index.create("alice", "Opening scaffolding message")
    _seed(config, conv.conv_id, turns)
    stub_llm.response = {"content": "Some new title"}

    await maybe_auto_title(config, conv.conv_id, EventBus())

    assert stub_llm == []
    assert index.get(conv.conv_id).title == "Opening scaffolding message"


@pytest.mark.asyncio
async def test_later_cadence_points_fire(config, stub_llm):
    index = ConversationIndex(config)
    conv = index.create("alice", "Opening scaffolding message")
    _seed(config, conv.conv_id, 3)
    stub_llm.response = {"content": "Title at three"}
    await maybe_auto_title(config, conv.conv_id, EventBus())
    assert stub_llm == []  # turn 3 is not a cadence point

    _seed(config, conv.conv_id, 2)  # bring the total to 5 turns
    stub_llm.response = {"content": "Title at five"}
    await maybe_auto_title(config, conv.conv_id, EventBus())
    assert len(stub_llm) == 1
    assert index.get(conv.conv_id).title == "Title at five"


@pytest.mark.asyncio
async def test_custom_title_never_re_titled(config, stub_llm):
    index = ConversationIndex(config)
    conv = index.create("alice", "Opening scaffolding message")
    index.rename(conv.conv_id, "User kept this", manual=True)
    _seed(config, conv.conv_id, 2)
    stub_llm.response = {"content": "Should not apply"}

    await maybe_auto_title(config, conv.conv_id, EventBus())

    assert stub_llm == []
    assert index.get(conv.conv_id).title == "User kept this"


@pytest.mark.asyncio
async def test_no_retitle_when_title_unchanged(config, stub_llm):
    index = ConversationIndex(config)
    conv = index.create("alice", "Same title")
    _seed(config, conv.conv_id, 2)
    stub_llm.response = {"content": "same TITLE"}
    bus, events = _bus_with_recorder()

    await maybe_auto_title(config, conv.conv_id, bus)

    assert len(stub_llm) == 1
    assert index.get(conv.conv_id).title == "Same title"
    assert events == []


@pytest.mark.asyncio
async def test_unknown_conv_is_noop(config, stub_llm):
    _seed(config, "web-alice-00000000", 2)
    stub_llm.response = {"content": "Title"}

    await maybe_auto_title(config, "web-alice-00000000", EventBus())

    assert stub_llm == []


@pytest.mark.asyncio
async def test_llm_failure_is_swallowed(config, stub_llm, monkeypatch):
    index = ConversationIndex(config)
    conv = index.create("alice", "Opening scaffolding message")
    _seed(config, conv.conv_id, 2)

    async def boom(*a, **k):
        raise RuntimeError("provider down")

    monkeypatch.setattr(auto_titling.llm, "call_llm", boom)

    await maybe_auto_title(config, conv.conv_id, EventBus())  # must not raise

    assert index.get(conv.conv_id).title == "Opening scaffolding message"


@pytest.mark.asyncio
async def test_dedup_across_concurrent_triggers(config, stub_llm):
    """Two tabs of the same conv both see turn_complete: one LLM call only."""
    index = ConversationIndex(config)
    conv = index.create("alice", "Opening scaffolding message")
    _seed(config, conv.conv_id, 2)
    stub_llm.response = {"content": "Deduped title"}
    bus, events = _bus_with_recorder()

    await asyncio.gather(
        maybe_auto_title(config, conv.conv_id, bus),
        maybe_auto_title(config, conv.conv_id, bus),
    )

    assert len(stub_llm) == 1
    assert index.get(conv.conv_id).title == "Deduped title"
    assert len(events) == 1


# -- guard order and turn counting ---------------------------------------------


@pytest.mark.asyncio
async def test_custom_title_skips_archive_read(config, stub_llm, monkeypatch):
    """The user-rename guard bails out before any archive read (#1072 F1)."""
    index = ConversationIndex(config)
    conv = index.create("alice", "Opening scaffolding message")
    index.rename(conv.conv_id, "User kept this", manual=True)
    _seed(config, conv.conv_id, 2)
    calls = _spy_archive_reads(monkeypatch)

    await maybe_auto_title(config, conv.conv_id, EventBus())

    assert calls == []
    assert stub_llm == []


@pytest.mark.asyncio
async def test_unknown_conv_skips_archive_read(config, stub_llm, monkeypatch):
    """Conversations absent from the web index bail before any archive read."""
    _seed(config, "web-alice-00000000", 2)
    calls = _spy_archive_reads(monkeypatch)

    await maybe_auto_title(config, "web-alice-00000000", EventBus())

    assert calls == []
    assert stub_llm == []


@pytest.mark.asyncio
async def test_exhausted_conv_skips_archive_read(config, stub_llm, monkeypatch):
    """Once the last cadence point was attempted, later turns skip the
    archive read entirely (#1072 F1)."""
    index = ConversationIndex(config)
    conv = index.create("alice", "Opening scaffolding message")
    _seed(config, conv.conv_id, 20)
    stub_llm.response = {"content": "Final title"}

    await maybe_auto_title(config, conv.conv_id, EventBus())
    assert len(stub_llm) == 1

    _seed(config, conv.conv_id, 1)  # a later turn brings the total to 21
    calls = _spy_archive_reads(monkeypatch)
    await maybe_auto_title(config, conv.conv_id, EventBus())
    await maybe_auto_title(config, conv.conv_id, EventBus())

    assert calls == []
    assert len(stub_llm) == 1
    assert index.get(conv.conv_id).title == "Final title"


@pytest.mark.asyncio
async def test_widget_response_reaches_cadence(config, stub_llm):
    """Two real user turns plus one widget response counts as 2 turns, so
    the turn-2 cadence fires (#1072 note 2)."""
    index = ConversationIndex(config)
    conv = index.create("alice", "Opening scaffolding message")
    _seed(config, conv.conv_id, 2)
    append_message(
        config,
        conv.conv_id,
        {"role": "user", "source": "widget_response", "content": "widget pick"},
    )
    stub_llm.response = {"content": "Real turn title"}

    await maybe_auto_title(config, conv.conv_id, EventBus())

    assert len(stub_llm) == 1
    assert index.get(conv.conv_id).title == "Real turn title"


@pytest.mark.asyncio
async def test_widget_response_does_not_reach_cadence(config, stub_llm):
    """One real user turn plus one widget response is 1 turn, not 2: no
    turn-2 attempt."""
    index = ConversationIndex(config)
    conv = index.create("alice", "Opening scaffolding message")
    _seed(config, conv.conv_id, 1)
    append_message(
        config,
        conv.conv_id,
        {"role": "user", "source": "widget_response", "content": "widget pick"},
    )
    stub_llm.response = {"content": "Should not apply"}

    await maybe_auto_title(config, conv.conv_id, EventBus())

    assert stub_llm == []
    assert index.get(conv.conv_id).title == "Opening scaffolding message"


@pytest.mark.asyncio
async def test_synthetic_messages_excluded_from_turn_count(config, stub_llm):
    """Reflection retries and system updates (both marked with source and
    legacy unmarked) do not count as user turns (#1132)."""
    index = ConversationIndex(config)
    conv = index.create("alice", "Opening scaffolding message")
    _seed(config, conv.conv_id, 1)

    # 1 real user turn + marked reflection retry = 1 turn (not 2)
    append_message(
        config,
        conv.conv_id,
        {"role": "user", "source": "reflection_retry", "content": "[reflection] Try again"},
    )
    # Marked system update
    append_message(
        config,
        conv.conv_id,
        {"role": "user", "source": "system_update", "content": "[System Update: tools changed]"},
    )
    # Legacy unmarked reflection
    append_message(
        config,
        conv.conv_id,
        {"role": "user", "content": "[reflection] Legacy critique"},
    )
    # Legacy unmarked system update
    append_message(
        config,
        conv.conv_id,
        {"role": "user", "content": "[System Update: prompt changed]"},
    )

    stub_llm.response = {"content": "Should not apply"}
    await maybe_auto_title(config, conv.conv_id, EventBus())

    assert stub_llm == []
    assert index.get(conv.conv_id).title == "Opening scaffolding message"

    # Now add a 2nd real turn; now count is 2 and cadence fires
    _seed(config, conv.conv_id, 1)
    stub_llm.response = {"content": "Real turn 2 title"}
    await maybe_auto_title(config, conv.conv_id, EventBus())

    assert len(stub_llm) == 1
    assert index.get(conv.conv_id).title == "Real turn 2 title"


def test_synthetic_messages_excluded_from_history_text(config):
    """Synthetic runtime messages are omitted from the history summary
    passed to the titling prompt (#1132)."""
    conv_id = "web-alice-00000000"
    append_message(config, conv_id, {"role": "user", "content": "Real prompt"})
    append_message(config, conv_id, {"role": "assistant", "content": "Assistant answer"})
    append_message(
        config,
        conv_id,
        {"role": "user", "source": "reflection_retry", "content": "[reflection] Critique"},
    )
    append_message(
        config,
        conv_id,
        {"role": "user", "source": "system_update", "content": "[System Update: info]"},
    )
    append_message(
        config,
        conv_id,
        {"role": "user", "source": "widget_response", "content": "button clicked"},
    )

    history = auto_titling._history_text(config, conv_id)
    assert "Real prompt" in history
    assert "Assistant answer" in history
    assert "[reflection]" not in history
    assert "[System Update:" not in history
    assert "button clicked" not in history


# -- head + tail history window (#1979) ---------------------------------------


def _seed_distinct(config, conv_id: str, count: int) -> None:
    """Seed `count` alternating messages whose content names their index."""
    for i in range(count):
        role = "user" if i % 2 == 0 else "assistant"
        append_message(config, conv_id, {"role": role, "content": f"message-{i:03d}"})


def test_short_conversation_history_unchanged(config):
    """An archive shorter than head + tail renders once, in order, with no
    marker (#1979). This is today's behaviour and must not change."""
    conv_id = "web-alice-00000000"
    _seed_distinct(config, conv_id, 6)

    history = auto_titling._history_text(config, conv_id)

    assert auto_titling.GAP_MARKER not in history
    assert history.splitlines() == [
        "user: message-000",
        "assistant: message-001",
        "user: message-002",
        "assistant: message-003",
        "user: message-004",
        "assistant: message-005",
    ]


def test_history_at_exact_window_size_renders_once_without_marker(config):
    """When the archive is exactly head + tail, the windows are contiguous:
    every message appears once and there is no gap to mark (#1979)."""
    conv_id = "web-alice-00000000"
    total = auto_titling.HEAD_HISTORY_MESSAGES + auto_titling.TAIL_HISTORY_MESSAGES
    _seed_distinct(config, conv_id, total)

    history = auto_titling._history_text(config, conv_id)

    lines = history.splitlines()
    assert auto_titling.GAP_MARKER not in history
    assert len(lines) == total
    assert lines[0] == "user: message-000"
    assert lines[-1] == f"assistant: message-{total - 1:03d}"


def test_long_conversation_includes_both_ends_and_omits_middle(config):
    """A long archive samples the opening and the tail, and the middle is
    absent — proving this is two windows, not a widened tail (#1979)."""
    conv_id = "web-alice-00000000"
    _seed_distinct(config, conv_id, 100)

    history = auto_titling._history_text(config, conv_id)

    # Opening message and final message survive.
    assert "message-000" in history
    assert "message-099" in history
    # Middle messages are sliced away on both sides.
    assert "message-050" not in history
    assert "message-012" not in history
    assert "message-071" not in history
    # The window boundary messages are present.
    assert f"message-{auto_titling.HEAD_HISTORY_MESSAGES - 1:03d}" in history
    assert f"message-{100 - auto_titling.TAIL_HISTORY_MESSAGES:03d}" in history
    # Exactly one gap marker separates the two windows.
    assert history.splitlines().count(auto_titling.GAP_MARKER) == 1


def test_gap_marker_absent_when_windows_overlap(config):
    """A conversation just under head + tail has contiguous windows, so the
    two blocks are rendered as one and no marker is inserted (#1979)."""
    conv_id = "web-alice-00000000"
    total = auto_titling.HEAD_HISTORY_MESSAGES + auto_titling.TAIL_HISTORY_MESSAGES
    _seed_distinct(config, conv_id, total - 1)

    history = auto_titling._history_text(config, conv_id)

    assert auto_titling.GAP_MARKER not in history
    assert history.splitlines() == [
        f"{'user' if i % 2 == 0 else 'assistant'}: message-{i:03d}" for i in range(total - 1)
    ]


def test_head_window_skips_synthetic_messages(config):
    """A synthetic user message among the opening messages is skipped, so the
    head window cannot leak session preamble into the title prompt (#1979)."""
    conv_id = "web-alice-00000000"
    append_message(
        config,
        conv_id,
        {"role": "user", "source": "system_update", "content": "[System Update: session preamble]"},
    )
    _seed_distinct(config, conv_id, 60)

    history = auto_titling._history_text(config, conv_id)

    assert "session preamble" not in history
    assert "[System Update:" not in history
    # The real opening message still anchors the head window.
    assert "message-000" in history
    assert auto_titling.GAP_MARKER in history


def test_per_message_truncation_applies_in_both_windows(config):
    """The 400-character truncation applies to head and tail messages alike
    (#1979)."""
    conv_id = "web-alice-00000000"
    long_head = "H" * (auto_titling.MAX_MESSAGE_CHARS + 50)
    long_tail = "T" * (auto_titling.MAX_MESSAGE_CHARS + 50)
    append_message(config, conv_id, {"role": "user", "content": long_head})
    for i in range(50):
        append_message(config, conv_id, {"role": "user", "content": f"middle-{i:03d}"})
    append_message(config, conv_id, {"role": "assistant", "content": long_tail})

    history = auto_titling._history_text(config, conv_id)

    assert long_head not in history
    assert long_tail not in history
    assert f"user: {'H' * auto_titling.MAX_MESSAGE_CHARS}…" in history
    assert f"assistant: {'T' * auto_titling.MAX_MESSAGE_CHARS}…" in history


@pytest.mark.asyncio
async def test_superseded_older_cadence_discarded_when_resolved_out_of_order(config, monkeypatch):
    """If a titling request for turn 15 finishes after a request for turn 20,
    the turn 15 result is discarded rather than overwriting the newer title (#1132)."""
    index = ConversationIndex(config)
    conv = index.create("alice", "Opening scaffolding message")
    bus, events = _bus_with_recorder()

    _seed(config, conv.conv_id, 15)

    turn_15_paused = asyncio.Event()
    turn_15_continue = asyncio.Event()

    async def fake_call_llm(cfg, messages, **kwargs):
        if not turn_15_paused.is_set():
            turn_15_paused.set()
            await turn_15_continue.wait()
            return {"content": "Turn 15 Title"}
        return {"content": "Turn 20 Title"}

    monkeypatch.setattr("decafclaw.llm.call_llm", fake_call_llm)

    # Launch turn 15 titling in background
    task_15 = asyncio.create_task(maybe_auto_title(config, conv.conv_id, bus))
    await turn_15_paused.wait()

    # Advance conversation to turn 20 while turn 15 is paused
    _seed(config, conv.conv_id, 5)

    # Run turn 20 titling to completion
    await maybe_auto_title(config, conv.conv_id, bus)

    assert index.get(conv.conv_id).title == "Turn 20 Title"
    assert len(events) == 1
    assert events[0]["title"] == "Turn 20 Title"

    # Now let turn 15 finish
    turn_15_continue.set()
    await task_15

    # Title must still be Turn 20 Title, and no superseded event published
    assert index.get(conv.conv_id).title == "Turn 20 Title"
    assert len(events) == 1


# -- title normalization --------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('"Quoted title"', "Quoted title"),
        ("  Padded  title  ", "Padded title"),
        ("Trailing punctuation.", "Trailing punctuation"),
        ("  ", ""),
        ("", ""),
    ],
)
def test_clean_title(raw, expected):
    assert _clean_title(raw) == expected


# -- websocket post-turn hook ---------------------------------------------------


@pytest.mark.asyncio
async def test_turn_complete_fires_background_titling(config, stub_llm, monkeypatch):
    """The turn_complete branch schedules the titling task and does not
    block on it: the client's TURN_COMPLETE frame goes out first."""
    index = ConversationIndex(config)
    conv = index.create("alice", "Opening scaffolding message")
    _seed(config, conv.conv_id, 2)
    stub_llm.response = {"content": "Hook title"}

    manager = MagicMock()
    captured: dict = {}

    def fake_subscribe(conv_id, callback):
        captured["callback"] = callback
        return "sub-1"

    manager.subscribe.side_effect = fake_subscribe

    sent = []

    async def ws_send(msg):
        sent.append(msg)

    state = {"config": config, "event_bus": EventBus(), "manager": manager, "ws_send": ws_send}
    websocket._subscribe_to_conv(state, conv.conv_id)

    # Spy on task creation so we can await the background work deterministically.
    created = []
    real_create_task = asyncio.create_task

    def spy_create_task(coro, **kwargs):
        task = real_create_task(coro, **kwargs)
        created.append(task)
        return task

    monkeypatch.setattr(asyncio, "create_task", spy_create_task)

    await captured["callback"]({"type": "turn_complete", "conv_id": conv.conv_id})

    # The turn frame is delivered; exactly one background task was scheduled.
    assert sent == [{"type": "turn_complete", "conv_id": conv.conv_id}]
    assert len(created) == 1

    # stub_llm shares this test's monkeypatch instance, so keep the patch in
    # place until the background task has actually run.
    await asyncio.gather(*created)
    monkeypatch.undo()

    assert index.get(conv.conv_id).title == "Hook title"


@pytest.mark.asyncio
async def test_conv_renamed_forwarder_filters_by_user(config):
    """The bus forwarder only relays conv_renamed events for this user's
    web conversations, with the client wire shape."""
    sent = []

    async def ws_send(msg):
        sent.append(msg)

    forward = websocket._make_conv_renamed_forwarder(ws_send, "alice")

    await forward({"type": "conv_renamed", "conv_id": "web-alice-12345678", "title": "Mine", "updated_at": "t1"})
    await forward({"type": "conv_renamed", "conv_id": "web-bob-12345678", "title": "Not mine", "updated_at": "t2"})
    await forward({"type": "conversation_status", "conv_id": "web-alice-12345678", "status": "idle"})
    await forward({"type": "conv_renamed", "conv_id": "system-20260101-000000", "title": "System", "updated_at": "t3"})

    assert sent == [{"type": "conv_renamed", "conv_id": "web-alice-12345678", "title": "Mine", "updated_at": "t1"}]


@pytest.mark.asyncio
async def test_conv_renamed_forwarder_colliding_usernames(config):
    """A socket for 'alice' must never receive events for 'alice-team' (#1132)."""
    alice_sent = []
    team_sent = []

    async def alice_ws(msg):
        alice_sent.append(msg)

    async def team_ws(msg):
        team_sent.append(msg)

    alice_forward = websocket._make_conv_renamed_forwarder(alice_ws, "alice")
    team_forward = websocket._make_conv_renamed_forwarder(team_ws, "alice-team")

    team_event = {
        "type": "conv_renamed",
        "conv_id": "web-alice-team-12345678",
        "title": "Team Secret Discussion",
        "updated_at": "t1",
    }
    await alice_forward(team_event)
    await team_forward(team_event)

    assert alice_sent == []
    assert team_sent == [
        {
            "type": "conv_renamed",
            "conv_id": "web-alice-team-12345678",
            "title": "Team Secret Discussion",
            "updated_at": "t1",
        }
    ]


# -- on-demand retitling (#1156) ----------------------------------------------


@pytest.mark.asyncio
async def test_on_demand_retitle_success(config, stub_llm):
    config.agent_path.mkdir(parents=True, exist_ok=True)
    index = ConversationIndex(config)
    conv = index.create("alice", "Original title")
    _seed(config, conv.conv_id, 3)

    bus, events = _bus_with_recorder()
    stub_llm.response = {"content": "Fresh Summary Title"}

    ok, title = await auto_titling.retitle_conversation(config, conv.conv_id, bus)
    assert ok is True
    assert title == "Fresh Summary Title"

    updated = index.get(conv.conv_id)
    assert updated is not None
    assert updated.title == "Fresh Summary Title"
    assert updated.custom_title is False

    assert len(events) == 1
    assert events[0]["type"] == "conv_renamed"
    assert events[0]["conv_id"] == conv.conv_id
    assert events[0]["title"] == "Fresh Summary Title"


@pytest.mark.asyncio
async def test_on_demand_retitle_bypasses_cadence_and_exhausted(config, stub_llm):
    """An on-demand retitle runs regardless of turn count or exhausted state."""
    config.agent_path.mkdir(parents=True, exist_ok=True)
    index = ConversationIndex(config)
    conv = index.create("alice", "Original title")
    _seed(config, conv.conv_id, 25)
    auto_titling._exhausted.add(conv.conv_id)

    bus, events = _bus_with_recorder()
    stub_llm.response = {"content": "Bypassed Cadence Title"}

    ok, title = await auto_titling.retitle_conversation(config, conv.conv_id, bus)
    assert ok is True
    assert title == "Bypassed Cadence Title"
    assert index.get(conv.conv_id).title == "Bypassed Cadence Title"


@pytest.mark.asyncio
async def test_on_demand_retitle_clears_custom_title_and_restores_periodic_cadence(config, stub_llm):
    """An on-demand retitle overrides custom_title and clears it so periodic refinement continues."""
    config.agent_path.mkdir(parents=True, exist_ok=True)
    index = ConversationIndex(config)
    conv = index.create("alice", "Original")
    _seed(config, conv.conv_id, 3)

    # User manually renamed it earlier:
    index.rename(conv.conv_id, "User Renamed Manually", manual=True)
    assert index.get(conv.conv_id).custom_title is True

    bus, events = _bus_with_recorder()
    stub_llm.response = {"content": "Regenerated Title"}

    ok, title = await auto_titling.retitle_conversation(config, conv.conv_id, bus)
    assert ok is True
    assert title == "Regenerated Title"
    assert index.get(conv.conv_id).custom_title is False

    # Periodic auto-titling at next cadence (turn 5) is no longer blocked:
    _seed(config, conv.conv_id, 2)
    stub_llm.response = {"content": "Turn 5 Refined Title"}
    await maybe_auto_title(config, conv.conv_id, bus)
    assert index.get(conv.conv_id).title == "Turn 5 Refined Title"


@pytest.mark.asyncio
async def test_on_demand_retitle_fails_open_on_llm_error(config, monkeypatch):
    """Fails open with error message without raising or mutating title."""
    config.agent_path.mkdir(parents=True, exist_ok=True)
    index = ConversationIndex(config)
    conv = index.create("alice", "Original title")
    _seed(config, conv.conv_id, 2)

    async def broken_llm(*args, **kwargs):
        raise RuntimeError("API timeout")

    monkeypatch.setattr("decafclaw.llm.call_llm", broken_llm)

    bus, events = _bus_with_recorder()
    ok, err = await auto_titling.retitle_conversation(config, conv.conv_id, bus)
    assert ok is False
    assert "Failed to generate title" in err
    assert index.get(conv.conv_id).title == "Original title"
    assert events == []


@pytest.mark.asyncio
async def test_on_demand_retitle_empty_history(config, stub_llm):
    """Fails open when conversation has no messages."""
    config.agent_path.mkdir(parents=True, exist_ok=True)
    index = ConversationIndex(config)
    conv = index.create("alice", "Opening message")

    bus, events = _bus_with_recorder()
    ok, err = await auto_titling.retitle_conversation(config, conv.conv_id, bus)
    assert ok is False
    assert "Not enough conversation history" in err
    assert index.get(conv.conv_id).title == "Opening message"
    assert events == []


@pytest.mark.asyncio
async def test_on_demand_retitle_unknown_conv(config):
    bus, events = _bus_with_recorder()
    ok, err = await auto_titling.retitle_conversation(config, "web-alice-missing", bus)
    assert ok is False
    assert "Conversation not found" in err
    assert events == []
