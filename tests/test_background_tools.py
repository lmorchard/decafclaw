"""Tests for background process management — BackgroundJobManager lifecycle."""

import asyncio
import math
import os
import re
import time
from collections import deque
from types import SimpleNamespace

import pytest

from decafclaw.skills.background import tools
from decafclaw.skills.background.parsers import (
    AutoParser,
    NoneParser,
    PercentParser,
    ProgressParserPreset,
    PytestParser,
    StepParser,
    get_progress_parser,
    parse_progress_preset,
    strip_ansi,
)
from decafclaw.skills.background.tools import BackgroundJobManager, JobStatus

# ---------------------------------------------------------------------------
# JobStatus enum (#1383) — the five lifecycle states, one source.
# ---------------------------------------------------------------------------


def test_job_status_enum_values_match_wire_strings():
    """The enum values are the wire strings archive records and tool data use —
    changing them would silently break existing conversations (#1383)."""
    assert JobStatus.RUNNING == "running"
    assert JobStatus.COMPLETED == "completed"
    assert JobStatus.ERROR == "error"
    assert JobStatus.EXPIRED == "expired"
    assert JobStatus.STOPPED == "stopped"


def test_tool_schema_status_list_sources_from_enum():
    """The shell_background_status description enumerates the JobStatus values —
    that list must stay in sync with the enum (#1383)."""
    status_def = next(d for d in tools.TOOL_DEFINITIONS if d["function"]["name"] == "shell_background_status")
    expected = "/".join(s.value for s in JobStatus)
    assert f"Returns {expected} status" in status_def["function"]["description"]


# ---------------------------------------------------------------------------
# ProgressParserPreset enum (#1384) — the five parser presets, one source.
# ---------------------------------------------------------------------------


def test_progress_parser_preset_values_match_wire_strings():
    """The enum values are the wire strings tool data and the tool schema use —
    changing them would silently break existing conversations (#1384)."""
    assert ProgressParserPreset.AUTO == "auto"
    assert ProgressParserPreset.STEP == "step"
    assert ProgressParserPreset.PERCENT == "percent"
    assert ProgressParserPreset.PYTEST == "pytest"
    assert ProgressParserPreset.NONE == "none"


def test_tool_schema_parser_enum_sources_from_preset():
    """The shell_background_start progress_parser enum list must stay in sync
    with ProgressParserPreset (#1384)."""
    start_def = next(d for d in tools.TOOL_DEFINITIONS if d["function"]["name"] == "shell_background_start")
    assert start_def["function"]["parameters"]["properties"]["progress_parser"]["enum"] == [
        p.value for p in ProgressParserPreset
    ]


def test_parse_progress_preset_tolerant():
    """Raw names are case/whitespace tolerant; None and unknown values fall back
    to AUTO (the factory's historical behavior, #1384)."""
    assert parse_progress_preset(ProgressParserPreset.STEP) is ProgressParserPreset.STEP
    assert parse_progress_preset("  Step ") == ProgressParserPreset.STEP
    assert parse_progress_preset(None) == ProgressParserPreset.AUTO
    assert parse_progress_preset("unknown") == ProgressParserPreset.AUTO


# ---------------------------------------------------------------------------
# Transport cleanup (#605) — close the subprocess transport deterministically
# so BaseSubprocessTransport.__del__ doesn't fire after the event loop closes.
# ---------------------------------------------------------------------------


def test_close_transport_closes_open_transport():
    closed = []

    class FakeTransport:
        def close(self):
            closed.append(True)

    job = SimpleNamespace(process=SimpleNamespace(_transport=FakeTransport()), job_id="j1")
    tools._close_transport(job)
    assert closed == [True]


def test_close_transport_fail_open_on_missing_transport():
    # No _transport attribute — must not raise.
    job = SimpleNamespace(process=SimpleNamespace(), job_id="j2")
    tools._close_transport(job)


def test_close_transport_fail_open_when_close_raises():
    class BoomTransport:
        def close(self):
            raise RuntimeError("boom")

    job = SimpleNamespace(process=SimpleNamespace(_transport=BoomTransport()), job_id="j3")
    tools._close_transport(job)  # swallowed, must not raise


@pytest.mark.asyncio
async def test_transport_closed_even_when_finalize_raises(monkeypatch, tmp_path):
    """The transport must be closed deterministically even if _finalize_job
    raises (or the reader is cancelled mid-finalize) — else the #605 leak
    regresses. Guards the try/finally in _run_reader's cleanup."""

    async def boom(job):
        raise RuntimeError("finalize boom")

    closed = []
    real_close = tools._close_transport

    def spy(job):
        closed.append(job.job_id)
        real_close(job)  # actually close so this test doesn't leak a transport

    monkeypatch.setattr(tools, "_finalize_job", boom)
    monkeypatch.setattr(tools, "_close_transport", spy)

    manager = BackgroundJobManager()
    job = await manager.start("echo hi", cwd=str(tmp_path))
    with pytest.raises(RuntimeError, match="finalize boom"):
        await job.reader_task

    assert closed == [job.job_id]  # ran despite finalize raising
    # No cleanup_all() here: the process already exited and the spy closed the
    # transport, and cleanup_all would re-invoke the patched (raising) finalize.


# ---------------------------------------------------------------------------
# Helpers used by tool-layer tests
# ---------------------------------------------------------------------------


async def _yes_approval(*a, **k):
    return {"approved": True}


@pytest.mark.asyncio
async def test_start_job(tmp_path):
    """Start a job and verify initial state."""
    manager = BackgroundJobManager()
    job = await manager.start("sleep 10", cwd=str(tmp_path))

    assert job.job_id
    assert len(job.job_id) == 12
    assert job.pid > 0
    assert job.status == JobStatus.RUNNING
    assert job.command == "sleep 10"
    assert job.exit_code is None

    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_status_after_exit(tmp_path):
    """Job that exits normally shows completed status with output."""
    manager = BackgroundJobManager()
    job = await manager.start("echo hello", cwd=str(tmp_path))

    # Wait for the reader task to drain + process exit — no fixed sleep.
    assert job.reader_task is not None
    await job.reader_task

    assert job.status == JobStatus.COMPLETED
    assert job.exit_code == 0
    stdout = list(job.stdout_buffer)
    assert any("hello" in line for line in stdout)

    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_status_error_exit(tmp_path):
    """Job with non-zero exit shows error status."""
    manager = BackgroundJobManager()
    job = await manager.start("exit 1", cwd=str(tmp_path))

    assert job.reader_task is not None
    await job.reader_task

    assert job.status == JobStatus.ERROR
    assert job.exit_code == 1

    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_stop_running_job(tmp_path):
    """Stop a running job."""
    manager = BackgroundJobManager()
    job = await manager.start("sleep 60", cwd=str(tmp_path))

    assert job.status == JobStatus.RUNNING

    stopped = await manager.stop(job.job_id)
    assert stopped is not None
    assert stopped.status != JobStatus.RUNNING

    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_stop_nonexistent():
    """Stop returns None for unknown job_id."""
    manager = BackgroundJobManager()
    result = await manager.stop("nonexistent")
    assert result is None


@pytest.mark.asyncio
async def test_output_buffering(tmp_path):
    """Output buffer is capped at 500 lines."""
    manager = BackgroundJobManager()
    # Generate 600 lines of output
    job = await manager.start(
        "for i in $(seq 1 600); do echo line$i; done",
        cwd=str(tmp_path),
    )

    assert job.reader_task is not None
    await job.reader_task

    assert job.status == JobStatus.COMPLETED
    stdout = list(job.stdout_buffer)
    assert len(stdout) == 500
    # Should have the last 500 lines (line101 through line600)
    assert stdout[-1] == "line600"
    assert stdout[0] == "line101"  # first 100 lines evicted

    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_stream_hooks_count_absolute_lines(tmp_path):
    """Line counters survive buffer eviction, so cursor math stays absolute (#1846)."""
    manager = BackgroundJobManager()
    job = await manager.start(
        "for i in $(seq 1 600); do echo line$i; done",
        cwd=str(tmp_path),
    )
    await job.reader_task

    assert job.stdout_total_lines == 600
    assert len(job.stdout_buffer) == 500

    await manager.cleanup_all()


def test_output_window_incremental_and_gap():
    """Cursor reads return only new lines; a cursor that fell off the buffer is
    reported as a gap instead of silently losing output (#1846)."""
    from collections import deque

    buffer = deque([f"line-{i}" for i in range(7, 10)], maxlen=500)

    lines, next_cursor, gap, truncated = tools._output_window(buffer, 10, cursor=8, from_start=False, tail_lines=None)
    assert lines == ["line-8", "line-9"]
    assert next_cursor == 10
    assert gap == 0
    assert truncated is False

    lines, next_cursor, gap, truncated = tools._output_window(buffer, 10, cursor=0, from_start=False, tail_lines=None)
    assert lines == ["line-7", "line-8", "line-9"]
    assert next_cursor == 10
    assert gap == 7  # lines 0-6 left the 500-line buffer

    lines, next_cursor, gap, truncated = tools._output_window(buffer, 10, cursor=5, from_start=True, tail_lines=None)
    assert lines == ["line-7", "line-8", "line-9"]
    assert next_cursor == 5  # from_start never advances the cursor


def test_output_window_tail_only_trims_default_reads():
    """A running-job tail is applied only to full reads, not cursor deltas (#1846)."""
    from collections import deque

    buffer = deque(f"line-{i}" for i in range(30))

    lines, _next, gap, truncated = tools._output_window(buffer, 30, cursor=None, from_start=False, tail_lines=20)
    assert lines == [f"line-{i}" for i in range(10, 30)]
    assert gap == 0
    assert truncated is False

    lines, _next, _gap, _truncated = tools._output_window(buffer, 30, cursor=25, from_start=False, tail_lines=20)
    assert lines == [f"line-{i}" for i in range(25, 30)]


@pytest.mark.asyncio
async def test_cleanup_expired(tmp_path):
    """Expired jobs are killed during cleanup."""
    manager = BackgroundJobManager()
    job = await manager.start(
        "sleep 60",
        cwd=str(tmp_path),
        max_lifetime=0.1,
    )

    # Backdate started_at so the lifetime check trips immediately — no
    # need to actually sleep out the timer.
    job.started_at -= 1.0
    expired = await manager.cleanup_expired()

    assert len(expired) == 1
    assert expired[0].job_id == job.job_id
    assert expired[0].status == JobStatus.EXPIRED

    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_cleanup_expired_ignores_finished(tmp_path):
    """Cleanup doesn't touch already-finished jobs."""
    manager = BackgroundJobManager()
    job = await manager.start("echo done", cwd=str(tmp_path), max_lifetime=0.1)

    assert job.reader_task is not None
    await job.reader_task
    assert job.status == JobStatus.COMPLETED

    expired = await manager.cleanup_expired()
    assert len(expired) == 0  # already completed, not expired

    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_list_active(tmp_path):
    """List returns all tracked jobs."""
    manager = BackgroundJobManager()
    job1 = await manager.start("sleep 10", cwd=str(tmp_path))
    job2 = await manager.start("sleep 10", cwd=str(tmp_path))

    jobs = manager.list_jobs()
    assert len(jobs) == 2
    job_ids = {j.job_id for j in jobs}
    assert job1.job_id in job_ids
    assert job2.job_id in job_ids

    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_get_job(tmp_path):
    """Get returns job by ID or None."""
    manager = BackgroundJobManager()
    job = await manager.start("sleep 10", cwd=str(tmp_path))

    assert manager.get(job.job_id) is job
    assert manager.get("nonexistent") is None

    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_stderr_captured(tmp_path):
    """Stderr output is captured in stderr_buffer."""
    manager = BackgroundJobManager()
    job = await manager.start("echo error >&2", cwd=str(tmp_path))

    assert job.reader_task is not None
    await job.reader_task

    stderr = list(job.stderr_buffer)
    assert any("error" in line for line in stderr)

    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_cleanup_all(tmp_path):
    """Cleanup all stops all running jobs."""
    manager = BackgroundJobManager()
    await manager.start("sleep 60", cwd=str(tmp_path))
    await manager.start("sleep 60", cwd=str(tmp_path))

    stopped = await manager.cleanup_all()
    assert len(stopped) == 2

    for job in stopped:
        assert job.status != JobStatus.RUNNING


@pytest.mark.asyncio
async def test_shutdown_stops_all_jobs_and_clears_managers(tmp_path):
    """The skill's shutdown() (server shutdown) stops every job in the
    module-level _managers registry and clears it. Idempotent: a second
    call with no managers is a no-op."""
    ctx = SimpleNamespace(conv_id="shutdown-conv", context_id="shutdown-conv")
    manager = tools._get_job_manager(ctx)
    job = await manager.start("sleep 10", cwd=str(tmp_path))
    assert job.status == JobStatus.RUNNING
    assert job.reader_task is not None and not job.reader_task.done()

    try:
        await tools.shutdown()
    finally:
        # Safety net: a failed shutdown must not leak the running process.
        if tools._managers:
            await tools.shutdown()

    assert job.process.returncode is not None  # process exited
    assert job.reader_task.done()  # no reader task remains
    assert job.status != JobStatus.RUNNING
    assert tools._managers == {}

    await tools.shutdown()  # second call: no managers left, must be a no-op


def test_build_background_event_record_truncates_tails():
    from collections import deque

    from decafclaw.skills.background.tools import build_background_event_record

    stdout_buf = deque([f"line-{i}" for i in range(100)], maxlen=500)
    stderr_buf = deque([f"err-{i}" for i in range(100)], maxlen=500)

    rec = build_background_event_record(
        job_id="j1",
        command="echo",
        status=JobStatus.COMPLETED,
        exit_code=0,
        stdout_buffer=stdout_buf,
        stderr_buffer=stderr_buf,
        elapsed_ms=1234,
        completion_tail_lines=10,
    )

    assert rec["role"] == "background_event"
    assert rec["job_id"] == "j1"
    assert rec["status"] == "completed"
    assert rec["exit_code"] == 0
    assert rec["command"] == "echo"
    # last 10 lines
    assert rec["stdout_tail"].startswith("line-90\n")
    assert rec["stdout_tail"].endswith("line-99")
    assert rec["completion_tail_lines"] == 10
    assert "timestamp" in rec


