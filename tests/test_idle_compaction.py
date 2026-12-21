"""Tests for idle auto-compaction of stale conversations (#2736).

Covers the opt-in background sweep that compacts settled, idle conversations
above a size floor through the enabled ``CompactionExtension``: eligibility,
skip conditions (busy turn, pending confirmation, active workflow, below
floor, already compacted), one-compaction-per-settle-generation semantics,
fail-open behavior on summarizer failure, and the manager's settle clock.
"""

import asyncio
import time
from unittest.mock import AsyncMock, patch

import pytest

from decafclaw.archive import append_message, read_archive, read_compacted_history
from decafclaw.compaction import SUMMARY_PREFIX
from decafclaw.config_types import CompactionConfig
from decafclaw.confirmations import ConfirmationAction, ConfirmationRequest
from decafclaw.conversation_manager import ConversationManager, TurnKind, _QueuedConfirmation
from decafclaw.events import EventBus
from decafclaw.extensions import ExtensionManager
from decafclaw.extensions.compaction import CompactionExtension
from decafclaw.idle_compaction import IdleCompactionSweeper

LIFECYCLE = "decafclaw.context.call_llm"


def _summary_response() -> dict:
    return {"content": "Summary of earlier conversation.", "tool_calls": None, "role": "assistant", "usage": None}


@pytest.fixture
def manager(config):
    bus = EventBus()
    return ConversationManager(config, bus)


@pytest.fixture
def sweeper(manager, config):
    config.compaction.idle_timeout_sec = 30.0
    config.compaction.idle_sweep_interval_sec = 60.0
    config.compaction.memory_sweep_enabled = False
    # Mount the enabled CompactionExtension the sweep delegates to, mirroring
    # runtime seeding (default-enabled core extensions).
    ext_manager = ExtensionManager(manager.event_bus, config)
    ext = CompactionExtension({}, config)
    ext_manager.register("compaction", ext)
    ext_manager.enable("compaction")
    manager.extension_manager = ext_manager
    return IdleCompactionSweeper(config, manager)


def _settled(manager, conv_id: str, *, idle_sec: float = 45.0, timeout_used: float = 30.0):
    """Create tracked state for ``conv_id`` with a turn that settled in the past."""
    state = manager._get_or_create(conv_id)
    state.last_settled_at = time.monotonic() - idle_sec
    return state


def _populate_archive(config, conv_id: str, turns: int = 8):
    for i in range(turns):
        append_message(config, conv_id, {"role": "user", "content": f"message {i}"})
        append_message(config, conv_id, {"role": "assistant", "content": f"response {i}"})


# -- Configuration gating ------------------------------------------------------


def test_disabled_by_default(manager, config):
    """``idle_timeout_sec`` defaults to 0: no task, no compaction."""
    sweeper = IdleCompactionSweeper(config, manager)
    assert sweeper._enabled() is False
    sweeper.start()
    assert sweeper._task is None


@pytest.mark.asyncio
async def test_disabled_sweeper_never_compacts(manager, config, sweeper, monkeypatch):
    config.compaction.idle_timeout_sec = 0.0
    _populate_archive(config, "test-conv")
    state = _settled(manager, "test-conv")
    state.history = [{"role": "user", "content": "x"}]
    compact = AsyncMock(return_value=True)
    monkeypatch.setattr("decafclaw.compaction.compact_history", compact)
    assert await sweeper.tick() == []
    compact.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_creates_task_when_enabled_and_stop_cancels(manager, config, sweeper):
    sweeper.start()
    assert sweeper._task is not None and not sweeper._task.done()
    await sweeper.stop()
    assert sweeper._task is None


@pytest.mark.asyncio
async def test_start_is_idempotent(manager, config, sweeper):
    sweeper.start()
    task = sweeper._task
    sweeper.start()
    assert sweeper._task is task
    await sweeper.stop()


# -- Eligibility ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_idle_conversation_compacts_once(manager, config, sweeper, monkeypatch):
    """A settled conversation idle past the timeout compacts through the
    extension's fail-open ``compact`` path, exactly once per settle."""
    _populate_archive(config, "test-conv")
    state = _settled(manager, "test-conv")
    state.history = [{"role": "user", "content": f"message {i}"} for i in range(8)]

    compact = AsyncMock(return_value=True)
    monkeypatch.setattr("decafclaw.compaction.compact_history", compact)

    assert await sweeper.tick() == ["test-conv"]
    compact.assert_awaited_once()
    # The settle generation is consumed: a later tick must not re-compact.
    assert state.idle_compacted_settled_at == state.last_settled_at
    assert await sweeper.tick() == []
    compact.assert_awaited_once()


