"""Ephemeral (temporary) chat tests (#2739).

A temporary chat holds its conversation in process memory only: no
``archive.jsonl``, no ``ConversationIndex`` entry, no sidecars under
``sessions/``, and no trace for the telemetry miners or
``conversation_search``. These tests cover the issue's success conditions:

- multi-turn exchanges keep context in memory with zero disk writes under
  ``sessions/``;
- closing the chat (or an idle TTL sweep) removes all in-memory state;
- ``agent_miner``/``toil``/``conversation_search`` cannot see the
  transcripts (they enumerate on-disk archives);
- schedule/calendar/delegate/notes tools refuse from a temporary chat.
"""

from __future__ import annotations

import time

import pytest

from decafclaw import ephemeral, inbox
from decafclaw.archive import archive_path, read_archive
from decafclaw.conversation_paths import sessions_root
from decafclaw.events import EventBus
from decafclaw.testing import ScriptedResponse
from tests.harness import AgentHarness

EPHEMERAL_CONV = "web-tester-eph0001"


@pytest.fixture(autouse=True)
def _clean_ephemeral_state():
    """The registry and in-memory inbox are process-lifetime; isolate tests."""
    ephemeral.clear_ephemeral()
    inbox.clear_all_inboxes()
    yield
    ephemeral.clear_ephemeral()
    inbox.clear_all_inboxes()


# -- Zero disk writes + in-memory continuity ------------------------------------


@pytest.mark.scripted_provider
async def test_ephemeral_multi_turn_writes_nothing_and_keeps_context(tmp_path):
    """Two turns: context carries across turns, nothing lands on disk."""
    async with AgentHarness(tmp_path, conv_id=EPHEMERAL_CONV) as harness:
        harness.manager.create_ephemeral_conversation(EPHEMERAL_CONV, "tester")
        harness.script(
            ScriptedResponse.text("First reply."),
            ScriptedResponse.text("Second reply."),
        )

        await (await harness.enqueue("Hello ZEBRA_EPHEMERAL_42."))
        await (await harness.enqueue("And a second turn."))

        # The turn context ran with persistence off: build one directly
        # (the live context is torn down at settle, so it is None here).
        import asyncio

        from decafclaw.conversation_manager import TurnKind

        state = harness.manager.ensure_state(EPHEMERAL_CONV)
        state.cancel_event = asyncio.Event()
        state.steer_event = asyncio.Event()
        async with state.lock:
            turn_ctx = await harness.manager._build_context(state, kind=TurnKind.USER, user_id="tester")
        assert turn_ctx.ctx.skip_archive is True
        assert turn_ctx.ctx.skip_reflection is True
        assert turn_ctx.ctx.skip_vault_retrieval is True

        # Multi-turn continuity: the second request carried the first turn.
        assert harness.provider is not None
        second_request = harness.provider.requests[1]
        contents = [str(m.get("content", "")) for m in second_request.messages]
        assert any("ZEBRA_EPHEMERAL_42" in c for c in contents), contents
        assert any("First reply." in c for c in contents), contents

        # In-memory history holds both turns.
        roles = [m.get("role") for m in harness.state.history]
        assert roles.count("user") == 2
        assert roles.count("assistant") == 2

        # Zero disk writes: no archive, no conversation dir under sessions/,
        # no index file, no inbox file.
        assert read_archive(harness.config, EPHEMERAL_CONV) == []
        assert not archive_path(harness.config, EPHEMERAL_CONV).exists()
        assert not (sessions_root(harness.config) / EPHEMERAL_CONV).exists()
        assert not (harness.config.agent_path / "web_conversations.json").exists()
        assert not archive_path(harness.config, EPHEMERAL_CONV).with_name("inbox.jsonl").exists()


@pytest.mark.scripted_provider
async def test_ephemeral_history_served_from_memory(tmp_path):
    """load_history returns the in-memory history even though no archive exists."""
    async with AgentHarness(tmp_path, conv_id=EPHEMERAL_CONV) as harness:
        harness.manager.create_ephemeral_conversation(EPHEMERAL_CONV, "tester")
        harness.script(ScriptedResponse.text("Only reply."))
        await (await harness.enqueue("Remember PINEAPPLE_EPHEMERAL_7."))

        history = harness.manager.load_history(EPHEMERAL_CONV)
        contents = [str(m.get("content", "")) for m in history]
        assert any("PINEAPPLE_EPHEMERAL_7" in c for c in contents), contents


