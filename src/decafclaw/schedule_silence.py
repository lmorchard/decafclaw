"""Silence detection and dead-man monitoring for scheduled tasks (#958).

A scheduled task can fail silently: it keeps firing on schedule and keeps
answering ``HEARTBEAT_OK``, yet stops producing meaningful output — the
upstream source went stale, the condition is always empty, the artifact
never appears again. Nothing errors, so nothing alerts.

This module tracks per-task quiet cycles and emits a high-priority stall
alert once a task's own declared thresholds are exceeded:

- ``deadman`` — a duration (e.g. ``48h``): the maximum allowed interval
  between *productive* (non-quiet) runs. When the interval is exceeded the
  task is stalled; the alert repeats every ``deadman`` seconds while the
  task stays stalled.
- ``quiet-streak`` — a count: alert on the Nth consecutive quiet cycle
  (and again on every subsequent multiple of N, so a permanently stalled
  task keeps a periodic reminder without spamming every cycle).

State persists as human-readable JSON under ``workspace/.schedule_silence/``
(the same pattern as ``.schedule_last_run/``), so streaks survive restarts
and a human can inspect them. Tracking is fail-open: a tracking failure
must never break the scheduled turn that triggered it.

Note: in-process detection can only fire when a task actually runs. A
scheduler that dies entirely produces no runs to evaluate — that failure
mode needs external dead-man monitoring (systemd, healthchecks.io).
"""

import dataclasses
import json
import logging
import time
from dataclasses import dataclass, field

log = logging.getLogger(__name__)


@dataclass
class SilenceState:
    """Per-task silence-tracking state, persisted as JSON.

    Timestamps are wall-clock seconds (``time.time()``) so they survive
    restarts and stay comparable across processes.
    """

    first_seen_at: float = 0.0
    last_quiet_at: float = 0.0
    last_productive_at: float = 0.0
    consecutive_quiet: int = 0
    quiet_runs: int = 0
    productive_runs: int = 0
    last_stall_alert_at: float = 0.0


@dataclass
class StallAlert:
    """A stall condition detected for a task; the caller emits the notification."""

    task_name: str
    reasons: tuple[str, ...]
    state: SilenceState = field(default_factory=SilenceState)


def _silence_path(config, task_name: str):
    base = config.workspace_path / ".schedule_silence"
    # Function-level import: schedules owns task naming and must not be
    # imported at module level here while schedules imports this module.
    from .schedules import _safe_task_name

    path = (base / f"{_safe_task_name(task_name)}.json").resolve()
    if not str(path).startswith(str(base.resolve())):
        raise ValueError(f"Task name resolves outside silence directory: {task_name!r}")
    return path


def read_silence_state(config, task_name: str) -> SilenceState:
    """Read a task's silence state. Missing/corrupt files yield defaults."""
    path = _silence_path(config, task_name)
    try:
        if path.exists():
            data = json.loads(path.read_text())
            known = {f.name for f in dataclasses.fields(SilenceState)}
            return SilenceState(**{k: v for k, v in data.items() if k in known})
    except (json.JSONDecodeError, OSError, TypeError, ValueError) as e:
        log.warning("Silence state for %r unreadable, using defaults: %s", task_name, e)
    return SilenceState()


def write_silence_state(config, task_name: str, state: SilenceState) -> None:
    """Persist a task's silence state as readable JSON."""
    path = _silence_path(config, task_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dataclasses.asdict(state), indent=2))


def evaluate_stall(
    state: SilenceState,
    *,
    deadman_sec: float = 0.0,
    quiet_streak: int = 0,
    now: float | None = None,
) -> tuple[str, ...]:
    """Pure stall decision: return human-readable reasons, empty when healthy.

    - Streak rule: fires on the ``quiet_streak``-th consecutive quiet cycle
      and on every subsequent multiple (N, 2N, 3N, …), so a permanently
      stalled task re-alerts periodically without alerting every cycle.
    - Dead-man rule: fires when the interval since the last productive run
      (or, if never productive, since first seen) reaches ``deadman_sec``.
      Re-alerts are throttled to one per ``deadman_sec`` via
      ``state.last_stall_alert_at``.
    """
    now = time.time() if now is None else now
    reasons: list[str] = []

    if quiet_streak > 0 and state.consecutive_quiet >= quiet_streak:
        overshoot = state.consecutive_quiet - quiet_streak
        if overshoot % quiet_streak == 0:
            reasons.append(
                f"{state.consecutive_quiet} consecutive quiet cycles "
                f"(threshold {quiet_streak}) — last quiet: {state.last_quiet_at:.0f}"
            )

    if deadman_sec > 0:
        baseline = state.last_productive_at if state.last_productive_at > 0 else state.first_seen_at
        if baseline > 0 and now - baseline >= deadman_sec:
            if state.last_stall_alert_at <= 0 or now - state.last_stall_alert_at >= deadman_sec:
                reasons.append(f"no productive output for {now - baseline:.0f}s (deadman threshold {deadman_sec:.0f}s)")

    return tuple(reasons)


def record_run(
    config,
    task_name: str,
    *,
    ok: bool,
    deadman_sec: float = 0.0,
    quiet_streak: int = 0,
    now: float | None = None,
) -> StallAlert | None:
    """Record one scheduled run and return a :class:`StallAlert` when stalled.

    ``ok`` follows the heartbeat convention: ``True`` = quiet cycle
    (``HEARTBEAT_OK`` / ``heartbeat_status(status="quiet")``), ``False`` =
    the task reported something (including errors — a loud error is not
    silence). Quiet runs increment the streak; productive runs reset it and
    move the dead-man baseline. The caller owns notification emission; this
    function only decides and persists.
    """
    now = time.time() if now is None else now
    state = read_silence_state(config, task_name)
    if state.first_seen_at <= 0:
        state.first_seen_at = now

    if ok:
        state.consecutive_quiet += 1
        state.last_quiet_at = now
        state.quiet_runs += 1
    else:
        state.consecutive_quiet = 0
        state.last_productive_at = now
        state.productive_runs += 1

    write_silence_state(config, task_name, state)

    reasons = evaluate_stall(state, deadman_sec=deadman_sec, quiet_streak=quiet_streak, now=now)
    if reasons:
        state.last_stall_alert_at = now
        write_silence_state(config, task_name, state)
        return StallAlert(task_name=task_name, reasons=reasons, state=state)
    return None
