"""Ephemeral conversation lifecycle tests (#2798).

Covers the acceptance criteria from the issue: zero disk writes, multi-turn
continuity, cleanup on close, cleanup on restart, and the three refusals
(scheduling, calendar events, background subagents) — plus the two TTL
enforcement layers (lazy access-point checks and the background sweep).

The registry (:mod:`decafclaw.ephemeral`) and the in-memory inbox are module
globals, so every test runs with both isolated (see ``_isolate_ephemeral``).
"""

import asyncio

import pytest

from decafclaw import ephemeral
from decafclaw.archive import archive_path
from decafclaw.conversation_manager import ConversationManager, TurnKind
from decafclaw.events import EventBus


@pytest.fixture(autouse=True)
def _isolate_ephemeral():
    """Clear the process-lifetime registry and in-memory inbox around each test."""
    from decafclaw import inbox

    ephemeral.clear_ephemeral()
    inbox._mem_inbox.clear()
    yield
    ephemeral.clear_ephemeral()
    inbox._mem_inbox.clear()


@pytest.fixture
def manager(config):
    return ConversationManager(config, EventBus())


@pytest.fixture
def index(config):
    from decafclaw.web.conversations import ConversationIndex

    return ConversationIndex(config)


@pytest.fixture
def ephemeral_conv(index, manager):
    """An ephemeral web conversation the manager already tracks."""
    conv = index.create("testuser", title="eph", ephemeral=True)
    manager._get_or_create(conv.conv_id)
    return conv


# -- Registry semantics ---------------------------------------------------------


def test_note_activity_never_creates_registry_entries():
    ephemeral.note_activity("never-seen")
    assert not ephemeral.is_ephemeral("never-seen")

    ephemeral.mark_ephemeral("seen")
    ephemeral.note_activity("seen")
    assert ephemeral.last_activity("seen") is not None
    assert ephemeral.ephemeral_conv_ids() == frozenset({"seen"})


# -- Zero disk writes ------------------------------------------------------------


def test_ephemeral_create_leaves_no_disk_record(index, config):
    conv = index.create("testuser", title="eph", ephemeral=True)
    assert conv.ephemeral is True
    # The in-memory registry resolves it ...
    assert index.get(conv.conv_id) is not None
    # ... but nothing was written to the on-disk index.
    assert not (config.agent_path / "web_conversations.json").exists()


def test_archive_writers_never_touch_disk(config, ephemeral_conv):
    from decafclaw.archive import append_message, write_compacted_history
    from decafclaw.context_sidecars import write_context_sidecar
    from decafclaw.persistence import write_skill_data, write_skills_state

    conv_id = ephemeral_conv.conv_id
    append_message(config, conv_id, {"role": "user", "content": "hello"})
    write_compacted_history(config, conv_id, [{"role": "user", "content": "x"}])
    write_skills_state(config, conv_id, {"skill": "hash"})
    write_skill_data(config, conv_id, {"k": "v"})
    write_context_sidecar(config, conv_id, {"tokens": 1})

    # No archive, no sidecar, not even the conversation directory.
    assert not archive_path(config, conv_id).exists()
    assert not archive_path(config, conv_id).parent.exists()


def test_inbox_queues_in_memory(config, ephemeral_conv):
    from decafclaw.conversation_paths import sidecar_path
    from decafclaw.inbox import _append_inbox, _read_inbox

    conv_id = ephemeral_conv.conv_id
    _append_inbox(config, conv_id, {"text": "queued"})
    assert _read_inbox(config, conv_id) == [{"text": "queued"}]
    assert not sidecar_path(config, conv_id, "inbox.jsonl").exists()


