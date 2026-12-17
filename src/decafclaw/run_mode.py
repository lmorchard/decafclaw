"""First-class autonomy run modes (#2167) — the operator trust dial.

Unattended pipelines (overnight burndowns, issue building, repository
maintenance) get one explicit operational setting: how much autonomy the
operator grants.

- ``auto`` — schedule automatically, dispatch automatically, land/merge
  automatically when test gates pass. The pre-#2167 behavior, and the default.
- ``supervised`` — schedule and dispatch automatically and run test gates,
  but landing/merging pauses at an operator review barrier: an unattended
  turn never merges to main without explicit operator confirmation.
- ``manual`` — nothing runs unattended. The schedule timer never auto-dispatches;
  the operator triggers each run (Web UI "Run now", ``POST /api/schedules/{name}/run``).

The contract lives here as pure data plus predicates so every consumer — the
schedule timer, scheduled-turn prompt assembly, the config CLI, the Web UI,
and external pipeline tools — reads the same dial instead of reimplementing
it. Resolution precedence (highest first):

1. Per-pipeline override: the ``run-mode`` frontmatter key on a schedule
   file (skills schedule themselves through their ``SCHEDULE.md`` sidecar,
   so this is also the per-skill override; admin overlays can override any
   skill schedule).
2. Global default: ``run_mode`` in ``config.json`` (env: ``DECAFCLAW_RUN_MODE``,
   then ``RUN_MODE``), settable at runtime with ``decafclaw mode set <mode>``.
3. :data:`DEFAULT_RUN_MODE`.

Mode transitions are recorded in session telemetry: the ``ready`` lifecycle
announcement carries ``run_mode`` (see ``state.py``), and an in-place change
applied by the config watcher appends a record to the fail-open
``workspace/telemetry/run_mode.jsonl`` sidecar (:func:`record_transition`).
"""

from __future__ import annotations

import json
import logging
import os
import time
from enum import StrEnum
from pathlib import Path

log = logging.getLogger(__name__)


class RunMode(StrEnum):
    """The three-position autonomy trust dial."""

    AUTO = "auto"
    SUPERVISED = "supervised"
    MANUAL = "manual"


#: Valid mode strings, in dial order. Single source for validation and UI lists.
VALID_RUN_MODES: tuple[str, ...] = tuple(mode.value for mode in RunMode)

#: The mode in effect when nothing is configured — full autonomy, the
#: pre-#2167 behavior.
DEFAULT_RUN_MODE = RunMode.AUTO.value


class RunModeError(ValueError):
    """Raised when a mode string is not one of :data:`VALID_RUN_MODES`."""

    def __init__(self, value: str) -> None:
        super().__init__(f"invalid run mode {value!r}; expected one of {', '.join(VALID_RUN_MODES)}")
        self.value = value


def parse_run_mode(raw: object, *, context: str = "") -> RunMode | None:
    """Normalize and validate a mode string.

    Returns ``None`` (with a warning) for anything outside
    :data:`VALID_RUN_MODES`, so a typo'd value degrades to the inherited
    default instead of crashing a schedule file or a config load.
    ``context`` names the source (file, env var) in the warning.
    """
    if not isinstance(raw, str):
        if raw is not None:
            log.warning("%s: run mode must be a string, got %s; ignoring", context or "run mode", type(raw).__name__)
        return None
    normalized = raw.strip().lower()
    for mode in RunMode:
        if normalized == mode.value:
            return mode
    log.warning("%s: %s; ignoring", context or "run mode", RunModeError(normalized))
    return None


def global_run_mode(config) -> RunMode:
    """The configured global mode, falling back to :data:`DEFAULT_RUN_MODE`.

    Reads ``config.run_mode``; an invalid value warns and falls back rather
    than failing the caller (a misconfigured dial must not take the timer down).
    """
    mode = parse_run_mode(getattr(config, "run_mode", ""), context="config.run_mode")
    if mode is None:
        return RunMode(DEFAULT_RUN_MODE)
    return mode


def task_run_mode(config, task) -> RunMode:
    """The effective mode for one schedule task.

    The task's own ``run_mode`` override wins when set and valid; otherwise
    the global :func:`global_run_mode` applies.
    """
    override = parse_run_mode(getattr(task, "run_mode", ""), context=f"schedule {getattr(task, 'name', '?')!r}")
    if override is not None:
        return override
    return global_run_mode(config)


def auto_dispatches(mode: RunMode) -> bool:
    """True when the timer may launch this mode's tasks on its own.

    ``manual`` is the only False: nothing runs unattended, and the operator
    triggers runs through the manual-run endpoint.
    """
    return mode is not RunMode.MANUAL


def landing_requires_confirmation(mode: RunMode) -> bool:
    """True when landing/merging pauses at an operator review barrier.

    ``supervised`` is the only True: autonomous work proceeds in isolated
    branches/worktrees, but merging to main needs explicit operator
    confirmation.
    """
    return mode is RunMode.SUPERVISED


def run_mode_prompt_block(mode: RunMode) -> str:
    """The ``<run_mode>`` prompt section for unattended turns, or ``""``.

    Scheduled turns carry their trust dial so the agent knows the contract
    it is operating under. ``auto`` is the silent default (no injection);
    ``supervised`` tells the agent that landing requires operator
    confirmation; ``manual`` marks a manually-triggered run as attended.
    """
    if mode is RunMode.SUPERVISED:
        return (
            "<run_mode>\n"
            "supervised — this turn runs unattended under an operator trust dial.\n"
            "You may plan, code, and test autonomously in an isolated branch or worktree.\n"
            "Do NOT merge, land, or push to main without explicit operator confirmation:\n"
            "prepare the branch, pass the test gates, then stop and ask the operator for\n"
            "review (finish your response with the review request, or use the ask mechanism).\n"
            "</run_mode>\n\n"
        )
    if mode is RunMode.MANUAL:
        return (
            "<run_mode>\n"
            "manual — this run was triggered explicitly by the operator; nothing here runs\n"
            "unattended. Do not schedule follow-up autonomous work.\n"
            "</run_mode>\n\n"
        )
    return ""


def transition_path(config) -> Path:
    """Path of the mode-transition telemetry sidecar (workspace-relative)."""
    return Path(config.workspace_path) / "telemetry" / "run_mode.jsonl"


def record_transition(config, previous: str, current: str, *, trigger: str) -> None:
    """Append one mode transition to ``workspace/telemetry/run_mode.jsonl``.

    Fail-open like every telemetry sidecar: a write that raises is logged and
    dropped, never propagated — telemetry must not break a reload or a turn.
    """
    record = {
        "t": time.time(),
        "previous": previous,
        "current": current,
        "trigger": trigger,
        "pid": os.getpid(),
    }
    try:
        path = transition_path(config)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
    except (OSError, TypeError, ValueError) as exc:
        log.warning("run_mode: could not record transition %s -> %s: %s", previous, current, exc)
