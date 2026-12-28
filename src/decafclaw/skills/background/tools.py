"""Background process management — start, monitor, and stop long-running processes."""

import asyncio
import codecs
import logging
import math
import os
import re
import sys
import time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from glob import glob
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable
from uuid import uuid4

from decafclaw.media import ToolResult, ToolStatus, WidgetRequest
from decafclaw.progress_tracker import progress_payload, progress_step
from decafclaw.skills.background._registry import (  # noqa: F401 — re-exported; the registry itself lives in _registry (#2271)
    _get_job_manager,
    _managers,
    get_job_manager,
)
from decafclaw.skills.background.parsers import (
    BaseProgressParser,
    ProgressParserPreset,
    get_progress_parser,
    parse_progress_preset,
)
from decafclaw.subprocess_limits import describe_kill
from decafclaw.tools.shell_env import sanitize_runtime_env
from decafclaw.tools.shell_tools import _resolve_shell_cwd, shell_cap_prefix

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)

_OUTPUT_BUFFER_SIZE = 500
_DEFAULT_RUNNING_TAIL_LINES = 20  # a running-job poll shows the recent tail, not all 500 lines
_DEFAULT_MAX_LIFETIME = 600  # 10 minutes
_STOP_GRACE_PERIOD = 2  # seconds between SIGTERM and SIGKILL
_STICKY_THROTTLE_SEC = 0.5  # min interval between sticky-slot progress updates
_STICKY_EMIT_TIMEOUT_SEC = 2.0  # delivery timeout for background sticky updates
_STICKY_NOTE_MAX = 200  # max chars of a single output line shown in the sticky slot
_MAX_PENDING_CHARS = 65536  # 64 KB cap to bound pending stream buffer
# Finished jobs stay readable by shell_background_status for this long after
# they exit, whatever their execution lifetime (#2114). The clock starts at
# completion: a short job started with a tiny max_lifetime used to be reaped by
# the next cleanup_expired sweep before the agent could read its result.
_FINISHED_JOB_RETENTION_SEC = 3600  # 1 hour
# Hard cap on retained finished jobs, so a flood of short jobs cannot grow the
# manager without bound. The oldest finished jobs are collected first.
_MAX_FINISHED_JOBS = 100
# follow_files (#2199): cap on the number of followed files, so one poll never
# reads an unbounded set; and the per-read delivery cap for a single followed
# file, mirroring the stdout buffer so growth past it reports a gap instead of
# being silently dropped.
_MAX_FOLLOW_FILES = 5
_FOLLOW_MAX_LINES = 500


def _format_lifetime(seconds: float) -> str:
    """Render a job lifetime; ``inf`` means expiry is disabled (#1746)."""
    if not math.isfinite(seconds):
        return "none (expiry disabled)"
    return f"{seconds:.0f}s"


class JobStatus(StrEnum):
    """Lifecycle state of a background job (``BackgroundJob.status``, #1383).

    String-valued so archive records, tool-result data, and any JSON
    round-trip keep the existing wire values; the enum makes a typo'd
    status impossible to construct. Transitions: ``RUNNING`` →
    ``COMPLETED``/``ERROR`` (process exit), ``STOPPED`` (user stop), or
    ``EXPIRED`` (max lifetime, via ``cleanup_expired``).

    ``UNKNOWN`` is not an in-memory state — a live job is always one of
    the five above. It is the archive-only status of a pre-dispatch intent
    record (#2212) whose job never recorded an outcome: the daemon died
    (restart/crash/kill) while the job ran, so its fate cannot be
    confirmed. Serving it as ``unknown`` keeps a restarted daemon from
    reporting "not found" — which reads as "never ran" and can re-fire
    side-effecting work.
    """

    RUNNING = "running"  # process alive and being monitored
    COMPLETED = "completed"  # exited with code 0
    ERROR = "error"  # non-zero exit, or the reader failed before exit
    EXPIRED = "expired"  # killed after max_lifetime elapsed
    STOPPED = "stopped"  # user-stopped via shell_background_stop
    UNKNOWN = "unknown"  # archive-only: dispatched, outcome lost to a daemon restart (#2212)


@dataclass
class FollowedFileState:
    """Per-file follow state for a job's ``follow_files`` set (#2199).

    One entry per resolved file, keyed by absolute path on the job's
    ``follow_files`` dict. ``cursor`` counts the file's lines consumed by
    ``status(cursor="auto")`` reads, so repeat polls return only what is new
    for that file — the same server-owned-cursor contract stdout has.
    ``delivered`` marks that the file's first content has reached a cursor
    read, which is what the ``(new)`` marker in status text reports.
    """

    pattern: str  # the follow_files spec that matched this file
    path: str  # resolved absolute path, inside the workspace
    cursor: int = 0
    delivered: bool = False


@dataclass
class BackgroundJob:
    """A background process tracked by the job manager."""

    job_id: str
    command: str
    process: asyncio.subprocess.Process
    pid: int
    started_at: float  # time.monotonic()
    # When the max_lifetime clock started. None means "same as started_at".
    # A foreground-to-background handoff resets this to the handoff instant so
    # the time spent waiting in the foreground does not burn the job's budget.
    lifetime_started_at: float | None = None
    max_lifetime: float = _DEFAULT_MAX_LIFETIME
    stdout_buffer: deque = field(default_factory=lambda: deque(maxlen=_OUTPUT_BUFFER_SIZE))
    stderr_buffer: deque = field(default_factory=lambda: deque(maxlen=_OUTPUT_BUFFER_SIZE))
    # Absolute line counts survive buffer eviction, so an incremental read can
    # tell "no new output" from "the lines you missed scrolled out" (#1846).
    stdout_total_lines: int = 0
    stderr_total_lines: int = 0
    # Server-owned cursor for shell_background_status(cursor="auto"). The caller
    # never carries position state; it lives with the per-conversation job.
    cursor_stdout: int = 0
    cursor_stderr: int = 0
    # follow_files (#2199): worker log files this job follows. The patterns are
    # validated at start time (workspace containment, same rule as cwd); the
    # resolved files are tracked here with per-file cursors so status
    # cursor reads report each file's new lines without overlap. Files are
    # only read — never written, deleted, or held open between reads.
    follow_patterns: list[str] = field(default_factory=list)
    follow_files: dict[str, FollowedFileState] = field(default_factory=dict)
    # Set exactly once when the job leaves RUNNING, so a blocking status read
    # wakes on completion instead of polling.
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    # Set on every captured stdout/stderr line (#2197), so a milestone waiter
    # (shell_background_status(wait_until=...)) wakes per line instead of
    # polling the buffer. Producers set; waiters clear before scanning — the
    # line is already buffered and counted when the hook runs, so a waiter
    # that wakes always scans the appended line, never a missing one.
    output_event: asyncio.Event = field(default_factory=asyncio.Event)
    reader_task: asyncio.Task | None = None
    exit_code: int | None = None
    status: JobStatus = JobStatus.RUNNING
    # Correlation for the exit-notification (populated by BackgroundJobManager.start).
    config: Any = None
    conv_id: str = ""
    event_bus: Any = None
    # Started on an attended turn: the human is (or was) in this conversation,
    # so the WAKE turn is the user-facing signal and the inbox record would only
    # add bell noise (#1842). Unattended jobs keep their inbox notification.
    attended: bool = False
    # Set when a BLOCKING status read observed this job leave RUNNING, i.e. the
    # caller waited for it and has the result inline. Suppresses the completion
    # wake: telling the agent about a result it just read costs a full model
    # round-trip to discover nothing (#1961).
    #
    # Deliberately not set by a non-blocking poll. A poll can land after
    # completion at any time, and treating that as consumption would silence
    # wakes the agent never asked to wait for.
    #
    # This is the shell_background_status counterpart of #1136's `foreground`
    # claim, which suppresses the whole completion sequence on the budgeted
    # `shell` path. That path was covered; this one was not.
    result_consumed: bool = False
    # Number of blocking `shell_background_status(wait=...)` callers parked on
    # done_event right now. Paired with result_consumed to close a scheduling
    # race (#1961): _finalize_job runs in the reader task and decides the wake
    # immediately after setting done_event, so a waiter may not have resumed to
    # record `result_consumed` yet. Checking the counter too makes the decision
    # independent of which coroutine the loop schedules first.
    blocking_waiters: int = 0
    completion_tail_lines: int = 50
    pin_sticky: bool = False  # stream live output to the sticky slot (#1104)
    progress_parser: ProgressParserPreset = ProgressParserPreset.AUTO  # parser preset (#1137, #1384)
    parser: BaseProgressParser | None = None
    last_output_line: str = ""  # latest stdout/stderr line observed (#1104)
    # time.monotonic() when the process left RUNNING; None while running. The
    # finished-job retention window is measured from here, not from started_at
    # (#2114), so a completed job is never reaped just for having run a while.
    finished_at: float | None = None
    finalized: bool = False
    manager: Any = None
    sticky_publish_task: asyncio.Task | None = None
    # Foreground-claim flag (#1136): set by the budgeted `shell` path BEFORE it
    # starts waiting on the process. While True, the reader's finally skips
    # _finalize_job — a command that settles as a foreground result must not also
    # fire the background completion sequence (archive record / notification /
    # wake). The handoff path clears it synchronously on budget expiry, so a job
    # that becomes background always settles exactly once through _finalize_job.
    foreground: bool = False
    # Origin of the job (#2171): "shell" for shell_background_start, "ssh" for
    # ssh_background_start. ssh_background_list filters on it so the two tools
    # do not report each other's jobs.
    kind: str = "shell"

    @property
    def lifetime_anchor(self) -> float:
        """Monotonic start of the max_lifetime clock (handoff resets it)."""
        return self.started_at if self.lifetime_started_at is None else self.lifetime_started_at


async def _read_stream(
    stream: asyncio.StreamReader | None,
    buffer: deque,
    on_line: Callable[[str], Awaitable[None]] | None = None,
) -> None:
    """Read lines/chunks from an async stream into a deque until EOF.

    Frames on \r\n, \r, and \n so in-place progress bars updating via
    carriage returns are delivered promptly to the on_line hook.
    Uses an incremental UTF-8 decoder and bounds pending buffer size.
    """
    if stream is None:
        return
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    pending = ""
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            pending += decoder.decode(b"", final=True)
            break
        pending += decoder.decode(chunk)
        if len(pending) >= _MAX_PENDING_CHARS and "\r" not in pending and "\n" not in pending:
            buffer.append(pending)
            if on_line is not None:
                try:
                    await on_line(pending)
                except Exception:
                    log.warning("on_line hook raised while reading stream; continuing", exc_info=True)
            pending = ""
            continue
        lines = re.split(r"\r\n|\r|\n", pending)
        pending = lines.pop()
        for line in lines:
            buffer.append(line)
            if on_line is not None:
                try:
                    await on_line(line)
                except Exception:
                    log.warning("on_line hook raised while reading stream; continuing", exc_info=True)
    if pending:
        buffer.append(pending)
        if on_line is not None:
            try:
                await on_line(pending)
            except Exception:
                log.warning("on_line hook raised while reading stream; continuing", exc_info=True)