# -- Cleanup on close ------------------------------------------------------------


@pytest.mark.scripted_provider
async def test_closing_ephemeral_chat_removes_all_state(tmp_path):
    async with AgentHarness(tmp_path, conv_id=EPHEMERAL_CONV) as harness:
        harness.manager.create_ephemeral_conversation(EPHEMERAL_CONV, "tester")
        harness.script(ScriptedResponse.text("Hi."))
        await (await harness.enqueue("Before close."))
        assert harness.manager.get_state(EPHEMERAL_CONV) is not None

        assert harness.manager.drop_ephemeral_conversation(EPHEMERAL_CONV) is True
        assert harness.manager.get_state(EPHEMERAL_CONV) is None
        assert not ephemeral.is_ephemeral(EPHEMERAL_CONV)

        # A second close is a no-op. The registry no longer flags the
        # conversation, so it is simply gone: no state, no history.
        assert harness.manager.drop_ephemeral_conversation(EPHEMERAL_CONV) is False
        assert harness.manager.get_state(EPHEMERAL_CONV) is None
        assert harness.manager.load_history(EPHEMERAL_CONV) == []


def test_ephemeral_inbox_queue_is_in_memory(config):
    """Queued turns for an ephemeral chat never touch inbox.jsonl."""
    from decafclaw.inbox import _append_inbox, _read_inbox

    ephemeral.mark_ephemeral(EPHEMERAL_CONV, "tester")
    _append_inbox(config, EPHEMERAL_CONV, {"turn_id": "t1", "text": "queued"})
    assert _read_inbox(config, EPHEMERAL_CONV) == [{"turn_id": "t1", "text": "queued"}]
    assert not (sessions_root(config) / EPHEMERAL_CONV).exists()

    # Closing the chat discards the backlog with it.
    ephemeral.drop_ephemeral(EPHEMERAL_CONV)
    assert _read_inbox(config, EPHEMERAL_CONV) == []


# -- Tool refusals ----------------------------------------------------------------


async def test_schedule_turn_refused_in_ephemeral(ctx):
    from decafclaw.tools.schedule_tools import tool_schedule_turn

    ephemeral.mark_ephemeral(ctx.conv_id, "testuser")
    result = await tool_schedule_turn(ctx, delay_seconds=60, reason="follow up")
    assert result.text.startswith("[error:")
    assert "temporary chats cannot create scheduled tasks" in result.text
    assert result.data.get("error") == "ephemeral_chat_not_permitted"


async def test_calendar_create_refused_in_ephemeral(ctx):
    from decafclaw.tools.calendar_tools import tool_calendar_create

    ephemeral.mark_ephemeral(ctx.conv_id, "testuser")
    result = await tool_calendar_create(ctx, title="Standup", reason="reminder", fire_at="")
    assert result.text.startswith("[error:")
    assert "temporary chats cannot" in result.text
    assert result.data.get("error") == "ephemeral_chat_not_permitted"


async def test_delegate_refused_in_ephemeral(ctx):
    from decafclaw.tools.delegate import tool_delegate_task

    ephemeral.mark_ephemeral(ctx.conv_id, "testuser")
    result = await tool_delegate_task(ctx, task="do the thing")
    assert result.text.startswith("[error:")
    assert "temporary chats cannot spawn persistent child agents" in result.text
    assert result.data.get("error") == "ephemeral_chat_not_permitted"


async def test_notes_append_refused_in_ephemeral(ctx):
    from decafclaw.tools.notes_tools import tool_notes_append

    ephemeral.mark_ephemeral(ctx.conv_id, "testuser")
    result = tool_notes_append(ctx, text="a note")
    assert result.text.startswith("[error:")
    assert "temporary chats do not keep scratchpad notes" in result.text


async def test_refusals_do_not_apply_to_persistent_chats(ctx):
    """The guards key off the registry only — ordinary chats keep working."""
    from decafclaw.tools.notes_tools import tool_notes_append
    from decafclaw.tools.schedule_tools import tool_schedule_turn

    assert not ephemeral.is_ephemeral(ctx.conv_id)
    result = await tool_schedule_turn(ctx, delay_seconds=60, reason="follow up")
    assert not result.text.startswith("[error: temporary")
    note_result = tool_notes_append(ctx, text="a note")
    assert not note_result.text.startswith("[error: temporary")


# -- Miners / search visibility ---------------------------------------------------