def test_build_background_event_record_clamps_4kb():
    from collections import deque

    from decafclaw.skills.background.tools import build_background_event_record

    # 100 lines of 200 chars each = ~20KB
    big = deque(["x" * 200 for _ in range(100)], maxlen=500)
    rec = build_background_event_record(
        job_id="j1",
        command="echo",
        status=JobStatus.COMPLETED,
        exit_code=0,
        stdout_buffer=big,
        stderr_buffer=deque(),
        elapsed_ms=0,
        completion_tail_lines=500,
    )
    assert len(rec["stdout_tail"].encode("utf-8")) <= 4096


def test_build_background_event_record_zero_tail_lines():
    from collections import deque

    from decafclaw.skills.background.tools import build_background_event_record

    buf = deque(["some output"], maxlen=500)
    rec = build_background_event_record(
        job_id="j1",
        command="echo",
        status=JobStatus.COMPLETED,
        exit_code=0,
        stdout_buffer=buf,
        stderr_buffer=deque(),
        elapsed_ms=0,
        completion_tail_lines=0,
    )
    assert rec["stdout_tail"] == ""
    assert rec["completion_tail_lines"] == 0


def test_build_background_event_record_clamps_completion_tail_lines_max():
    """values above _OUTPUT_BUFFER_SIZE are clamped down to the buffer size."""
    from collections import deque

    from decafclaw.skills.background.tools import (
        _OUTPUT_BUFFER_SIZE,
        build_background_event_record,
    )

    buf = deque([f"line-{i}" for i in range(100)], maxlen=500)
    rec = build_background_event_record(
        job_id="j1",
        command="echo",
        status=JobStatus.COMPLETED,
        exit_code=0,
        stdout_buffer=buf,
        stderr_buffer=deque(),
        elapsed_ms=0,
        completion_tail_lines=999_999,
    )
    assert rec["completion_tail_lines"] == _OUTPUT_BUFFER_SIZE


# ---------------------------------------------------------------------------
# Task 6.1: completion_tail_lines plumbing tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_completion_tail_lines_plumbs_to_job(ctx, monkeypatch):
    """completion_tail_lines passed to the tool propagates into BackgroundJob."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
    )

    result = await tool_shell_background_start(ctx, command="true", completion_tail_lines=123)
    mgr = _get_job_manager(ctx)
    job_id = result.data["job_id"]
    job = mgr.get(job_id)
    assert job is not None
    assert job.completion_tail_lines == 123

    await mgr.cleanup_all()


@pytest.mark.asyncio
async def test_completion_tail_lines_clamps_out_of_range(ctx, monkeypatch):
    """Values outside [0, _OUTPUT_BUFFER_SIZE] are clamped at the tool layer."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    from decafclaw.skills.background.tools import (
        _OUTPUT_BUFFER_SIZE,
        _get_job_manager,
        tool_shell_background_start,
    )

    # Over-large value → clamped to _OUTPUT_BUFFER_SIZE
    result = await tool_shell_background_start(ctx, command="true", completion_tail_lines=9999)
    mgr = _get_job_manager(ctx)
    job = mgr.get(result.data["job_id"])
    assert job is not None
    assert job.completion_tail_lines == _OUTPUT_BUFFER_SIZE

    # Negative value → clamped to 0
    result = await tool_shell_background_start(ctx, command="true", completion_tail_lines=-5)
    job = mgr.get(result.data["job_id"])
    assert job is not None
    assert job.completion_tail_lines == 0

    await mgr.cleanup_all()


# ---------------------------------------------------------------------------
# Task 6.2: _finalize_job — archive write and idempotency
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_job_exit_appends_background_event(ctx, monkeypatch):
    """When a job exits cleanly, a background_event record is written to the archive."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    from decafclaw.archive import restore_history
    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
    )

    result = await tool_shell_background_start(ctx, command="true")
    mgr = _get_job_manager(ctx)
    job = mgr.get(result.data["job_id"])
    assert job is not None

    # Wait for the reader task to detect completion and finalize.
    await job.reader_task

    history = restore_history(ctx.config, ctx.conv_id) or []
    # The pre-dispatch intent (#2212) precedes the terminal record; this test
    # pins the terminal one.
    events = [m for m in history if m.get("role") == "background_event" and not m.get("intent")]
    assert len(events) == 1
    assert events[0]["job_id"] == result.data["job_id"]
    assert events[0]["status"] == "completed"

    await mgr.cleanup_all()


@pytest.mark.asyncio
async def test_finalize_job_is_idempotent(ctx, monkeypatch):
    """Stopping a job whose reader already finalized does not double-fire notifications."""
    from decafclaw.context_types import TaskMode

    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    # Notifications are suppressed for attended jobs (#1842); use an
    # unattended turn so this test still observes the notify-once behavior.
    ctx.task_mode = TaskMode.SCHEDULED
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    import decafclaw.notifications as notifications_module

    notify_count = 0
    orig_notify = notifications_module.notify

    async def counting_notify(*a, **k):
        nonlocal notify_count
        notify_count += 1
        return await orig_notify(*a, **k)

    monkeypatch.setattr(notifications_module, "notify", counting_notify)

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
    )

    result = await tool_shell_background_start(ctx, command="true")
    mgr = _get_job_manager(ctx)
    job = mgr.get(result.data["job_id"])
    assert job is not None

    # Reader finalizes here (sets job.finalized = True, fires notify once).
    await job.reader_task

    # stop() should detect job.finalized and skip the second notification.
    await mgr.stop(job.job_id)

    assert notify_count == 1  # exactly once

    await mgr.cleanup_all()


@pytest.mark.asyncio
async def test_attended_job_skips_inbox_notification(ctx, monkeypatch):
    """A job started in a live conversation still archives and wakes, but does
    not add a bell entry (#1842)."""
    from decafclaw.archive import restore_history

    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    notified = []

    async def fake_notify(*args, **kwargs):
        notified.append(kwargs)

    monkeypatch.setattr("decafclaw.notifications.notify", fake_notify)

    from decafclaw.skills.background.tools import _get_job_manager, tool_shell_background_start

    result = await tool_shell_background_start(ctx, command="true")
    mgr = _get_job_manager(ctx)
    job = mgr.get(result.data["job_id"])
    assert job is not None
    assert job.attended is True

    await job.reader_task

    assert notified == []
    history = restore_history(ctx.config, ctx.conv_id) or []
    assert [m for m in history if m.get("role") == "background_event"]

    await mgr.cleanup_all()


@pytest.mark.asyncio
async def test_unattended_job_emits_inbox_notification(ctx, monkeypatch):
    """A job started on an unattended turn keeps its inbox notification."""
    from decafclaw.context_types import TaskMode

    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    ctx.task_mode = TaskMode.SCHEDULED
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    notified = []

    async def fake_notify(*args, **kwargs):
        notified.append(kwargs)

    monkeypatch.setattr("decafclaw.notifications.notify", fake_notify)

    from decafclaw.skills.background.tools import _get_job_manager, tool_shell_background_start

    result = await tool_shell_background_start(ctx, command="true")
    mgr = _get_job_manager(ctx)
    job = mgr.get(result.data["job_id"])
    assert job is not None
    assert job.attended is False

    await job.reader_task

    assert len(notified) == 1
    assert notified[0]["category"] == "background"

    await mgr.cleanup_all()


# ---------------------------------------------------------------------------
# Task 6.4: _enqueue_wake — real ConversationManager.enqueue_turn dispatch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_job_exit_enqueues_wake_turn(ctx, monkeypatch):
    """After a background job exits, a WAKE turn is enqueued on the
    originating conv via ConversationManager.enqueue_turn."""
    from decafclaw.conversation_manager import ConversationManager, TurnKind

    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    # Ensure ctx has a conv_id.
    ctx.conv_id = "c1"

    # Attach a real-ish manager so monkeypatch can target it.
    conv_mgr = ConversationManager(ctx.config, ctx.event_bus)
    ctx.manager = conv_mgr

    seen_kinds = []

    async def fake_enqueue(conv_id, *, kind, prompt, **kwargs):
        seen_kinds.append({"conv_id": conv_id, "kind": kind, "metadata": kwargs.get("metadata")})
        fut = asyncio.get_event_loop().create_future()
        fut.set_result(None)
        return fut

    monkeypatch.setattr(ctx.manager, "enqueue_turn", fake_enqueue)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
    )

    result = await tool_shell_background_start(ctx, command="true")
    mgr = _get_job_manager(ctx)
    job = mgr.get(result.data["job_id"])
    assert job is not None

    # Wait for reader to finalize.
    await job.reader_task
    # Let _enqueue_wake dispatch run (it's awaited inside _finalize_job).
    await asyncio.sleep(0)

    wake_events = [s for s in seen_kinds if s["kind"] is TurnKind.WAKE]
    assert len(wake_events) == 1
    assert wake_events[0]["conv_id"] == "c1"
    assert wake_events[0]["metadata"] == {"job_id": result.data["job_id"]}

    await mgr.cleanup_all()


@pytest.mark.asyncio
async def test_job_exit_skips_wake_when_no_manager(ctx, monkeypatch):
    """If the ctx has no manager (e.g. test fixture), wake is skipped
    gracefully — no crash, archive and notification still fire."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    ctx.manager = None
    ctx.conv_id = "c1"

    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    from decafclaw.archive import restore_history
    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
    )

    result = await tool_shell_background_start(ctx, command="true")
    mgr = _get_job_manager(ctx)
    job = mgr.get(result.data["job_id"])
    assert job is not None

    await job.reader_task
    # No crash means success.
    # Archive still has the event.
    history = restore_history(ctx.config, "c1") or []
    events = [m for m in history if m.get("role") == "background_event" and not m.get("intent")]
    assert len(events) == 1

    await mgr.cleanup_all()


# ---------------------------------------------------------------------------
# Item 1: _run_reader exception path still finalizes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_reader_error_path_still_finalizes(ctx, monkeypatch):
    """If the stream-reader hits a generic Exception, _finalize_job still runs
    so the archive record, inbox notification, and wake turn all fire."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    ctx.conv_id = "c-err-1"
    ctx.manager = None

    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    # Patch _read_stream to raise a non-Cancelled exception.
    async def boom(*a, **k):
        raise RuntimeError("simulated stream error")

    monkeypatch.setattr("decafclaw.skills.background.tools._read_stream", boom)

    from decafclaw.archive import restore_history
    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
    )

    result = await tool_shell_background_start(ctx, command="true")
    mgr = _get_job_manager(ctx)
    job = mgr.get(result.data["job_id"])
    assert job is not None

    # Reader task should complete despite the exception.
    await job.reader_task

    assert job.status == JobStatus.ERROR

    # _finalize_job ran → archive has event.
    history = restore_history(ctx.config, "c-err-1") or []
    events = [m for m in history if m.get("role") == "background_event" and not m.get("intent")]
    assert len(events) == 1
    assert events[0]["status"] == "error"

    await mgr.cleanup_all()


# ---------------------------------------------------------------------------
# Item 2: completion_tail_lines defaults from config
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_completion_tail_lines_defaults_from_config(ctx, monkeypatch):
    """When completion_tail_lines is not passed, the value from
    config.background.default_completion_tail_lines is used."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    ctx.config.background.default_completion_tail_lines = 123

    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
    )

    result = await tool_shell_background_start(ctx, command="true")
    mgr = _get_job_manager(ctx)
    job = mgr.get(result.data["job_id"])
    assert job is not None
    assert job.completion_tail_lines == 123

    await mgr.cleanup_all()


# ---------------------------------------------------------------------------
# Blocking wait + cursor reads (#1846)
# ---------------------------------------------------------------------------


def test_status_schema_advertises_wait_cursor_and_no_tool_timeout():
    status_def = next(d for d in tools.TOOL_DEFINITIONS if d["function"]["name"] == "shell_background_status")
    props = status_def["function"]["parameters"]["properties"]
    assert {"wait", "wait_until", "cursor", "from_start", "tail_lines"} <= set(props)
    assert status_def["timeout"] is None  # wait= may intentionally block


@pytest.mark.asyncio
async def test_status_wait_returns_on_completion(ctx, monkeypatch):
    """wait= blocks until the job finishes instead of needing a sleep loop."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
        tool_shell_background_status,
    )

    result = await tool_shell_background_start(ctx, command="sleep 0.05; echo waited-done")
    mgr = _get_job_manager(ctx)
    assert result.data["job_id"]

    status = await tool_shell_background_status(ctx, result.data["job_id"], wait=5)

    assert status.data["status"] == JobStatus.COMPLETED
    assert status.data["wait_timed_out"] is False
    assert "waited-done" in status.data["stdout"]

    await mgr.cleanup_all()


@pytest.mark.asyncio
async def test_status_wait_timeout_reports_running(ctx, monkeypatch):
    """A wait that expires returns the running job and says it timed out."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
        tool_shell_background_status,
    )

    result = await tool_shell_background_start(ctx, command="sleep 30")
    mgr = _get_job_manager(ctx)

    status = await tool_shell_background_status(ctx, result.data["job_id"], wait=0.01)

    assert status.data["status"] == JobStatus.RUNNING
    assert status.data["wait_timed_out"] is True
    assert "Wait timed out" in status.text

    await mgr.stop(result.data["job_id"])
    await mgr.cleanup_all()


@pytest.mark.asyncio
async def test_status_running_tail_then_completed_full(ctx, monkeypatch):
    """A running poll shows a small tail by default; completion returns all."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
        tool_shell_background_status,
    )

    result = await tool_shell_background_start(ctx, command="sleep 30")
    mgr = _get_job_manager(ctx)
    job = mgr.get(result.data["job_id"])
    assert job is not None
    job.stdout_buffer.extend(f"line-{i}" for i in range(30))
    job.stdout_total_lines = 30

    default = await tool_shell_background_status(ctx, job.job_id)
    assert "line-10" in default.data["stdout"]
    assert "line-9\n" not in default.data["stdout"]
    assert "showing the last 20 of 30 captured line(s) while the job runs" in default.text

    short = await tool_shell_background_status(ctx, job.job_id, tail_lines=5)
    assert short.data["stdout"].splitlines() == [f"line-{i}" for i in range(25, 30)]

    await mgr.stop(job.job_id)
    completed = await tool_shell_background_status(ctx, job.job_id)
    assert completed.data["stdout"].splitlines() == [f"line-{i}" for i in range(30)]

    await mgr.cleanup_all()


