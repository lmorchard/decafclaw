"""Regression tests for issue #2216.

`scavenger_env_exec` is an ``async def`` tool handler whose foreground path ran
``env_exec()`` — a blocking ``subprocess.run()`` over ssh — directly inside the
coroutine. That stalled the whole asyncio event loop for the entire remote
command: HTTP stopped answering, heartbeat and scheduler timers never fired,
and SIGTERM could not be handled, so systemd eventually SIGKILLed the daemon.

These tests fail if that blocking call is ever made inline again.
"""

import asyncio
import time

import pytest

from contrib.skills.scavenger import scavenger as sc
from contrib.skills.scavenger import tools as st


class _FakeLease:
    env_id = "test-env"
    host = "fake-host"
    kind = "container"
    container_name = "scavenger-env-test-env"
    workspace_path = None


@pytest.fixture
def fake_lease(monkeypatch):
    """Make env lookup succeed without touching operator fleet/lease state."""
    monkeypatch.setattr(st, "load_fleet_config", lambda: {})
    monkeypatch.setattr(st, "find_lease", lambda fleet, env_id: _FakeLease())
    return _FakeLease()


async def _ticker(ticks, done):
    """Count event-loop iterations until `done` is set."""
    while not done.is_set():
        ticks.append(1)
        await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_env_exec_does_not_block_event_loop(fake_lease, monkeypatch):
    """The loop must keep turning *while* a slow env exec is in flight.

    The fake exec samples the tick counter partway through its own sleep. Run
    inline on the loop, the ticker cannot advance at all and the sample is 0 —
    which is exactly the production freeze. Offloaded to a thread, the ticker
    keeps ticking and the sample is large.
    """
    ticks = []
    done = asyncio.Event()
    sample = {}

    def slow_env_exec(fleet, res, command, timeout_seconds=1800, extra_env=None):
        time.sleep(0.15)
        sample["mid"] = len(ticks)  # loop liveness while this call is in flight
        time.sleep(0.15)
        return sc.subprocess.CompletedProcess(args=command, returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(st, "env_exec", slow_env_exec)

    ticker_task = asyncio.create_task(_ticker(ticks, done))
    try:
        result = await st.scavenger_env_exec(None, "test-env", "echo hi", timeout=60)
    finally:
        done.set()
        await ticker_task

    assert "Exit Code: 0" in result
    assert "ok" in result
    assert sample["mid"] > 3, (
        f"event loop was starved: only {sample.get('mid')} tick(s) advanced during "
        "the env exec — the blocking call is back on the loop (issue #2216)"
    )


@pytest.mark.asyncio
async def test_env_exec_propagates_subprocess_error(fake_lease, monkeypatch):
    """A raising env_exec still surfaces as an exception through the offload."""

    def boom(fleet, res, command, timeout_seconds=1800, extra_env=None):
        raise RuntimeError("ssh blew up")

    monkeypatch.setattr(st, "env_exec", boom)

    with pytest.raises(RuntimeError, match="ssh blew up"):
        await st.scavenger_env_exec(None, "test-env", "echo hi", timeout=60)


@pytest.mark.asyncio
async def test_env_exec_passes_args_through_offload(fake_lease, monkeypatch):
    """The offload must not mangle the call signature."""
    seen = {}

    def capture(fleet, res, command, timeout_seconds=1800, extra_env=None):
        seen.update(
            command=command,
            timeout=timeout_seconds,
            env_id=res.env_id,
            extra_env=extra_env,
        )
        return sc.subprocess.CompletedProcess(args=command, returncode=3, stdout="", stderr="")

    monkeypatch.setattr(st, "env_exec", capture)

    result = await st.scavenger_env_exec(None, "test-env", "make check", timeout=42)

    assert seen == {
        "command": "make check",
        "timeout": 42,
        "env_id": "test-env",
        "extra_env": None,
    }
    assert "Exit Code: 3" in result
