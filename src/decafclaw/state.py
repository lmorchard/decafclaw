"""Lifecycle state announcements.

DecafClaw appends one line per lifecycle transition to ``state.jsonl`` so an
observer can hold expectations about what the daemon is doing *right now*
rather than inferring it from side effects.

The daemon does not know who reads this file. It announces; anything may
listen. See ``docs/specs/state-jsonl.md`` for the design and the watchdog
contract.

Writes are fail-open. A full disk, a read-only home, or a missing directory
logs and continues: the daemon outranks its own instrumentation, and a state
file must never be the reason a turn fails.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path

log = logging.getLogger(__name__)

#: Rotation cap. Arbitrary by admission: we cannot predict what will prove
#: useful in a diagnosis, so we keep "probably everything, but bounded".
MAX_BYTES = 1 * 1024 * 1024

#: Seconds from process start to ready; set by the runner at the ready boundary.
_process_started: float | None = None

#: Wall-clock instant the stop began, so `exiting` can report `stop_s`.
#: Recorded as a field of the `stopping` announcement rather than threaded
#: through call signatures — the runner's shutdown path already spans several
#: functions, and the module is the natural single owner of lifecycle timing.
_stopping_at: float | None = None


def default_path() -> Path:
    """Location of the state log, honouring XDG and a test override."""
    override = os.environ.get("DECAFCLAW_STATE_FILE")
    if override:
        return Path(override)
    state_home = os.environ.get("XDG_STATE_HOME") or "~/.local/state"
    return Path(os.path.expanduser(state_home)) / "decafclaw" / "state.jsonl"


def mark_process_start() -> None:
    """Record the process start instant for ``startup_s``.

    Called as early as the entry point can manage, so the number reflects real
    startup cost rather than only the work after ``run_all`` begins. See
    §12.1 of the spec for what this deliberately does not cover.
    """
    global _process_started
    _process_started = time.monotonic()


def _rotate(path: Path) -> None:
    """Rename to `.1` (replacing any prior) when the cap is exceeded."""
    rotated = path.with_suffix(path.suffix + ".1")
    try:
        os.replace(str(path), str(rotated))
    except OSError as exc:
        log.warning("state: could not rotate %s: %s", path, exc)


def announce(state: str, **fields: object) -> None:
    """Append one lifecycle claim. Never raises.

    `state` is one of `starting`, `ready`, `stopping`, `exiting`, `exited`.
    Extra fields are merged into the record (e.g. `startup_s`, `reason`).
    """
    global _stopping_at
    if state == "stopping" and _stopping_at is None:
        _stopping_at = time.time()

    record: dict[str, object] = {"state": state, "t": time.time(), "pid": os.getpid()}
    record.update(fields)

    path = default_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size >= MAX_BYTES:
            _rotate(path)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
    except (OSError, TypeError, ValueError) as exc:
        # Fail-open, deliberately. A state file that cannot be written is worth
        # a log line, not a failed startup or a crash mid-shutdown.
        log.warning("state: could not announce %r: %s", state, exc)


def stopping_at() -> float | None:
    """The instant the stop began, or None if it never did."""
    return _stopping_at


def announce_ready() -> None:
    """Announce readiness, including how long startup took."""
    if _process_started is None:
        announce("ready")
        return
    announce("ready", startup_s=round(time.monotonic() - _process_started, 3))


def announce_exiting(stopping_at: float | None = None) -> float | None:
    """Announce that teardown finished, reporting the drain duration.

    Returns the `stop_s` recorded, or None when the stopping instant is
    unknown. This is the number the stuck-handler incident lacked: without it,
    "the upgrade never restarted" says nothing about how close the drain was to
    its budget.
    """
    stop_s = None
    if stopping_at is not None:
        stop_s = round(time.time() - stopping_at, 3)
    announce("exiting", stop_s=stop_s)
    return stop_s


#: Interval for the `alive` claim. The spec (§5) originally said "a live daemon
#: has no reason to go quiet" — which was only true if something appends
#: periodically, and nothing did. A daemon between lifecycle boundaries is
#: silent *by design*, so staleness then fired on every daemon older than the
#: threshold. This heartbeat is what makes "quiet" mean "stopped". Observed
#: live: `ready` was announced once and the file held two lines, so a 60s
#: stale_after squawked on a perfectly healthy process.
DEFAULT_HEARTBEAT_SECONDS = 30.0


async def run_heartbeat(interval: float = DEFAULT_HEARTBEAT_SECONDS, stop: asyncio.Event | None = None) -> None:
    """Append an `alive` claim every `interval` until stopped.

    Owned here rather than borrowed from the task heartbeat: that subsystem's
    schedule is the agent's business, and coupling the state channel to it would
    make the watchdog's signal depend on whether a heartbeat cycle is enabled.

    `stop` is required in practice — with None the loop runs forever, which is
    only ever correct if the caller is about to cancel it. The parameter stays
    optional for callers that manage cancellation themselves, but every real
    caller passes the shutdown event.
    """
    while not (stop is not None and stop.is_set()):
        announce("alive")
        if stop is None:
            await asyncio.sleep(interval)
            continue
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except (TimeoutError, asyncio.TimeoutError):
            continue