@pytest.mark.asyncio
async def test_status_cursor_incremental_and_latched(ctx, monkeypatch):
    """cursor='auto' returns only new lines, then latches after completion."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
        tool_shell_background_status,
    )

    result = await tool_shell_background_start(ctx, command="printf 'alpha\\nbeta\\n'")
    mgr = _get_job_manager(ctx)
    job = mgr.get(result.data["job_id"])
    assert job is not None
    await job.reader_task

    first = await tool_shell_background_status(ctx, job.job_id, cursor="auto")
    assert first.data["stdout"] == "alpha\nbeta"
    assert first.data["cursor"]["stdout"] == 2

    second = await tool_shell_background_status(ctx, job.job_id, cursor="auto")
    assert second.data["stdout"] == ""
    assert second.data["cursor"]["stdout"] == 2
    assert "cursor caught up" in second.text

    full = await tool_shell_background_status(ctx, job.job_id, from_start=True)
    assert full.data["stdout"] == "alpha\nbeta"
    assert full.data["cursor"]["stdout"] == 2  # from_start does not advance

    await mgr.cleanup_all()


@pytest.mark.asyncio
async def test_status_caught_up_stopped_job_does_not_claim_no_output(ctx, monkeypatch):
    """A latched cursor hides already-read lines; it must not read as if the
    killed job captured nothing (#1746/#1846)."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
        tool_shell_background_status,
    )

    result = await tool_shell_background_start(ctx, command="sleep 30")
    mgr = _get_job_manager(ctx)
    job = mgr.get(result.data["job_id"])
    assert job is not None
    job.stdout_buffer.append("partial result")
    job.stdout_total_lines = 1

    await mgr.stop(job.job_id)
    first = await tool_shell_background_status(ctx, job.job_id, cursor="auto")
    assert first.data["stdout"] == "partial result"

    latched = await tool_shell_background_status(ctx, job.job_id, cursor="auto")
    assert "none captured before termination" not in latched.text
    assert "cursor caught up" in latched.text

    await mgr.cleanup_all()


@pytest.mark.asyncio
async def test_status_cursor_gap_is_loud(ctx, monkeypatch):
    """A cursor that fell behind the 500-line buffer reports the gap (#1846)."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
        tool_shell_background_status,
    )

    result = await tool_shell_background_start(ctx, command="for i in $(seq 1 600); do echo line$i; done")
    mgr = _get_job_manager(ctx)
    job = mgr.get(result.data["job_id"])
    assert job is not None
    await job.reader_task

    status = await tool_shell_background_status(ctx, job.job_id, cursor="auto")

    assert status.data["stdout"].splitlines()[0] == "line101"
    assert status.data["cursor"]["stdout"] == 600
    assert "cursor gap: 100 line(s)" in status.text

    await mgr.cleanup_all()


@pytest.mark.asyncio
async def test_status_rejects_invalid_arguments(ctx):
    """Ambiguous or negative arguments fail loudly instead of guessing."""
    from decafclaw.skills.background.tools import tool_shell_background_status

    assert "[error: wait must be >= 0]" in (await tool_shell_background_status(ctx, "job", wait=-1)).text
    assert (
        "[error: cursor must be empty or 'auto']"
        in (await tool_shell_background_status(ctx, "job", cursor="since")).text
    )
    assert (
        "[error: cursor and from_start are mutually exclusive]"
        in (await tool_shell_background_status(ctx, "job", cursor="auto", from_start=True)).text
    )
    assert "[error: tail_lines must be >= 0]" in (await tool_shell_background_status(ctx, "job", tail_lines=-1)).text


# ---------------------------------------------------------------------------
# wait_until — regex milestone wait (#2197)
# ---------------------------------------------------------------------------


def test_find_milestone_returns_first_matching_line():
    """The scan helper is pure: the first line in iteration order that matches,
    else None — unit-testable without a live process (#2197)."""
    pattern = re.compile(r"(Verdict:|make check passed)")
    lines = ["Monitor: phase=step step=review-changes", "beta", "Verdict: clean", "make check passed"]
    assert tools._find_milestone(lines, pattern) == "Verdict: clean"
    assert tools._find_milestone(["alpha", "beta"], pattern) is None
    assert tools._find_milestone([], pattern) is None


def test_scan_milestone_anchors_at_baseline():
    """Only lines appended after the wait's baselines count: a milestone string
    already sitting in the buffer (e.g. a job that re-prints its own command
    line) is stale by definition and must not match (#2197)."""
    job = SimpleNamespace(
        stdout_buffer=deque(["Verdict: clean", "Monitor: phase=done"]),
        stdout_total_lines=2,
        stderr_buffer=deque(["stderr says Verdict: too"]),
        stderr_total_lines=1,
    )
    pattern = re.compile("Verdict:")
    # Baselines at the current totals: nothing appended yet, so the stale
    # "Verdict: clean" in the buffer stays out of the scan.
    assert tools._scan_milestone(job, 2, 1, pattern) is None
    # One stdout line back: the new line does not match, and the stale line
    # before it is still excluded.
    assert tools._scan_milestone(job, 1, 1, pattern) is None
    # One stderr line back: the stderr line is new and matches.
    assert tools._scan_milestone(job, 2, 0, pattern) == "stderr says Verdict: too"


@pytest.mark.asyncio
async def test_status_wait_until_rejects_missing_wait(ctx):
    """wait_until without wait would be an unbounded regex wait in a turn — a
    hang waiting to happen — so it is rejected before the job is looked up
    (#2197)."""
    from decafclaw.skills.background.tools import tool_shell_background_status

    result = await tool_shell_background_status(ctx, "job", wait_until="Verdict:")
    assert "[error: wait_until requires wait > 0" in result.text
    assert result.data["status"] == "error"


@pytest.mark.asyncio
async def test_status_wait_until_rejects_invalid_regex(ctx):
    """An invalid regex is a clean tool error, not a traceback (#2197)."""
    from decafclaw.skills.background.tools import tool_shell_background_status

    result = await tool_shell_background_status(ctx, "job", wait_until="(unclosed", wait=5)
    assert "[error: wait_until is not a valid regex" in result.text
    assert result.data["status"] == "error"


@pytest.mark.asyncio
async def test_status_wait_until_returns_on_milestone(ctx, monkeypatch):
    """A milestone line appended after the wait starts wakes the caller
    immediately — no polling loop, no sleeping to the ceiling (#2197)."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
        tool_shell_background_status,
    )

    # The milestone line is printed only after the wait is already parked,
    # so it is a genuinely new line, not stale buffer text.
    result = await tool_shell_background_start(ctx, command="sleep 0.3; echo 'Verdict: clean'; sleep 30")
    mgr = _get_job_manager(ctx)
    job = mgr.get(result.data["job_id"])
    assert job is not None

    started = time.monotonic()
    status = await tool_shell_background_status(ctx, job.job_id, wait_until="Verdict:", wait=30)
    elapsed = time.monotonic() - started

    assert status.data["wait_timed_out"] is False
    assert status.data["matched_line"] == "Verdict: clean"
    assert status.data["wait_until"] == "Verdict:"
    assert "wait_until matched: Verdict: clean" in status.text
    assert elapsed < 10, f"milestone wait slept to the ceiling instead of waking on the line ({elapsed:.1f}s)"
    # The job is still running: a milestone hit must not consume the
    # completion result, or a later failure would wake nobody (#1961/#2197).
    assert job.status == JobStatus.RUNNING
    assert job.result_consumed is False

    await mgr.cleanup_all()


@pytest.mark.asyncio
async def test_status_wait_until_ignores_stale_milestone_text(ctx, monkeypatch):
    """A milestone string already in the buffer before the wait starts must not
    match: the scan anchors at the line counts captured when the wait began,
    so the wait times out instead of returning instantly (#2197)."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
        tool_shell_background_status,
    )

    result = await tool_shell_background_start(ctx, command="sleep 30")
    mgr = _get_job_manager(ctx)
    job = mgr.get(result.data["job_id"])
    assert job is not None
    # Stale milestone text, already in the buffer before the wait starts.
    job.stdout_buffer.append("Verdict: clean (re-printed by the job itself)")
    job.stdout_total_lines = 1

    status = await tool_shell_background_status(ctx, job.job_id, wait_until="Verdict:", wait=0.5)

    assert status.data["matched_line"] is None
    assert status.data["wait_timed_out"] is True
    assert status.data["status"] == JobStatus.RUNNING
    assert "wait_until timed out" in status.text

    await mgr.stop(job.job_id)
    await mgr.cleanup_all()


@pytest.mark.asyncio
async def test_status_wait_until_milestone_does_not_suppress_wake(ctx, monkeypatch):
    """A milestone hit is not a completion: after the waiter returns, the job
    can still fail, so the completion wake must survive the milestone wait
    (#2197 — the #1961 invariants this feature must not break)."""
    from decafclaw.conversation_manager import ConversationManager, TurnKind

    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    ctx.conv_id = "c-2197-milestone"
    ctx.manager = ConversationManager(ctx.config, ctx.event_bus)
    seen_kinds = []

    async def fake_enqueue(conv_id, *, kind, prompt, **kwargs):
        seen_kinds.append(kind)
        fut = asyncio.get_running_loop().create_future()
        fut.set_result(None)
        return fut

    monkeypatch.setattr(ctx.manager, "enqueue_turn", fake_enqueue)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
        tool_shell_background_status,
    )

    result = await tool_shell_background_start(ctx, command="sleep 0.3; echo 'Verdict: clean'; sleep 30")
    mgr = _get_job_manager(ctx)
    job = mgr.get(result.data["job_id"])
    assert job is not None

    status = await tool_shell_background_status(ctx, job.job_id, wait_until="Verdict:", wait=30)
    assert status.data["matched_line"] == "Verdict: clean"
    assert job.result_consumed is False

    # Nobody has read the completion output yet, so the job exiting must wake.
    await mgr.stop(job.job_id)
    await asyncio.sleep(0)

    assert seen_kinds == [TurnKind.WAKE], "a milestone hit swallowed the completion wake; the job ended with no reader"

    await mgr.cleanup_all()


# ---------------------------------------------------------------------------
# Task 7: pin_sticky — live progress streaming to the sticky slot (#1104)
# ---------------------------------------------------------------------------


class _StickyCapturingManager:
    """Stands in for ConversationManager: records per-conv emit events."""

    def __init__(self):
        self.events: list[tuple[str, dict]] = []

    async def emit(self, conv_id: str, event: dict) -> None:
        self.events.append((conv_id, event))

    @property
    def sticky_events(self) -> list[dict]:
        return [event for _cid, event in self.events if event.get("type") in ("sticky_set", "sticky_clear")]


@pytest.fixture
def sticky_registry(config, monkeypatch):
    """Load the bundled widget registry so progress_tracker validates."""
    import decafclaw.widgets as widgets_module
    from decafclaw.widgets import init_widgets

    monkeypatch.setattr(widgets_module, "_registry", init_widgets(config))
    return widgets_module._registry