@pytest.mark.asyncio
async def test_full_turn_is_memory_only_and_continues(manager, config, monkeypatch, ephemeral_conv):
    """Two turns on one ephemeral conversation: the turn context carries the
    ephemeral flag, history continues in memory, and no disk trace remains."""
    conv_id = ephemeral_conv.conv_id
    seen: list[dict] = []

    async def fake_run_agent_turn(ctx, user_message, history, **kwargs):
        seen.append(
            {
                "ephemeral": ctx.ephemeral,
                "skip_vault": ctx.skip_vault_retrieval,
                "history_len": len(history),
            }
        )
        # Mirror the real agent loop: append to the live history list (the
        # same object the manager serves) and archive (a no-op here).
        from decafclaw.archive import append_message

        history.append({"role": "user", "content": user_message})
        append_message(ctx.config, ctx.conv_id, {"role": "user", "content": user_message})
        history.append({"role": "assistant", "content": "reply"})
        from decafclaw.media import ToolResult

        return ToolResult(text="reply")

    monkeypatch.setattr("decafclaw.agent.run_agent_turn", fake_run_agent_turn)

    future = await manager.enqueue_turn(conv_id=conv_id, kind=TurnKind.USER, prompt="first", user_id="u")
    await asyncio.wait_for(future, timeout=5.0)
    future = await manager.enqueue_turn(conv_id=conv_id, kind=TurnKind.USER, prompt="second", user_id="u")
    await asyncio.wait_for(future, timeout=5.0)

    # Ephemeral wiring reached the turn context.
    assert seen[0]["ephemeral"] is True
    assert seen[0]["skip_vault"] is True
    # Multi-turn continuity: the second turn saw the first turn's messages.
    assert seen[0]["history_len"] == 0
    assert seen[1]["history_len"] == 2

    # Zero disk writes: no archive, no conversation directory, no index file.
    assert not archive_path(config, conv_id).exists()
    assert not archive_path(config, conv_id).parent.exists()
    assert not (config.agent_path / "web_conversations.json").exists()

    # The in-memory history is the only source, and it holds both turns.
    roles = [m["role"] for m in manager.load_history(conv_id)]
    assert roles == ["user", "assistant", "user", "assistant"]


# -- Cleanup on close -------------------------------------------------------------


def test_close_drops_state_registry_and_queued_turns(config, manager, ephemeral_conv):
    from decafclaw.inbox import _append_inbox, _read_inbox

    conv_id = ephemeral_conv.conv_id
    state = manager.get_state(conv_id)
    assert state is not None
    state.history.append({"role": "user", "content": "hi"})
    _append_inbox(config, conv_id, {"text": "queued"})

    assert manager.discard_conversation(conv_id) is True
    assert not ephemeral.is_ephemeral(conv_id)
    assert manager.get_state(conv_id) is None
    # No archive on disk to resurrect from.
    assert manager.load_history(conv_id) == []
    assert _read_inbox(config, conv_id) == []

    # Non-ephemeral conversations persist through the normal delete path.
    assert manager.discard_conversation("persistent-conv") is False


# -- Cleanup on restart -----------------------------------------------------------


def test_restart_drops_ephemeral_conversations(config, manager, index, ephemeral_conv):
    """The registry dies with the process: after a restart every probe of an
    old ephemeral id reports unknown, because nothing was ever on disk."""
    conv_id = ephemeral_conv.conv_id
    manager.get_state(conv_id).history.append({"role": "user", "content": "hi"})

    # Simulate the process restart: the registry is gone and a fresh manager
    # holds no conversation state.
    ephemeral.clear_ephemeral()
    fresh_manager = ConversationManager(config, EventBus())

    assert fresh_manager.get_state(conv_id) is None
    assert fresh_manager.load_history(conv_id) == []
    assert index.get(conv_id) is None
    assert not archive_path(config, conv_id).exists()


# -- Idle TTL enforcement ---------------------------------------------------------


def test_idle_ttl_drops_on_access(manager, monkeypatch):
    from decafclaw import ephemeral_lifecycle

    ephemeral.mark_ephemeral("c-ttl")
    state = manager._get_or_create("c-ttl")
    state.history.append({"role": "user", "content": "hi"})
    # The conversation now sits idle past the TTL.
    monkeypatch.setattr(ephemeral_lifecycle, "EPHEMERAL_IDLE_TTL_SEC", 0)

    # The lazy access-point check drops the expired conversation instead of
    # letting it resurrect.
    assert manager.get_state("c-ttl") is None
    assert not ephemeral.is_ephemeral("c-ttl")


