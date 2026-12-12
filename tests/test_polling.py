"""Tests for decafclaw.polling."""

import asyncio

import pytest

from decafclaw.polling import build_task_preamble, parse_interval, run_polling_loop

# -- interval parsing tests (moved from the heartbeat timer, #2350) --


def test_parse_interval_minutes():
    assert parse_interval("30m") == 1800


def test_parse_interval_hours():
    assert parse_interval("1h") == 3600


def test_parse_interval_hours_and_minutes():
    assert parse_interval("1h30m") == 5400


def test_parse_interval_plain_seconds():
    assert parse_interval("90") == 90


def test_parse_interval_empty():
    assert parse_interval("") is None


def test_parse_interval_zero():
    assert parse_interval("0") is None


def test_parse_interval_invalid():
    assert parse_interval("garbage") is None


def test_parse_interval_whitespace():
    assert parse_interval("  30m  ") == 1800


# -- task preamble tests --


def test_build_task_preamble_scheduled_requires_narrative_with_marker():
    """Scheduled-task preamble requires a narrative summary AND preserves
    HEARTBEAT_OK as a leading marker for quiet cycles (#362).

    Scheduled tasks also go through `is_heartbeat_ok()` (via
    `schedules.py::run_schedule_task`) for log-line tidiness. The marker
    must still reach the first 300 chars of the response for detection,
    so the preamble instructs the model to put it FIRST when the cycle
    was quiet. Narrative is required either way — this fixes the #362
    symptom of scheduled archives ending with bare tokens."""
    result = build_task_preamble("scheduled task")
    assert "scheduled task" in result
    assert "narrative summary" in result
    # Preserved as quiet-cycle marker — leading position keeps
    # is_heartbeat_ok() detection reliable.
    assert "HEARTBEAT_OK" in result


def test_build_task_preamble_with_task_name():
    result = build_task_preamble("scheduled task", "my-task")
    assert "my-task" in result


@pytest.mark.asyncio
async def test_polling_loop_calls_tick():
    shutdown = asyncio.Event()
    calls = []

    async def tick():
        calls.append(1)
        shutdown.set()

    await run_polling_loop(0.01, shutdown, tick, label="test")
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_polling_loop_survives_tick_error():
    shutdown = asyncio.Event()
    calls = []

    async def bad_tick():
        calls.append(1)
        if len(calls) == 1:
            raise ValueError("boom")
        shutdown.set()

    await run_polling_loop(0.01, shutdown, bad_tick, label="test")
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_polling_loop_exits_immediately_if_shutdown_set():
    shutdown = asyncio.Event()
    shutdown.set()
    calls = []

    async def tick():
        calls.append(1)

    await run_polling_loop(0.01, shutdown, tick, label="test")
    assert len(calls) == 0
