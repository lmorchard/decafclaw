"""Typed run-mode trust dial for unattended work (#2167, #2653, #2656).

This module declares the three-position autonomy dial (``auto`` /
``supervised`` / ``manual``), its documented default, the parsing helpers,
the predicates later consumers will gate on, and the transition telemetry
sidecar (#2656). Nothing outside config loading, the CLI, and the config
watcher reads the value yet — schedule dispatch and the schedules API
behave exactly as before.
"""

import json
import logging
import os
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import Config

log = logging.getLogger(__name__)


class RunMode(StrEnum):
    """How much autonomy unattended work gets.

    - ``AUTO``: the behavior that predates #2167 — schedules dispatch
      themselves and pipelines may land work when gates pass.
    - ``SUPERVISED``: autonomous planning, coding, and testing, but landing
      or merging requires an operator barrier (enforced by a later slice;
      this value alone declares the expectation).
    - ``MANUAL``: nothing runs unattended.
    """

    AUTO = "auto"
    SUPERVISED = "supervised"
    MANUAL = "manual"


VALID_RUN_MODES: tuple[str, ...] = tuple(member.value for member in RunMode)

DEFAULT_RUN_MODE = RunMode.AUTO.value
"""Default run mode.

``auto`` is the default because it preserves the behavior that predates
#2167: schedules dispatch themselves and pipelines may land work when gates
pass. Operators who want a stricter dial opt in via ``run_mode`` in
config.json or the ``DECAFCLAW_RUN_MODE`` / ``RUN_MODE`` environment
variables.
"""


class RunModeError(ValueError):
    """A run-mode value outside :data:`VALID_RUN_MODES`.

    The message names the offending value and every valid mode so callers
    can surface it to operators verbatim. Reserved for strict consumers;
    :func:`parse_run_mode` degrades to ``None`` (with a warning) instead of
    raising, so a typo never crashes config loading.
    """

    def __init__(self, raw: object = None) -> None:
        detail = f" {raw!r}" if raw is not None else ""
        super().__init__(f"Invalid run mode{detail}; expected one of: {', '.join(VALID_RUN_MODES)}")


def _invalid_message(raw: object, context: str) -> str:
    where = f" for {context}" if context else ""
    return f"Invalid run mode{where}: {raw!r}; expected one of {', '.join(VALID_RUN_MODES)}"


def parse_run_mode(raw: object, *, context: str = "") -> RunMode | None:
    """Parse a raw value into a :class:`RunMode`, or ``None`` when unusable.

    Normalizes case and surrounding whitespace. Non-strings (including
    ``None``) and unknown values log a warning naming the valid modes and
    return ``None``, so a typo degrades to the caller's inherited default
    instead of crashing config loading. ``context`` (e.g. the config key or
    env var the value came from) is included in the warning when given.
    """
    if not isinstance(raw, str):
        log.warning("%s", _invalid_message(raw, context))
        return None
    try:
        return RunMode(raw.strip().lower())
    except ValueError:
        log.warning("%s", _invalid_message(raw, context))
        return None


def global_run_mode(config: "Config") -> RunMode:
    """Resolve the operator's trust dial from ``config.run_mode``.

    Falls back to :data:`DEFAULT_RUN_MODE` when the value is invalid or
    absent, warning through ``logging`` — a typo degrades, never crashes.
    """
    parsed = parse_run_mode(config.run_mode, context="run_mode")
    if parsed is None:
        return RunMode(DEFAULT_RUN_MODE)
    return parsed


def auto_dispatches(mode: RunMode) -> bool:
    """True unless ``mode`` is ``manual`` — manual is the only non-dispatching mode."""
    return mode != RunMode.MANUAL


def landing_requires_confirmation(mode: RunMode) -> bool:
    """True only for ``supervised`` — landing or merging needs an operator barrier there."""
    return mode == RunMode.SUPERVISED


def transition_path(config: "Config") -> Path:
    """The append-only run-mode transition log for this agent.

    Lives under the agent workspace at ``telemetry/run_mode.jsonl``, beside
    the other workspace telemetry sidecars.
    """
    return Path(config.workspace_path) / "telemetry" / "run_mode.jsonl"


def record_transition(config: "Config", previous: object, current: object, *, trigger: str) -> None:
    """Append one JSON line recording a run-mode change. Never raises.

    The record carries ``timestamp`` (ISO-8601 UTC), ``previous``,
    ``current``, ``trigger`` (e.g. ``config-reload``), and ``pid``. Writes
    are fail-open: an ``OSError`` or a serialization error logs a warning
    and the record is dropped. Telemetry must never break a reload.
    """
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "previous": previous,
        "current": current,
        "trigger": trigger,
        "pid": os.getpid(),
    }
    try:
        line = json.dumps(record)
        path = transition_path(config)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except (OSError, TypeError, ValueError) as exc:
        log.warning("run_mode: could not record transition: %s", exc)