@pytest.mark.asyncio
async def test_real_compaction_writes_sidecar_and_keeps_archive(manager, config, sweeper, monkeypatch):
    """End-to-end through ``compact_history``: compacted.jsonl advances,
    archive.jsonl stays intact, and the in-memory history becomes the
    compacted view for the next turn."""
    _populate_archive(config, "test-conv")
    state = _settled(manager, "test-conv")
    state.history = [{"role": "user", "content": f"message {i}"} for i in range(8)]

    with patch(LIFECYCLE, new_callable=AsyncMock, return_value=_summary_response()) as llm:
        assert await sweeper.tick() == ["test-conv"]

    llm.assert_awaited_once()
    compacted = read_compacted_history(config, "test-conv")
    assert compacted, "compacted sidecar should exist"
    assert "Summary of earlier conversation." in compacted[0]["content"]
    archive = read_archive(config, "test-conv")
    turns = [m for m in archive if m.get("role") not in ("compaction", "model", "mode")]
    assert len(turns) == 16, "archive.jsonl turn messages must remain fully inspectable"
    # The next turn's history is the compacted view.
    assert state.history[0]["content"].startswith(SUMMARY_PREFIX)
    assert "Summary of earlier conversation." in state.history[0]["content"]


@pytest.mark.asyncio
async def test_new_settle_rearms_eligibility(manager, config, sweeper, monkeypatch):
    """After a new turn settles past the timeout, the conversation is
    eligible again (incremental compaction folds only newly-old turns)."""
    _populate_archive(config, "test-conv")
    state = _settled(manager, "test-conv")
    state.history = [{"role": "user", "content": f"message {i}"} for i in range(8)]

    with patch(LIFECYCLE, new_callable=AsyncMock, return_value=_summary_response()):
        assert await sweeper.tick() == ["test-conv"]

    # Same settle generation: no repeat.
    assert await sweeper.tick() == []

    # A new turn settles: two more archive turns + an advanced clock.
    append_message(config, "test-conv", {"role": "user", "content": "message new"})
    append_message(config, "test-conv", {"role": "assistant", "content": "response new"})
    state.last_settled_at = time.monotonic()
    with patch(LIFECYCLE, new_callable=AsyncMock, return_value=_summary_response()) as llm:
        # Not idle yet: below the timeout.
        assert await sweeper.tick() == []
        llm.assert_not_awaited()
        state.last_settled_at = time.monotonic() - 45.0
        assert await sweeper.tick() == ["test-conv"]
        llm.assert_awaited_once()


@pytest.mark.asyncio
async def test_not_idle_yet_is_skipped(manager, config, sweeper, monkeypatch):
    _populate_archive(config, "test-conv")
    state = _settled(manager, "test-conv", idle_sec=10.0)  # timeout is 30s
    state.history = [{"role": "user", "content": "x"}]
    compact = AsyncMock(return_value=True)
    monkeypatch.setattr("decafclaw.compaction.compact_history", compact)
    assert await sweeper.tick() == []
    compact.assert_not_awaited()


@pytest.mark.asyncio
async def test_never_settled_conversation_is_skipped(manager, config, sweeper, monkeypatch):
    """A conversation with no settled turn in this process (e.g. state created
    by a read after restart) is not idle-compacted."""
    _populate_archive(config, "test-conv")
    state = manager._get_or_create("test-conv")
    state.history = [{"role": "user", "content": "x"}]
    assert state.last_settled_at == 0.0
    compact = AsyncMock(return_value=True)
    monkeypatch.setattr("decafclaw.compaction.compact_history", compact)
    assert await sweeper.tick() == []
    compact.assert_not_awaited()


# -- Skip conditions -----------------------------------------------------------


@pytest.mark.asyncio
async def test_busy_turn_is_skipped(manager, config, sweeper, monkeypatch):
    _populate_archive(config, "test-conv")
    state = _settled(manager, "test-conv")
    state.history = [{"role": "user", "content": "x"}]
    state.busy = True
    compact = AsyncMock(return_value=True)
    monkeypatch.setattr("decafclaw.compaction.compact_history", compact)
    assert await sweeper.tick() == []
    compact.assert_not_awaited()


@pytest.mark.asyncio
async def test_in_flight_agent_task_is_skipped(manager, config, sweeper, monkeypatch):
    _populate_archive(config, "test-conv")
    state = _settled(manager, "test-conv")
    state.history = [{"role": "user", "content": "x"}]
    release = asyncio.Event()
    state.agent_task = asyncio.create_task(release.wait())
    try:
        compact = AsyncMock(return_value=True)
        monkeypatch.setattr("decafclaw.compaction.compact_history", compact)
        assert await sweeper.tick() == []
        compact.assert_not_awaited()
    finally:
        state.agent_task.cancel()
        release.set()