async def _run_reader(job: BackgroundJob) -> None:
    """Read stdout/stderr until process exits, then capture exit code."""
    cancelled = False
    stdout_hook, stderr_hook = _stream_hooks(job)
    try:
        await asyncio.gather(
            _read_stream(job.process.stdout, job.stdout_buffer, on_line=stdout_hook),
            _read_stream(job.process.stderr, job.stderr_buffer, on_line=stderr_hook),
        )
        await job.process.wait()
        job.exit_code = job.process.returncode
        job.status = JobStatus.COMPLETED if job.exit_code == 0 else JobStatus.ERROR
    except asyncio.CancelledError:
        cancelled = True
        raise
    except Exception as e:
        log.warning(f"Background job {job.job_id} reader error: {e}")
        job.status = JobStatus.ERROR
        if job.process.returncode is not None:
            job.exit_code = job.process.returncode
    finally:
        # Close the transport even if _finalize_job raises or the reader is
        # cancelled mid-finalize — the deterministic-cleanup guarantee (#605)
        # must not depend on finalize succeeding. Foreground-claimed jobs
        # (#1136) skip finalize: the foreground path settles them (or aborts
        # them on cancellation), so no background completion sequence fires.
        try:
            if not cancelled and not job.foreground:
                await _finalize_job(job)
        finally:
            _close_transport(job)


def _close_transport(job: BackgroundJob) -> None:
    """Deterministically close the subprocess transport once the job is done.

    ``Process.wait()`` reaps the child but never closes the transport; asyncio
    otherwise leaves it for GC. Under pytest's per-test event loops that means
    ``BaseSubprocessTransport.__del__`` runs after the loop is closed, raising
    ``RuntimeError('Event loop is closed')`` as an unraisable and tripping
    ``PytestUnraisableExceptionWarning`` (#605). Closing it here — inside the
    still-live loop — sets ``_closed`` so ``__del__`` is a no-op. ``_transport``
    is asyncio-internal (no public accessor on ``Process``); ``close()`` is
    idempotent. Fail-open: cleanup must never break the reader.
    """
    transport = getattr(job.process, "_transport", None)
    if transport is None:
        return
    try:
        transport.close()
    except Exception as exc:
        log.debug("closing subprocess transport for %s failed: %s", job.job_id, exc)


async def _notify_job_exit(job: BackgroundJob) -> None:
    """Append an inbox notification for a background-job exit.

    Attended jobs skip the inbox: their WAKE turn already reports the result in
    the live conversation, so a bell entry is duplicate noise (#1842). The
    archive record and wake turn still fire for both kinds.
    """
    if job.config is None or job.attended:
        return
    from decafclaw import notifications

    title = "Background job completed"
    priority = "normal"
    if job.status == JobStatus.EXPIRED:
        title = "Background job expired"
        priority = "high"
    elif job.status == JobStatus.STOPPED:
        title = "Background job stopped"
    elif job.exit_code != 0:
        title = "Background job failed"
        priority = "high"
    cmd_preview = job.command[:80] + ("..." if len(job.command) > 80 else "")
    body = f"{cmd_preview} (exit {job.exit_code})"
    # An interrupted job must not read like a clean run: say that partial
    # output exists (and where it is) instead of reporting only an exit code
    # (#1746). The status tool and the archive record carry the tails.
    if job.status in (JobStatus.EXPIRED, JobStatus.STOPPED):
        body += (
            f" — captured {len(job.stdout_buffer)} stdout / {len(job.stderr_buffer)} stderr line(s) before termination"
        )
    # Say when a cgroup limit killed it: "-9" alone reads as a mystery crash,
    # and "it hit its memory cap" is the difference between a bug to chase and
    # a budget to raise.
    kill_note = describe_kill(job.exit_code, label="Background command")
    if kill_note:
        body += f" — {kill_note}"
    last_stderr = job.stderr_buffer[-1] if job.stderr_buffer else ""
    if last_stderr and job.exit_code != 0:
        body += f" — {last_stderr[:120]}"
    try:
        await notifications.notify(
            job.config,
            job.event_bus,
            category="background",
            title=title,
            body=body,
            priority=priority,
            conv_id=job.conv_id or None,
        )
    except Exception as e:
        log.warning(f"Failed to emit background-job notification: {e}")


async def _enqueue_wake(job: BackgroundJob) -> None:
    """Wake the agent via ConversationManager.enqueue_turn(kind=WAKE).
    Fail-open: a missing manager or a failed enqueue is logged but not raised
    — the archive record and user-facing inbox notification already landed."""
    if job.manager is None or not job.conv_id:
        log.debug("No manager or conv_id for job %s — skipping wake", job.job_id)
        return
    # Import here to avoid top-level circular dependency.
    from decafclaw.conversation_manager import TurnKind

    nudge = (
        "A background job you started has completed. Its status and output "
        "are in your history above. Review the result and take any follow-up "
        "action (respond to the user, call other tools, or reply with "
        "BACKGROUND_WAKE_OK to end the turn silently if no action is needed)."
    )
    # A blocking status read already delivered this result to the caller inline;
    # waking it to report the same thing is a full model round-trip spent
    # rediscovering what it just read (#1961).
    #
    # The `blocking_waiters` check closes a race: this runs in the reader task
    # immediately after done_event.set(), so the waiter may not have resumed and
    # set result_consumed yet. A nonzero counter means somebody is parked on the
    # event specifically to read the output, which is the same fact.
    if job.result_consumed or job.blocking_waiters > 0:
        log.debug(
            "Job %s has a blocking reader (consumed=%s, waiters=%d) — skipping wake",
            job.job_id,
            job.result_consumed,
            job.blocking_waiters,
        )
        return
    try:
        await job.manager.enqueue_turn(
            conv_id=job.conv_id,
            kind=TurnKind.WAKE,
            prompt=nudge,
            metadata={"job_id": job.job_id},
        )
    except Exception as e:
        log.warning(f"Failed to enqueue wake turn for {job.job_id}: {e}")


def _cmd_preview(command: str) -> str:
    """Short command preview for sticky-slot labels."""
    return command[:80] + ("..." if len(command) > 80 else "")


def _last_output_line(job: BackgroundJob) -> str:
    """Most recent output line observed across stdout/stderr; '' when both empty."""
    return job.last_output_line


def _running_sticky_data(job: BackgroundJob) -> dict:
    """progress_tracker payload for a running job."""
    if job.parser is not None:
        try:
            return job.parser.format_running_sticky(job.command)
        except Exception:
            log.warning("Parser format_running_sticky failed for job %s", job.job_id, exc_info=True)
    last_line = _last_output_line(job)[:_STICKY_NOTE_MAX]
    step = progress_step(_cmd_preview(job.command), "in_progress", note=last_line or None)
    return progress_payload("Background job", last_line or f"Running: {_cmd_preview(job.command)}", [step])


def _final_sticky_data(job: BackgroundJob) -> dict:
    """progress_tracker payload for a completed or failed job."""
    if job.parser is not None:
        try:
            return job.parser.format_final_sticky(job.command, job.exit_code, job.status)
        except Exception:
            log.warning("Parser format_final_sticky failed for job %s", job.job_id, exc_info=True)
    last_line = _last_output_line(job)
    if job.status == JobStatus.COMPLETED:
        step_status = "done"
        summary = f"Completed: {_cmd_preview(job.command)} (exit {job.exit_code})"
        note = f"exit {job.exit_code}"
    else:
        step_status = "failed"
        summary = f"Failed: {_cmd_preview(job.command)} (exit {job.exit_code})"
        note = f"exit {job.exit_code}" + (f" — {last_line[:120]}" if last_line else "")
        # Name the cgroup cap in the sticky too (#1825). A run killed for
        # memory looks identical to a crash here otherwise, and the sticky is
        # often the only surface visible while the job is being watched.
        kill_note = describe_kill(job.exit_code, label="Background command")
        if kill_note:
            summary = f"{summary} — {kill_note}"
    step = progress_step(_cmd_preview(job.command), step_status, note=note)
    return progress_payload("Background job", summary, [step])


async def _publish_job_sticky(job: BackgroundJob) -> None:
    """Pin the job's running status into the sticky slot. Fail-open: a
    sticky failure must never break job monitoring."""
    if not job.pin_sticky or job.config is None or not job.conv_id:
        return
    try:
        from decafclaw import sticky as sticky_mod

        emit = job.manager.emit if job.manager is not None else None
        await asyncio.wait_for(
            sticky_mod.set_sticky(job.config, job.conv_id, "progress_tracker", _running_sticky_data(job), emit=emit),
            timeout=_STICKY_EMIT_TIMEOUT_SEC,
        )
    except Exception:
        log.warning("Failed to publish sticky update for background job %s", job.job_id, exc_info=True)


async def _sticky_publish_when_due(job: BackgroundJob, due_at: float, last: dict | None = None) -> None:
    """Publish the latest sticky snapshot once the throttle interval has elapsed."""
    delay = due_at - time.monotonic()
    if delay > 0:
        await asyncio.sleep(delay)
    if job.finalized:
        return
    now = time.monotonic()
    if last is not None:
        last["t"] = now
    await _publish_job_sticky(job)


async def _cancel_sticky_publish(job: BackgroundJob) -> None:
    """Cancel a pending throttled sticky publish before finalization."""
    task = job.sticky_publish_task
    job.sticky_publish_task = None
    if task is None or task.done():
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def _finish_job_sticky(job: BackgroundJob) -> None:
    """Transition the sticky slot to the job's final state: done/failed for
    a completed/error exit, cleared for stopped/expired. Fail-open."""
    if not job.pin_sticky or job.config is None or not job.conv_id:
        return
    await _cancel_sticky_publish(job)
    try:
        from decafclaw import sticky as sticky_mod

        emit = job.manager.emit if job.manager is not None else None
        if job.status in (JobStatus.COMPLETED, JobStatus.ERROR):
            await sticky_mod.set_sticky(job.config, job.conv_id, "progress_tracker", _final_sticky_data(job), emit=emit)
        else:
            await sticky_mod.clear_sticky(job.config, job.conv_id, emit=emit)
    except Exception:
        log.warning("Failed to finalize sticky slot for background job %s", job.job_id, exc_info=True)


def _sticky_stream_hooks(
    job: BackgroundJob,
) -> tuple[Callable[[str], Awaitable[None]] | None, Callable[[str], Awaitable[None]] | None]:
    """Build throttled sticky callbacks for stdout and stderr streams."""
    if not job.pin_sticky:
        return None, None
    last = {"t": 0.0}

    def _make_hook(stream: str) -> Callable[[str], Awaitable[None]]:
        async def on_line(line: str) -> None:
            job.last_output_line = line
            if job.parser is not None:
                try:
                    job.parser.feed_line(line, stream=stream)
                except Exception:
                    log.warning("Progress parser feed_line failed for job %s", job.job_id, exc_info=True)
            now = time.monotonic()
            if now - last["t"] < _STICKY_THROTTLE_SEC:
                task = job.sticky_publish_task
                if task is None or task.done():
                    due_at = last["t"] + _STICKY_THROTTLE_SEC
                    job.sticky_publish_task = asyncio.create_task(_sticky_publish_when_due(job, due_at, last))
                return
            last["t"] = now
            task = job.sticky_publish_task
            if task is not None and not task.done():
                return
            job.sticky_publish_task = asyncio.create_task(_sticky_publish_when_due(job, now, last))

        return on_line

    return _make_hook("stdout"), _make_hook("stderr")


