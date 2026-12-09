"""Unit tests for RestartCoordinator (#1533)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from decafclaw import state
from decafclaw.events import EventBus
from decafclaw.restart import RestartCoordinator


@pytest.fixture(autouse=True)
def scratch_state(tmp_path, monkeypatch):
    """Restart tests must never write the operator's real state.jsonl (#2329).

    The coordinator announces lifecycle states, and the forced paths now do
    so too; redirect the file to a scratch path for every test in this module.
    """
    path = tmp_path / "state.jsonl"
    monkeypatch.setenv("DECAFCLAW_STATE_FILE", str(path))
    monkeypatch.setattr(state, "_stopping_at", None)
    return path


def read_records(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class RecordingShutdownEvent:
    """An ``asyncio.Event`` stand-in that snapshots state.jsonl at set() time.

    Snapshotting inside ``set()`` proves the announcement happened *before*
    teardown began, not merely that some ``stopping`` record exists.
    """

    def __init__(self, state_path: Path) -> None:
        self._event = asyncio.Event()
        self._state_path = state_path
        self.records_at_set: list[dict] | None = None

    def set(self) -> None:
        self.records_at_set = read_records(self._state_path)
        self._event.set()

    def is_set(self) -> bool:
        return self._event.is_set()

    async def wait(self) -> None:
        await self._event.wait()


@pytest.mark.asyncio
async def test_immediate_restart_signals_shutdown_instantly():
    shutdown_event = asyncio.Event()
    bus = EventBus()
    events = []
    bus.subscribe(lambda e: events.append(e))

    coord = RestartCoordinator(shutdown_event, event_bus=bus)
    result = await coord.request_restart(reason="urgent maintenance", on_idle=False)

    assert result is True
    assert shutdown_event.is_set()
    assert coord.is_restart_pending() is True
    assert any(e.get("type") == "restart_scheduled" and e.get("immediate") is True for e in events)


@pytest.mark.asyncio
async def test_on_idle_restart_when_already_idle():
    shutdown_event = asyncio.Event()
    manager = MagicMock()
    manager._conversations = {}

    coord = RestartCoordinator(shutdown_event, manager=manager)
    result = await coord.request_restart(reason="idle test", on_idle=True, poll_interval=0.01)

    assert result is True
    # Allow background drain task to check idle
    await asyncio.sleep(0.05)
    assert shutdown_event.is_set()


@pytest.mark.asyncio
async def test_on_idle_restart_drains_and_restarts():
    shutdown_event = asyncio.Event()

    state = MagicMock()
    state.busy = True
    state.agent_task = None

    manager = MagicMock()
    manager._conversations = {"c1234567890": state}

    coord = RestartCoordinator(shutdown_event, manager=manager)
    await coord.request_restart(reason="config reload", on_idle=True, poll_interval=0.02)

    # Active turn in progress: shutdown_event should NOT be set yet
    await asyncio.sleep(0.05)
    assert not shutdown_event.is_set()
    assert coord.is_restart_pending() is True

    # Turn completes
    state.busy = False
    await asyncio.sleep(0.08)
    assert shutdown_event.is_set()


@pytest.mark.asyncio
async def test_on_idle_restart_timeout_forces_restart():
    shutdown_event = asyncio.Event()

    state = MagicMock()
    state.busy = True
    state.agent_task = None

    manager = MagicMock()
    manager._conversations = {"c1234567890": state}

    coord = RestartCoordinator(shutdown_event, manager=manager)
    # Set tiny timeout of 0.05s
    await coord.request_restart(
        reason="timeout test",
        on_idle=True,
        max_wait_seconds=0.05,
        poll_interval=0.01,
    )

    await asyncio.sleep(0.1)
    assert shutdown_event.is_set()


@pytest.mark.asyncio
async def test_cancel_restart():
    shutdown_event = asyncio.Event()
    bus = EventBus()
    events = []
    bus.subscribe(lambda e: events.append(e))

    state = MagicMock()
    state.busy = True
    manager = MagicMock()
    manager._conversations = {"c1": state}

    coord = RestartCoordinator(shutdown_event, manager=manager, event_bus=bus)
    await coord.request_restart(reason="test", on_idle=True, poll_interval=0.01)
    assert coord.is_restart_pending() is True

    cancelled = await coord.cancel_restart()
    assert cancelled is True
    assert coord.is_restart_pending() is False
    assert any(e.get("type") == "restart_cancelled" for e in events)

    # Wait to make sure shutdown_event was NOT set
    state.busy = False
    await asyncio.sleep(0.05)
    assert not shutdown_event.is_set()


@pytest.mark.asyncio
async def test_stop_drain_cancels_on_idle_task_without_clearing_wakes():
    """Shutdown cancels the drain task but keeps restart state and wakes (#1799)."""
    shutdown_event = asyncio.Event()
    state = MagicMock()
    state.busy = True
    manager = MagicMock()
    manager._conversations = {"conv-1": state}

    coord = RestartCoordinator(shutdown_event, manager=manager)
    await coord.request_restart(reason="drain test", on_idle=True, poll_interval=10)
    drain = coord._drain_task
    assert drain is not None and not drain.done()

    await coord.stop_drain()

    assert drain.done()
    assert coord._drain_task is None
    assert coord.is_restart_pending() is True
    assert not shutdown_event.is_set()


def _busy_manager() -> MagicMock:
    busy = MagicMock()
    busy.busy = True
    busy.agent_task = None
    manager = MagicMock()
    manager._conversations = {"c1234567890": busy}
    return manager


@pytest.mark.asyncio
async def test_drain_timeout_announces_stopping_before_shutdown(scratch_state):
    """A forced restart after drain timeout must claim `stopping` (#2329).

    Without it, state.jsonl stays on `ready` while the HTTP server closes,
    and the freeze watchdog captures false-positive freeze reports.
    """
    shutdown_event = RecordingShutdownEvent(scratch_state)
    coord = RestartCoordinator(shutdown_event, manager=_busy_manager())
    await coord.request_restart(
        reason="timeout test",
        on_idle=True,
        max_wait_seconds=0.01,
        poll_interval=0.005,
    )

    drain = coord._drain_task
    assert drain is not None
    await asyncio.wait_for(drain, timeout=5)
    assert shutdown_event.is_set()

    assert shutdown_event.records_at_set is not None, "shutdown fired without a state snapshot"
    stopping = [r for r in shutdown_event.records_at_set if r["state"] == "stopping"]
    assert stopping, f"no 'stopping' claim at shutdown time: {shutdown_event.records_at_set}"
    assert stopping[-1]["reason"] == "restart:timeout test:timeout"


@pytest.mark.asyncio
async def test_immediate_restart_announces_stopping_before_shutdown(scratch_state):
    """`request_restart(on_idle=False)` must claim `stopping` before setting
    the shutdown event, matching the signal path (#2329)."""
    shutdown_event = RecordingShutdownEvent(scratch_state)
    coord = RestartCoordinator(shutdown_event, manager=_busy_manager())
    result = await coord.request_restart(reason="immediate test", on_idle=False)

    assert result is True
    assert shutdown_event.is_set()
    assert shutdown_event.records_at_set is not None
    stopping = [r for r in shutdown_event.records_at_set if r["state"] == "stopping"]
    assert stopping, f"no 'stopping' claim at shutdown time: {shutdown_event.records_at_set}"
    assert stopping[-1]["reason"] == "restart:immediate test"