@pytest.mark.asyncio
async def test_pending_confirmation_is_skipped(manager, config, sweeper, monkeypatch):
    _populate_archive(config, "test-conv")
    state = _settled(manager, "test-conv")
    state.history = [{"role": "user", "content": "x"}]
    state.pending_confirmation = ConfirmationRequest(action_type=ConfirmationAction.RUN_SHELL_COMMAND)
    compact = AsyncMock(return_value=True)
    monkeypatch.setattr("decafclaw.compaction.compact_history", compact)
    assert await sweeper.tick() == []
    compact.assert_not_awaited()


@pytest.mark.asyncio
async def test_queued_confirmation_is_skipped(manager, config, sweeper, monkeypatch):
    _populate_archive(config, "test-conv")
    state = _settled(manager, "test-conv")
    state.history = [{"role": "user", "content": "x"}]
    state.confirmation_queue.append(
        _QueuedConfirmation(request=ConfirmationRequest(action_type=ConfirmationAction.RUN_SHELL_COMMAND))
    )
    compact = AsyncMock(return_value=True)
    monkeypatch.setattr("decafclaw.compaction.compact_history", compact)
    assert await sweeper.tick() == []
    compact.assert_not_awaited()


@pytest.mark.asyncio
async def test_active_workflow_is_skipped(manager, config, sweeper, monkeypatch):
    from decafclaw.workflow.journal import Journal, save_journal

    _populate_archive(config, "test-conv")
    state = _settled(manager, "test-conv")
    state.history = [{"role": "user", "content": "x"}]
    save_journal(config, "test-conv", Journal(workflow_name="wf", status="running"))
    compact = AsyncMock(return_value=True)
    monkeypatch.setattr("decafclaw.compaction.compact_history", compact)
    assert await sweeper.tick() == []
    compact.assert_not_awaited()

    # A finished workflow does not block idle compaction.
    save_journal(config, "test-conv", Journal(workflow_name="wf", status="done"))
    assert await sweeper.tick() == ["test-conv"]
    compact.assert_awaited_once()


@pytest.mark.asyncio
async def test_unreadable_workflow_journal_fails_closed(manager, config, sweeper, monkeypatch):
    """A journal that cannot be read is treated as running: compacting under
    an unknown workflow state is the risky side of the error."""
    import decafclaw.workflow.journal as journal_mod

    _populate_archive(config, "test-conv")
    state = _settled(manager, "test-conv")
    state.history = [{"role": "user", "content": "x"}]

    def boom(*args, **kwargs):
        raise OSError("disk on fire")

    monkeypatch.setattr(journal_mod, "load_journal", boom)
    compact = AsyncMock(return_value=True)
    monkeypatch.setattr("decafclaw.compaction.compact_history", compact)
    assert await sweeper.tick() == []
    compact.assert_not_awaited()


@pytest.mark.asyncio
async def test_below_token_floor_is_skipped(manager, config, sweeper, monkeypatch):
    _populate_archive(config, "test-conv")
    state = _settled(manager, "test-conv")
    state.history = [{"role": "user", "content": "tiny chat"}]
    config.compaction.idle_min_tokens = 100_000
    compact = AsyncMock(return_value=True)
    monkeypatch.setattr("decafclaw.compaction.compact_history", compact)
    assert await sweeper.tick() == []
    compact.assert_not_awaited()


@pytest.mark.asyncio
async def test_at_or_above_token_floor_compacts(manager, config, sweeper, monkeypatch):
    _populate_archive(config, "test-conv")
    state = _settled(manager, "test-conv")
    state.history = [{"role": "user", "content": "x" * 4000} for _ in range(10)]
    config.compaction.idle_min_tokens = 1000
    compact = AsyncMock(return_value=True)
    monkeypatch.setattr("decafclaw.compaction.compact_history", compact)
    assert await sweeper.tick() == ["test-conv"]
    compact.assert_awaited_once()


@pytest.mark.asyncio
async def test_below_message_floor_is_skipped(manager, config, sweeper, monkeypatch):
    _populate_archive(config, "test-conv")
    state = _settled(manager, "test-conv")
    state.history = [{"role": "user", "content": "x"}]
    config.compaction.idle_min_messages = 100
    compact = AsyncMock(return_value=True)
    monkeypatch.setattr("decafclaw.compaction.compact_history", compact)
    assert await sweeper.tick() == []
    compact.assert_not_awaited()