@pytest.mark.asyncio
async def test_pin_sticky_streams_running_then_completed(tmp_path, config, sticky_registry):
    """pin_sticky=True pins an in-progress tracker on start and a done
    tracker when the job exits cleanly."""
    manager = BackgroundJobManager()
    fake = _StickyCapturingManager()
    job = await manager.start(
        "echo hello",
        cwd=str(tmp_path),
        config=config,
        conv_id="conv-sticky",
        manager=fake,
        pin_sticky=True,
    )

    # Initial "Running" pin lands before the first output line.
    events = fake.sticky_events
    assert events, "expected at least the initial running pin"
    first = events[0]
    assert first["type"] == "sticky_set"
    assert first["widget_type"] == "progress_tracker"
    assert first["data"]["steps"][0]["status"] == "in_progress"
    assert first["data"]["steps"][0]["label"] == "echo hello"

    await job.reader_task

    events = fake.sticky_events
    assert len(events) >= 2, "expected a final sticky state after exit"
    final = events[-1]
    assert final["type"] == "sticky_set"
    assert final["data"]["steps"][0]["status"] == "done"
    assert "exit 0" in final["data"]["steps"][0]["note"]

    # The final pin must be persisted for reload recovery.
    from decafclaw import sticky as sticky_mod

    state = sticky_mod.read_sticky_state(config, "conv-sticky")
    assert state["widget_type"] == "progress_tracker"
    assert state["data"]["steps"][0]["status"] == "done"

    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_pin_sticky_failed_job_shows_failed_state(tmp_path, config, sticky_registry):
    manager = BackgroundJobManager()
    fake = _StickyCapturingManager()
    job = await manager.start(
        "exit 3",
        cwd=str(tmp_path),
        config=config,
        conv_id="conv-sticky-fail",
        manager=fake,
        pin_sticky=True,
    )
    await job.reader_task

    final = fake.sticky_events[-1]
    assert final["type"] == "sticky_set"
    assert final["data"]["steps"][0]["status"] == "failed"
    assert "exit 3" in final["data"]["steps"][0]["note"]
    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_pin_sticky_throttles_burst_output(tmp_path, config, sticky_registry):
    """A burst of output lines produces a bounded number of sticky updates,
    never one per line."""
    manager = BackgroundJobManager()
    fake = _StickyCapturingManager()
    job = await manager.start(
        "seq 1 200",
        cwd=str(tmp_path),
        config=config,
        conv_id="conv-sticky-burst",
        manager=fake,
        pin_sticky=True,
    )
    await job.reader_task

    assert len(job.stdout_buffer) == 200, "the hook must not drop buffered output"
    events = fake.sticky_events
    # initial pin + bounded throttled line updates + final state.
    assert 2 <= len(events) < 20, f"expected throttled updates, got {len(events)} sticky events"
    assert events[-1]["data"]["steps"][0]["status"] == "done"
    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_pin_sticky_disabled_emits_nothing(tmp_path, config, sticky_registry):
    manager = BackgroundJobManager()
    fake = _StickyCapturingManager()
    job = await manager.start(
        "echo hi",
        cwd=str(tmp_path),
        config=config,
        conv_id="conv-sticky-off",
        manager=fake,
        pin_sticky=False,
    )
    await job.reader_task
    assert fake.sticky_events == []
    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_pin_sticky_stopped_job_clears_slot(tmp_path, config, sticky_registry):
    manager = BackgroundJobManager()
    fake = _StickyCapturingManager()
    job = await manager.start(
        "sleep 30",
        cwd=str(tmp_path),
        config=config,
        conv_id="conv-sticky-stop",
        manager=fake,
        pin_sticky=True,
    )
    assert fake.sticky_events and fake.sticky_events[0]["type"] == "sticky_set"
    await manager.stop(job.job_id)
    assert fake.sticky_events[-1]["type"] == "sticky_clear"

    from decafclaw import sticky as sticky_mod

    assert sticky_mod.read_sticky_state(config, "conv-sticky-stop") == sticky_mod.empty_sticky_state()
    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_pin_sticky_failure_is_fail_open(tmp_path, config, sticky_registry, monkeypatch):
    """A sticky publish failure must never break job monitoring."""
    import decafclaw.sticky as sticky_mod

    async def boom(*a, **k):
        raise RuntimeError("sticky boom")

    monkeypatch.setattr(sticky_mod, "set_sticky", boom)
    monkeypatch.setattr(sticky_mod, "clear_sticky", boom)

    manager = BackgroundJobManager()
    job = await manager.start(
        "echo hi",
        cwd=str(tmp_path),
        config=config,
        conv_id="conv-sticky-boom",
        manager=None,
        pin_sticky=True,
    )
    await job.reader_task
    assert job.status == JobStatus.COMPLETED
    assert job.exit_code == 0
    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_pin_sticky_plumbs_to_job(ctx, monkeypatch):
    """pin_sticky passed to the tool propagates into BackgroundJob."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
    )

    result = await tool_shell_background_start(ctx, command="true", pin_sticky=True)
    mgr = _get_job_manager(ctx)
    job = mgr.get(result.data["job_id"])
    assert job is not None
    assert job.pin_sticky is True

    # Default stays False.
    result = await tool_shell_background_start(ctx, command="true")
    job = mgr.get(result.data["job_id"])
    assert job is not None
    assert job.pin_sticky is False

    await mgr.cleanup_all()


class _BlockingStickyManager:
    """Allow the initial sticky pin, then block later emits until released."""

    def __init__(self):
        self.events: list[tuple[str, dict]] = []
        self.release = asyncio.Event()
        self.emit_started = asyncio.Event()

    async def emit(self, conv_id: str, event: dict) -> None:
        self.events.append((conv_id, event))
        if len(self.events) == 1:
            return
        self.emit_started.set()
        await self.release.wait()


class _StickyTrailingManager:
    """Capture sticky events and signal when a specific output line is published."""

    def __init__(self):
        self.events: list[tuple[str, dict]] = []
        self.sticky_event = asyncio.Event()

    async def emit(self, conv_id: str, event: dict) -> None:
        self.events.append((conv_id, event))
        if event.get("type") != "sticky_set":
            return
        data = event.get("data") or {}
        steps = data.get("steps") or []
        if steps and steps[0].get("note") == "second":
            self.sticky_event.set()

    @property
    def sticky_events(self) -> list[dict]:
        return [event for _cid, event in self.events if event.get("type") in ("sticky_set", "sticky_clear")]


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.environ.get("PYTEST_XDIST_WORKER") is not None,
    reason="known xdist-only flake (#1886); run this test with -n 0",
)
async def test_pin_sticky_emit_timeout_does_not_block_reader(tmp_path, config, sticky_registry, monkeypatch):
    """A slow sticky subscriber cannot block the subprocess output reader."""
    monkeypatch.setattr(tools, "_STICKY_THROTTLE_SEC", 0.01)
    monkeypatch.setattr(tools, "_STICKY_EMIT_TIMEOUT_SEC", 0.05)

    manager = BackgroundJobManager()
    fake = _BlockingStickyManager()
    job = await manager.start(
        "echo hi; sleep 2",
        cwd=str(tmp_path),
        config=config,
        conv_id="conv-sticky-timeout",
        manager=fake,
        pin_sticky=True,
    )
    assert fake.events, "expected initial sticky pin"
    assert job.reader_task is not None
    assert not job.reader_task.done()

    await fake.emit_started.wait()
    task = job.sticky_publish_task
    assert task is not None
    assert not task.done()
    await asyncio.wait_for(task, timeout=1)
    assert task.done()
    fake.release.set()
    await manager.stop(job.job_id)
    assert job.reader_task is not None
    assert job.reader_task.done()
    assert job.status in (JobStatus.COMPLETED, JobStatus.STOPPED)
    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_pin_sticky_tracks_latest_output_line_across_streams(tmp_path, config, sticky_registry):
    """A stderr line after stdout must become the latest sticky output line."""
    manager = BackgroundJobManager()
    fake = _StickyCapturingManager()
    job = await manager.start(
        'bash -c "echo stdout-line; echo stderr-line >&2; exit 3"',
        cwd=str(tmp_path),
        config=config,
        conv_id="conv-sticky-mixed",
        manager=fake,
        pin_sticky=True,
    )
    await job.reader_task

    final = fake.sticky_events[-1]
    assert final["data"]["steps"][0]["status"] == "failed"
    assert "stderr-line" in final["data"]["steps"][0]["note"]
    assert "stdout-line" not in final["data"]["steps"][0]["note"]
    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_pin_sticky_schedules_trailing_update_after_burst(tmp_path, config, sticky_registry, monkeypatch):
    """Suppressed throttled lines coalesce into a trailing update."""
    monkeypatch.setattr(tools, "_STICKY_THROTTLE_SEC", 0.2)

    manager = BackgroundJobManager()
    fake = _StickyTrailingManager()
    job = await manager.start(
        'bash -c "echo first; echo second; sleep 2"',
        cwd=str(tmp_path),
        config=config,
        conv_id="conv-sticky-trailing",
        manager=fake,
        pin_sticky=True,
    )
    await fake.sticky_event.wait()
    assert fake.sticky_events[-1]["data"]["steps"][0]["note"] == "second"
    await manager.stop(job.job_id)
    await manager.cleanup_all()


# ---------------------------------------------------------------------------
# Task 8: Progress parser engine & sticky progress integration (#1137)
# ---------------------------------------------------------------------------


def test_strip_ansi_removes_escape_codes():
    raw = "\x1b[32m[1/5]\x1b[0m Compiling core...\r\n"
    assert strip_ansi(raw) == "[1/5] Compiling core...\r\n"


def test_none_parser_line_counts():
    p = NoneParser()
    p.feed_line("line 1")
    p.feed_line("line 2")
    up = p.get_progress()
    assert up.current == 2
    assert up.total is None
    assert up.unit == "lines"
    assert up.label == "line 2"

    sticky = p.format_running_sticky("cat file")
    assert sticky["summary"] == "line 2"
    assert sticky["steps"][0]["note"] == "line 2"


def test_step_parser_formats():
    p = StepParser()
    # Bracket format
    p.feed_line("[1/10] Building foo")
    up = p.get_progress()
    assert up.current == 1
    assert up.total == 10
    assert up.unit == "steps"
    assert up.label == "Building foo"

    # Parenthesis format
    p.feed_line("(2/10) Building bar")
    up = p.get_progress()
    assert up.current == 2
    assert up.total == 10
    assert up.label == "Building bar"

    # Step N of M format
    p.feed_line("Step 3 of 10: Building baz")
    up = p.get_progress()
    assert up.current == 3
    assert up.total == 10
    assert up.label == "Building baz"

    sticky = p.format_running_sticky("make build")
    assert "[3/10] Building baz" in sticky["summary"]
    assert sticky["steps"][0]["note"] == "[3/10] Building baz"


def test_step_parser_invalid_fallbacks():
    p = StepParser()
    p.feed_line("[0/0] Invalid total")
    up = p.get_progress()
    assert up.total is None
    assert up.unit == "lines"

    p.feed_line("Random unrecognized line")
    up = p.get_progress()
    assert up.current == 2
    assert up.total is None


def test_percent_parser_formats():
    p = PercentParser()
    p.feed_line("Downloading assets: 45%")
    up = p.get_progress()
    assert up.current == 45
    assert up.total == 100
    assert up.unit == "%"
    assert "Downloading assets" in up.label

    sticky = p.format_running_sticky("curl url")
    assert "45%" in sticky["summary"]
    assert "45%" in sticky["steps"][0]["note"]


def test_pytest_parser_formats():
    p = PytestParser()
    p.feed_line("collected 50 items")
    assert p.total_tests == 50

    p.feed_line("tests/test_one.py::test_alpha PASSED [ 2%]")
    up = p.get_progress()
    assert p.passed == 1
    assert p.failed == 0
    assert up.current == 1
    assert up.total == 50
    assert up.unit == "tests"

    p.feed_line("tests/test_one.py::test_beta FAILED [ 4%]")
    up = p.get_progress()
    assert p.passed == 1
    assert p.failed == 1
    assert up.status == "failed"

    p.feed_line("=== 48 passed, 2 failed in 5.2s ===")
    up = p.get_progress()
    assert p.passed == 48
    assert p.failed == 2


def test_auto_parser_detects_format_and_falls_back():
    p = AutoParser()
    # Initial lines unrecognized: line counter fallback
    p.feed_line("Starting task...")
    up = p.get_progress()
    assert up.unit == "lines"
    assert up.current == 1

    # Step format encountered
    p.feed_line("[1/4] Preparing environment")
    up = p.get_progress()
    assert up.unit == "steps"
    assert up.current == 1
    assert up.total == 4


@pytest.mark.asyncio
async def test_pin_sticky_with_step_parser(tmp_path, config, sticky_registry):
    """pin_sticky=True with progress_parser='step' updates progress_tracker with step counts."""
    manager = BackgroundJobManager()
    fake = _StickyCapturingManager()
    cmd = (
        'bash -c "echo \\"[1/3] Step one\\"; '
        'sleep 0.1; echo \\"[2/3] Step two\\"; '
        'sleep 0.1; echo \\"[3/3] Step three\\""'
    )
    job = await manager.start(
        cmd,
        cwd=str(tmp_path),
        config=config,
        conv_id="conv-sticky-step",
        manager=fake,
        pin_sticky=True,
        progress_parser="step",
    )
    await job.reader_task

    events = fake.sticky_events
    assert len(events) >= 2
    final = events[-1]
    assert final["data"]["steps"][0]["status"] == "done"
    assert "[3/3]" in final["data"]["steps"][0]["note"]
    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_pin_sticky_with_percent_parser(tmp_path, config, sticky_registry):
    """pin_sticky=True with progress_parser='percent' updates progress_tracker with percentages."""
    manager = BackgroundJobManager()
    fake = _StickyCapturingManager()
    cmd = 'bash -c "echo \\"downloading 25%\\"; sleep 0.1; echo \\"downloading 75%\\""'
    job = await manager.start(
        cmd,
        cwd=str(tmp_path),
        config=config,
        conv_id="conv-sticky-pct",
        manager=fake,
        pin_sticky=True,
        progress_parser="percent",
    )
    await job.reader_task

    events = fake.sticky_events
    assert len(events) >= 2
    final = events[-1]
    assert final["data"]["steps"][0]["status"] == "done"
    assert "75%" in final["data"]["steps"][0]["note"]
    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_pin_sticky_with_pytest_parser(tmp_path, config, sticky_registry):
    """pin_sticky=True with progress_parser='pytest' tracks pass/fail counts."""
    manager = BackgroundJobManager()
    fake = _StickyCapturingManager()
    cmd = (
        'bash -c "echo \\"collected 10 items\\"; '
        'echo \\"tests/test_a.py::test_1 PASSED [ 50%]\\"; '
        'echo \\"tests/test_a.py::test_2 FAILED [100%]\\"; '
        'exit 1"'
    )
    job = await manager.start(
        cmd,
        cwd=str(tmp_path),
        config=config,
        conv_id="conv-sticky-pytest",
        manager=fake,
        pin_sticky=True,
        progress_parser="pytest",
    )
    await job.reader_task

    events = fake.sticky_events
    final = events[-1]
    assert final["data"]["steps"][0]["status"] == "failed"
    assert "1 passed, 1 failed" in final["data"]["steps"][0]["note"]
    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_progress_parser_tool_plumbing(ctx, monkeypatch):
    """progress_parser parameter plumbs from tool_shell_background_start to job."""
    from decafclaw.skills.background.tools import _get_job_manager, tool_shell_background_start

    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    result = await tool_shell_background_start(ctx, command="true", pin_sticky=True, progress_parser="pytest")
    mgr = _get_job_manager(ctx)
    job = mgr.get(result.data["job_id"])
    assert job is not None
    assert job.pin_sticky is True
    # The raw LLM string normalizes to the enum member on the job (#1384).
    assert isinstance(job.progress_parser, ProgressParserPreset)
    assert job.progress_parser == ProgressParserPreset.PYTEST
    assert result.data["progress_parser"] == "pytest"

    await mgr.cleanup_all()


def test_pytest_parser_xdist_format():
    p = PytestParser()
    p.feed_line("created: 8/8 workers")
    p.feed_line("8 workers [39 items]")
    assert p.total_tests == 39

    p.feed_line("....................................... [100%]")
    up = p.get_progress()
    assert up.total == 39
    assert up.current == 39


def test_get_progress_parser_factory():
    assert isinstance(get_progress_parser(ProgressParserPreset.AUTO), AutoParser)
    assert isinstance(get_progress_parser(ProgressParserPreset.STEP), StepParser)
    assert isinstance(get_progress_parser(ProgressParserPreset.PERCENT), PercentParser)
    assert isinstance(get_progress_parser(ProgressParserPreset.PYTEST), PytestParser)
    assert isinstance(get_progress_parser(ProgressParserPreset.NONE), NoneParser)
    # Unknown raw string falls back to AutoParser (LLM JSON carries plain strings).
    assert isinstance(get_progress_parser("unknown"), AutoParser)


def test_auto_parser_huge_line_safety():
    p = AutoParser()
    huge_line = "A" * 5000 + " [1/2] Step one"
    p.feed_line(huge_line)
    # Should not raise, lines beyond 2000 capped safely
    up = p.get_progress()
    assert up.status == "in_progress"


@pytest.mark.asyncio
async def test_pin_sticky_auto_interleaved_stderr(tmp_path, config, sticky_registry):
    """Interleaved stderr lines do not disrupt step progress in auto mode."""
    manager = BackgroundJobManager()
    fake = _StickyCapturingManager()
    cmd = (
        'bash -c "echo \\"[1/2] Step one\\"; '
        'echo \\"warning: some deprecation\\" >&2; '
        'sleep 0.1; echo \\"[2/2] Step two\\""'
    )
    job = await manager.start(
        cmd,
        cwd=str(tmp_path),
        config=config,
        conv_id="conv-sticky-interleaved",
        manager=fake,
        pin_sticky=True,
        progress_parser="auto",
    )
    await job.reader_task

    events = fake.sticky_events
    final = events[-1]
    assert final["data"]["steps"][0]["status"] == "done"
    assert "[2/2]" in final["data"]["steps"][0]["note"]
    await manager.cleanup_all()


def test_pytest_summary_reordered_failure_before_passed():
    p = PytestParser()
    p.feed_line("=== 2 failed, 35 passed, 1 skipped in 1.23s ===")
    assert p.passed == 35
    assert p.failed == 2
    assert p.skipped == 1


def test_pytest_format_running_sticky_dots_mode():
    p = PytestParser()
    p.feed_line("collected 100 items")
    p.feed_line(".................................................. [ 50%]")
    sticky = p.format_running_sticky("pytest")
    assert "50/100 (50%)" in sticky["summary"]
    assert "50/100 (50%)" in sticky["steps"][0]["note"]


def test_auto_parser_detects_pytest_from_skipped_line():
    p = AutoParser()
    p.feed_line("tests/test_mod.py::test_skipped SKIPPED [ 10%]")
    up = p.get_progress()
    assert p._active_preset == ProgressParserPreset.PYTEST
    assert up.unit == "tests"


def test_step_parser_unlabeled_step_resets_label():
    p = StepParser()
    p.feed_line("[1/2] Step one label")
    assert p.step_label == "Step one label"
    p.feed_line("[2/2]")
    assert p.step_label == ""


def test_feed_line_carriage_return_separated():
    p = PercentParser()
    p.feed_line("10%\r50%\r100%")
    up = p.get_progress()
    assert up.current == 100


def test_pytest_summary_undecorated_quiet_mode():
    p = PytestParser()
    p.feed_line("4 passed in 0.10s")
    assert p.passed == 4

    p2 = PytestParser()
    p2.feed_line("2 failed, 4 passed in 1.2s")
    assert p2.passed == 4
    assert p2.failed == 2


def test_pytest_collection_with_deselected():
    p = PytestParser()
    p.feed_line("collected 50 items / 40 deselected / 10 selected")
    assert p.total_tests == 10


def test_pytest_xdist_verbose_outcome_first():
    p = PytestParser()
    p.feed_line("[gw0] [ 50%] FAILED tests/test_a.py::test_one")
    assert p.failed == 1
    assert p.pct == 50
    assert p.current_test == "tests/test_a.py::test_one"


def test_auto_parser_switches_presets_on_format_change():
    p = AutoParser()
    p.feed_line("[1/2] Step one")
    assert p._active_preset == ProgressParserPreset.STEP
    # New format lines take over
    p.feed_line("downloading 50%")
    assert p._active_preset == ProgressParserPreset.PERCENT
    up = p.get_progress()
    assert up.current == 50
    assert up.unit == "%"


@pytest.mark.asyncio
async def test_pin_sticky_streaming_carriage_returns(tmp_path, config, sticky_registry):
    """Processes writing in-place with carriage returns update sticky slot."""
    manager = BackgroundJobManager()
    fake = _StickyCapturingManager()
    cmd = 'bash -c "printf \\"downloading 20%%\\\\r\\"; sleep 0.1; printf \\"downloading 80%%\\\\r\\""'
    job = await manager.start(
        cmd,
        cwd=str(tmp_path),
        config=config,
        conv_id="conv-sticky-cr",
        manager=fake,
        pin_sticky=True,
        progress_parser="percent",
    )
    await job.reader_task

    events = fake.sticky_events
    assert len(events) >= 2
    final = events[-1]
    assert "80%" in final["data"]["steps"][0]["note"]
    await manager.cleanup_all()


def test_pytest_summary_with_errors():
    p = PytestParser()
    p.feed_line("1 passed, 2 errors in 0.20s")
    assert p.passed == 1
    assert p.failed == 2

    p2 = PytestParser()
    p2.feed_line("=== 2 failed, 1 error, 5 passed in 1.5s ===")
    assert p2.passed == 5
    assert p2.failed == 3


def test_auto_parser_fallback_resets_probes():
    p = AutoParser()
    p.feed_line("[1/5] Step one")
    assert p._active_preset == ProgressParserPreset.STEP
    for i in range(25):
        p.feed_line(f"plain log line {i}")
    assert p._active_preset is None
    assert p.step_parser.current_step is None


@pytest.mark.asyncio
async def test_read_stream_incremental_utf8():
    from collections import deque

    from decafclaw.skills.background.tools import _read_stream

    # Split 3-byte UTF-8 character '€' (0xe2 0x82 0xac) across chunks
    euro_bytes = "Price: 100€\n".encode("utf-8")
    stream = asyncio.StreamReader()
    stream.feed_data(euro_bytes[:8])  # ends mid-euro (e2 82)
    stream.feed_data(euro_bytes[8:])  # finishes euro (ac) and \n
    stream.feed_eof()

    lines = []
    buf = deque()
    await _read_stream(stream, buf, on_line=lambda line: lines.append(line) or asyncio.sleep(0))
    assert lines == ["Price: 100€"]


@pytest.mark.asyncio
async def test_read_stream_bounds_pending_buffer():
    from collections import deque

    from decafclaw.skills.background.tools import _read_stream

    # Emit > 64 KB with no newline or carriage return
    big_data = b"X" * 70000
    stream = asyncio.StreamReader()
    stream.feed_data(big_data)
    stream.feed_eof()

    lines = []
    buf = deque()
    await _read_stream(stream, buf, on_line=lambda line: lines.append(line) or asyncio.sleep(0))
    # Should have split into a flushed chunk and remainder rather than waiting for EOF
    assert len(lines) >= 2
    assert sum(len(item) for item in lines) == 70000


# ---------------------------------------------------------------------------
# #1746 — lifetime controls, cwd handling, partial output on termination
# ---------------------------------------------------------------------------


def test_start_schema_advertises_cwd_and_lifetime():
    """The model can only use the new controls if the schema exposes them."""
    defs = {d["function"]["name"]: d for d in tools.TOOL_DEFINITIONS}
    params = defs["shell_background_start"]["function"]["parameters"]["properties"]
    assert "cwd" in params
    assert "max_lifetime_sec" in params


@pytest.mark.asyncio
async def test_start_uses_config_default_lifetime(ctx, monkeypatch):
    """The tool's default lifetime comes from config, not a hardcode (#1746)."""
    from decafclaw.skills.background.tools import _get_job_manager, tool_shell_background_start

    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    ctx.config.background.default_max_lifetime_sec = 7200
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    result = await tool_shell_background_start(ctx, command="true")
    mgr = _get_job_manager(ctx)
    job = mgr.get(result.data["job_id"])
    assert job is not None
    assert job.max_lifetime == 7200
    assert "7200s" in result.text

    await mgr.cleanup_all()