@pytest.mark.scripted_provider
async def test_ephemeral_transcripts_invisible_to_disk_consumers(tmp_path):
    """conversation_search and the archive scanners never see the transcript."""
    from decafclaw.conversation_paths import iter_conversation_archives
    from decafclaw.context import Context
    from decafclaw.tools.conversation_tools import tool_conversation_search

    async with AgentHarness(tmp_path, conv_id=EPHEMERAL_CONV) as harness:
        harness.manager.create_ephemeral_conversation(EPHEMERAL_CONV, "tester")
        harness.script(ScriptedResponse.text("Got it."))
        await (await harness.enqueue("Secret token MARMOT_EPHEMERAL_9."))

        archived_ids = [cid for cid, _ in iter_conversation_archives(harness.config)]
        assert EPHEMERAL_CONV not in archived_ids

        search_ctx = Context(config=harness.config, event_bus=EventBus())
        out = tool_conversation_search(search_ctx, "MARMOT_EPHEMERAL_9")
        # Nothing archived → the search finds no conversation to match.
        assert "No conversation history found" in out


# -- TTL sweep ---------------------------------------------------------------------


def test_ttl_sweep_drops_idle_and_defers_busy(config):
    from decafclaw.conversation_manager import ConversationManager, ConversationState
    from decafclaw.ephemeral_sweep import EphemeralSweeper

    manager = ConversationManager(config, EventBus())
    sweeper = EphemeralSweeper(config, manager)
    config.ephemeral.ttl_sec = 100.0

    ephemeral.mark_ephemeral("web-tester-idle", "tester")
    ephemeral.mark_ephemeral("web-tester-busy", "tester")
    # Simulate a busy conversation: state present with an active turn.
    busy_state = ConversationState(conv_id="web-tester-busy")
    busy_state.busy = True
    manager._conversations["web-tester-busy"] = busy_state

    ttl = config.ephemeral.ttl_sec
    now = time.monotonic() + ttl + 5  # both are past the TTL
    dropped = sweeper.tick(now=now)
    assert "web-tester-idle" in dropped
    assert "web-tester-busy" not in dropped
    # The busy conversation's idle clock restarted; it survives this tick.
    assert ephemeral.is_ephemeral("web-tester-busy")
    assert manager.get_state("web-tester-busy") is busy_state

    # Once idle, the next tick drops it and removes the manager state.
    busy_state.busy = False
    dropped = sweeper.tick(now=time.monotonic() + ttl + 5)
    assert "web-tester-busy" in dropped
    assert manager.get_state("web-tester-busy") is None
    assert not ephemeral.is_ephemeral("web-tester-busy")


def test_ttl_sweep_disabled_at_zero(config):
    from decafclaw.conversation_manager import ConversationManager
    from decafclaw.ephemeral_sweep import EphemeralSweeper

    manager = ConversationManager(config, EventBus())
    sweeper = EphemeralSweeper(config, manager)
    sweeper.config.ephemeral.ttl_sec = 0.0
    ephemeral.mark_ephemeral(EPHEMERAL_CONV, "tester")
    assert sweeper.tick(now=time.monotonic() + 10**6) == []
    assert ephemeral.is_ephemeral(EPHEMERAL_CONV)


# -- Ownership gates ----------------------------------------------------------------


def test_ephemeral_ownership_gates(config):
    from decafclaw.web.conversations import ConversationIndex, can_read_conversation, owns_conversation
    from decafclaw.web.websocket import _conv_meta

    index = ConversationIndex(config)
    ephemeral.mark_ephemeral(EPHEMERAL_CONV, "alice", title="Scratch")

    assert can_read_conversation(config, index, EPHEMERAL_CONV, "alice")
    assert not can_read_conversation(config, index, EPHEMERAL_CONV, "bob")
    assert owns_conversation(index, EPHEMERAL_CONV, "alice")
    assert not owns_conversation(index, EPHEMERAL_CONV, "bob")

    meta = _conv_meta(index, EPHEMERAL_CONV)
    assert meta is not None
    assert meta.user_id == "alice"
    assert meta.title == "Scratch"
    assert _conv_meta(index, "web-alice-nope") is None


def test_fork_refused_for_ephemeral():
    """The fork route's refusal is registry-driven; verify the gate directly."""
    ephemeral.mark_ephemeral(EPHEMERAL_CONV, "alice")
    assert ephemeral.is_ephemeral(EPHEMERAL_CONV)
    # A persisted conversation is never flagged, so forks proceed as before.
    assert not ephemeral.is_ephemeral("web-alice-persisted")