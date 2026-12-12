"""Shared polling loop and task preamble utilities."""

import asyncio
import logging
import re

log = logging.getLogger(__name__)

# Interval parsing: 30m, 1h, 1h30m, or plain seconds
_INTERVAL_RE = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?$")


def parse_interval(value: str) -> int | None:
    """Parse a time interval string into seconds.

    Supports: "30m", "1h", "1h30m", "90" (plain seconds).
    Returns None if disabled ("", "0") or invalid.
    """
    value = value.strip()
    if not value or value == "0":
        return None

    # Try plain integer (seconds)
    if value.isdigit():
        n = int(value)
        return n if n > 0 else None

    match = _INTERVAL_RE.match(value)
    if not match:
        log.warning(f"Invalid interval: {value!r}")
        return None

    hours = int(match.group(1) or 0)
    minutes = int(match.group(2) or 0)
    total = hours * 3600 + minutes * 60
    return total if total > 0 else None


async def run_polling_loop(
    interval: int | float,
    shutdown_event,
    on_tick,
    label: str = "poll",
):
    """Run a polling loop that calls on_tick every `interval` seconds.

    - Waits for shutdown_event between ticks (clean cancel).
    - Logs and continues on tick failure.
    """
    while not shutdown_event.is_set():
        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=interval)
            break  # shutdown signaled
        except asyncio.TimeoutError:
            pass  # normal — time to check

        if shutdown_event.is_set():
            break

        try:
            await on_tick()
        except Exception as e:
            log.error(f"{label}: tick failed: {e}", exc_info=True)


def build_task_preamble(task_type: str, task_name: str = "") -> str:
    """Produce the common instruction text for scheduled tasks.

    Scheduled tasks use ``HEARTBEAT_OK`` as a quiet-cycle signal consumed by
    ``sentinels.is_heartbeat_ok()``: they pick between a tidy "HEARTBEAT_OK"
    log line and a response-preview log line with it. The name outlives the
    heartbeat timer that originally owned it (#2350).

    Per #362 we want scheduled archives to always end with real narrative
    (not bare tokens) for retrospective tools like ``!newsletter``. So the
    preamble requires a narrative summary AND allows ``HEARTBEAT_OK``
    as a leading marker when the cycle was quiet. The marker goes first so
    ``is_heartbeat_ok()`` still detects quiet cycles reliably.

    Args:
        task_type: e.g. "scheduled task".
        task_name: optional task name included in the preamble.
    """
    name_clause = f': "{task_name}"' if task_name else ""
    closing = (
        "End your turn with a short narrative summary of what you did "
        "this cycle. If the cycle was quiet — nothing notable "
        "happened, no changes made — begin your summary with "
        "HEARTBEAT_OK on its own line, followed by a brief note "
        "saying why. Otherwise, just describe the actual activity.\n"
    )
    return (
        f"You are running a {task_type}{name_clause}.\n"
        "Execute the following task and report your findings.\n"
        f"{closing}"
        "Prefer workspace tools (workspace_read, workspace_write, "
        "workspace_list) over shell commands.\n\n"
    )