@pytest.mark.asyncio
async def test_start_lifetime_override_and_disable(ctx, monkeypatch):
    """max_lifetime_sec overrides the default; 0 disables expiry (#1746)."""
    from decafclaw.skills.background.tools import _get_job_manager, tool_shell_background_start

    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)
    mgr = _get_job_manager(ctx)

    result = await tool_shell_background_start(ctx, command="true", max_lifetime_sec=42)
    job = mgr.get(result.data["job_id"])
    assert job is not None
    assert job.max_lifetime == 42

    result = await tool_shell_background_start(ctx, command="sleep 5", max_lifetime_sec=0)
    job = mgr.get(result.data["job_id"])
    assert job is not None
    assert math.isinf(job.max_lifetime)
    assert result.data["max_lifetime_sec"] is None
    assert "expiry disabled" in result.text

    result = await tool_shell_background_start(ctx, command="true", max_lifetime_sec=-1)
    assert result.data["status"] == "error"
    assert "finite number >= 0" in result.text

    result = await tool_shell_background_start(ctx, command="true", max_lifetime_sec=math.nan)
    assert result.data["status"] == "error"
    assert "finite number >= 0" in result.text

    await mgr.cleanup_all()


@pytest.mark.asyncio
async def test_start_honors_cwd(ctx, monkeypatch):
    """shell_background_start runs in cwd instead of the workspace root (#1746)."""
    from decafclaw.skills.background.tools import _get_job_manager, tool_shell_background_start

    workspace = ctx.config.workspace_path
    workspace.mkdir(parents=True, exist_ok=True)
    sub = workspace / "sub"
    sub.mkdir()
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)
    mgr = _get_job_manager(ctx)

    result = await tool_shell_background_start(ctx, command="pwd", cwd="sub")
    job = mgr.get(result.data["job_id"])
    assert job is not None
    assert result.data["cwd"] == str(sub.resolve())
    assert job.reader_task is not None
    await job.reader_task
    assert str(sub.resolve()) in "\n".join(job.stdout_buffer)

    # Unusable paths fail loudly before any process starts.
    result = await tool_shell_background_start(ctx, command="pwd", cwd="missing-dir")
    assert result.data["status"] == "error"
    assert "does not exist" in result.text

    result = await tool_shell_background_start(ctx, command="pwd", cwd="../outside")
    assert result.data["status"] == "error"
    assert "outside the workspace" in result.text

    await mgr.cleanup_all()


@pytest.mark.asyncio
async def test_cleanup_expired_skips_disabled_lifetime(tmp_path):
    """A job with expiry disabled is never killed by cleanup (#1746)."""
    manager = BackgroundJobManager()
    job = await manager.start("sleep 60", cwd=str(tmp_path), max_lifetime=math.inf)
    job.started_at -= 10_000

    assert await manager.cleanup_expired() == []
    assert job.status == JobStatus.RUNNING

    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_cleanup_removes_finished_job_with_disabled_lifetime(tmp_path):
    """Expiry-disabled jobs still get a retention window once finished (#1746, #2114).

    The window runs from completion, not from start, so a just-finished job is
    never removed on its first cleanup; once it is past the window it goes.
    """
    manager = BackgroundJobManager()
    job = await manager.start("echo done", cwd=str(tmp_path), max_lifetime=math.inf)
    assert job.reader_task is not None
    await job.reader_task
    job.started_at -= 10_000  # start time alone must not decide retention

    await manager.cleanup_expired()
    assert manager.get(job.job_id) is job

    job.finished_at = time.monotonic() - (tools._FINISHED_JOB_RETENTION_SEC + 1)
    await manager.cleanup_expired()
    assert manager.get(job.job_id) is None


def test_status_text_flags_no_output_after_termination():
    """An interrupted job with empty buffers is not a clean no-output success."""
    text = tools.format_status_text(
        job_id="abc",
        status=JobStatus.EXPIRED,
        command="pytest",
        pid=1,
        elapsed_ms=190_000,
        remaining_ms=None,
        exit_code=-15,
        stdout="",
        stderr="",
    )
    assert "- **Output:** none captured before termination" in text

    # An external SIGTERM lands as ERROR, not EXPIRED — it still needs the note.
    text = tools.format_status_text(
        job_id="abc",
        status=JobStatus.ERROR,
        command="pytest",
        pid=1,
        elapsed_ms=190_000,
        remaining_ms=None,
        exit_code=-15,
        stdout="",
        stderr="",
    )
    assert "- **Output:** none captured before termination" in text


def test_status_text_keeps_partial_output():
    """Partial stdout captured before termination is reported, not dropped."""
    text = tools.format_status_text(
        job_id="abc",
        status=JobStatus.EXPIRED,
        command="pytest",
        pid=1,
        elapsed_ms=190_000,
        remaining_ms=None,
        exit_code=-15,
        stdout="303 passed, 2 failed",
        stderr="",
    )
    assert "303 passed, 2 failed" in text
    assert "none captured" not in text


