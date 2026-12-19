"""Typed run-mode trust dial for unattended work (#2167, #2653, #2656).

This module declares the three-position autonomy dial (``auto`` /
``supervised`` / ``manual``), its documented default, the parsing helpers,
the predicates later consumers will gate on, the transition telemetry
sidecar (#2656), and the per-pipeline / per-skill override resolution
(#2654). Config loading, the CLI, and the config watcher read the global
value; :func:`resolve_run_mode` resolves the effective mode for scheduled
turns (pipeline override > most restrictive skill override > global
default) and the schedules API reports it. Dispatch gating still lands in
a later slice — resolution alone does not change what runs.
"""

import json
import logging
import os
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from .config import Config
    from .schedules import ScheduleTask
    from .skills import SkillInfo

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


MODE_RESTRICTIVENESS: dict[str, int] = {
    RunMode.AUTO.value: 0,
    RunMode.SUPERVISED.value: 1,
    RunMode.MANUAL.value: 2,
}
"""Rank of each mode by restrictiveness (higher = stricter).

`manual` beats `supervised`, and `supervised` beats `auto` — the ordering
:func:`most_restrictive` uses when several skills each declare an override
on one scheduled turn.
"""


def most_restrictive(modes: "Iterable[str]") -> str:
    """The strictest of ``modes``; :data:`DEFAULT_RUN_MODE` when none are valid.

    Unknown values are ignored rather than raising — every parse path in
    this module degrades instead of crashing, and an empty or all-invalid
    input must not invent a stricter mode than was declared.
    """
    valid = [m for m in modes if isinstance(m, str) and m in MODE_RESTRICTIVENESS]
    if not valid:
        return DEFAULT_RUN_MODE
    return max(valid, key=lambda m: MODE_RESTRICTIVENESS[m])


def _normalized_override(raw: object, *, context: str = "") -> str:
    """Normalize an optional override value to ``""`` (inherit) or a mode value.

    Empty/absent values are inherit and never warn — an unset override is
    not an error. A non-empty invalid value warns through
    :func:`parse_run_mode` and degrades to ``""`` so the caller inherits
    the next level instead of rejecting the schedule or the skill.
    """
    if not isinstance(raw, str) or not raw.strip():
        return ""
    parsed = parse_run_mode(raw, context=context)
    return parsed.value if parsed is not None else ""


def task_run_mode(config: "Config", task: "ScheduleTask") -> str:
    """The pipeline's run-mode override, normalized; ``""`` when inheriting.

    Reads ``task.run_mode`` (the schedule file's ``run-mode`` frontmatter).
    An invalid non-empty value warns and behaves as absent — it never
    rejects the schedule.
    """
    return _normalized_override(task.run_mode, context=f"schedule {task.name!r}")


def skill_run_mode(config: "Config", skill: "SkillInfo") -> str:
    """The skill's run-mode override, normalized; ``""`` when inheriting.

    Reads ``skill.run_mode`` (the SKILL.md ``run-mode`` frontmatter). An
    invalid non-empty value warns and behaves as absent — it never rejects
    the skill. This is a declaration, not a capability grant: trust tiers
    are unchanged (see ``skills.grants_capability``).
    """
    return _normalized_override(skill.run_mode, context=f"skill {skill.name!r}")


def resolve_run_mode(
    config: "Config",
    *,
    task: "ScheduleTask | None" = None,
    skill: "SkillInfo | None" = None,
    skills: "Sequence[SkillInfo] | None" = None,
) -> str:
    """The effective run mode for a scheduled turn, highest precedence first.

    1. The pipeline override (``task.run_mode``) when valid.
    2. The most restrictive skill override among ``skill``/``skills``
       (:func:`most_restrictive`) when any is valid.
    3. The global default (:func:`global_run_mode`, falling back to
       :data:`DEFAULT_RUN_MODE`).

    Invalid overrides warn and behave as absent, so resolution falls
    through to the next level. Returns the mode's string value.
    """
    if task is not None:
        override = task_run_mode(config, task)
        if override:
            return override
    candidates: list["SkillInfo"] = []
    if skill is not None:
        candidates.append(skill)
    if skills:
        candidates.extend(skills)
    modes = [m for m in (skill_run_mode(config, s) for s in candidates) if m]
    if modes:
        return most_restrictive(modes)
    return global_run_mode(config).value


def run_mode_prompt_block(mode: str) -> str:
    """The ``<run_mode>`` prompt block for an effective run mode.

    Silent for ``auto`` — the pre-dial behavior needs no declaration — and
    explicit for ``supervised`` and ``manual`` so a scheduled turn knows
    the autonomy it operates under. Unknown values return ``""`` rather
    than risk injecting a misleading instruction.
    """
    if mode == RunMode.SUPERVISED:
        return (
            "<run_mode>supervised</run_mode>\n\n"
            "This turn runs in supervised mode: plan, code, and test "
            "autonomously, but landing or merging requires an operator "
            "barrier — present the result for review instead of landing it.\n\n"
        )
    if mode == RunMode.MANUAL:
        return (
            "<run_mode>manual</run_mode>\n\n"
            "This turn runs in manual mode: produce the work product for "
            "operator review; nothing runs unattended on your behalf.\n\n"
        )
    return ""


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