def test_busy_conversation_survives_ttl(manager, monkeypatch):
    from decafclaw import ephemeral_lifecycle

    ephemeral.mark_ephemeral("c-busy")
    state = manager._get_or_create("c-busy")
    state.busy = True
    monkeypatch.setattr(ephemeral_lifecycle, "EPHEMERAL_IDLE_TTL_SEC", 0)

    assert manager.get_state("c-busy") is state


def test_sweep_drops_idle_only(manager, monkeypatch):
    from decafclaw import ephemeral_lifecycle

    ephemeral.mark_ephemeral("c-idle")
    ephemeral.mark_ephemeral("c-busy")
    manager._get_or_create("c-busy").busy = True
    monkeypatch.setattr(ephemeral_lifecycle, "EPHEMERAL_IDLE_TTL_SEC", 0)

    assert manager.sweep_ephemeral() == ["c-idle"]
    assert not ephemeral.is_ephemeral("c-idle")
    assert ephemeral.is_ephemeral("c-busy")
    assert manager.get_state("c-busy").busy is True


def test_start_without_running_loop_is_noop(manager):
    # Lazy TTL checks still apply even when no sweep loop ever runs.
    manager.start_ephemeral_sweep()
    assert manager._ephemeral_sweep_task is None


@pytest.mark.asyncio
async def test_sweep_starts_and_stops(manager):
    manager.start_ephemeral_sweep(interval_sec=1.0)
    task = manager._ephemeral_sweep_task
    assert task is not None and not task.done()

    await manager.stop_ephemeral_sweep()
    assert manager._ephemeral_sweep_task is None
    assert task.done()


# -- The three refusals -----------------------------------------------------------


@pytest.mark.asyncio
async def test_schedule_turn_is_refused(ctx):
    from decafclaw.tools.schedule_tools import tool_schedule_turn

    ctx.ephemeral = True
    result = await tool_schedule_turn(ctx, delay_seconds=60, reason="check later")
    assert result.data == {"error": "ephemeral_not_permitted"}
    assert "ephemeral" in result.text


@pytest.mark.asyncio
async def test_calendar_create_is_refused(ctx):
    from decafclaw.tools.calendar_tools import tool_calendar_create

    ctx.ephemeral = True
    result = await tool_calendar_create(ctx, title="standup", reason="daily sync", fire_at="2030-01-01T09:00:00Z")
    assert result.data == {"error": "ephemeral_not_permitted"}
    assert "ephemeral" in result.text


@pytest.mark.asyncio
async def test_background_delegate_is_refused(ctx, monkeypatch):
    from decafclaw.tools import delegate

    async def _no_child(*args, **kwargs):
        raise AssertionError("ephemeral ctx reached run_child_turn despite background=True")

    monkeypatch.setattr(delegate, "run_child_turn", _no_child)
    ctx.ephemeral = True
    result = await delegate.tool_delegate_task(ctx, task="do the thing", background=True)
    assert result.data == {"error": "ephemeral_not_permitted"}
    assert "ephemeral" in result.text


@pytest.mark.asyncio
async def test_awaited_delegate_still_runs(ctx, monkeypatch):
    """The refusal is scoped to background=true: an awaited child resolves
    inside the turn, so ephemeral conversations may still delegate."""
    from decafclaw.tools import delegate

    async def _fake_child(ctx_arg, task, **kwargs):
        return "child reply", None

    monkeypatch.setattr(delegate, "run_child_turn", _fake_child)
    ctx.ephemeral = True
    result = await delegate.tool_delegate_task(ctx, task="do the thing", background=False)
    assert result.text == "child reply"
    assert result.data != {"error": "ephemeral_not_permitted"}