@pytest.mark.asyncio
async def test_notify_job_exit_distinguishes_expiry(ctx, monkeypatch):
    """Expiry reads as expired and reports the partial output line counts (#1746)."""
    from collections import deque

    captured: dict = {}

    async def fake_notify(*args, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr("decafclaw.notifications.notify", fake_notify)
    job = SimpleNamespace(
        config=ctx.config,
        event_bus=None,
        command="uv run pytest tests/",
        exit_code=-15,
        status=JobStatus.EXPIRED,
        stdout_buffer=deque(["collected 1 item", "303 passed"]),
        stderr_buffer=deque(["killed"]),
        conv_id="conv-1",
        attended=False,
    )

    await tools._notify_job_exit(job)

    assert captured["title"] == "Background job expired"
    assert "captured 2 stdout / 1 stderr line(s) before termination" in captured["body"]


@pytest.mark.asyncio
async def test_notify_job_exit_skips_attended_job(ctx, monkeypatch):
    """_notify_job_exit is a no-op for a job started in a live conversation."""
    from collections import deque

    calls = []

    async def fake_notify(*args, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr("decafclaw.notifications.notify", fake_notify)
    job = SimpleNamespace(
        config=ctx.config,
        event_bus=None,
        command="uv run pyright",
        exit_code=0,
        status=JobStatus.COMPLETED,
        stdout_buffer=deque(["0 errors"]),
        stderr_buffer=deque(),
        conv_id="conv-1",
        attended=True,
    )

    await tools._notify_job_exit(job)

    assert calls == []


def test_expired_record_keeps_partial_output():
    """The archive record for an expired job keeps its partial tails (#1746)."""
    from collections import deque

    rec = tools.build_background_event_record(
        job_id="abc",
        command="uv run pytest tests/",
        status=JobStatus.EXPIRED,
        exit_code=-15,
        stdout_buffer=deque(["303 passed, 2 failed"]),
        stderr_buffer=deque(["F"]),
        elapsed_ms=190_000,
        completion_tail_lines=50,
    )
    assert rec["status"] == JobStatus.EXPIRED
    assert rec["stdout_tail"] == "303 passed, 2 failed"
    assert rec["stderr_tail"] == "F"


# -- cgroup cap diagnosis (#1825) --------------------------------------------
#
# A capped command is OOM-killed inside its systemd scope, and OOMPolicy=stop
# then SIGTERMs the process the caller waits on. So a memory cap most often
# surfaces as a bare -15, indistinguishable from a crash unless something says
# so. describe_kill existed and _notify_job_exit used it, but the status text —
# the surface the agent actually reads while debugging — did not, which sent an
# agent chasing a supervisor bug that did not exist.


@pytest.mark.parametrize(
    ("exit_code", "expected"),
    [
        (-9, "memory cap"),
        (137, "memory cap"),
        (-24, "CPU time limit"),
        (152, "CPU time limit"),
        (-15, "terminated by SIGTERM"),
        (143, "terminated by SIGTERM"),
    ],
)
def test_status_text_explains_cgroup_kills(exit_code, expected):
    """Every cap-kill signature carries a note, not just a bare exit code."""
    text = tools.format_status_text(
        job_id="abc",
        status=JobStatus.ERROR,
        command="uv run pytest tests/",
        pid=1,
        elapsed_ms=200_000,
        remaining_ms=None,
        exit_code=exit_code,
        stdout="",
        stderr="",
    )
    assert "- **Exit code:** " in text
    assert "- **Likely cause:**" in text
    assert expected in text


def test_status_text_omits_cause_for_clean_and_ordinary_failures():
    """A successful run, or a plain non-zero exit, gets no misleading note."""
    for exit_code in (0, 1, 2):
        text = tools.format_status_text(
            job_id="abc",
            status=JobStatus.COMPLETED if exit_code == 0 else JobStatus.ERROR,
            command="go test ./...",
            pid=1,
            elapsed_ms=1_000,
            remaining_ms=None,
            exit_code=exit_code,
            stdout="",
            stderr="",
        )
        assert "Likely cause" not in text


def test_status_text_forwards_persisted_kill_note():
    """A note recorded at job exit wins over re-deriving it."""
    text = tools.format_status_text(
        job_id="abc",
        status=JobStatus.ERROR,
        command="cargo build",
        pid=1,
        elapsed_ms=1_000,
        remaining_ms=None,
        exit_code=-15,
        stdout="",
        stderr="",
        kill_note="Background command ran out of room in its cgroup scope.",
    )
    assert "ran out of room in its cgroup scope" in text


def test_background_event_record_persists_kill_note():
    """The archive row carries the note so a woken agent inherits it."""
    from collections import deque

    rec = tools.build_background_event_record(
        job_id="abc",
        command="uv run pytest",
        status=JobStatus.ERROR,
        exit_code=-9,
        stdout_buffer=deque(),
        stderr_buffer=deque(),
        elapsed_ms=1000,
        completion_tail_lines=5,
    )
    assert rec["kill_note"]
    assert "memory cap" in rec["kill_note"]


def test_background_event_record_kill_note_none_for_clean_exit():
    from collections import deque

    rec = tools.build_background_event_record(
        job_id="abc",
        command="echo hi",
        status=JobStatus.COMPLETED,
        exit_code=0,
        stdout_buffer=deque(),
        stderr_buffer=deque(),
        elapsed_ms=10,
        completion_tail_lines=5,
    )
    assert rec["kill_note"] is None


def test_expanded_background_event_reports_capped_kill():
    """A woken agent expanding the archive row sees the cause, not just -15."""
    import json as _json

    from decafclaw.context_messages import _expand_background_event

    rec = {
        "role": "background_event",
        "job_id": "abc",
        "status": JobStatus.ERROR.value,
        "command": "uv run pytest tests/",
        "exit_code": -15,
        "stdout_tail": "",
        "stderr_tail": "",
        "elapsed_ms": 200_000,
    }
    expanded = _expand_background_event(rec)
    tool_content = _json.loads(_json.dumps(expanded[1]["content"]))
    assert "Likely cause" in tool_content
    assert "SIGTERM" in tool_content


def test_expanded_legacy_record_without_kill_note_still_explains():
    """Rows written before #1825 have no kill_note; derive it from exit_code."""
    from decafclaw.context_messages import _expand_background_event

    rec = {
        "role": "background_event",
        "job_id": "legacy",
        "status": JobStatus.ERROR.value,
        "command": "make test",
        "exit_code": -9,
        "stdout_tail": "",
        "stderr_tail": "",
        "elapsed_ms": 1000,
    }
    expanded = _expand_background_event(rec)
    assert "memory cap" in expanded[1]["content"]


# ---------------------------------------------------------------------------
# #2114: shell_background_status must not lose completed/reaped jobs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_finished_job_survives_plain_cleanup(ctx, monkeypatch):
    """A short job that finishes is still readable after cleanup_expired (#2114).

    Before the fix, cleanup_expired removed any finished job once
    (now - started_at) passed its max_lifetime. A job started with a tiny
    lifetime — or one that had simply been alive a while — vanished even
    though it had just completed, so the next status call said "not found".
    """
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
        tool_shell_background_status,
    )

    result = await tool_shell_background_start(ctx, command="echo kept-alive", max_lifetime_sec=0.01)
    mgr = _get_job_manager(ctx)
    job = mgr.get(result.data["job_id"])
    assert job is not None
    await job.reader_task
    assert job.status == JobStatus.COMPLETED

    expired = await mgr.cleanup_expired()
    assert expired == []

    status = await tool_shell_background_status(ctx, result.data["job_id"])
    assert "not found" not in status.text
    assert status.data["status"] == JobStatus.COMPLETED
    assert "kept-alive" in status.data["stdout"]

    await mgr.cleanup_all()


@pytest.mark.asyncio
async def test_cleanup_expired_reaps_finished_jobs_after_grace(tmp_path, monkeypatch):
    """Finished jobs are retained for a grace window, then collected (#2114).

    The retention clock starts when the job finishes, not when it started, so
    a long-running job that just completed is not reaped the moment it exits.
    """
    manager = BackgroundJobManager()
    job = await manager.start("echo done", cwd=str(tmp_path), max_lifetime=0.1)
    assert job.reader_task is not None
    await job.reader_task

    assert job.finished_at is not None

    # Inside the retention window (and well past the old started_at+max_lifetime
    # rule): the job must survive the sweep.
    job.started_at -= 10_000
    job.finished_at = time.monotonic() - 1.0
    assert await manager.cleanup_expired() == []
    assert manager.get(job.job_id) is not None

    # Past the retention window: collected.
    job.finished_at = time.monotonic() - (tools._FINISHED_JOB_RETENTION_SEC + 1)
    assert await manager.cleanup_expired() == []
    assert manager.get(job.job_id) is None


@pytest.mark.asyncio
async def test_cleanup_expired_caps_finished_jobs(tmp_path):
    """The ring buffer keeps at most _MAX_FINISHED_JOBS finished jobs (#2114)."""
    manager = BackgroundJobManager()
    jobs = []
    for i in range(tools._MAX_FINISHED_JOBS + 3):
        job = await manager.start(f"echo {i}", cwd=str(tmp_path))
        assert job.reader_task is not None
        await job.reader_task
        jobs.append(job)

    await manager.cleanup_expired()

    remaining = [j.job_id for j in manager.list_jobs()]
    assert len(remaining) == tools._MAX_FINISHED_JOBS
    # Oldest finished jobs go first; the most recent ones stay readable.
    assert jobs[0].job_id not in remaining
    assert jobs[-1].job_id in remaining


@pytest.mark.asyncio
async def test_status_falls_back_to_archive_record(ctx, monkeypatch):
    """A reaped job's status is served from its background_event record (#2114).

    When the in-memory job is gone (manager re-instantiated, or the job
    reaped), the completed job's archive record still carries the command,
    exit code, and captured output. Before the fix, status returned
    "job not found" and the result was lost.
    """
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    from decafclaw.archive import append_message
    from decafclaw.skills.background.tools import _get_job_manager, tool_shell_background_status

    job_id = "abc123def456"
    append_message(
        ctx.config,
        ctx.conv_id,
        {
            "role": "background_event",
            "timestamp": "2026-11-30T00:00:00Z",
            "job_id": job_id,
            "command": "find . -name '*.py'",
            "status": JobStatus.COMPLETED.value,
            "exit_code": 0,
            "stdout_tail": "./src/decafclaw/voids.py",
            "stderr_tail": "",
            "elapsed_ms": 12_300,
        },
    )
    # Nothing in memory for this conversation: the manager is fresh.
    mgr = _get_job_manager(ctx)
    assert mgr.get(job_id) is None

    status = await tool_shell_background_status(ctx, job_id)

    assert "not found" not in status.text
    assert status.data["status"] == JobStatus.COMPLETED
    assert status.data["exit_code"] == 0
    assert status.data["command"] == "find . -name '*.py'"
    assert "./src/decafclaw/voids.py" in status.data["stdout"]
    assert status.data["elapsed_ms"] == 12_300
    assert "archive" in status.text.lower()


@pytest.mark.asyncio
async def test_status_archive_fallback_ignores_other_jobs(ctx, monkeypatch):
    """The fallback matches the exact job_id; an unknown id still errors (#2114)."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)

    from decafclaw.archive import append_message
    from decafclaw.skills.background.tools import tool_shell_background_status

    append_message(
        ctx.config,
        ctx.conv_id,
        {
            "role": "background_event",
            "job_id": "known0000000",
            "command": "true",
            "status": JobStatus.COMPLETED.value,
            "exit_code": 0,
            "stdout_tail": "",
            "stderr_tail": "",
            "elapsed_ms": 1,
        },
    )

    status = await tool_shell_background_status(ctx, "unknown00000")
    assert "not found" in status.text
    assert status.data["status"] == "error"


@pytest.mark.asyncio
async def test_status_archive_fallback_survives_unreadable_archive(ctx, monkeypatch):
    """A failing archive read is fail-open: the original not-found error stands (#2114)."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)

    from decafclaw.skills.background.tools import tool_shell_background_status

    def boom(*a, **k):
        raise OSError("archive unreadable")

    monkeypatch.setattr("decafclaw.archive.iter_archive_messages", boom)

    status = await tool_shell_background_status(ctx, "unknown00000")
    assert "not found" in status.text


# ---------------------------------------------------------------------------
# #2198 — surface parsed progress in shell_background_status results
# ---------------------------------------------------------------------------


def test_derive_parsed_progress_step_fields():
    """The read-time derivation maps parser state onto the progress dict
    shape from the issue: preset/phase/current/total/percent/last_line."""
    from collections import deque

    job = SimpleNamespace(
        progress_parser=ProgressParserPreset.STEP,
        stdout_buffer=deque(["[1/4] Step one", "[2/4] Step two", "[3/4] Final step"]),
        stderr_buffer=deque(),
    )
    progress = tools._derive_parsed_progress(job)
    assert progress is not None
    assert progress["preset"] == ProgressParserPreset.STEP
    assert progress["phase"] == "Final step"
    assert progress["current"] == 3
    assert progress["total"] == 4
    assert progress["percent"] == 75
    assert progress["last_line"] == "[3/4] Final step"


def test_derive_parsed_progress_null_cases():
    """preset 'none' and marker-free output derive to None, not a
    half-filled object (#2198). The raw line-count fallback is not a
    parsed marker."""
    from collections import deque

    none_job = SimpleNamespace(
        progress_parser=ProgressParserPreset.NONE,
        stdout_buffer=deque(["[3/10] labeled steps"]),
        stderr_buffer=deque(),
    )
    assert tools._derive_parsed_progress(none_job) is None

    plain_job = SimpleNamespace(
        progress_parser=ProgressParserPreset.AUTO,
        stdout_buffer=deque(["hello", "world"]),
        stderr_buffer=deque(),
    )
    assert tools._derive_parsed_progress(plain_job) is None


def test_derive_parsed_progress_percent_and_pytest_units():
    """percent markers report the percentage itself; pytest markers report
    executed/collected with a computed percent (#2198)."""
    from collections import deque

    pct_job = SimpleNamespace(
        progress_parser=ProgressParserPreset.PERCENT,
        stdout_buffer=deque(["downloading 45%"]),
        stderr_buffer=deque(),
    )
    progress = tools._derive_parsed_progress(pct_job)
    assert progress is not None
    assert progress["current"] == 45
    assert progress["total"] == 100
    assert progress["percent"] == 45

    pytest_job = SimpleNamespace(
        progress_parser=ProgressParserPreset.PYTEST,
        stdout_buffer=deque(["collected 10 items", "tests/test_a.py::test_1 PASSED [ 50%]"]),
        stderr_buffer=deque(),
    )
    progress = tools._derive_parsed_progress(pytest_job)
    assert progress is not None
    assert progress["current"] == 5
    assert progress["total"] == 10
    assert progress["percent"] == 50
    assert progress["phase"] == "tests/test_a.py::test_1"


def test_format_status_text_renders_progress_above_stdout():
    """The summary line renders above the stdout tail so an agent's read is
    scannable without parsing raw output (#2198)."""
    text = tools.format_status_text(
        job_id="abc",
        status=JobStatus.RUNNING,
        command="monitor.sh",
        pid=1,
        elapsed_ms=1000,
        remaining_ms=None,
        exit_code=None,
        stdout="[3/10] raw tail",
        stderr="",
        progress={
            "preset": "step",
            "phase": "review-changes",
            "current": 3,
            "total": 10,
            "percent": 30,
            "last_line": "[3/10] review-changes",
        },
    )
    assert "progress: phase=review-changes 3/10 (30%)" in text
    assert text.index("progress:") < text.index("**stdout:**")


async def _start_job_and_await_exit(ctx, monkeypatch, command, **kwargs):
    """Start a job through the tool and await its reader task, so the status
    assertions below never race the subprocess output. Returns the job."""
    from decafclaw.skills.background.tools import _get_job_manager, tool_shell_background_start

    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)
    result = await tool_shell_background_start(ctx, command=command, **kwargs)
    assert result.data.get("job_id"), result.text
    mgr = _get_job_manager(ctx)
    job = mgr.get(result.data["job_id"])
    assert job is not None
    assert job.reader_task is not None
    await job.reader_task
    return job


@pytest.mark.asyncio
async def test_status_progress_step_preset(ctx, monkeypatch):
    """step-shaped output yields structured progress in status.data and a
    summary line in the text — with no pin_sticky involved (#2198)."""
    from decafclaw.skills.background.tools import _get_job_manager, tool_shell_background_status

    job = await _start_job_and_await_exit(
        ctx,
        monkeypatch,
        "echo '[1/4] Step one'; echo '[2/4] Step two'; echo '[3/4] Final step'",
        progress_parser="step",
    )
    status = await tool_shell_background_status(ctx, job.job_id)
    progress = status.data["progress"]
    assert progress is not None
    assert progress["preset"] == "step"
    assert progress["phase"] == "Final step"
    assert progress["current"] == 3
    assert progress["total"] == 4
    assert progress["percent"] == 75
    assert progress["last_line"] == "[3/4] Final step"
    assert "progress: phase=Final step 3/4 (75%)" in status.text

    await _get_job_manager(ctx).cleanup_all()


@pytest.mark.asyncio
async def test_status_progress_percent_preset(ctx, monkeypatch):
    """percent-shaped output reports the percentage in data and text."""
    from decafclaw.skills.background.tools import _get_job_manager, tool_shell_background_status

    job = await _start_job_and_await_exit(
        ctx,
        monkeypatch,
        "echo 'downloading 60%'; echo 'downloading 75%'",
        progress_parser="percent",
    )
    status = await tool_shell_background_status(ctx, job.job_id)
    progress = status.data["progress"]
    assert progress is not None
    assert progress["preset"] == "percent"
    assert progress["current"] == 75
    assert progress["total"] == 100
    assert progress["percent"] == 75
    assert "progress: phase=downloading 75/100 (75%)" in status.text

    await _get_job_manager(ctx).cleanup_all()


@pytest.mark.asyncio
async def test_status_progress_pytest_preset(ctx, monkeypatch):
    """pytest-shaped output tracks executed/collected and the current test."""
    from decafclaw.skills.background.tools import _get_job_manager, tool_shell_background_status

    job = await _start_job_and_await_exit(
        ctx,
        monkeypatch,
        "echo 'collected 8 items'; "
        "echo 'tests/test_a.py::test_1 PASSED [ 50%]'; "
        "echo 'tests/test_a.py::test_2 PASSED [100%]'",
        progress_parser="pytest",
    )
    status = await tool_shell_background_status(ctx, job.job_id)
    progress = status.data["progress"]
    assert progress is not None
    assert progress["preset"] == "pytest"
    assert progress["phase"] == "tests/test_a.py::test_2"
    assert progress["current"] == 8
    assert progress["total"] == 8
    assert progress["percent"] == 100
    assert "progress: phase=tests/test_a.py::test_2 8/8 (100%)" in status.text

    await _get_job_manager(ctx).cleanup_all()


@pytest.mark.asyncio
async def test_status_progress_auto_preset_detects_markers(ctx, monkeypatch):
    """The default 'auto' preset surfaces detected step markers too."""
    from decafclaw.skills.background.tools import _get_job_manager, tool_shell_background_status

    job = await _start_job_and_await_exit(
        ctx,
        monkeypatch,
        "echo '[1/2] Preparing'; echo '[2/2] Done'",
    )
    status = await tool_shell_background_status(ctx, job.job_id)
    progress = status.data["progress"]
    assert progress is not None
    assert progress["preset"] == "auto"
    assert progress["current"] == 2
    assert progress["total"] == 2
    assert progress["percent"] == 100
    assert "progress:" in status.text

    await _get_job_manager(ctx).cleanup_all()


@pytest.mark.asyncio
async def test_status_progress_null_without_markers(ctx, monkeypatch):
    """A job that emits no recognized markers returns progress: null, and no
    summary line (#2198)."""
    from decafclaw.skills.background.tools import _get_job_manager, tool_shell_background_status

    job = await _start_job_and_await_exit(ctx, monkeypatch, "echo hello; echo world")
    status = await tool_shell_background_status(ctx, job.job_id)
    assert status.data["progress"] is None
    assert "progress:" not in status.text

    await _get_job_manager(ctx).cleanup_all()


@pytest.mark.asyncio
async def test_status_progress_none_preset_is_null(ctx, monkeypatch):
    """preset 'none' never parses markers, even step-shaped output (#2198)."""
    from decafclaw.skills.background.tools import _get_job_manager, tool_shell_background_status

    job = await _start_job_and_await_exit(
        ctx,
        monkeypatch,
        "echo '[1/3] Step one'; echo '[2/3] Step two'; echo '[3/3] Step three'",
        progress_parser="none",
    )
    status = await tool_shell_background_status(ctx, job.job_id)
    assert status.data["progress"] is None
    assert "progress:" not in status.text

    await _get_job_manager(ctx).cleanup_all()


# ---------------------------------------------------------------------------
# #2199: follow_files — follow worker log files from shell_background_start
# ---------------------------------------------------------------------------


def test_split_follow_pattern_variants():
    """The pattern splitter separates the literal directory from the glob (#2199)."""
    assert tools._split_follow_pattern("tmp/run/session-*.log") == ("tmp/run", "session-*.log")
    # A literal path is its own glob; the directory is the workspace root.
    assert tools._split_follow_pattern("worker.log") == (".", "worker.log")
    assert tools._split_follow_pattern("*.log") == (".", "*.log")
    # Glob characters in a directory component stay part of the glob.
    assert tools._split_follow_pattern("tmp/*/worker.log") == ("tmp", "*/worker.log")
    with pytest.raises(ValueError, match="empty"):
        tools._split_follow_pattern("   ")


def test_resolve_follow_base_enforces_containment(tmp_path):
    """Follow directories follow the cwd containment rule; escapes fail loudly (#2199)."""
    workspace = (tmp_path / "ws").resolve()
    workspace.mkdir()
    # A missing directory is fine — worker logs are created after launch.
    assert tools._resolve_follow_base(workspace, "tmp/run") == workspace / "tmp" / "run"
    with pytest.raises(ValueError, match="outside the workspace"):
        tools._resolve_follow_base(workspace, "../secrets")
    with pytest.raises(ValueError, match="outside the workspace"):
        tools._resolve_follow_base(workspace, "/etc")


def test_start_schema_advertises_follow_files():
    """The model can only follow files if the schema exposes follow_files (#2199)."""
    defs = {d["function"]["name"]: d for d in tools.TOOL_DEFINITIONS}
    params = defs["shell_background_start"]["function"]["parameters"]["properties"]
    assert params["follow_files"]["type"] == "array"
    assert params["follow_files"]["items"]["type"] == "string"


@pytest.mark.asyncio
async def test_follow_files_reject_escape_at_start(ctx, monkeypatch):
    """Paths outside the workspace are rejected at start, before a process (#2199)."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    from decafclaw.skills.background.tools import _get_job_manager, tool_shell_background_start

    mgr = _get_job_manager(ctx)
    before = len(mgr.list_jobs())

    for entry in ("../escape.log", "/etc/passwd", "../logs/*.log", "../../etc/passwd"):
        result = await tool_shell_background_start(ctx, command="true", follow_files=[entry])
        assert result.data["status"] == "error", entry
        assert "outside the workspace" in result.text, entry
        assert "job_id" not in result.data, entry

    # Empty entries are a caller mistake, not a silent no-op.
    result = await tool_shell_background_start(ctx, command="true", follow_files=["   "])
    assert result.data["status"] == "error"
    assert "non-empty" in result.text

    assert len(mgr.list_jobs()) == before


@pytest.mark.asyncio
async def test_follow_files_reject_symlink_escape(ctx, monkeypatch):
    """A symlinked directory pointing outside the workspace is not followed (#2199)."""
    workspace = ctx.config.workspace_path
    workspace.mkdir(parents=True, exist_ok=True)
    outside = workspace.parent / "outside-dir"
    outside.mkdir(parents=True, exist_ok=True)
    (outside / "worker.log").write_text("secret line\n")
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
        tool_shell_background_status,
    )

    # Escape already in place at start: rejected before any process starts.
    (workspace / "link").symlink_to(outside)
    result = await tool_shell_background_start(ctx, command="true", follow_files=["link/worker.log"])
    assert result.data["status"] == "error"
    assert "outside the workspace" in result.text

    # Symlink appearing after start: the re-resolution at status time fails
    # closed (logged, skipped) instead of following the escape.
    (workspace / "link").unlink()
    result = await tool_shell_background_start(ctx, command="sleep 30", follow_files=["link/worker.log"])
    job_id = result.data["job_id"]
    (workspace / "link").symlink_to(outside)
    status = await tool_shell_background_status(ctx, job_id, cursor="auto")
    assert status.data["follow"] == []
    assert "secret line" not in status.text

    await _get_job_manager(ctx).cleanup_all()


@pytest.mark.asyncio
async def test_follow_files_glob_matches_file_created_after_start(ctx, monkeypatch):
    """A glob that matched nothing at start still follows a late-created file (#2199)."""
    workspace = ctx.config.workspace_path
    workspace.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
        tool_shell_background_status,
    )

    result = await tool_shell_background_start(ctx, command="sleep 30", follow_files=["logs/worker-*.log"])
    job_id = result.data["job_id"]
    assert result.data["follow_files"] == ["logs/worker-*.log"]

    # The worker creates its log after the parent launched.
    logs = workspace / "logs"
    logs.mkdir()
    (logs / "worker-1.log").write_text("step one\nstep two\n")

    status = await tool_shell_background_status(ctx, job_id, cursor="auto")
    assert "step one" in status.text
    assert "step two" in status.text
    assert status.data["follow"][0]["path"] == "logs/worker-1.log"
    assert status.data["follow"][0]["marker"] == "new"
    assert status.data["follow"][0]["cursor"] == 2

    await _get_job_manager(ctx).cleanup_all()