@pytest.mark.asyncio
async def test_extension_disabled_blocks_idle_compaction(manager, config, sweeper, monkeypatch):
    """Idle compaction rides the enabled CompactionExtension: with the
    extension disabled (no manager service), the sweep is a no-op."""
    _populate_archive(config, "test-conv")
    state = _settled(manager, "test-conv")
    state.history = [{"role": "user", "content": "x"}]
    manager.extension_manager = ExtensionManager(manager.event_bus, config)  # nothing registered
    compact = AsyncMock(return_value=True)
    monkeypatch.setattr("decafclaw.compaction.compact_history", compact)
    assert await sweeper.tick() == []
    compact.assert_not_awaited()


# -- Fail-open -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_summarizer_failure_is_fail_open(manager, config, sweeper, monkeypatch):
    """A raising summarizer must not crash the sweep, corrupt storage, or
    consume the settle generation (the conversation retries next tick)."""
    _populate_archive(config, "test-conv")
    state = _settled(manager, "test-conv")
    state.history = [{"role": "user", "content": f"message {i}"} for i in range(8)]

    with patch(LIFECYCLE, new_callable=AsyncMock, side_effect=RuntimeError("provider down")):
        assert await sweeper.tick() == []

    assert read_compacted_history(config, "test-conv") in (None, []), "no sidecar may be written on failure"
    turns = [m for m in read_archive(config, "test-conv") if m.get("role") not in ("compaction", "model", "mode")]
    assert len(turns) == 16, "archive.jsonl turn messages must stay intact"
    assert state.idle_compacted_settled_at == -1.0, "failed compaction must not consume the generation"
    assert state.history == [{"role": "user", "content": f"message {i}"} for i in range(8)]

    # Recovery: once the provider works again, the same settle compacts.
    with patch(LIFECYCLE, new_callable=AsyncMock, return_value=_summary_response()):
        assert await sweeper.tick() == ["test-conv"]


@pytest.mark.asyncio
async def test_tick_swallows_per_conversation_errors(manager, config, sweeper, monkeypatch):
    """One conversation's compaction error must not stop the sweep for others."""
    _populate_archive(config, "bad-conv")
    _populate_archive(config, "good-conv")
    _settled(manager, "bad-conv")
    _settled(manager, "good-conv")
    manager._get_or_create("bad-conv").history = [{"role": "user", "content": "x"}]
    manager._get_or_create("good-conv").history = [{"role": "user", "content": "x"}]

    async def flaky(ctx, history):
        if ctx.key() == "bad-conv":
            raise RuntimeError("boom")
        return True

    monkeypatch.setattr("decafclaw.compaction.compact_history", flaky)
    assert await sweeper.tick() == ["good-conv"]


# -- Manager settle clock ------------------------------------------------------


@pytest.mark.asyncio
async def test_turn_settle_records_last_settled_at(manager, config, monkeypatch):
    """Every settled turn (the manager's busy reset) stamps the idle clock,
    which is what makes the conversation idle-compaction eligible."""

    async def fake_run_agent_turn(ctx, user_message, history, **kwargs):
        from decafclaw.media import ToolResult

        return ToolResult(text="ok")

    monkeypatch.setattr("decafclaw.agent.run_agent_turn", fake_run_agent_turn)

    state = manager._get_or_create("settle-conv")
    assert state.last_settled_at == 0.0

    future = await manager.enqueue_turn(conv_id="settle-conv", kind=TurnKind.USER, prompt="hello")
    await asyncio.wait_for(future, timeout=2.0)

    assert state.last_settled_at > 0.0
    assert state.idle_compacted_settled_at == -1.0


def test_env_config_picks_up_idle_fields(monkeypatch, tmp_data):
    """The systematic COMPACTION_* env mapping reaches the new fields."""
    from decafclaw.config import load_config

    monkeypatch.setenv("DATA_HOME", str(tmp_data))
    monkeypatch.setenv("AGENT_ID", "env-test-agent")
    monkeypatch.setenv("COMPACTION_IDLE_TIMEOUT_SEC", "3600")
    monkeypatch.setenv("COMPACTION_IDLE_MIN_TOKENS", "5000")
    monkeypatch.setenv("COMPACTION_IDLE_MIN_MESSAGES", "10")
    monkeypatch.setenv("COMPACTION_IDLE_SWEEP_INTERVAL_SEC", "120")
    cfg = load_config()
    assert isinstance(cfg.compaction, CompactionConfig)
    assert cfg.compaction.idle_timeout_sec == 3600.0
    assert cfg.compaction.idle_min_tokens == 5000
    assert cfg.compaction.idle_min_messages == 10
    assert cfg.compaction.idle_sweep_interval_sec == 120.0