def _sticky_line_hook(job: BackgroundJob) -> Callable[[str], Awaitable[None]] | None:
    """Backwards-compatible single hook for tests."""
    stdout_hook, _ = _sticky_stream_hooks(job)
    return stdout_hook


def _stream_hooks(
    job: BackgroundJob,
) -> tuple[Callable[[str], Awaitable[None]], Callable[[str], Awaitable[None]]]:
    """Count every line and, when pin_sticky is on, forward it to the sticky hook.

    The counters always run: incremental status reads need an absolute
    position even when nothing is pinned (#1846).
    """
    sticky_stdout, sticky_stderr = _sticky_stream_hooks(job)

    def _counting(stream: str, sticky: Callable[[str], Awaitable[None]] | None) -> Callable[[str], Awaitable[None]]:
        async def on_line(line: str) -> None:
            if stream == "stdout":
                job.stdout_total_lines += 1
            else:
                job.stderr_total_lines += 1
            # Wake milestone waiters (#2197). The line is already in the
            # buffer and counted by the time this hook runs, so a waiter
            # that wakes scans the appended line, never a missing one.
            job.output_event.set()
            if sticky is not None:
                await sticky(line)

        return on_line

    return _counting("stdout", sticky_stdout), _counting("stderr", sticky_stderr)


async def _finalize_job(job: BackgroundJob) -> None:
    """Run the post-exit sequence: append archive record, finalize the sticky
    slot, emit inbox notification, enqueue a wake turn. Called EXACTLY ONCE
    per job at the moment status transitions out of 'running'.
    """
    if job.finalized:
        return
    job.finalized = True
    if job.finished_at is None:
        job.finished_at = time.monotonic()
    # Unblock any shell_background_status(wait=...) caller before the slower
    # archive/notification/wake sequence.
    job.done_event.set()
    # Wake milestone waiters too (#2197): the job's final lines are the last
    # chance for a wait_until match, and a parked waiter must not sleep out
    # its full timeout for a job that has already exited.
    job.output_event.set()

    # Deterministically release the subprocess transport now that the process
    # has exited, while the event loop is still alive. asyncio otherwise only
    # closes it when the Process is garbage-collected; if that GC runs after
    # the loop is gone (e.g. pytest-asyncio's function-scoped loop),
    # BaseSubprocessTransport.__del__ raises against a dead loop and surfaces
    # as a PytestUnraisableExceptionWarning (#632). Harmless in production
    # (single long-lived loop), but we close explicitly so cleanup is
    # deterministic regardless of loop lifetime. `_transport` is a real
    # asyncio.subprocess.Process attribute that its type stub omits.
    transport = job.process._transport  # type: ignore[attr-defined]
    if transport is not None:
        transport.close()

    if job.config is None:
        return  # no config => nothing we can do

    # 1. Append background_event to conversation archive.
    try:
        from decafclaw.archive import append_message

        elapsed_ms = int((time.monotonic() - job.started_at) * 1000)
        rec = build_background_event_record(
            job_id=job.job_id,
            command=job.command,
            status=job.status,
            exit_code=job.exit_code,
            stdout_buffer=job.stdout_buffer,
            stderr_buffer=job.stderr_buffer,
            elapsed_ms=elapsed_ms,
            completion_tail_lines=job.completion_tail_lines,
        )
        if job.conv_id:
            append_message(job.config, job.conv_id, rec)
            # Emit on the conv event stream so live subscribers (web UI, etc.)
            # see the completion immediately when the record is appended.
            if job.manager is not None:
                try:
                    await job.manager.emit(
                        job.conv_id,
                        {
                            "type": "background_event",
                            "record": rec,
                        },
                    )
                except Exception as emit_e:
                    log.warning(f"Failed to emit background_event event for {job.job_id}: {emit_e}")
    except Exception as e:
        log.warning(f"Failed to append background_event for {job.job_id}: {e}")

    # 2. Finalize the sticky slot if this job was streaming progress there
    #    (#1104): done/failed on a normal exit, cleared when stopped/expired.
    await _finish_job_sticky(job)

    # 3. User-facing inbox notification.
    await _notify_job_exit(job)

    # 4. Enqueue wake turn.
    await _enqueue_wake(job)


def _tail_clamped(lines: deque, n: int, max_bytes: int = 4096) -> str:
    """Take the last n lines; join with \\n; drop oldest lines until under max_bytes."""
    if n <= 0:
        return ""
    tail = list(lines)[-n:]
    s = "\n".join(tail)
    # Drop from the oldest end until within byte budget.
    while len(s.encode("utf-8")) > max_bytes and tail:
        tail = tail[1:]
        s = "\n".join(tail)
    return s


def _output_window(
    buffer: deque,
    total: int,
    *,
    cursor: int | None,
    from_start: bool,
    tail_lines: int | None,
) -> tuple[list[str], int, int, bool]:
    """Select the output lines for one status read (#1846).

    Returns ``(lines, next_cursor, gap_lines, buffer_truncated)``.

    - ``cursor is None``: full/default read; ``tail_lines`` may trim it.
    - ``from_start``: explicit re-read of everything still buffered; the cursor
      is not advanced.
    - otherwise: incremental read from ``cursor``. If that position has left
      the 500-line buffer, return the whole buffer and report the gap — never
      silently drop output.
    """
    buffered = list(buffer)
    available_start = max(0, total - len(buffered))
    if from_start or cursor is None:
        lines = buffered
        if tail_lines is not None:
            lines = lines[-tail_lines:] if tail_lines else []
        return lines, cursor if cursor is not None else total, 0, total > len(buffered)

    gap = max(0, available_start - cursor) + max(0, cursor - total)
    if gap:
        return buffered, total, gap, False
    return buffered[cursor - available_start :], total, 0, False


def _find_milestone(lines: Iterable[str], pattern: re.Pattern[str]) -> str | None:
    """Return the first line matching ``pattern``, or None.

    Pure scan over the lines it is given; the caller decides which lines
    count. The milestone wait hands it only the lines appended after the
    wait began (#2197), so milestone text already sitting in the buffer —
    e.g. a job that re-prints its own command line — can never match.
    """
    for line in lines:
        if pattern.search(line):
            return line
    return None


def _scan_milestone(
    job: BackgroundJob,
    baseline_stdout: int,
    baseline_stderr: int,
    pattern: re.Pattern[str],
) -> str | None:
    """First line appended since the wait's baselines that matches ``pattern``.

    Anchors at the job's absolute line counts captured when the wait began,
    reusing the same window arithmetic as the status read: lines before the
    baseline are stale by definition and stay out of the scan (#2197).
    """
    stdout_lines, _, _, _ = _output_window(
        job.stdout_buffer,
        job.stdout_total_lines,
        cursor=baseline_stdout,
        from_start=False,
        tail_lines=None,
    )
    hit = _find_milestone(stdout_lines, pattern)
    if hit is not None:
        return hit
    stderr_lines, _, _, _ = _output_window(
        job.stderr_buffer,
        job.stderr_total_lines,
        cursor=baseline_stderr,
        from_start=False,
        tail_lines=None,
    )
    return _find_milestone(stderr_lines, pattern)