@pytest.mark.asyncio
async def test_follow_files_cursor_deltas_are_non_overlapping(ctx, monkeypatch):
    """Repeat cursor polls return only each file's new lines (#2199)."""
    workspace = ctx.config.workspace_path
    workspace.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)
    log_file = workspace / "session.log"
    log_file.write_text("line-1\nline-2\nline-3\n")

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
        tool_shell_background_status,
    )

    result = await tool_shell_background_start(ctx, command="sleep 30", follow_files=["session.log"])
    job_id = result.data["job_id"]

    status = await tool_shell_background_status(ctx, job_id, cursor="auto")
    assert "line-1" in status.text
    assert "line-3" in status.text
    assert status.data["follow"][0]["cursor"] == 3

    # A repeat poll with no new content returns nothing new.
    status = await tool_shell_background_status(ctx, job_id, cursor="auto")
    assert status.data["follow"][0]["content"] == ""
    assert "line-1" not in status.text

    # Growth between polls arrives as a delta only.
    with log_file.open("a") as fh:
        fh.write("line-4\n")
    status = await tool_shell_background_status(ctx, job_id, cursor="auto")
    assert "line-4" in status.text
    assert "line-1" not in status.text
    assert status.data["follow"][0]["cursor"] == 4

    await _get_job_manager(ctx).cleanup_all()


@pytest.mark.asyncio
async def test_follow_files_silent_job_still_yields_trail(ctx, monkeypatch):
    """A job with no stdout of its own still yields a readable trail (#2199)."""
    workspace = ctx.config.workspace_path
    workspace.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
        tool_shell_background_status,
    )

    # The orchestrator prints nothing of its own; the file carries the trail.
    result = await tool_shell_background_start(ctx, command="sleep 30", follow_files=["quiet.log"])
    job_id = result.data["job_id"]

    (workspace / "quiet.log").write_text("progress a\nprogress b\n")
    status = await tool_shell_background_status(ctx, job_id, cursor="auto")
    assert status.data["stdout"] == ""
    assert "progress a" in status.text
    assert "progress b" in status.text

    await _get_job_manager(ctx).cleanup_all()


@pytest.mark.asyncio
async def test_follow_files_gap_when_growth_exceeds_cap(ctx, monkeypatch):
    """A file that grows past the per-read cap reports a gap (#2199)."""
    workspace = ctx.config.workspace_path
    workspace.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)
    log_file = workspace / "busy.log"
    log_file.write_text("\n".join(f"line-{i}" for i in range(600)) + "\n")

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
        tool_shell_background_status,
    )

    result = await tool_shell_background_start(ctx, command="sleep 30", follow_files=["busy.log"])
    status = await tool_shell_background_status(ctx, result.data["job_id"], cursor="auto")

    entry = status.data["follow"][0]
    assert entry["gap_lines"] == 600 - tools._FOLLOW_MAX_LINES
    assert entry["lines_shown"] == tools._FOLLOW_MAX_LINES
    assert entry["cursor"] == 600
    assert "line-599" in status.text
    assert "gap" in status.text

    await _get_job_manager(ctx).cleanup_all()


@pytest.mark.asyncio
async def test_follow_files_truncation_resets_cursor(ctx, monkeypatch):
    """A file that shrinks is reported (rotated) and restarts from 0 (#2199)."""
    workspace = ctx.config.workspace_path
    workspace.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)
    log_file = workspace / "rotate.log"
    log_file.write_text("a\nb\nc\nd\ne\n")

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
        tool_shell_background_status,
    )

    result = await tool_shell_background_start(ctx, command="sleep 30", follow_files=["rotate.log"])
    job_id = result.data["job_id"]

    status = await tool_shell_background_status(ctx, job_id, cursor="auto")
    assert status.data["follow"][0]["cursor"] == 5

    # Truncation/rotation: the file shrinks under the cursor.
    log_file.write_text("x\ny\n")
    status = await tool_shell_background_status(ctx, job_id, cursor="auto")
    entry = status.data["follow"][0]
    assert entry["marker"] == "rotated"
    assert entry["cursor"] == 0
    assert entry["content"] == ""
    assert "rotated" in status.text

    # The next read restarts from 0: the whole new file arrives…
    with log_file.open("a") as fh:
        fh.write("z\n")
    status = await tool_shell_background_status(ctx, job_id, cursor="auto")
    assert status.data["follow"][0]["content"] == "x\ny\nz"

    # …and later reads stay non-overlapping.
    with log_file.open("a") as fh:
        fh.write("w\n")
    status = await tool_shell_background_status(ctx, job_id, cursor="auto")
    assert status.data["follow"][0]["content"] == "w"

    await _get_job_manager(ctx).cleanup_all()


@pytest.mark.asyncio
async def test_follow_files_cap_enforced(ctx, monkeypatch):
    """At most _MAX_FOLLOW_FILES files are followed, in sorted order (#2199)."""
    workspace = ctx.config.workspace_path
    workspace.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)
    many = workspace / "many"
    many.mkdir()
    for i in range(8):
        (many / f"w{i}.log").write_text(f"content-{i}\n")

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
        tool_shell_background_status,
    )

    result = await tool_shell_background_start(ctx, command="sleep 30", follow_files=["many/*.log"])
    status = await tool_shell_background_status(ctx, result.data["job_id"], cursor="auto")

    follows = status.data["follow"]
    assert len(follows) == tools._MAX_FOLLOW_FILES
    assert sorted(f["path"] for f in follows) == [f"many/w{i}.log" for i in range(5)]
    assert "content-0" in status.text
    assert "content-7" not in status.text

    await _get_job_manager(ctx).cleanup_all()


@pytest.mark.asyncio
async def test_follow_files_default_read_peeks_tail_without_consuming(ctx, monkeypatch):
    """A default read peeks the file tail and leaves the cursor untouched (#2199)."""
    workspace = ctx.config.workspace_path
    workspace.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)
    log_file = workspace / "peek.log"
    log_file.write_text("\n".join(f"row-{i}" for i in range(25)) + "\n")

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
        tool_shell_background_status,
    )

    result = await tool_shell_background_start(ctx, command="sleep 30", follow_files=["peek.log"])
    job_id = result.data["job_id"]

    status = await tool_shell_background_status(ctx, job_id)
    entry = status.data["follow"][0]
    assert entry["cursor"] == 0  # the peek consumed nothing
    assert entry["content"].count("\n") == tools._DEFAULT_RUNNING_TAIL_LINES - 1
    assert "row-24" in status.text
    assert "row-0\n" not in status.text

    # The later cursor read still delivers everything, marked new.
    status = await tool_shell_background_status(ctx, job_id, cursor="auto")
    entry = status.data["follow"][0]
    assert entry["marker"] == "new"
    assert entry["content"].count("\n") == 24
    assert entry["cursor"] == 25

    await _get_job_manager(ctx).cleanup_all()


@pytest.mark.asyncio
async def test_from_start_rereads_followed_file(ctx, monkeypatch):
    """from_start re-reads a followed file and leaves its cursor untouched (#2199)."""
    workspace = ctx.config.workspace_path
    workspace.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _yes_approval)
    log_file = workspace / "again.log"
    log_file.write_text("line-1\nline-2\nline-3\n")

    from decafclaw.skills.background.tools import (
        _get_job_manager,
        tool_shell_background_start,
        tool_shell_background_status,
    )

    result = await tool_shell_background_start(ctx, command="sleep 30", follow_files=["again.log"])
    job_id = result.data["job_id"]

    status = await tool_shell_background_status(ctx, job_id, cursor="auto")
    assert status.data["follow"][0]["cursor"] == 3

    status = await tool_shell_background_status(ctx, job_id, from_start=True)
    assert status.data["follow"][0]["content"] == "line-1\nline-2\nline-3"
    assert status.data["follow"][0]["cursor"] == 3

    await _get_job_manager(ctx).cleanup_all()


# ---------------------------------------------------------------------------
# #2212 — pre-dispatch journaling: a killed job reads "unknown", not "not found"
# ---------------------------------------------------------------------------


def _read_bg_records(config, conv_id):
    from decafclaw.archive import read_archive

    return [m for m in read_archive(config, conv_id) if m.get("role") == "background_event"]


async def _kill_quietly(job):
    """Tear down a job's reader without finalizing — the test-side
    equivalent of the daemon dying mid-job (#2212). The process itself is
    killed by the caller via tools._kill_process."""
    if job.reader_task is not None and not job.reader_task.done():
        job.reader_task.cancel()
        try:
            await job.reader_task
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
async def test_start_journals_intent_before_spawn(ctx, monkeypatch):
    """start() writes the intent record to the archive BEFORE spawning, so a
    crash between journal and exit still leaves the dispatch on record."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    real_exec = asyncio.create_subprocess_exec
    archive_at_spawn: list[list] = []

    async def spy_exec(*args, **kwargs):
        archive_at_spawn.append(_read_bg_records(ctx.config, ctx.conv_id))
        return await real_exec(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy_exec)

    manager = BackgroundJobManager()
    job = await manager.start("true", cwd=str(ctx.config.workspace_path), config=ctx.config, conv_id=ctx.conv_id)
    try:
        assert archive_at_spawn, "create_subprocess_exec was never called"
        intents = [m for m in archive_at_spawn[0] if m.get("intent")]
        assert len(intents) == 1
        assert intents[0]["job_id"] == job.job_id
        assert intents[0]["command"] == "true"
        assert intents[0]["kind"] == "shell"
        assert intents[0]["status"] == JobStatus.UNKNOWN
        # append_message stamps the dispatch timestamp.
        assert intents[0].get("timestamp")
    finally:
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_status_reports_unknown_after_simulated_restart(ctx):
    """After the in-memory registry is lost (daemon restart/crash), a job
    whose only archive record is the unresolved intent reports unknown —
    not 'not found', which reads as 'never ran' (#2212)."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)

    manager = BackgroundJobManager()
    job = await manager.start("sleep 30", cwd=str(ctx.config.workspace_path), config=ctx.config, conv_id=ctx.conv_id)
    job_id = job.job_id

    # Simulate the daemon dying: no reader finalization, no terminal record.
    await _kill_quietly(job)
    await tools._kill_process(job.process)
    manager.jobs.clear()

    from decafclaw.skills.background.tools import tool_shell_background_status

    status = await tool_shell_background_status(ctx, job_id)

    assert "not found" not in status.text
    assert status.data["status"] == JobStatus.UNKNOWN
    assert status.data["source"] == "archive"
    assert "daemon restarted or crashed" in status.text
    # The status must not imply the job ran and produced nothing.
    assert "none captured before termination" not in status.text


@pytest.mark.asyncio
async def test_terminal_record_wins_over_intent_after_normal_completion(ctx):
    """A job that completes through _finalize_job leaves the terminal record
    last; after manager eviction, status reports the terminal state, not
    unknown (#2212)."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)

    manager = BackgroundJobManager()
    job = await manager.start("true", cwd=str(ctx.config.workspace_path), config=ctx.config, conv_id=ctx.conv_id)
    job_id = job.job_id
    await job.reader_task
    manager.jobs.clear()

    from decafclaw.skills.background.tools import tool_shell_background_status

    status = await tool_shell_background_status(ctx, job_id)

    assert status.data["status"] == JobStatus.COMPLETED
    assert "unknown" not in status.text.lower()


@pytest.mark.asyncio
async def test_spawn_failure_records_terminal_error_not_unknown(ctx, monkeypatch):
    """When create_subprocess_exec fails before launch, the journal settles
    with a terminal error record — status must not claim unknown for a
    process that definitively never started (#2212)."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)

    async def boom(*args, **kwargs):
        raise OSError("simulated spawn failure")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", boom)

    manager = BackgroundJobManager()
    with pytest.raises(OSError):
        await manager.start("true", cwd=str(ctx.config.workspace_path), config=ctx.config, conv_id=ctx.conv_id)

    records = _read_bg_records(ctx.config, ctx.conv_id)
    # Intent first, then the terminal settle: the archive must not end on the
    # dangling intent.
    assert len(records) == 2
    assert records[0].get("intent") is True
    assert records[1]["status"] == JobStatus.ERROR
    assert records[1]["spawn_error"] == "simulated spawn failure"
    assert not records[1].get("intent")

    from decafclaw.skills.background.tools import tool_shell_background_status

    status = await tool_shell_background_status(ctx, records[1]["job_id"])
    assert status.data["status"] == JobStatus.ERROR
    assert "spawn failed before launch" in status.text


@pytest.mark.asyncio
async def test_journal_false_writes_no_intent(ctx):
    """journal=False (the #1136 foreground-claim path) leaves no intent
    behind — aborted foreground commands must not read as unknown jobs."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)

    manager = BackgroundJobManager()
    job = await manager.start(
        "true",
        cwd=str(ctx.config.workspace_path),
        config=ctx.config,
        conv_id=ctx.conv_id,
        journal=False,
    )
    try:
        assert _read_bg_records(ctx.config, ctx.conv_id) == []
        await job.reader_task
        # The terminal record still fires on normal completion.
        records = _read_bg_records(ctx.config, ctx.conv_id)
        assert len(records) == 1
        assert records[0]["status"] == JobStatus.COMPLETED
    finally:
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_shell_background_list_surfaces_unresolved_intents(ctx):
    """After manager eviction, shell_background_list shows the unresolved
    intent as unknown instead of reporting no jobs (#2212)."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)

    manager = BackgroundJobManager()
    job = await manager.start("sleep 30", cwd=str(ctx.config.workspace_path), config=ctx.config, conv_id=ctx.conv_id)
    job_id = job.job_id
    await _kill_quietly(job)
    await tools._kill_process(job.process)
    manager.jobs.clear()

    from decafclaw.skills.background.tools import tool_shell_background_list

    listing = await tool_shell_background_list(ctx)

    assert job_id in [entry["job_id"] for entry in listing.data["jobs"]]
    entry = next(e for e in listing.data["jobs"] if e["job_id"] == job_id)
    assert entry["status"] == JobStatus.UNKNOWN
    assert entry["command"] == "sleep 30"
    assert "unknown" in listing.text


@pytest.mark.asyncio
async def test_list_excludes_live_jobs_from_intent_scan(ctx):
    """A job the manager still tracks is not double-listed as unknown: its
    intent is superseded by live state (#2212)."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)

    manager = tools._get_job_manager(ctx)
    job = await manager.start("sleep 30", cwd=str(ctx.config.workspace_path), config=ctx.config, conv_id=ctx.conv_id)
    try:
        from decafclaw.skills.background.tools import tool_shell_background_list

        listing = await tool_shell_background_list(ctx)
        entries = [e for e in listing.data["jobs"] if e["job_id"] == job.job_id]
        assert len(entries) == 1
        assert entries[0]["status"] == JobStatus.RUNNING
    finally:
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_intent_scan_survives_unreadable_archive(ctx, monkeypatch):
    """A failing archive scan is fail-open: the list still serves live jobs
    and never crashes the tool (#2212)."""
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)

    def boom(*a, **k):
        raise OSError("archive unreadable")

    monkeypatch.setattr("decafclaw.archive.iter_archive_messages", boom)

    from decafclaw.skills.background.tools import tool_shell_background_list

    listing = await tool_shell_background_list(ctx)
    assert listing.data["jobs"] == []
    assert "No background jobs" in listing.text


@pytest.mark.asyncio
async def test_provider_history_expands_latest_record_per_job(ctx, config):
    """assemble_provider_history expands only the latest background_event
    record per job_id: a normally completed job contributes its terminal
    card, not intent + terminal (#2212)."""
    from decafclaw.context_pipeline import assemble_provider_history

    intent = {
        "role": "background_event",
        "job_id": "job-2212",
        "command": "make test",
        "kind": "shell",
        "status": JobStatus.UNKNOWN.value,
        "intent": True,
        "timestamp": "2026-12-10T00:00:00+00:00",
    }
    terminal = {
        "role": "background_event",
        "job_id": "job-2212",
        "command": "make test",
        "status": JobStatus.COMPLETED.value,
        "exit_code": 0,
        "stdout_tail": "all green",
        "stderr_tail": "",
        "elapsed_ms": 5000,
        "completion_tail_lines": 50,
        "timestamp": "2026-12-10T00:00:05+00:00",
    }
    history = [
        {"role": "user", "content": "run the tests"},
        intent,
        terminal,
    ]

    llm_history, _ = assemble_provider_history(history, config, ctx, [])

    tool_results = [m for m in llm_history if m.get("role") == "tool"]
    assert len(tool_results) == 1
    assert "completed" in tool_results[0]["content"]
    assert "unknown" not in tool_results[0]["content"]


@pytest.mark.asyncio
async def test_provider_history_expands_unresolved_intent_as_unknown(ctx, config):
    """An unresolved intent (the daemon died mid-job) expands into an
    unknown-status card explaining the situation (#2212)."""
    from decafclaw.context_pipeline import assemble_provider_history

    intent = {
        "role": "background_event",
        "job_id": "job-lost",
        "command": "sleep 30",
        "kind": "shell",
        "status": JobStatus.UNKNOWN.value,
        "intent": True,
        "timestamp": "2026-12-10T00:00:00+00:00",
    }

    llm_history, _ = assemble_provider_history([intent], config, ctx, [])

    tool_results = [m for m in llm_history if m.get("role") == "tool"]
    assert len(tool_results) == 1
    content = tool_results[0]["content"]
    assert "unknown" in content
    assert "daemon restarted or crashed" in content


@pytest.mark.asyncio
async def test_account_history_tokens_counts_latest_record_only(ctx, config):
    """Token accounting skips superseded intents, so a completed job is not
    counted twice (#2212)."""
    from decafclaw.context_pipeline import account_history_tokens

    intent = {
        "role": "background_event",
        "job_id": "job-2212",
        "command": "make test",
        "status": JobStatus.UNKNOWN.value,
        "intent": True,
    }
    terminal = {
        "role": "background_event",
        "job_id": "job-2212",
        "command": "make test",
        "status": JobStatus.COMPLETED.value,
        "exit_code": 0,
        "stdout_tail": "x" * 4000,
        "stderr_tail": "",
        "elapsed_ms": 1,
    }

    tokens_deduped, msgs_deduped = account_history_tokens([intent, terminal])
    assert msgs_deduped == 2  # one expanded pair, not two

    tokens_alone, _ = account_history_tokens([terminal])
    assert tokens_deduped == tokens_alone


# ---------------------------------------------------------------------------
# Approval redirect wording (#2289) — shell_background_start must not promise
# a human on unattended turns.
# ---------------------------------------------------------------------------


async def _redirect_approval(*_args, **_kwargs):
    return {
        "approved": False,
        "decision": "redirect",
        "redirected": True,
        "feedback": "Use read_file instead.",
    }


@pytest.mark.asyncio
async def test_unattended_background_start_redirect_warns_repeat_is_denied(ctx, monkeypatch):
    """No human can confirm on an unattended turn: the redirect must warn that
    repeating will be denied, not that a human will be asked (#2289)."""
    from decafclaw.context_types import TaskMode
    from decafclaw.skills.background.tools import tool_shell_background_start

    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _redirect_approval)
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)
    ctx.task_mode = TaskMode.UNATTENDED

    result = await tool_shell_background_start(ctx, command="true")

    assert result.text.startswith("[error: command not run")
    assert "Use read_file instead." in result.text
    assert "a human will be asked" not in result.text
    assert "unattended" in result.text
    assert "denied" in result.text


@pytest.mark.asyncio
async def test_interactive_background_start_redirect_invites_human_confirmation(ctx, monkeypatch):
    """The interactive redirect keeps the invitation to revise or repeat for
    human confirmation (#2289)."""
    from decafclaw.skills.background.tools import tool_shell_background_start

    monkeypatch.setattr("decafclaw.tools.shell_tools.check_shell_approval", _redirect_approval)
    ctx.config.workspace_path.mkdir(parents=True, exist_ok=True)

    result = await tool_shell_background_start(ctx, command="true")

    assert result.text.startswith("[error: command not run")
    assert "Use read_file instead." in result.text
    assert "ask a human for confirmation" in result.text