async def _wait_for_milestone(job: BackgroundJob, pattern: re.Pattern[str], timeout: float) -> str | None:
    """Block until a line appended after now matches ``pattern`` or ``timeout``
    expires. Returns the matched line, or None when the timeout elapsed (or the
    job exited) without a match.

    Registers as a blocking waiter so a concurrent exit is observed through
    the same #1961 bookkeeping as ``wait=``. ``result_consumed`` is
    deliberately left alone: a milestone hit is not a completion — the job is
    still running and may yet fail, and swallowing that wake is the silent
    failure the wake mechanism exists to prevent (#2197). The caller decides
    consumption once the wait returns and the job's real state is known.
    """
    baseline_stdout = job.stdout_total_lines
    baseline_stderr = job.stderr_total_lines
    deadline = time.monotonic() + timeout
    job.blocking_waiters += 1
    try:
        while True:
            if job.done_event.is_set():
                # The job exited under us: its final lines are the last scan.
                return _scan_milestone(job, baseline_stdout, baseline_stderr, pattern)
            hit = _scan_milestone(job, baseline_stdout, baseline_stderr, pattern)
            if hit is not None:
                return hit
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            # Clear before waiting: the producer sets the event only after
            # the line is buffered and counted, so a set landing after this
            # clear wakes the wait below, and no yield point sits between
            # the scan above and the clear, so a line can never be appended
            # in between unnoticed.
            job.output_event.clear()
            try:
                await asyncio.wait_for(job.output_event.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                pass  # loop re-scans, then exits on the deadline
    finally:
        job.blocking_waiters -= 1


def _window_notes(
    label: str,
    lines: list[str],
    total: int,
    gap_lines: int,
    buffer_truncated: bool,
    *,
    status: JobStatus,
    cursor_mode: bool,
    tail_applied: bool,
) -> list[str]:
    """Explain anything a status read is not showing, so it is never quietly partial."""
    notes: list[str] = []
    if gap_lines:
        notes.append(
            f"{label} cursor gap: {gap_lines} line(s) were not shown because they left "
            f"the {_OUTPUT_BUFFER_SIZE}-line buffer."
        )
    if buffer_truncated and not tail_applied:
        notes.append(
            f"{label}: showing the last {len(lines)} of {total} captured line(s); "
            f"older lines left the {_OUTPUT_BUFFER_SIZE}-line buffer."
        )
    if cursor_mode and not lines and total > 0:
        if status == JobStatus.RUNNING:
            notes.append(f"{label}: no new output since the last cursor read.")
        else:
            notes.append(
                f"{label}: cursor caught up; no unread output. Use from_start=true to re-read the buffered output."
            )
    elif tail_applied and len(lines) < total:
        notes.append(f"{label}: showing the last {len(lines)} of {total} captured line(s) while the job runs.")
    return notes


# -- follow_files: worker log following (#2199) --------------------------------

_GLOB_MAGIC = re.compile(r"[*?\[\]]")


def _split_follow_pattern(pattern: str) -> tuple[str, str]:
    """Split a ``follow_files`` entry into ``(directory, file-glob)`` parts.

    ``'tmp/run/session-*.log'`` → ``('tmp/run', 'session-*.log')``. The first
    path component containing glob characters starts the glob; everything
    before it is the literal directory. A pattern with no glob characters is
    its own literal path (which need not exist yet — worker logs are usually
    created after the job launches). Raises ``ValueError`` on an empty entry.
    """
    pattern = pattern.strip()
    parts = [p for p in Path(pattern).parts if p not in ("", ".")]
    if not parts:
        raise ValueError(f"follow_files entry is empty: {pattern!r}")
    dir_parts: list[str] = []
    glob_parts: list[str] = []
    in_glob = False
    for part in parts:
        if not in_glob and _GLOB_MAGIC.search(part):
            in_glob = True
        (glob_parts if in_glob else dir_parts).append(part)
    if not in_glob:
        return str(Path(pattern).parent), Path(pattern).name
    directory = os.path.join(*dir_parts) if dir_parts else "."
    return directory, os.path.join(*glob_parts)


def _resolve_follow_base(workspace: Path, directory: str) -> Path:
    """Resolve a follow pattern's directory under the workspace containment rule.

    Same rule ``_resolve_shell_cwd`` enforces for ``cwd``: relative paths are
    workspace-relative, absolute paths must stay inside the workspace. The
    directory need not exist (a worker log is created after launch); escapes —
    including symlinked directories pointing outside — are rejected. Raises
    ``ValueError`` with a user-facing message on an escape.
    """
    candidate = Path(directory)
    target = (candidate if candidate.is_absolute() else workspace / candidate).resolve()
    if not target.is_relative_to(workspace):
        raise ValueError(f"follow_files path is outside the workspace: {directory}")
    return target


def _follow_matches(workspace: Path, pattern: str) -> list[str]:
    """Resolve one ``follow_files`` pattern to workspace-contained absolute paths.

    Raises ``ValueError`` when the pattern's literal prefix escapes the
    workspace (the start-time containment check). A pattern that matches
    nothing is not an error — it is re-resolved on each status read so a
    late-created file is still followed. Matches through symlinks that leave
    the workspace are filtered out rather than followed.
    """
    directory, file_glob = _split_follow_pattern(pattern)
    base = _resolve_follow_base(workspace, directory)
    matches = []
    for candidate in sorted(glob(str(base / file_glob))):
        resolved = Path(candidate).resolve()
        if resolved.is_relative_to(workspace):
            matches.append(str(resolved))
    return matches


def _refresh_follow_set(job: BackgroundJob, workspace: Path) -> None:
    """Track files for ``follow_patterns`` that have matched nothing yet (#2199).

    Called at start (initial resolution) and on every status read: a glob that
    matched nothing at start is re-resolved each time, so a worker log created
    after launch is still followed. The follow set is capped at
    ``_MAX_FOLLOW_FILES`` to keep reads bounded. Fail-open on a pattern that
    stops resolving: it is logged and skipped, never fatal to the poll.
    """
    have = {state.pattern for state in job.follow_files.values()}
    for pattern in job.follow_patterns:
        if pattern in have:
            continue
        try:
            matches = _follow_matches(workspace, pattern)
        except ValueError as exc:
            log.warning("follow pattern %r no longer resolves: %s", pattern, exc)
            continue
        for path in matches:
            if len(job.follow_files) >= _MAX_FOLLOW_FILES:
                log.info("follow cap (%d) reached; ignoring further matches for %r", _MAX_FOLLOW_FILES, pattern)
                break
            resolved = str(Path(path).resolve())
            if resolved in job.follow_files:
                continue
            job.follow_files[resolved] = FollowedFileState(pattern=pattern, path=resolved)


def _display_path(workspace: Path, path: str) -> str:
    """Workspace-relative form of a followed file's path, for display."""
    try:
        return str(Path(path).relative_to(workspace))
    except ValueError:
        return path


def _poll_followed_file(
    state: FollowedFileState,
    *,
    cursor_mode: bool,
    from_start: bool,
    running: bool,
) -> tuple[list[str], str | None, int, int | None]:
    """Read one followed file for a status poll (#2199).

    Files are stat + tail-on-read: opened fresh on every poll, no handle held
    open between reads, so a completed job leaves nothing dangling. Returns
    ``(lines, marker, gap_lines, total_lines)``:

    - ``cursor_mode``: return only the lines since this file's cursor and
      advance it. Growth past ``_FOLLOW_MAX_LINES`` reports a gap instead of
      being silently dropped. A shrink (truncation/rotation) reports
      ``marker="rotated"`` and restarts the cursor at 0 — the new content
      arrives on the next read, never as a permanent gap.
    - ``from_start``: the whole current content, cursor untouched.
    - otherwise (peek): a running job shows the recent tail, a finished job
      everything (capped). The cursor is untouched — peeks do not consume.

    ``total_lines`` is None when the file could not be read (unreadable or
    deleted between polls); that poll simply shows nothing for the file.
    """
    try:
        with open(state.path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError as exc:
        log.debug("follow file %s unreadable: %s", state.path, exc)
        return [], None, 0, None

    total = len(lines)
    if cursor_mode:
        if total < state.cursor:
            # Truncated or rotated: restart from 0 instead of reporting a
            # permanent gap; the new file's content is delivered next read.
            state.cursor = 0
            return [], "rotated", 0, total
        if total <= state.cursor:
            return [], None, 0, total
        delta = lines[state.cursor :]
        state.cursor = total
        gap = max(0, len(delta) - _FOLLOW_MAX_LINES)
        if gap:
            delta = delta[-_FOLLOW_MAX_LINES:]
        marker = None
        if not state.delivered:
            state.delivered = True
            marker = "new"
        return delta, marker, gap, total
    if from_start:
        return lines[-_FOLLOW_MAX_LINES:], None, 0, total
    if running:
        return lines[-_DEFAULT_RUNNING_TAIL_LINES:], None, 0, total
    return lines[-_FOLLOW_MAX_LINES:], None, 0, total


def append_job_intent_record(config: Any, conv_id: str, job_id: str, command: str, kind: str = "shell") -> None:
    """Journal a pre-dispatch intent record for a background job (#2212).

    Written BEFORE the subprocess spawn so a daemon crash/restart leaves the
    archive stating the job was dispatched: after eviction,
    :func:`_find_archived_job_record` finds this unresolved intent and the
    status tools report ``unknown`` instead of "not found" (which reads as
    "never ran" and can re-fire side-effecting work).

    The record carries ``intent: True`` so consumers can tell it apart from
    the terminal record ``_finalize_job`` appends on exit; the terminal
    record supersedes it (same job_id, later timestamp). Fail-open: a job
    must not fail to start because the archive is unwritable.
    """
    if config is None or not conv_id:
        return
    try:
        from decafclaw.archive import append_message

        # append_message stamps the dispatch timestamp (now_iso()).
        append_message(
            config,
            conv_id,
            {
                "role": "background_event",
                "job_id": job_id,
                "command": command,
                "kind": kind,
                "status": JobStatus.UNKNOWN.value,
                "intent": True,
            },
        )
    except Exception as exc:  # noqa: BLE001 - journaling is best-effort
        log.warning(f"Failed to journal background job intent for {job_id}: {exc}")


def append_job_spawn_failure_record(
    config: Any, conv_id: str, job_id: str, command: str, kind: str, error: str
) -> None:
    """Record a terminal error state when the spawn itself failed (#2212).

    Without this, a failed ``create_subprocess_exec`` would leave the archive
    ending on the dangling intent, and status would report ``unknown`` for a
    process that definitively never launched. Fail-open, like the intent.
    """
    if config is None or not conv_id:
        return
    try:
        from decafclaw.archive import append_message

        append_message(
            config,
            conv_id,
            {
                "role": "background_event",
                "job_id": job_id,
                "command": command,
                "kind": kind,
                "status": JobStatus.ERROR.value,
                "exit_code": None,
                "kill_note": None,
                "stdout_tail": "",
                "stderr_tail": "",
                "elapsed_ms": 0,
                "completion_tail_lines": 0,
                "spawn_error": error,
            },
        )
    except Exception as exc:  # noqa: BLE001 - journaling is best-effort
        log.warning(f"Failed to journal spawn failure for background job {job_id}: {exc}")


def build_background_event_record(
    *,
    job_id: str,
    command: str,
    status: JobStatus,
    exit_code: int | None,
    stdout_buffer: deque,
    stderr_buffer: deque,
    elapsed_ms: int,
    completion_tail_lines: int,
) -> dict:
    """Build a background_event archive record.

    Tails are each clamped to `completion_tail_lines` lines AND a 4KB byte
    ceiling (whichever is tighter). The in-memory buffer (_OUTPUT_BUFFER_SIZE
    lines) remains the authoritative source for richer data via
    shell_background_status.
    """
    n = max(0, min(completion_tail_lines, _OUTPUT_BUFFER_SIZE))
    return {
        "role": "background_event",
        "timestamp": datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "job_id": job_id,
        "command": command,
        "status": status,
        "exit_code": exit_code,
        # Persisted with the record, not derived at render time (#1825): the
        # woken agent expands this archive row into status text, and a bare
        # exit code there is the same dead end the live status used to be.
        "kill_note": describe_kill(exit_code, label="Background command"),
        "stdout_tail": _tail_clamped(stdout_buffer, n),
        "stderr_tail": _tail_clamped(stderr_buffer, n),
        "elapsed_ms": elapsed_ms,
        "completion_tail_lines": n,
    }


def _derive_parsed_progress(job: BackgroundJob) -> dict | None:
    """Replay the job's buffered output through its parser preset at read time (#2198).

    The sticky widget consumes the live parser instance; the status result
    re-derives from the buffers instead, so parsed progress is available even
    when ``pin_sticky`` is false and the job object stays untouched. A fresh
    parser per read is cheap: each buffer is capped at 500 lines.

    Returns ``None`` when the preset is ``none`` or no buffered line matches a
    structured marker — the raw line-count fallback (``unit == "lines"``) is
    not a parsed marker. Fields are best-effort and individually optional.
    """
    preset = job.progress_parser
    if preset == ProgressParserPreset.NONE:
        return None
    parser = get_progress_parser(preset)
    for line in job.stdout_buffer:
        parser.feed_line(line)
    for line in job.stderr_buffer:
        parser.feed_line(line, stream="stderr")
    update = parser.get_progress()
    if update.unit == "lines":
        return None
    current, total = update.current, update.total
    percent: int | float | None = None
    if update.unit == "%" and isinstance(current, (int, float)):
        percent = current  # already a percentage of 100
    elif total and isinstance(current, (int, float)):
        percent = round(current / total * 100)
    return {
        "preset": preset,
        "phase": update.label or None,
        "current": current,
        "total": total,
        "percent": percent,
        "last_line": parser.last_line or None,
    }


def _format_progress_line(progress: dict) -> str:
    """Render a parsed-progress dict as one scannable summary line (#2198).

    Shape follows the issue's convention: ``progress: phase=<label> 3/10 (30%)``.
    Each piece is optional; whatever the parser found is what shows.
    """
    parts: list[str] = []
    if progress.get("phase"):
        parts.append(f"phase={progress['phase']}")
    current = progress.get("current")
    total = progress.get("total")
    if current is not None and total:
        parts.append(f"{current}/{total}")
    elif current is not None:
        parts.append(str(current))
    percent = progress.get("percent")
    if percent is not None:
        parts.append(f"({percent}%)")
    if not parts:
        return "progress: detected"
    return "progress: " + " ".join(parts)


def format_status_text(
    *,
    job_id: str,
    status: str,
    command: str,
    pid: int,
    elapsed_ms: int,
    remaining_ms: int | None,
    exit_code: int | None,
    stdout: str,
    stderr: str,
    kill_note: str | None = None,
    captured_output: bool = False,
    source_note: str | None = None,
    progress: dict | None = None,
) -> str:
    """Render a background-job status as markdown text.

    Shared by tool_shell_background_status (when the agent polls) and the
    ContextComposer's expansion of background_event archive records (so a
    woken agent sees the same format).

    ``kill_note`` lets a caller forward a note persisted on the archive record;
    when omitted it is derived from ``exit_code``. ``captured_output`` says the
    job produced lines that this particular view omitted (a caught-up cursor),
    so the "none captured before termination" fallback must not fire.
    ``source_note`` adds a line explaining a non-live view (e.g. served from
    the conversation archive once the in-memory job is gone, #2114).
    ``progress`` is a parsed-progress dict from ``_derive_parsed_progress``;
    when present, one summary line renders above the output tails (#2198).
    """
    parts = [f"**Job `{job_id}`** — {status}"]
    parts.append(f"- **Command:** `{command}`")
    parts.append(f"- **PID:** {pid}")
    parts.append(f"- **Elapsed:** {elapsed_ms / 1000:.1f}s")
    if remaining_ms is not None:
        parts.append(f"- **Remaining:** {remaining_ms / 1000:.1f}s")
    if exit_code is not None:
        parts.append(f"- **Exit code:** {exit_code}")
        # Say when a cgroup limit killed it (#1825). A bare "-15" reads as a
        # mystery crash and sends the agent chasing a supervisor bug that does
        # not exist; the caps config, not the code, is the thing to change.
        # _notify_job_exit has always carried this note, but the status text
        # is what the agent reads while debugging, so it has to carry it too.
        note = kill_note or describe_kill(exit_code, label="Background command")
        if note:
            parts.append(f"- **Likely cause:** {note}")
    if source_note:
        parts.append(f"- **Source:** {source_note}")
    if progress:
        # One scannable summary above the tails, so an agent's read answers
        # "how far along is it" without eyeballing raw output (#2198).
        parts.append(_format_progress_line(progress))
    if stdout:
        parts.append(f"**stdout:**\n```\n{stdout}\n```")
    if stderr:
        parts.append(f"**stderr:**\n```\n{stderr}\n```")
    if (
        not stdout
        and not stderr
        and not captured_output
        and status not in (JobStatus.COMPLETED.value, JobStatus.RUNNING.value)
    ):
        # A killed or failed run with no captured lines is not a clean
        # "no output" success; say so explicitly (#1746).
        parts.append("- **Output:** none captured before termination")
    return "\n".join(parts)


async def _kill_process(process: asyncio.subprocess.Process) -> None:
    """SIGTERM the process group, wait grace period, SIGKILL if needed."""
    import os
    import signal

    if process.returncode is not None:
        return  # already exited
    try:
        # Kill the whole process group (created via start_new_session=True)
        pgid = os.getpgid(process.pid)
        os.killpg(pgid, signal.SIGTERM)
        try:
            await asyncio.wait_for(process.wait(), timeout=_STOP_GRACE_PERIOD)
        except asyncio.TimeoutError:
            os.killpg(pgid, signal.SIGKILL)
            await process.wait()
    except (ProcessLookupError, PermissionError):
        pass  # already gone or can't signal


class BackgroundJobManager:
    """Manages background process lifecycle for a conversation."""

    def __init__(self):
        self.jobs: dict[str, BackgroundJob] = {}

    async def start(
        self,
        command: str,
        cwd: str,
        max_lifetime: float = _DEFAULT_MAX_LIFETIME,
        config: Any = None,
        conv_id: str = "",
        event_bus: Any = None,
        attended: bool = False,
        completion_tail_lines: int = 50,
        manager: Any = None,
        pin_sticky: bool = False,
        progress_parser: str | ProgressParserPreset = ProgressParserPreset.AUTO,
        env: dict | None = None,
        kind: str = "shell",
        journal: bool = True,
    ) -> BackgroundJob:
        """Start a background process. Returns immediately.

        ``config``, ``conv_id``, ``event_bus``, ``manager``, and ``pin_sticky``
        are carried into the job so the reader task can emit an inbox
        notification (and fan out to channel adapters), stream progress to the
        sticky slot, and enqueue a WAKE turn when the process exits.
        ``attended`` records whether the originating turn had a human watching;
        attended jobs skip the inbox notification (#1842). ``env``
        replaces the inherited environment (None = inherit, as before); the
        budgeted foreground shell path (#1136) uses it to expose
        DECAFCLAW_WORKSPACE like the legacy foreground runner did. ``kind``
        records the originating tool family ("shell" or "ssh", #2171).

        ``journal`` writes a pre-dispatch intent record to the conversation
        archive BEFORE the spawn (#2212), so a daemon restart leaves the
        job readable as ``unknown`` instead of "not found". Pass
        ``journal=False`` for commands the caller claims as foreground and
        may abort without a completion record (#1136) — journaling those
        would leave a misleading ``unknown`` for work that never ran as a
        background job.
        """
        # Same cgroup caps as the foreground shell path: a long-running command
        # is more likely to grow, not less, so a background job that outgrows
        # its budget must die in its scope rather than starve the daemon.
        #
        # See shell_tools._execute_command for why the command text bounces
        # through DECAFCLAW_SHELL_CMD + execl instead of sitting on argv:
        # systemd < 256 unescapes "$$" to "$" and expands "$VAR" in ExecStart.
        cap_prefix = shell_cap_prefix(config, label="background command")
        # Sanitized inherited base, then the caller's overrides win: the daemon's
        # own venv must not leak, but an explicit VIRTUAL_ENV is intentional (#2849).
        child_env = {**sanitize_runtime_env(os.environ), **(env or {})}

        if cap_prefix:
            child_env["DECAFCLAW_SHELL_CMD"] = command
            spawn_args = [
                *cap_prefix,
                sys.executable,
                "-c",
                "import os; os.execl('/bin/sh', 'sh', '-c', os.environ['DECAFCLAW_SHELL_CMD'])",
            ]
        else:
            spawn_args = ["/bin/sh", "-c", command]

        # The job_id exists before the spawn so the intent record can carry
        # it (#2212). Journaling is fail-open inside the helper: an
        # unwritable archive must not prevent the job from starting.
        job_id = uuid4().hex[:12]
        if journal:
            append_job_intent_record(config, conv_id, job_id, command, kind)

        try:
            process = await asyncio.create_subprocess_exec(
                *spawn_args,
                cwd=cwd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                env=child_env,
            )
        except Exception as exc:
            # The spawn failed before launch: settle the journal with a
            # terminal error record so the archive does not end on a dangling
            # intent that would read as "outcome unknown" for a process that
            # definitively never started (#2212).
            if journal:
                append_job_spawn_failure_record(config, conv_id, job_id, command, kind, str(exc))
            raise

        preset = parse_progress_preset(progress_parser)
        parser = get_progress_parser(preset) if pin_sticky else None
        job = BackgroundJob(
            job_id=job_id,
            command=command,
            process=process,
            pid=process.pid,
            started_at=time.monotonic(),
            max_lifetime=max_lifetime,
            config=config,
            conv_id=conv_id,
            event_bus=event_bus,
            attended=attended,
            completion_tail_lines=completion_tail_lines,
            manager=manager,
            pin_sticky=pin_sticky,
            progress_parser=preset,
            parser=parser,
            kind=kind,
        )
        job.reader_task = asyncio.create_task(_run_reader(job))
        self.jobs[job.job_id] = job
        log.info(f"Started background job {job.job_id}: pid={job.pid}, command={command[:80]}")
        if job.pin_sticky:
            # Initial "Running" pin so the slot appears before the first
            # output line arrives.
            await _publish_job_sticky(job)
        return job

    def get(self, job_id: str) -> BackgroundJob | None:
        """Get a job by ID, or None if not found."""
        return self.jobs.get(job_id)

    async def stop(self, job_id: str) -> BackgroundJob | None:
        """Stop a job. Returns the job, or None if not found."""
        job = self.jobs.get(job_id)
        if job is None:
            return None

        if job.status == JobStatus.RUNNING:
            # If process already exited, let the reader finish updating status
            if job.process.returncode is not None:
                if job.reader_task and not job.reader_task.done():
                    try:
                        await asyncio.wait_for(job.reader_task, timeout=1.0)
                    except (asyncio.TimeoutError, asyncio.CancelledError):
                        pass
            else:
                # Process still running — kill it
                await _kill_process(job.process)
                if job.reader_task and not job.reader_task.done():
                    job.reader_task.cancel()
                    try:
                        await job.reader_task
                    except asyncio.CancelledError:
                        pass
                # Only set "stopped" if reader didn't set a final status
                if job.status == JobStatus.RUNNING:
                    job.exit_code = job.process.returncode
                    job.status = JobStatus.STOPPED

        log.info(f"Stopped background job {job.job_id}")
        await _finalize_job(job)
        return job

    async def abort(self, job_id: str) -> None:
        """Kill a job WITHOUT the completion sequence (#1136).

        No archive record, no inbox notification, no wake: the job never
        "completed" — it was aborted. Used when a foreground-claimed command's
        turn is cancelled before the handoff, so no unmanaged process survives.
        Idempotent; unknown job IDs are a no-op.
        """
        job = self.jobs.pop(job_id, None)
        if job is None:
            return
        try:
            await _kill_process(job.process)
        except Exception as exc:  # noqa: BLE001 - abort must not raise
            log.warning(f"abort: killing process for job {job_id} failed: {exc}")
        if job.reader_task is not None and not job.reader_task.done():
            # The reader's finally skips _finalize_job for a cancelled reader
            # and still closes the transport deterministically (#605).
            job.reader_task.cancel()
            try:
                await job.reader_task
            except asyncio.CancelledError:
                pass  # expected: we just cancelled it

    def list_jobs(self) -> list[BackgroundJob]:
        """Return all tracked jobs (running and finished)."""
        return list(self.jobs.values())

    async def cleanup_expired(self) -> list[BackgroundJob]:
        """Kill expired jobs and remove stale finished jobs.

        Finished jobs are kept for ``_FINISHED_JOB_RETENTION_SEC`` measured from
        their completion time, so a short job is never reaped before its result
        can be read (#2114). Beyond the time window, at most
        ``_MAX_FINISHED_JOBS`` finished jobs are retained; the oldest go first.
        """
        now = time.monotonic()
        expired = []
        to_remove = []
        for job in list(self.jobs.values()):
            if job.status == JobStatus.RUNNING and (now - job.lifetime_anchor) > job.max_lifetime:
                log.info(f"Background job {job.job_id} expired after {job.max_lifetime}s")
                await _kill_process(job.process)
                if job.reader_task and not job.reader_task.done():
                    job.reader_task.cancel()
                    try:
                        await job.reader_task
                    except asyncio.CancelledError:
                        pass
                job.exit_code = job.process.returncode
                job.status = JobStatus.EXPIRED
                await _finalize_job(job)
                expired.append(job)
            elif job.status != JobStatus.RUNNING:
                # A job that somehow left RUNNING without finalizing still gets
                # a retention clock, so it cannot linger forever (#1746).
                finished_at = job.finished_at if job.finished_at is not None else job.started_at
                if (now - finished_at) > _FINISHED_JOB_RETENTION_SEC:
                    to_remove.append(job.job_id)
        for job_id in to_remove:
            del self.jobs[job_id]

        # Bound the finished-job ring buffer by count, oldest completion first.
        finished = [j for j in self.jobs.values() if j.status != JobStatus.RUNNING]
        if len(finished) > _MAX_FINISHED_JOBS:
            finished.sort(key=lambda j: j.finished_at if j.finished_at is not None else j.started_at)
            for job in finished[: len(finished) - _MAX_FINISHED_JOBS]:
                log.info(f"Background job {job.job_id} collected: finished-job cap reached")
                del self.jobs[job.job_id]
        return expired

    async def cleanup_all(self) -> list[BackgroundJob]:
        """Stop all jobs. For shutdown."""
        stopped = []
        for job_id in list(self.jobs.keys()):
            job = await self.stop(job_id)
            if job:
                stopped.append(job)
        self.jobs.clear()
        return stopped


# The per-conversation job registry (_managers, _get_job_manager,
# get_job_manager) lives in _registry.py — a regular package module the
# skill loader never re-execs — and is re-exported above. Ownership there
# keeps every loaded module object (and the statically imported tools used
# by shell_tools/ssh_tools) sharing one _managers dict; state defined here
# would be per-module-instance and orphan handles across the boundary (#2271).


# -- Tool functions -----------------------------------------------------------


def _find_archived_job_record(ctx: "Context", job_id: str) -> dict | None:
    """Return the most recent background_event for ``job_id`` in this conversation.

    Fallback for shell_background_status when the in-memory job is gone: the
    manager may have been re-instantiated, or the job reaped after finishing.
    _finalize_job persisted the outcome to the archive, so the result is still
    recoverable (#2114). Fail-open: a missing archive or unreadable line is
    just "no record", and the caller keeps its not-found error.
    """
    conv_id = ctx.conv_id or ctx.context_id
    if not conv_id or ctx.config is None:
        return None
    from decafclaw.archive import iter_archive_messages

    found: dict | None = None
    for rec in iter_archive_messages(ctx.config, conv_id):
        if rec.get("role") == "background_event" and rec.get("job_id") == job_id:
            found = rec  # keep scanning: the last match is the freshest
    return found


def _unresolved_intent_jobs(ctx: "Context", *, kind: str | None = None) -> list[dict]:
    """Unresolved pre-dispatch intents in the conversation archive (#2212).

    A job whose LAST background_event record is an intent was dispatched but
    lost its supervisor (daemon restart/crash/kill): no terminal record ever
    arrived. The in-memory manager cannot know about those jobs, so the list
    tools scan the archive to surface them as ``unknown`` instead of letting
    them vanish. Fail-open: an unreadable archive simply contributes nothing.

    ``kind`` filters by originating tool family ("shell"/"ssh", #2171);
    None keeps both.
    """
    conv_id = ctx.conv_id or ctx.context_id
    if not conv_id or ctx.config is None:
        return []
    from decafclaw.archive import iter_archive_messages

    latest: dict[str, dict] = {}
    try:
        for rec in iter_archive_messages(ctx.config, conv_id):
            if rec.get("role") == "background_event" and rec.get("job_id"):
                latest[rec["job_id"]] = rec  # keep scanning: the last record is the freshest
    except Exception as exc:  # noqa: BLE001 - the scan is best-effort
        log.warning(f"background job list: archive intent scan failed: {exc}")
        return []

    out: list[dict] = []
    for job_id, rec in latest.items():
        if not rec.get("intent"):
            continue  # a terminal record settled this job; nothing unresolved
        rec_kind = str(rec.get("kind") or "shell")
        if kind is not None and rec_kind != kind:
            continue
        out.append({"job_id": job_id, "command": str(rec.get("command") or ""), "kind": rec_kind})
    return out


def archive_record_source_note(rec: dict) -> tuple[str | None, bool]:
    """(source_note, captured_output) for a persisted background_event record.

    Shared by the status tool's archive fallback and the composer's
    background_event expansion so both explain an unresolved pre-dispatch
    intent (#2212) or a spawn failure identically. ``captured_output`` is
    True when the "none captured before termination" fallback must not fire —
    those records carry no tails by design, and the fallback would wrongly
    imply the job ran and produced nothing.
    """
    if rec.get("intent"):
        return (
            "the job was dispatched but the daemon restarted or crashed before "
            "it could record an outcome; its state is unknown — do not assume "
            "it never ran, and do not blindly re-run it",
            True,
        )
    spawn_error = rec.get("spawn_error")
    if spawn_error:
        return f"spawn failed before launch: {spawn_error}", True
    return None, False


def _status_from_archive_record(rec: dict) -> ToolResult:
    """Render a reaped job's status from its persisted background_event (#2114)."""
    elapsed_ms = int(rec.get("elapsed_ms") or 0)
    stdout = rec.get("stdout_tail") or ""
    stderr = rec.get("stderr_tail") or ""
    command = rec.get("command") or ""
    exit_code = rec.get("exit_code")
    source_note, captured = archive_record_source_note(rec)
    if source_note is None:
        source_note = "conversation archive; the in-memory job was reaped, and output is the persisted tail"
        captured = bool(stdout or stderr)
    text = format_status_text(
        job_id=rec.get("job_id", ""),
        status=rec.get("status", "?"),
        command=command,
        pid=0,  # the process is long gone; no live pid to report
        elapsed_ms=elapsed_ms,
        remaining_ms=None,
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        captured_output=captured,
        source_note=source_note,
    )
    return ToolResult(
        text=text,
        data={
            "status": rec.get("status", "?"),
            "exit_code": exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "pid": 0,
            "command": command,
            "elapsed_ms": elapsed_ms,
            "remaining_ms": None,
            "wait_timed_out": False,
            # The archive record does not persist parsed progress, but the
            # field keeps the status-result shape uniform for consumers (#2198).
            "progress": None,
            "source": "archive",
            # Archive-served statuses have no live follow set (#2199); the key
            # stays present so the status data shape is stable.
            "follow": [],
            "cursor": {
                "stdout": 0,
                "stderr": 0,
                "stdout_total": 0,
                "stderr_total": 0,
            },
        },
    )


async def tool_shell_background_start(
    ctx: "Context",
    command: str,
    completion_tail_lines: int | None = None,
    pin_sticky: bool = False,
    progress_parser: str | ProgressParserPreset = ProgressParserPreset.AUTO,
    purpose: str = "",
    cwd: str = "",
    max_lifetime_sec: float | None = None,
    follow_files: list[str] | None = None,
) -> ToolResult:
    """Start a background process. Returns immediately with a job ID.

    ``follow_files`` names worker log files (paths or globs, workspace-relative)
    that ``shell_background_status`` should follow alongside the job's own
    stdout/stderr, each with its own server-owned cursor (#2199).
    """
    log.info(f"[tool:shell_background_start] command={command[:80]}")
    preset = parse_progress_preset(progress_parser)

    from decafclaw.tools.shell_tools import _redirect_text, check_shell_approval

    # Resolve cwd before approval so the judge and the confirmation see the
    # real starting directory, and an unusable path fails loudly (#1746).
    try:
        workdir = _resolve_shell_cwd(ctx, cwd)
    except ValueError as exc:
        log.info(f"[tool:shell_background_start] rejected cwd {cwd!r}: {exc}")
        return ToolResult(text=f"[error: {exc}]", data={"status": "error"})

    # follow_files paths are validated at start time with the same containment
    # rule as cwd: an escape fails before approval and before any process
    # starts (#2199). A glob may match nothing yet — those specs are
    # re-resolved on each status read so late-created worker logs are still
    # followed.
    follow_specs: list[str] = []
    if follow_files is not None:
        if isinstance(follow_files, str):
            follow_files = [follow_files]
        if not isinstance(follow_files, (list, tuple)):
            return ToolResult(
                text="[error: follow_files must be a list of paths or globs]",
                data={"status": "error"},
            )
        workspace = ctx.config.workspace_path.resolve()
        for entry in follow_files:
            if not isinstance(entry, str) or not entry.strip():
                return ToolResult(
                    text="[error: follow_files entries must be non-empty paths or globs]",
                    data={"status": "error"},
                )
            entry = entry.strip()
            try:
                directory, _ = _split_follow_pattern(entry)
                _resolve_follow_base(workspace, directory)
            except ValueError as exc:
                log.info(f"[tool:shell_background_start] rejected follow_files entry {entry!r}: {exc}")
                return ToolResult(text=f"[error: {exc}]", data={"status": "error"})
            follow_specs.append(entry)

    result = await check_shell_approval(
        ctx,
        command,
        tool_name="shell_background_start",
        cwd=str(workdir),
        message=f"Background process: `{command}`",
        purpose=purpose,
    )
    if result.get("redirected"):
        return ToolResult(
            text=_redirect_text(str(result.get("feedback") or ""), unattended=ctx.is_unattended),
            data={"status": "error"},
        )
    if not result.get("approved"):
        reason = result.get("reason") or "background process was denied by user"
        feedback = str(result.get("feedback") or "").strip()
        text = f"[error: {reason}]"
        if feedback:
            text = f"[error: {reason}. Feedback: {feedback}]"
        return ToolResult(
            text=text,
            # A refusal is the guard working, not a failure: classify it DENIED
            # so the per-tool breaker does not count it (#2395). The reason is
            # free-form, so it cannot be recognized from the text; the status is
            # set explicitly here. The text keeps its legacy ``[error:`` prefix.
            status=ToolStatus.DENIED,
            data={"status": "error"},
        )

    tail_lines: int = (
        ctx.config.background.default_completion_tail_lines if completion_tail_lines is None else completion_tail_lines
    )
    clamped_tail_lines = max(0, min(tail_lines, _OUTPUT_BUFFER_SIZE))

    # Lifetime: per-call override wins; 0 disables expiry (#1746). A negative
    # value is a caller mistake, not a request to disable — fail loudly.
    if max_lifetime_sec is None:
        max_lifetime = ctx.config.background.default_max_lifetime_sec
    else:
        max_lifetime = float(max_lifetime_sec)
    if max_lifetime < 0 or not math.isfinite(max_lifetime):
        return ToolResult(
            text="[error: max_lifetime_sec must be a finite number >= 0 (0 disables expiry)]",
            data={"status": "error"},
        )
    if max_lifetime == 0:
        max_lifetime = math.inf
        log.info("[tool:shell_background_start] expiry disabled by caller")

    manager = _get_job_manager(ctx)
    await manager.cleanup_expired()
    conv_manager = ctx.manager

    try:
        job = await manager.start(
            command,
            str(workdir),
            max_lifetime=max_lifetime,
            config=ctx.config,
            conv_id=ctx.conv_id,
            event_bus=ctx.event_bus,
            attended=not ctx.is_unattended,
            completion_tail_lines=clamped_tail_lines,
            manager=conv_manager,
            pin_sticky=pin_sticky,
            progress_parser=preset,
        )
    except Exception as e:
        return ToolResult(
            text=f"[error: failed to start background process: {e}]",
            data={"status": "error"},
        )

    if follow_specs:
        job.follow_patterns = follow_specs
        _refresh_follow_set(job, ctx.config.workspace_path.resolve())

    text = (
        f"Background process started.\n"
        f"- **Job ID:** `{job.job_id}`\n"
        f"- **PID:** {job.pid}\n"
        f"- **Command:** `{command}`\n"
        f"- **CWD:** `{workdir}`\n"
        f"- **Max lifetime:** {_format_lifetime(job.max_lifetime)}"
    )
    if follow_specs:
        text += f"\n- **Follow files:** {', '.join(f'`{p}`' for p in follow_specs)}"
    return ToolResult(
        text=text,
        data={
            "job_id": job.job_id,
            "status": JobStatus.RUNNING,
            "command": command,
            "cwd": str(workdir),
            "max_lifetime_sec": None if math.isinf(job.max_lifetime) else job.max_lifetime,
            "pid": job.pid,
            **({"pin_sticky": True, "progress_parser": preset} if pin_sticky else {}),
            **({"follow_files": follow_specs} if follow_specs else {}),
        },
    )


async def tool_shell_background_status(
    ctx: "Context",
    job_id: str,
    wait: float = 0.0,
    cursor: str = "",
    from_start: bool = False,
    tail_lines: int | None = None,
    wait_until: str = "",
) -> ToolResult:
    """Check a background job, optionally blocking and/or reading incrementally.

    ``wait`` blocks up to that many seconds until the job leaves RUNNING.
    ``wait_until`` blocks until a line appended after this call starts
    matches the regex, or ``wait`` seconds elapse (whichever first); it
    requires ``wait`` as a ceiling so a milestone wait cannot hang a turn,
    and the result carries the matched line so the caller knows why it woke.
    ``cursor="auto"`` returns only stdout/stderr lines since this
    conversation's previous cursor read; the cursor lives on the job, so the
    caller never carries position state. ``from_start=true`` re-reads the whole
    buffer and leaves the cursor untouched. ``tail_lines`` trims a running-job
    read (default 20); a finished job always returns everything unread.

    Jobs started with ``follow_files`` also report each followed file here
    (#2199): cursor reads return that file's new lines with its own
    server-owned cursor, a default read peeks its recent tail, and a file that
    shrank between reads is reported ``(rotated)`` instead of gapping.
    """
    log.info(
        f"[tool:shell_background_status] job_id={job_id} wait={wait} "
        f"cursor={cursor!r} from_start={from_start} tail_lines={tail_lines} wait_until={wait_until!r}"
    )
    if wait < 0:
        return ToolResult(text="[error: wait must be >= 0]", data={"status": "error"})
    if cursor not in ("", "auto"):
        return ToolResult(
            text="[error: cursor must be empty or 'auto']",
            data={"status": "error"},
        )
    if cursor and from_start:
        return ToolResult(
            text="[error: cursor and from_start are mutually exclusive]",
            data={"status": "error"},
        )
    if tail_lines is not None and tail_lines < 0:
        return ToolResult(text="[error: tail_lines must be >= 0]", data={"status": "error"})

    milestone_pattern: re.Pattern[str] | None = None
    if wait_until:
        # An unbounded regex wait in a turn is a hang waiting to happen: the
        # caller must supply the ceiling, and the pattern must compile (#2197).
        if wait <= 0:
            return ToolResult(
                text="[error: wait_until requires wait > 0 as a timeout ceiling]",
                data={"status": "error"},
            )
        try:
            milestone_pattern = re.compile(wait_until)
        except re.error as exc:
            return ToolResult(
                text=f"[error: wait_until is not a valid regex: {exc}]",
                data={"status": "error"},
            )

    manager = _get_job_manager(ctx)
    await manager.cleanup_expired()

    job = manager.get(job_id)
    if job is None:
        # The manager is in-memory only. Serve a finished job from its
        # persisted background_event record before declaring it gone (#2114).
        try:
            archived = _find_archived_job_record(ctx, job_id)
        except Exception as exc:  # noqa: BLE001 - fallback is fail-open
            log.warning(f"shell_background_status: archive fallback for {job_id} failed: {exc}")
            archived = None
        if archived is not None:
            return _status_from_archive_record(archived)
        return ToolResult(
            text=f"[error: job '{job_id}' not found]",
            data={"status": "error"},
        )

    wait_timed_out = False
    milestone_line: str | None = None
    if wait > 0 and job.status == JobStatus.RUNNING:
        if milestone_pattern is not None:
            milestone_line = await _wait_for_milestone(job, milestone_pattern, wait)
            if job.status != JobStatus.RUNNING:
                # The job exited during the wait and this call is returning
                # its output, so the completion wake would only re-announce
                # what the caller already has (#1961). A milestone hit while
                # the job runs deliberately does NOT land here — that would
                # swallow the wake for a job that later fails (#2197).
                job.result_consumed = True
            elif milestone_line is None:
                # Timed out with no milestone line and the job is still
                # running: nothing was consumed, so the completion wake
                # survives for whenever the job actually exits.
                wait_timed_out = True
        else:
            # Register as a blocking reader BEFORE awaiting, so _finalize_job in the
            # reader task can see that somebody is parked here for the output and
            # skip the wake regardless of coroutine scheduling order (#1961).
            job.blocking_waiters += 1
            try:
                await asyncio.wait_for(job.done_event.wait(), timeout=wait)
                # The wait observed the job leave RUNNING and this call is returning
                # its output, so the completion wake would only re-announce what the
                # caller already has.
                job.result_consumed = True
            except asyncio.TimeoutError:
                # Completion may have landed as the timeout fired; report the
                # actual state rather than a stale timeout. A timed-out wait
                # consumed nothing, so no suppression.
                wait_timed_out = job.status == JobStatus.RUNNING
            finally:
                job.blocking_waiters -= 1

    now = time.monotonic()
    elapsed_ms = int((now - job.started_at) * 1000)
    remaining_ms = None
    if job.status == JobStatus.RUNNING and math.isfinite(job.max_lifetime):
        remaining = job.max_lifetime - (now - job.lifetime_anchor)
        remaining_ms = max(0, int(remaining * 1000))

    cursor_mode = cursor == "auto" and not from_start
    running = job.status == JobStatus.RUNNING
    # A finished job returns everything unread/buffered. While running, the
    # default is a small tail; an explicit cursor read ignores tail_lines
    # because the point is the complete unread delta.
    effective_tail: int | None = None
    if not cursor_mode and not from_start and running:
        effective_tail = _DEFAULT_RUNNING_TAIL_LINES if tail_lines is None else min(tail_lines, _OUTPUT_BUFFER_SIZE)

    stdout_lines, next_stdout, stdout_gap, stdout_truncated = _output_window(
        job.stdout_buffer,
        job.stdout_total_lines,
        cursor=job.cursor_stdout if cursor_mode else None,
        from_start=from_start,
        tail_lines=effective_tail,
    )
    stderr_lines, next_stderr, stderr_gap, stderr_truncated = _output_window(
        job.stderr_buffer,
        job.stderr_total_lines,
        cursor=job.cursor_stderr if cursor_mode else None,
        from_start=from_start,
        tail_lines=effective_tail,
    )
    if cursor_mode:
        job.cursor_stdout = next_stdout
        job.cursor_stderr = next_stderr

    # Followed worker log files (#2199): resolved at start, read fresh on this
    # poll. A glob that matched nothing yet is re-resolved here, so a file
    # created after launch is still followed.
    follow_sections: list[str] = []
    follow_entries: list[dict] = []
    follow_notes: list[str] = []
    if job.follow_patterns:
        workspace = ctx.config.workspace_path.resolve()
        _refresh_follow_set(job, workspace)
        for state in list(job.follow_files.values()):
            lines, marker, gap, total = _poll_followed_file(
                state,
                cursor_mode=cursor_mode,
                from_start=from_start,
                running=running,
            )
            rel = _display_path(workspace, state.path)
            if lines or marker:
                header = f"--- follow: {rel}" + (f" ({marker})" if marker else "") + " ---"
                follow_sections.append(header + ("\n" + "\n".join(lines) if lines else ""))
            if gap:
                follow_notes.append(
                    f"follow '{rel}': cursor gap: {gap} line(s) grew past the "
                    f"{_FOLLOW_MAX_LINES}-line per-read cap and were not shown."
                )
            if marker == "rotated":
                follow_notes.append(
                    f"follow '{rel}': file shrank since the last read — treated as "
                    "rotated; the next read restarts from the beginning."
                )
            follow_entries.append(
                {
                    "path": rel,
                    "pattern": state.pattern,
                    "cursor": state.cursor,
                    "total_lines": total,
                    "marker": marker,
                    "gap_lines": gap,
                    "lines_shown": len(lines),
                    "content": "\n".join(lines),
                }
            )

    stdout = "\n".join(stdout_lines)
    stderr = "\n".join(stderr_lines)

    # Parsed progress for the result payload and the summary line (#2198).
    # Derived at read time from the buffers, so it works with or without
    # pin_sticky and never mutates the job.
    progress = _derive_parsed_progress(job)

    text = format_status_text(
        job_id=job_id,
        status=job.status,
        command=job.command,
        pid=job.pid,
        elapsed_ms=elapsed_ms,
        remaining_ms=remaining_ms,
        exit_code=job.exit_code,
        stdout=stdout,
        stderr=stderr,
        captured_output=bool(job.stdout_total_lines or job.stderr_total_lines),
        progress=progress,
    )
    notes = _window_notes(
        "stdout",
        stdout_lines,
        job.stdout_total_lines,
        stdout_gap,
        stdout_truncated,
        status=job.status,
        cursor_mode=cursor_mode,
        tail_applied=effective_tail is not None,
    ) + _window_notes(
        "stderr",
        stderr_lines,
        job.stderr_total_lines,
        stderr_gap,
        stderr_truncated,
        status=job.status,
        cursor_mode=cursor_mode,
        tail_applied=effective_tail is not None,
    )
    if follow_sections:
        text += "\n\n" + "\n\n".join(follow_sections)
    if milestone_line is not None:
        notes.insert(0, f"wait_until matched: {milestone_line}")
    elif wait_timed_out:
        if wait_until:
            notes.insert(
                0,
                f"wait_until timed out after {wait:.1f}s; no line matched /{wait_until}/ and the job is still running.",
            )
        else:
            notes.insert(0, f"Wait timed out after {wait:.1f}s; the job is still running.")
    notes.extend(follow_notes)
    if notes:
        text += "\n\n" + "\n".join(f"- {note}" for note in notes)

    data = {
        "status": job.status,
        "exit_code": job.exit_code,
        "stdout": stdout,
        "stderr": stderr,
        "pid": job.pid,
        "command": job.command,
        "elapsed_ms": elapsed_ms,
        "remaining_ms": remaining_ms,
        "wait_timed_out": wait_timed_out,
        "progress": progress,
        "follow": follow_entries,
        "cursor": {
            "stdout": job.cursor_stdout,
            "stderr": job.cursor_stderr,
            "stdout_total": job.stdout_total_lines,
            "stderr_total": job.stderr_total_lines,
        },
    }
    if wait_until:
        # Identify why the wait woke: the pattern and the matching line, so
        # the caller never has to re-scan the output to find out (#2197).
        data["wait_until"] = wait_until
        data["matched_line"] = milestone_line
    return ToolResult(text=text, data=data)


async def tool_shell_background_stop(ctx: "Context", job_id: str) -> ToolResult:
    """Terminate a background job."""
    log.info(f"[tool:shell_background_stop] job_id={job_id}")

    manager = _get_job_manager(ctx)
    job = await manager.stop(job_id)

    if job is None:
        return ToolResult(
            text=f"[error: job '{job_id}' not found]",
            data={"status": "error"},
        )

    stdout = "\n".join(job.stdout_buffer)
    stderr = "\n".join(job.stderr_buffer)

    return ToolResult(
        text=(f"Background job `{job_id}` stopped.\n- **Status:** {job.status}\n- **Exit code:** {job.exit_code}"),
        data={
            "status": job.status,
            "exit_code": job.exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "pid": job.pid,
            "command": job.command,
        },
    )


async def tool_shell_background_list(ctx: "Context") -> ToolResult:
    """List all background jobs for the current conversation."""
    log.info("[tool:shell_background_list]")

    manager = _get_job_manager(ctx)
    await manager.cleanup_expired()

    jobs = manager.list_jobs()
    # Unresolved pre-dispatch intents (#2212): jobs dispatched before a daemon
    # restart/crash that lost their supervisor. The in-memory manager cannot
    # know about them; the archive can. Jobs the manager still tracks are
    # excluded — their intent is superseded by live state.
    live_ids = {job.job_id for job in jobs}
    unknown_jobs = [j for j in _unresolved_intent_jobs(ctx) if j["job_id"] not in live_ids]

    if not jobs and not unknown_jobs:
        return ToolResult(text="No background jobs.", data={"jobs": []})

    now = time.monotonic()
    lines = [f"**Background jobs:** ({len(jobs) + len(unknown_jobs)})\n"]
    job_list = []
    for job in jobs:
        elapsed = now - job.started_at
        lines.append(f"- `{job.job_id}` — {job.status} | `{job.command[:50]}` | pid={job.pid} | elapsed={elapsed:.0f}s")
        job_list.append(
            {
                "job_id": job.job_id,
                "command": job.command,
                "status": job.status,
                "pid": job.pid,
                "elapsed_ms": int(elapsed * 1000),
            }
        )
    for entry in unknown_jobs:
        lines.append(
            f"- `{entry['job_id']}` — {JobStatus.UNKNOWN} | `{entry['command'][:50]}` | "
            "dispatched before a daemon restart; outcome unknown — do not blindly re-run"
        )
        job_list.append(
            {
                "job_id": entry["job_id"],
                "command": entry["command"],
                "status": JobStatus.UNKNOWN,
                "pid": 0,
                "elapsed_ms": None,
            }
        )

    widget = None
    if job_list:
        widget = WidgetRequest(
            widget_type="data_table",
            data={
                "caption": f"shell_background_list: {len(job_list)} job(s)",
                "columns": [
                    {"key": "job_id", "label": "Job ID"},
                    {"key": "status", "label": "Status"},
                    {"key": "command", "label": "Command"},
                    {"key": "pid", "label": "PID"},
                    {"key": "elapsed_ms", "label": "Elapsed (ms)"},
                ],
                "rows": job_list,
            },
            target="inline",
        )
    return ToolResult(
        text="\n".join(lines),
        data={"jobs": job_list},
        widget=widget,
    )


async def shutdown() -> None:
    """Stop every background job across all conversations (server shutdown).

    Called once at server shutdown by the loader (see docs/skills/overview.md).
    Idempotent: a second call finds no managers and does nothing.
    """
    for manager in list(_managers.values()):
        await manager.cleanup_all()
    # Clear the shared registry in place: rebinding _managers here (or in any
    # re-exporting module) would split the registry across module objects (#2271).
    _managers.clear()


# -- Registration -------------------------------------------------------------

TOOLS = {
    "shell_background_start": tool_shell_background_start,
    "shell_background_status": tool_shell_background_status,
    "shell_background_stop": tool_shell_background_stop,
    "shell_background_list": tool_shell_background_list,
}

TOOL_DEFINITIONS = [
    {
        "type": "function",
        "priority": "low",
        "timeout": None,
        "writes": True,
        "function": {
            "name": "shell_background_start",
            "description": (
                "Start a long-running command or background process (server, watcher, build, progress monitor). "
                "Returns immediately with a job_id. Use when a command runs longer than a few seconds. "
                "Use shell_background_status to monitor progress and check back on output, "
                "shell_background_stop to terminate. Pair with wait or schedule_turn to check status without "
                "busy-looping. REQUIRES USER CONFIRMATION unless the command matches an allow pattern. "
                "Jobs expire after config.background.default_max_lifetime_sec (default 1 hour); "
                "pass max_lifetime_sec to extend it, or 0 to disable expiry for unbounded runs. "
                "On expiry or stop, shell_background_status and the completion record keep the "
                "partial stdout/stderr captured before termination. Always fill `purpose` with what you are "
                "trying to accomplish; the security and auto-approval evaluators use it, and the "
                "user sees it on the confirmation prompt. If a command is denied with feedback, "
                "read it carefully and run the safer alternative. When the job delegates to worker "
                "subprocesses that write their own logs, pass follow_files so shell_background_status "
                "reports those files too, each with its own cursor."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "cwd": {
                        "type": "string",
                        "description": (
                            "Working directory, relative to the workspace root (or an absolute "
                            "path inside it). Defaults to the workspace root. An invalid path "
                            "fails before any process starts."
                        ),
                    },
                    "command": {
                        "type": "string",
                        "description": "The shell command to run in the background",
                    },
                    "max_lifetime_sec": {
                        "type": "number",
                        "description": (
                            "Maximum seconds before the job is terminated "
                            "(SIGTERM, then SIGKILL after 2s). Optional; defaults to "
                            "config.background.default_max_lifetime_sec (3600s). "
                            "Set 0 to disable expiry for runs whose duration you cannot "
                            "bound, such as a full test suite. Partial stdout/stderr is "
                            "kept in shell_background_status and the completion record."
                        ),
                    },
                    "purpose": {
                        "type": "string",
                        "description": (
                            "Brief explanation of what you intend to accomplish with this "
                            "command and why it is needed. Used by the security and "
                            "auto-approval evaluators, and shown to the user on confirmation."
                        ),
                    },
                    "completion_tail_lines": {
                        "type": "integer",
                        "description": (
                            "Number of trailing stdout/stderr lines to capture "
                            "in the archive record when the job exits. "
                            "Optional; default from config.background."
                            "default_completion_tail_lines; clamped to [0, 500]."
                        ),
                    },
                    "pin_sticky": {
                        "type": "boolean",
                        "description": (
                            "Stream the job's live output to the sticky slot "
                            "above the conversation controls (progress_tracker widget: "
                            "throttled updates while running, final "
                            "completed/failed state on exit). Use for long "
                            "jobs the user should watch instead of polling. "
                            "Optional; default false."
                        ),
                    },
                    "progress_parser": {
                        "type": "string",
                        # Preset list derived from ProgressParserPreset so the schema stays in sync (#1384).
                        "enum": [p.value for p in ProgressParserPreset],
                        "description": (
                            "Progress parser preset to derive live progress_tracker "
                            "updates from ordinary command output when pin_sticky is true. "
                            "Options: 'auto' (detects format, falls back to line counts), "
                            "'step' (e.g. [3/10], Step 3 of 10), 'percent' (e.g. 45%), "
                            "'pytest' (collected count, passed/failed counts), "
                            "or 'none' (raw line counting). Optional; default 'auto'."
                        ),
                    },
                    "follow_files": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Log files written by this job or by worker subprocesses it "
                            "delegates to (e.g. 'tmp/run/session-*.log'), as "
                            "workspace-relative paths or globs. Every path must resolve "
                            "inside the workspace; escapes are rejected before the process "
                            "starts. Files are resolved at start and followed for the job's "
                            "lifetime: shell_background_status reports each file's new "
                            "lines with its own server-owned cursor, so cursor='auto' "
                            "polls never overlap, and a glob that matches nothing yet is "
                            "re-resolved on each read so late-created files are still "
                            "followed. At most 5 files are followed; files are only read, "
                            "never written or deleted. Optional."
                        ),
                    },
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "priority": "low",
        "writes": False,
        "timeout": None,  # wait= can intentionally block past the default tool timeout
        "function": {
            "name": "shell_background_status",
            "description": (
                "Check the status and monitor progress of a background job or running build. "
                # Status list derived from JobStatus so the schema stays in sync (#1383).
                f"Returns {'/'.join(s.value for s in JobStatus)} status, exit code, and recent stdout/stderr. "
                "While the job runs, the default is its last 20 lines (tail_lines overrides); "
                "a finished job returns its full buffered output. "
                "Use wait to block until the job finishes or the timeout expires instead of "
                "guessing sleeps. Use wait_until=regex (with wait=N as a ceiling) to block "
                "until a newly appended output line matches a milestone, instead of polling "
                "in a wait loop. Use cursor='auto' for only the output since the previous "
                "cursor read in this conversation: the cursor is server-owned, the completion "
                "read returns everything unread, and a gap is reported instead of silently "
                "dropping lines. from_start=true re-reads the whole buffer and leaves the "
                "cursor untouched. Jobs started with follow_files also report each followed "
                "file's new lines here, with per-file cursors (#2199)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "job_id": {
                        "type": "string",
                        "description": "Job ID from shell_background_start",
                    },
                    "wait": {
                        "type": "number",
                        "description": (
                            "Seconds to block waiting for the job to leave running. "
                            "Returns immediately when it finishes. Optional; default 0 "
                            "(do not block). Negative values are rejected. Required "
                            "(> 0) with wait_until, as that wait's timeout ceiling."
                        ),
                    },
                    "wait_until": {
                        "type": "string",
                        "description": (
                            "Regex milestone to wait for: blocks until a line appended "
                            "after this call starts matches it, or wait seconds elapse "
                            "(whichever first). Only lines appended after the call "
                            "starts are scanned, so milestone text already in the "
                            "buffer never matches. On a match the result carries "
                            "matched_line and wait_until, and the job keeps running — "
                            "the completion wake still fires. Requires wait > 0; an "
                            "invalid regex is rejected."
                        ),
                    },
                    "cursor": {
                        "type": "string",
                        "enum": ["auto"],
                        "description": (
                            "Set to 'auto' to return only stdout/stderr lines since this "
                            "conversation's previous cursor read. The server owns the "
                            "position. A finished job's next cursor read returns "
                            "everything unread."
                        ),
                    },
                    "from_start": {
                        "type": "boolean",
                        "description": (
                            "Re-read the entire buffered output instead of the cursor "
                            "delta. Does not advance the cursor. Mutually exclusive "
                            "with cursor='auto'. Optional; default false."
                        ),
                    },
                    "tail_lines": {
                        "type": "integer",
                        "description": (
                            "Number of trailing buffered lines to return while the job "
                            "is still running (default 20, max 500). Ignored for a "
                            "finished job and for cursor='auto'. Optional."
                        ),
                    },
                },
                "required": ["job_id"],
            },
        },
    },
    {
        "type": "function",
        "priority": "low",
        "writes": True,
        "function": {
            "name": "shell_background_stop",
            "description": (
                "Terminate a background job. Sends SIGTERM, then SIGKILL after "
                "2 seconds if the process is still alive. Returns final output."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "job_id": {
                        "type": "string",
                        "description": "Job ID to stop",
                    },
                },
                "required": ["job_id"],
            },
        },
    },
    {
        "type": "function",
        "priority": "low",
        "writes": False,
        "function": {
            "name": "shell_background_list",
            "description": (
                "List all background jobs for the current conversation. "
                "Shows job ID, command, status, PID, and elapsed time."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
]
