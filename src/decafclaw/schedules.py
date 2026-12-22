"""Scheduled tasks — cron-style task files with per-task scheduling."""

import asyncio
import html
import logging
import math
import os
import re
import sys
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

import yaml
from croniter import croniter

from . import vault_history
from .mise import STATUS_OK, STATUS_RIPE, MiseSnapshot, collect_mise
from .run_mode import (
    VALID_RUN_MODES,
    _normalized_override,
    parse_run_mode,
    resolve_run_mode,
    run_mode_prompt_block,
)
from .schedule_stages import (
    DEFAULT_STAGE_CONCURRENCY,
    RUNTIME_LOCAL,
    Stage,
    StageFailure,
    get_stage_runtime,
    parse_stages,
    run_stage_pipeline,
    stage_do,
    stage_group,
    stage_prompt,
    stage_runtime,
    stage_with,
    stages_to_frontmatter,
    validate_stages_patch,
)
from .schedule_triggers import (
    TriggerDecision,
    cooldown_elapsed,
    evaluate_trigger,
    is_cron_expression,
    parse_duration,
    parse_trigger,
    semantic_condition,
)
from .skills import (
    _BUNDLED_SKILLS_DIR,
    _iter_skill_dirs,
    _parse_allowed_tools,
    _resolve_extra_skill_paths,
    _split_frontmatter,
    grants_capability,
    grants_schedule_capability,
    substitute_skill_placeholders,
)

if TYPE_CHECKING:
    from decafclaw.context import Context
    from decafclaw.mise import MiseSnapshot

log = logging.getLogger(__name__)

# Every source tier `discover_schedules` can assign. Declared in one place
# so the trust classification below can be checked for completeness.
SCHEDULE_TIERS = ("admin", "workspace", "bundled", "extra")

# Tiers whose frontmatter may GRANT capability — pre-approve tools, shell
# patterns, or email recipients. An allowlist, not a denylist: an
# unrecognized tier gets no pre-approval, because a security gate must
# fail closed.
#
# `workspace` is excluded because `workspace/schedules/*.md` is
# agent-writable by design, so an agent could otherwise approve its own
# shell commands (#731). `extra` (contrib) is excluded as defense in
# depth — it is force-disabled at discovery today, and a user opts in by
# copying the file to the admin dir, which makes its source `admin`.
#
# `web/static/components/schedule-metadata.js` hard-codes the same pair in
# `#renderPermissionsNote` to decide whether to show the "does not
# pre-approve at this tier" note. That copy is display-only — this set is
# the sole enforcement point — but the two must not drift, or the UI will
# promise pre-approval a run won't honour. Change one, change the other.
#
# Distinct from `skills.SKILL_CAPABILITY_TIERS`, which DOES include `extra`.
# The two describe different objects: this set is about a schedule's
# `task.source`, that one is about a skill's `trust_tier`. Excluding `extra`
# is free here (see above) but would break contrib skills there, since
# `extra` is where they live. Don't collapse them into one constant — see the
# comment on `SKILL_CAPABILITY_TIERS` for the full reasoning.
_PREAPPROVAL_TIERS = frozenset({"admin", "bundled"})

# Not read by any runtime gate — `trusted = task.source in _PREAPPROVAL_TIERS`
# is the only check that matters, and it's an allowlist on purpose (see
# above). This set exists solely so a new tier can't be added to
# SCHEDULE_TIERS without its trust being decided: see
# tests/test_schedule_tier_trust.py, whose completeness guard would go
# false-negative (fail-open) if this were consulted anywhere production
# code runs.
_UNTRUSTED_TIERS = frozenset({"workspace", "extra"})


@dataclass
class ScheduleTask:
    """A parsed schedule file."""

    name: str
    schedule: str  # 5-field cron expression
    body: str
    source: str  # "admin" | "workspace" | "bundled" | "extra"
    path: Path
    channel: str = ""
    enabled: bool = True
    model: str = ""  # named model config, empty = default
    # Per-pipeline run-mode override (#2654): "auto" / "supervised" /
    # "manual", empty = inherit (skill overrides, then the global
    # config.run_mode). Resolved by run_mode.resolve_run_mode; reported
    # in the scheduled turn's prompt and metadata, not yet dispatch-gated.
    run_mode: str = ""
    allowed_tools: list[str] = field(default_factory=list)
    disallowed_tools: list[str] = field(default_factory=list)
    shell_patterns: list[str] = field(default_factory=list)
    required_skills: list[str] = field(default_factory=list)
    required_servers: list[str] = field(default_factory=list)
    server_timeout: float = 30.0
    # Per-task overlay for `send_email` — exact addresses or
    # `@domain.com` suffix patterns that bypass confirmation. Merged
    # with `config.email.allowed_recipients` at tool-call time.
    email_recipients: list[str] = field(default_factory=list)
    # Path to a Python script run before the turn; its stdout is injected into
    # the prompt. Relative to workspace/ or data/{agent_id}/ (#450).
    pre_script: str = ""
    # Heavy tasks consume meaningful local compute. The timer serializes them
    # (one at a time) and defers a heavy task while another is in flight, so
    # staggered cron slots cannot stampede a small VM (#2164).
    heavy: bool = False
    # Name of a Mise en Place section whose status gates this task (#2164).
    # The task defers to the next poll tick unless the collected snapshot
    # carries that section with status ``ok`` or ``ripe`` — e.g.
    # ``requires-capacity: scavenger`` defers heavy compile/test work while
    # the fleet is fully leased. An absent section fails closed (defer).
    requires_capacity: str = ""
    # Declarative activation preconditions evaluated against the Mise en
    # Place snapshot (#2163): a mapping of predicate expressions plus an
    # optional `cooldown` duration. Empty dict = pure clock scheduling.
    # `schedule:` also accepts a natural-language condition string (stored
    # here as the schedule text when it is not a valid cron expression);
    # that text is advisory prompt content, the deterministic gate is
    # `trigger`. See decafclaw/schedule_triggers.py.
    trigger: dict[str, str] = field(default_factory=dict)
    # Silence monitoring (#958): `deadman` is a duration string (e.g.
    # "48h") — the maximum allowed interval between productive (non-quiet)
    # runs; exceeding it fires a high-priority stall alert. `quiet_streak`
    # is a count — the Nth consecutive quiet cycle fires an alert (and
    # again every multiple of N). Empty/0 = monitoring off for that rule.
    # See decafclaw/schedule_silence.py.
    deadman: str = ""
    quiet_streak: int = 0
    # Integer stage grouping (#2169): an ordered list of canonical stage
    # dicts (see schedule_stages.parse_stages). Stages sharing a `group`
    # run concurrently; the pipeline advances groups only on clean success.
    # Empty = single-turn task (the historical behavior).
    stages: list[Stage] = field(default_factory=list)
    # Frontmatter keys the parser does not recognize. Diagnostic only —
    # never serialized back, never patchable. Exists so a typo'd key is
    # visible in the UI instead of being silently dropped (#729).
    unknown_keys: list[str] = field(default_factory=list)


# Frontmatter keys `parse_schedule_file` understands. Anything else lands
# in `ScheduleTask.unknown_keys`. `effort` is the legacy alias for `model`.
_KNOWN_FRONTMATTER_KEYS = frozenset(
    {
        "schedule",
        "trigger",
        "enabled",
        "channel",
        "model",
        "effort",
        "run-mode",
        "run_mode",
        "allowed-tools",
        "disallowed-tools",
        "pre_script",
        "required-skills",
        "required-servers",
        "required_servers",
        "required-mcp-servers",
        "server-timeout",
        "server_timeout",
        "mcp-timeout",
        "email-recipients",
        "heavy",
        "requires-capacity",
        "deadman",
        "quiet-streak",
        "quiet_streak",
        "stages",
    }
)

# Valid patch keys accepted by `write_overlay`. Any other key raises ValueError.
VALID_PATCH_KEYS = frozenset(
    {
        "disallowed_tools",
        "enabled",
        "schedule",
        "trigger",
        "body",
        "channel",
        "allowed_tools",
        "required_skills",
        "required_servers",
        "server_timeout",
        "shell_patterns",
        "email_recipients",
        "model",
        "run_mode",
        "pre_script",
        "heavy",
        "requires_capacity",
        "deadman",
        "quiet_streak",
        "stages",
    }
)


def _coerce_bool(value: object, default: bool) -> bool:
    """Coerce a YAML-provided value to bool ('false' can arrive as a string)."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).lower() not in ("false", "0", "no", "off")


def _parse_silence_frontmatter(meta: dict, file_name: str) -> tuple[str, int]:
    """Parse the `deadman:` / `quiet-streak:` silence-monitoring keys (#958).

    Returns ``(deadman, quiet_streak)``. An unparseable value logs a warning
    and disables that rule — a typo'd threshold must not silently monitor
    nothing, and must not reject the whole schedule file.
    """
    deadman = str(meta.get("deadman") or "").strip()
    if deadman and parse_duration(deadman) is None:
        log.warning("deadman in %s is not a usable duration (%r); silence monitoring disabled", file_name, deadman)
        deadman = ""

    quiet_streak_raw = meta.get("quiet-streak", meta.get("quiet_streak", 0))
    try:
        quiet_streak = int(quiet_streak_raw)
        if quiet_streak < 0:
            log.warning("quiet-streak in %s is negative (%r); treating as disabled", file_name, quiet_streak_raw)
            quiet_streak = 0
    except (TypeError, ValueError):
        log.warning(
            "quiet-streak in %s is not an integer (%r); silence monitoring disabled", file_name, quiet_streak_raw
        )
        quiet_streak = 0
    return deadman, quiet_streak


def parse_schedule_file(path: Path) -> ScheduleTask | None:
    """Parse a schedule markdown file. Returns None if invalid."""
    try:
        text = path.read_text()
    except OSError as e:
        log.warning(f"Cannot read schedule file {path}: {e}")
        return None

    meta, body = _split_frontmatter(text)
    if meta is None:
        log.debug(f"No frontmatter in {path.name}, skipping")
        return None

    schedule = meta.get("schedule", "")
    if not isinstance(schedule, str):
        schedule = str(schedule) if schedule is not None else ""
    schedule = schedule.strip()

    # `trigger:` is a declarative precondition mapping (#2163). An invalid
    # declaration rejects the file the same way an invalid cron does — a
    # typo'd gate must fail closed, not silently become "always ripe".
    trigger: dict[str, str] = {}
    trigger_raw = meta.get("trigger")
    if trigger_raw is not None:
        if not isinstance(trigger_raw, dict):
            log.warning(f"trigger in {path.name} must be a mapping, skipping")
            return None
        # Canonicalize scalar values so YAML ints/floats survive the
        # serialize → reparse round-trip; parse_trigger validates semantics.
        canonical_trigger = {str(k): str(v) for k, v in trigger_raw.items() if not isinstance(v, (dict, list))}
        if parse_trigger(canonical_trigger) is None:
            log.warning(f"Invalid trigger declaration in {path.name}, skipping")
            return None
        trigger = canonical_trigger

    if not schedule and not trigger:
        log.warning(f"No schedule field in {path.name}, skipping")
        return None

    if schedule and not croniter.is_valid(schedule):
        # Not a cron expression: a semantic condition string ("When untriaged
        # issues exist..."). Advisory text — it rides the prompt of any run,
        # but only `trigger:` gates execution deterministically.
        log.warning(
            "schedule in %s is not a cron expression (%r) — treating it as a "
            "semantic condition; add 'trigger:' for deterministic gating",
            path.name,
            schedule,
        )

    # Type coercion — YAML can produce unexpected types (e.g. 'false' as string)
    enabled = _coerce_bool(meta.get("enabled", True), True)

    allowed_tools_raw = meta.get("allowed-tools", "")
    if allowed_tools_raw is None:
        allowed_tools_raw = ""
    elif isinstance(allowed_tools_raw, list):
        allowed_tools_raw = ", ".join(str(t) for t in allowed_tools_raw)
    allowed_tools, shell_patterns = _parse_allowed_tools(str(allowed_tools_raw))

    disallowed_tools_raw = meta.get("disallowed-tools", "")
    if disallowed_tools_raw is None:
        disallowed_tools_raw = ""
    elif isinstance(disallowed_tools_raw, list):
        disallowed_tools_raw = ", ".join(str(t) for t in disallowed_tools_raw)
    disallowed_tools, disallowed_patterns = _parse_allowed_tools(str(disallowed_tools_raw))
    if disallowed_patterns:
        log.warning("shell(...) patterns are not supported in disallowed-tools; use 'shell' to block the entire tool")
        raise ValueError(
            "shell(...) patterns are not supported in disallowed-tools; use 'shell' to block the entire tool"
        )

    required_skills = meta.get("required-skills", [])
    if not isinstance(required_skills, list):
        required_skills = [str(required_skills)] if required_skills else []

    email_recipients = meta.get("email-recipients", [])
    if not isinstance(email_recipients, list):
        email_recipients = [str(email_recipients)] if email_recipients else []

    required_servers = meta.get("required-servers", meta.get("required_servers", meta.get("required-mcp-servers", [])))
    if not isinstance(required_servers, list):
        required_servers = [str(required_servers)] if required_servers else []

    server_timeout_raw = meta.get("server-timeout", meta.get("server_timeout", meta.get("mcp-timeout", 30.0)))
    try:
        server_timeout = float(server_timeout_raw)
        if not math.isfinite(server_timeout) or server_timeout <= 0:
            server_timeout = 30.0
    except (TypeError, ValueError):
        server_timeout = 30.0
    unknown_keys = sorted(set(meta) - _KNOWN_FRONTMATTER_KEYS)
    if unknown_keys:
        log.warning("Unrecognized frontmatter in %s: %s (ignored)", path.name, ", ".join(unknown_keys))

    requires_capacity = meta.get("requires-capacity", meta.get("requires_capacity", ""))
    if requires_capacity is None:
        requires_capacity = ""

    # Per-pipeline run-mode override (#2654). An invalid value warns and
    # inherits — it must not reject the file or disable its schedule.
    run_mode = _normalized_override(meta.get("run-mode", meta.get("run_mode", "")), context=f"schedule {path.name!r}")

    deadman, quiet_streak = _parse_silence_frontmatter(meta, path.name)

    # Integer stage grouping (#2169): an ordered list of stages tagged
    # with integer groups. Invalid entries are skipped with a warning —
    # a typo'd stage must not reject the whole schedule file.
    stages = parse_stages(meta.get("stages"), context=f"schedule {path.name!r}")

    return ScheduleTask(
        name=path.stem,
        schedule=schedule,
        body=body.strip(),
        source="",  # set by caller
        path=path,
        channel=str(meta.get("channel", "")),
        pre_script=str(meta.get("pre_script", "")),
        enabled=enabled,
        model=str(meta.get("model", meta.get("effort", ""))),
        run_mode=run_mode,
        allowed_tools=allowed_tools,
        disallowed_tools=disallowed_tools,
        shell_patterns=shell_patterns,
        required_skills=[str(s) for s in required_skills],
        required_servers=[str(s) for s in required_servers],
        server_timeout=server_timeout,
        email_recipients=[str(r) for r in email_recipients],
        heavy=_coerce_bool(meta.get("heavy", False), False),
        requires_capacity=str(requires_capacity).strip(),
        trigger=trigger,
        deadman=deadman,
        quiet_streak=quiet_streak,
        stages=stages,
        unknown_keys=unknown_keys,
    )


# -- Discovery ----------------------------------------------------------------


def _discover_skill_schedule_files(config) -> dict[str, ScheduleTask]:
    """Discover SCHEDULE.md sidecars in skill directories.

    Scans: admin > extra > bundled (no workspace — workspace skills
    cannot self-schedule, matching the long-standing rule).

    Contrib (extra-path) SCHEDULE.md is forced to enabled=False so
    third-party skills don't silently activate cron jobs on install.

    Returns a {name -> ScheduleTask} dict. Caller decides how to
    merge with file-based schedules (currently: file-based wins).
    """
    bundled_dir = _BUNDLED_SKILLS_DIR.resolve()
    admin_skills_dir = (config.agent_path / "skills").resolve()
    extra_paths = _resolve_extra_skill_paths(config)

    sources: list[tuple[str, Path]] = [
        ("admin", admin_skills_dir),
        *(("extra", p) for p in extra_paths),
        ("bundled", bundled_dir),
    ]

    result: dict[str, ScheduleTask] = {}
    for tier, base_dir in sources:
        for skill_dir in _iter_skill_dirs(base_dir):
            sched_md = skill_dir / "SCHEDULE.md"
            if not sched_md.exists():
                continue
            task = parse_schedule_file(sched_md)
            if task is None:
                continue
            task.source = tier
            # Use the skill's directory name as the task name so the
            # overlay file at data/{agent_id}/schedules/{name}.md can
            # shadow it by simple name match.
            task.name = skill_dir.name
            if tier == "extra":
                task.enabled = False  # contrib opts-in via overlay
            # First-found wins (admin > extra > bundled)
            result.setdefault(task.name, task)
    return result


def discover_schedules(config) -> list[ScheduleTask]:
    """Discover schedule files from admin/workspace dirs and skill
    SCHEDULE.md sidecars.

    Precedence (highest wins on name collision):
      1. data/{agent_id}/schedules/{name}.md  (admin standalone; also
         acts as the overlay for skill SCHEDULE.md of the same name)
      2. workspace/schedules/{name}.md        (workspace standalone)
      3. Skill SCHEDULE.md (admin > extra > bundled)
    """
    tasks_by_name: dict[str, ScheduleTask] = {}

    # Skill SCHEDULE.md sidecars (lowest precedence — populated first
    # so that standalone files can shadow them).
    skill_tasks = _discover_skill_schedule_files(config)
    tasks_by_name.update(skill_tasks)

    # File-based standalone schedules: workspace then admin. Admin
    # wins over workspace, both win over skill SCHEDULE.md.
    for source, base_dir in [
        ("workspace", config.workspace_path / "schedules"),
        ("admin", config.agent_path / "schedules"),
    ]:
        if not base_dir.is_dir():
            continue
        for path in sorted(base_dir.glob("*.md")):
            task = parse_schedule_file(path)
            if task is None:
                continue
            task.source = source
            tasks_by_name[task.name] = task  # later sources override

    return list(tasks_by_name.values())


# -- Overlay helpers ----------------------------------------------------------


def serialize_to_markdown(task: ScheduleTask) -> str:
    """Render a ScheduleTask as a SCHEDULE.md-format markdown string.

    Frontmatter includes only fields with values. Field order:
    schedule, enabled (only if false), channel, model, run-mode (only if
    set), allowed-tools, pre_script, heavy (only if true),
    requires-capacity, required-skills, email-recipients, deadman,
    quiet-streak, stages (only if set).
    """
    fm: dict = {"schedule": task.schedule}
    if task.trigger:
        fm["trigger"] = dict(task.trigger)
    if not task.enabled:
        fm["enabled"] = False
    if task.channel:
        fm["channel"] = task.channel
    if task.model:
        fm["model"] = task.model
    if task.run_mode:
        fm["run-mode"] = task.run_mode
    if task.disallowed_tools:
        fm["disallowed-tools"] = ", ".join(task.disallowed_tools)
    if task.allowed_tools or task.shell_patterns:
        entries = list(task.allowed_tools)
        entries.extend(f"shell({p})" for p in task.shell_patterns)
        fm["allowed-tools"] = ", ".join(entries)
    if task.pre_script:
        fm["pre_script"] = task.pre_script
    if task.heavy:
        fm["heavy"] = True
    if task.requires_capacity:
        fm["requires-capacity"] = task.requires_capacity
    if task.required_skills:
        fm["required-skills"] = list(task.required_skills)
    if task.required_servers:
        fm["required-servers"] = list(task.required_servers)
    if task.server_timeout != 30.0:
        fm["server-timeout"] = task.server_timeout
    if task.email_recipients:
        fm["email-recipients"] = list(task.email_recipients)
    if task.deadman:
        fm["deadman"] = task.deadman
    if task.quiet_streak:
        fm["quiet-streak"] = task.quiet_streak
    if task.stages:
        fm["stages"] = stages_to_frontmatter(task.stages)
    fm_text = yaml.safe_dump(fm, sort_keys=False).rstrip()
    return f"---\n{fm_text}\n---\n\n{task.body}\n"


def _overlay_path(config, name: str) -> Path:
    """Path where an overlay would live; validated against safe name."""
    safe = _safe_task_name(name)
    if safe != name:
        raise ValueError(f"unsafe schedule name: {name!r}")
    return config.agent_path / "schedules" / f"{name}.md"


def _validated_run_mode_patch(raw: object, *, name: str) -> str:
    """Validate a ``write_overlay`` run_mode patch value (#2654).

    ``""`` (or empty/whitespace) clears the override; a non-empty value
    must be a valid mode — invalid raises, matching the strict style of
    the other patch validators (invalid cron → 400, not silence).
    """
    if not isinstance(raw, str) or not raw.strip():
        return ""
    parsed = parse_run_mode(raw, context=f"schedule overlay {name!r}")
    if parsed is None:
        raise ValueError(f"invalid run_mode: {raw!r}; expected one of {', '.join(VALID_RUN_MODES)}")
    return parsed.value


def _validate_patch_fields(patch: dict, name: str) -> None:
    """Validate and normalize ``write_overlay`` patch values in place.

    Split out of :func:`write_overlay` to keep its cyclomatic complexity
    under the code-health ratchet: every field validator is a guard that
    raises ``ValueError`` (the route turns that into a 400) rather than
    silently dropping or coercing a bad value. Mutates ``patch`` so the
    normalized values flow into the ``replace(...)`` call.
    """
    # Validate cron expression before touching disk.
    if "schedule" in patch:
        if not isinstance(patch["schedule"], str):
            raise ValueError(f"schedule must be a string, got {type(patch['schedule']).__name__}")
        if not croniter.is_valid(patch["schedule"]):
            raise ValueError(f"invalid cron expression: {patch['schedule']!r}")

    # Validate the declarative trigger (#2163) before touching disk: a
    # mapping of predicate expressions, same grammar as frontmatter. An
    # empty mapping clears the trigger (back to clock-only scheduling).
    if "trigger" in patch:
        raw = patch["trigger"]
        if not isinstance(raw, dict):
            raise ValueError(f"trigger must be a mapping, got {type(raw).__name__}")
        canonical = {str(k): str(v) for k, v in raw.items() if not isinstance(v, (dict, list))}
        if canonical and parse_trigger(canonical) is None:
            raise ValueError(f"invalid trigger declaration: {raw!r}")
        patch["trigger"] = canonical

    # Per-pipeline run-mode override (#2654): "" clears the override; a
    # non-empty value must be a valid mode (see _validated_run_mode_patch).
    if "run_mode" in patch:
        patch["run_mode"] = _validated_run_mode_patch(patch["run_mode"], name=name)

    # Integer stage grouping (#2169): strict validation — a malformed
    # stage entry raises ValueError (400) instead of silently dropping
    # the stage. An empty list clears the stage pipeline.
    if "stages" in patch:
        patch["stages"] = validate_stages_patch(patch["stages"], name=name)

    # Validate list fields — reject non-list values (e.g. comma-separated
    # strings) rather than silently iterating characters.
    for list_field in (
        "allowed_tools",
        "disallowed_tools",
        "required_skills",
        "required_servers",
        "shell_patterns",
        "email_recipients",
    ):
        if list_field in patch and not isinstance(patch[list_field], list):
            raise ValueError(f"{list_field} must be a list of strings")

    if "server_timeout" in patch:
        try:
            val = float(patch["server_timeout"])
            if not math.isfinite(val) or val <= 0:
                raise ValueError("server_timeout must be a finite positive number")
            patch["server_timeout"] = val
        except (TypeError, ValueError):
            raise ValueError("server_timeout must be a finite positive number")
    if "deadman" in patch:
        val = str(patch["deadman"] or "").strip()
        if val and parse_duration(val) is None:
            raise ValueError(f"deadman must be a usable duration like '48h' or '2d', got {patch['deadman']!r}")
        patch["deadman"] = val
    if "quiet_streak" in patch:
        try:
            val = int(patch["quiet_streak"])
        except (TypeError, ValueError):
            raise ValueError("quiet_streak must be a non-negative integer")
        if val < 0:
            raise ValueError("quiet_streak must be a non-negative integer")
        patch["quiet_streak"] = val


def write_overlay(config, name: str, patch: dict) -> ScheduleTask:
    """Apply patch to current effective state and write full resolved
    task to disk. Returns the newly resolved task.

    Patch keys (all optional): enabled (bool), schedule (str), trigger (dict),
    body (str), channel (str), allowed_tools (list[str]), required_skills
    (list[str]), shell_patterns (list[str]), email_recipients (list[str]),
    model (str), run_mode (str, "" clears the override), pre_script (str),
    heavy (bool), requires_capacity (str), deadman (str), quiet_streak (int),
    stages (list of stage mappings, [] clears the pipeline).

    Write targets:
    - workspace source → workspace/schedules/{name}.md (in-place edit)
    - admin source (standalone) → data/{agent_id}/schedules/{name}.md (in-place edit)
    - skill SCHEDULE.md source (bundled/admin/extra) → data/{agent_id}/schedules/{name}.md (creates overlay)

    Raises KeyError if the schedule name is not found.
    Raises ValueError if the name is unsafe or the cron expression is invalid.
    """
    tasks = {t.name: t for t in discover_schedules(config)}
    base = tasks.get(name)
    if base is None:
        raise KeyError(name)

    # Treat null (None) values as "leave unchanged" rather than overwriting.
    patch = {k: v for k, v in patch.items() if v is not None}

    # Reject unrecognized patch keys.
    unknown = set(patch) - VALID_PATCH_KEYS
    if unknown:
        keys_str = ", ".join(sorted(unknown))
        raise ValueError(f"unrecognized patch key(s): {keys_str}")

    # Validate/normalize every patched field before touching disk.
    _validate_patch_fields(patch, name)
    updated = replace(
        base,
        enabled=patch.get("enabled", base.enabled),
        schedule=patch.get("schedule", base.schedule),
        trigger=dict(patch.get("trigger", base.trigger)),
        body=patch.get("body", base.body),
        channel=patch.get("channel", base.channel),
        allowed_tools=list(patch.get("allowed_tools", base.allowed_tools)),
        disallowed_tools=list(patch.get("disallowed_tools", base.disallowed_tools)),
        required_skills=list(patch.get("required_skills", base.required_skills)),
        required_servers=list(patch.get("required_servers", base.required_servers)),
        server_timeout=patch.get("server_timeout", base.server_timeout),
        shell_patterns=list(patch.get("shell_patterns", base.shell_patterns)),
        email_recipients=list(patch.get("email_recipients", base.email_recipients)),
        model=patch.get("model", base.model),
        run_mode=patch.get("run_mode", base.run_mode),
        pre_script=patch.get("pre_script", base.pre_script),
        heavy=patch.get("heavy", base.heavy),
        requires_capacity=str(patch.get("requires_capacity", base.requires_capacity)).strip(),
        deadman=str(patch.get("deadman", base.deadman)).strip(),
        quiet_streak=int(patch.get("quiet_streak", base.quiet_streak)),
        stages=list(patch.get("stages", base.stages)),
    )

    if base.source == "workspace":
        safe = _safe_task_name(name)
        if safe != name:
            raise ValueError(f"unsafe schedule name: {name!r}")
        path = config.workspace_path / "schedules" / f"{name}.md"
    else:
        path = _overlay_path(config, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(serialize_to_markdown(updated))

    return {t.name: t for t in discover_schedules(config)}[name]


def delete_overlay(config, name: str) -> ScheduleTask:
    """Delete the admin standalone file for `name`. Returns the
    post-delete resolved task (which must still exist via a SCHEDULE.md
    fallback — caller validates).

    Raises FileNotFoundError if no overlay file exists.
    Raises KeyError if after delete no SCHEDULE.md remains.
    """
    path = _overlay_path(config, name)
    if not path.exists():
        raise FileNotFoundError(name)
    path.unlink()
    tasks = {t.name: t for t in discover_schedules(config)}
    if name not in tasks:
        raise KeyError(name)
    return tasks[name]


# -- Last-run tracking --------------------------------------------------------


def _safe_task_name(task_name: str) -> str:
    """Sanitize task name for use in filesystem paths."""
    # Strip path separators and dots, keep alphanumeric + hyphens + underscores
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", task_name)
    if not safe or safe in (".", ".."):
        safe = "_invalid_"
    return safe


def _last_run_path(config, task_name: str) -> Path:
    base = config.workspace_path / ".schedule_last_run"
    path = (base / _safe_task_name(task_name)).resolve()
    # Verify path stays under the base directory
    if not str(path).startswith(str(base.resolve())):
        raise ValueError(f"Task name resolves outside last-run directory: {task_name!r}")
    return path


def read_last_run(config, task_name: str) -> float:
    """Read last-run timestamp. Returns 0 if never run."""
    path = _last_run_path(config, task_name)
    try:
        if path.exists():
            return float(path.read_text().strip())
    except (ValueError, OSError):
        pass
    return 0


def write_last_run(config, task_name: str, timestamp: float | None = None) -> None:
    """Write last-run timestamp (defaults to now)."""
    path = _last_run_path(config, task_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(time.time() if timestamp is None else timestamp))


def is_due(config, task: ScheduleTask, *, now: float | None = None) -> bool:
    """Check if a clock-scheduled task is due to run.

    Only cron expressions schedule by clock. A semantic condition string or
    an empty schedule (condition-driven task) is never clock-due — the timer
    loop evaluates those through :func:`trigger_decision` instead.

    ``now`` pins the clock reference for tests, following the
    :func:`trigger_decision` convention; production callers omit it and read
    ``time.time()`` (#2603).
    """
    if not is_cron_expression(task.schedule):
        return False
    last_run = read_last_run(config, task.name)
    if last_run == 0:
        return True  # never run before

    cron = croniter(task.schedule, datetime.fromtimestamp(last_run, tz=timezone.utc))
    next_fire = cron.get_next(float)
    return (time.time() if now is None else now) >= next_fire


# -- Declarative triggers ------------------------------------------------------


def trigger_decision(
    config,
    task: ScheduleTask,
    snapshot: MiseSnapshot | None,
    *,
    now: float | None = None,
) -> TriggerDecision:
    """Evaluate a trigger-declaring task's preconditions (cooldown + predicates)
    against a Mise en Place snapshot (#2163).

    Returns an unripe decision with reasons when the task declares an invalid
    trigger, so callers can log why nothing fired.
    """
    spec = parse_trigger(task.trigger)
    if spec is None:
        return TriggerDecision(ripe=False, reasons=(f"invalid trigger declaration: {task.trigger!r}",))
    return evaluate_trigger(spec, snapshot, read_last_run(config, task.name), now=now)


def find_ripe_tasks(
    config,
    tasks: list[ScheduleTask],
    snapshot: MiseSnapshot | None = None,
    *,
    now: float | None = None,
) -> list[ScheduleTask]:
    """Matcher (#2163): filter trigger-declaring tasks to those ripe now.

    Tasks without a ``trigger:`` declaration are clock-driven and are not
    reported here — use :func:`is_due` for those. Skill-facing schedules
    (SCHEDULE.md sidecars) are ordinary tasks in this list, so filtering
    them answers "which skills are ripe for execution right now?".
    """
    now_ts = time.time() if now is None else now
    return [task for task in tasks if task.trigger and trigger_decision(config, task, snapshot, now=now_ts).ripe]


async def _snapshot_for_triggers(config, event_bus) -> MiseSnapshot | None:
    """Collect the Mise en Place snapshot trigger predicates evaluate against.

    Returns None when mise is disabled or collection fails — callers then
    treat predicates as unverifiable (tasks with predicates stay skipped;
    cooldown-only triggers still fire, since they need no snapshot).
    """
    from .context import Context

    mise_config = getattr(config, "mise", None)
    if mise_config is not None and not getattr(mise_config, "enabled", True):
        return None
    try:
        ctx = Context(config=config, event_bus=event_bus)
        return await collect_mise(ctx)
    except Exception as e:  # noqa: BLE001 - a broken collector must not break the timer
        log.warning("Mise collection for schedule triggers failed: %s", e)
        return None


# -- Task execution -----------------------------------------------------------


# tool_search lets the model recover deferred tools; activate_skill lets it
# load additional skill bodies. Scheduled tasks pre-activate required-skills
# and ship a tight allowed-tools list, so without this exemption the model
# has no escape hatch if the task is under-spec'd or the body fails to land.
_SCHEDULE_ESCAPE_HATCH_TOOLS = frozenset({"tool_search", "activate_skill"})

# A scheduled response starting with this suppresses notification delivery — no
# inbox entry, so no channel delivers either (every adapter subscribes to the
# notification). Start-anchored like every other sentinel; see
# sentinels.response_starts_with_sentinel.
#
# Inert unless a task's own body asks for it. Deliberately NOT added to
# build_task_preamble: telling every scheduled task to consider suppressing
# itself is a policy change, and this is a mechanism (#450).
SILENT_SENTINEL = "[SILENT]"

# Cap on injected pre_script stdout. A module constant, not config: there is no
# reason to tune it per agent, and every knob is surface area.
_PRE_SCRIPT_MAX_CHARS = 8000


def _resolve_pre_script_path(config, task: ScheduleTask) -> Path | None:
    """Resolve `pre_script` against trusted roots (data/{agent_id}/ excluding workspace) for trusted schedules.

    An admin/bundled schedule is resolved only against `config.agent_path`
    (data/{agent_id}/), explicitly excluding the agent-writable workspace (`config.workspace_path`)
    to prevent an agent from hijacking admin scripts (#738).
    Returns a Path if found and valid, or None if within the trusted root but the file does not exist.
    Raises ValueError if the path escapes the trusted root or falls within the workspace.
    """
    if not task.pre_script:
        return None

    agent_root = config.agent_path.resolve()
    workspace_root = config.workspace_path.resolve()

    try:
        candidate = (agent_root / task.pre_script).resolve()
        if not candidate.is_relative_to(agent_root) or candidate.is_relative_to(workspace_root):
            raise ValueError(f"pre_script {task.pre_script!r} is outside the allowed roots")
        if candidate.is_file():
            return candidate
    except (ValueError, OSError) as e:
        if isinstance(e, ValueError) and "allowed roots" in str(e):
            raise
        raise ValueError(f"pre_script {task.pre_script!r} is outside the allowed roots") from e

    return None


# Inherited env vars a script plausibly needs to run at all. Everything else is
# withheld: provider credentials live in this process's environment, and a
# pre_script's stdout goes straight into the model's context, so `print(os.environ)`
# in an otherwise innocent script would exfiltrate them (#450 review).
_PRE_SCRIPT_ENV_PASSTHROUGH = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TZ",
    "TMPDIR",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
)


def _pre_script_env(config, task: ScheduleTask) -> dict[str, str]:
    """The explicit environment a pre_script runs with.

    An allowlist, not `os.environ` — see _PRE_SCRIPT_ENV_PASSTHROUGH. A script
    that genuinely needs a secret should read it from a file it is pointed at,
    which leaves a reviewable trail.
    """
    env = {k: os.environ[k] for k in _PRE_SCRIPT_ENV_PASSTHROUGH if k in os.environ}
    # The task's effective run mode (#2655), resolved through the same
    # contract as the scheduled turn: pipeline override > most restrictive
    # skill override > global default. Derived per task, so it is deliberately
    # NOT in _PRE_SCRIPT_ENV_PASSTHROUGH — an ambient DECAFCLAW_RUN_MODE
    # exported by the daemon must not spoof the child's value. The skills
    # argument is the same lookup setup_schedule_ctx performs (names in
    # required-skills resolved against discovered_skills), with nothing
    # activated: run_mode is a declaration, not a capability grant.
    skill_map = {s.name: s for s in config.discovered_skills}
    task_skills = [skill_map[name] for name in task.required_skills if name in skill_map]
    env.update(
        {
            "DECAFCLAW_AGENT_ID": config.agent.id,
            "DECAFCLAW_ROUTINE_NAME": task.name,
            "DECAFCLAW_WORKSPACE": str(config.workspace_path),
            "DECAFCLAW_RUN_MODE": resolve_run_mode(config, task=task, skills=task_skills),
        }
    )
    return env


def _neutralize_delimiter(text: str) -> str:
    """Defuse a closing `</pre_script_output>` inside the payload.

    Otherwise a script that printed the closing tag would end the block early and
    everything after it would read as prompt text rather than data. The tag is
    replaced rather than escaped so the result stays plain and obvious to a model.
    """
    return text.replace("</pre_script_output>", "<\\/pre_script_output>")


async def _run_pre_script(config, task: ScheduleTask) -> str:
    """Run a task's pre_script and return the text to inject, or "".

    Fail-open with disclosure. A missing file, a non-zero exit, or a timeout
    returns an error string rather than raising, so the agent gets to say "the
    fetch failed" instead of the run disappearing. Aborting the turn would
    produce silence — which is what `[SILENT]` exists to make a *deliberate*
    choice about, not something a transient network blip should cause.
    """
    if not task.pre_script or not config.pre_script.enabled:
        return ""
    if task.source not in _PREAPPROVAL_TIERS:
        # Same tier gate as the shell/email preapprovals in
        # run_schedule_task: pre_script runs arbitrary Python with no
        # approval path at all (#731), so an agent-writable schedule must
        # not be able to make itself one. The gate lives here rather than
        # at the call site so a second caller can't route around it — and
        # so it sits *after* the `enabled` check, since "the feature is
        # off" must not be reported as "your tier isn't permitted".
        # Disclose rather than silently drop, matching the fail-open-with-
        # disclosure convention below.
        log.warning("pre_script ignored at %s tier: %s", task.source, task.name)
        return "[pre_script error: ignored — not permitted at this tier]"
    try:
        script = _resolve_pre_script_path(config, task)
    except ValueError:
        log.warning("Scheduled task %r: pre_script %r escapes the allowed roots", task.name, task.pre_script)
        return f"[pre_script error: {task.pre_script!r} is outside the allowed roots]"
    if script is None:
        return f"[pre_script error: {task.pre_script!r} not found]"

    timeout = config.pre_script.timeout_sec
    config.workspace_path.mkdir(parents=True, exist_ok=True)
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            str(script),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(config.workspace_path),
            env=_pre_script_env(config, task),
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        if proc is not None:
            proc.kill()
            # Reap it. kill() only signals; without the wait the child stays a
            # zombie until GC and asyncio complains about the transport on
            # shutdown — the kind of "harmless" noise CLAUDE.md rules out.
            await proc.wait()
        log.warning("Scheduled task %r: pre_script timed out after %ss", task.name, timeout)
        return f"[pre_script error: timed out after {timeout}s]"
    except OSError as exc:
        log.warning("Scheduled task %r: pre_script failed to start: %s", task.name, exc)
        return f"[pre_script error: {type(exc).__name__}: {exc}]"

    if err:
        # stderr is diagnostics, not interface — logged, never injected, so a
        # script's warnings don't end up in the model's context.
        log.warning("Scheduled task %r pre_script stderr: %s", task.name, err.decode(errors="replace")[:500])
    if proc.returncode != 0:
        return f"[pre_script error: exited {proc.returncode}]"

    text = _neutralize_delimiter(out.decode(errors="replace"))
    if len(text) > _PRE_SCRIPT_MAX_CHARS:
        # Say so rather than cutting silently. A truncated JSON array or item
        # list reads as a complete one, and the agent would summarize a partial
        # payload as if it were everything.
        log.warning("Scheduled task %r: pre_script output truncated from %d chars", task.name, len(text))
        text = (
            text[:_PRE_SCRIPT_MAX_CHARS] + f"\n[pre_script output truncated at {_PRE_SCRIPT_MAX_CHARS} "
            f"characters — {len(text)} were produced]"
        )
    return text


def _resolve_skill_dir(config, task: "ScheduleTask") -> str:
    """Resolve `$SKILL_DIR` substitutions for a scheduled task.

    Overlay schedules at `data/{agent_id}/schedules/{name}.md` shadow a
    skill's SCHEDULE.md but no longer sit next to the skill's scripts,
    so `task.path.parent` is the wrong anchor for `$SKILL_DIR` — the
    pattern would whitelist the schedules dir while the SKILL.md body
    (expanded via `info.location` in `_render_required_skill_bodies`)
    points the agent at the original skill dir, and the preapproval
    check fails to match.

    Resolution order: discovered SkillInfo matching `task.name` (which
    equals the original skill dir name for skill-derived schedules,
    including overlays) > first `required-skills` entry that resolves
    against `discovered_skills` > task file's parent dir as fallback for
    genuinely skill-independent schedules.

    Iterating all `required-skills` (not just the first) matches
    `_render_required_skill_bodies`, which silently skips unresolvable
    names and injects whatever else resolves. Stopping at index 0 here
    would let an unresolvable primary entry quietly desync the shell
    pattern from a body that still got injected from a later entry.

    **Only a capability-tier skill may anchor `$SKILL_DIR`.**
    `workspace/skills/` is agent-writable AND the highest-precedence scan
    entry, so without this an agent-planted skill repoints `$SKILL_DIR` and
    a *trusted* schedule's `shell_patterns` expand it into a pre-approved
    pattern on an unattended turn — no confirmation, no allow-pattern check
    (#739). A rejected candidate falls through to the next exactly as an
    unresolvable one does, so the fallback below still applies.

    The tier check is **unconditional**, not gated on `task.source`. The
    returned value feeds both the shell pattern and
    `substitute_skill_placeholders`, and keeping those two pointing at the same
    directory is this function's whole
    purpose (see above). Gating only the pre-approval path would desync them:
    the body would send the agent to the workspace dir while the pattern
    named somewhere else. One rule keeps the invariant, and keeps the trust
    decision out of this signature.
    """
    skill_map = {s.name: s for s in (config.discovered_skills or [])}
    for candidate in (task.name, *task.required_skills):
        info = skill_map.get(candidate)
        if info is None:
            continue
        if not grants_capability(info):
            log.warning(
                "Scheduled task %r: ignoring %s-tier skill %r when resolving "
                "$SKILL_DIR — only trusted-tier skills may anchor it",
                task.name,
                info.trust_tier,
                candidate,
            )
            continue
        return str(info.location.resolve())
    return str(task.path.parent.resolve())


def _render_required_skill_bodies(config, skill_names: list[str]) -> str:
    """Render `<loaded_skills>` block for pre-activated required-skills.

    Scheduled tasks ship a thin trigger in SCHEDULE.md and rely on
    `required-skills` to bring the SKILL.md body into context. Always-loaded
    skill bodies make it into the prompt via `prompts/__init__.py`, but
    per-conversation activated bodies normally arrive as `activate_skill`
    tool-result messages — a path that doesn't fire for scheduled tasks
    (no prior turn). This helper builds the equivalent block so a thin
    trigger has something to act on. Returns "" if nothing resolves.

    Capability-tier skills only, mirroring `prompts/__init__.py`, which
    already skips workspace tier when building this same block. This is not
    "just prompt content": `<loaded_skills>` is the full body presented as
    instructions in force — every bundled SCHEDULE.md body says "Follow the
    X skill instructions to completion" — and the same turn installs real
    pre-approvals, unattended. Letting an agent-authored body in would tell
    the agent to follow its own instructions under a trusted schedule's
    permissions (#740). The single exception is `grants_schedule_capability`
    (#2099): a workspace skill the user explicitly promoted through
    `config.trusted_workspace_skills` is a human trust decision, so its body
    may be injected like any trusted-tier skill's.
    """
    if not skill_names:
        return ""
    skill_map = {s.name: s for s in (config.discovered_skills or [])}
    blocks: list[str] = []
    for name in skill_names:
        info = skill_map.get(name)
        if info is None:
            log.warning(f"Schedule references unknown required-skill {name!r}; skipping body injection")
            continue
        if not grants_schedule_capability(info):
            # Logged, not silent: the agent gets a thin trigger referring to
            # instructions that aren't there, and that needs to be diagnosable.
            log.warning(
                "Skipping body injection for %s-tier required-skill %r — "
                "workspace skills are agent-writable and <loaded_skills> is "
                "presented as instructions in force (list the name in "
                "config.trusted_workspace_skills to promote it)",
                info.trust_tier,
                name,
            )
            continue
        if not info.body:
            continue
        # Shared placeholder helper (no user arguments on a scheduled turn).
        body = substitute_skill_placeholders(info.body, skill_dir=str(info.location.resolve()))
        safe_name = html.escape(info.name, quote=True)
        blocks.append(f'<skill name="{safe_name}">\n{body}\n</skill>')
    if not blocks:
        return ""
    return "<loaded_skills>\n" + "\n".join(blocks) + "\n</loaded_skills>"


async def _record_silence(config, event_bus, task: ScheduleTask, *, ok: bool, conv_id: str = "") -> None:
    """Update silence state for one run and emit a stall alert when stalled (#958).

    Fail-open: any tracking or notification failure is logged and swallowed —
    silence monitoring must never break the scheduled turn that triggered it.
    """
    from .schedule_silence import record_run
    from .schedule_triggers import parse_duration

    deadman_sec = 0.0
    if task.deadman:
        parsed = parse_duration(task.deadman)
        if parsed is None:
            log.warning(
                "Task %r declares deadman %r which could not be parsed; silence monitoring disabled",
                task.name,
                task.deadman,
            )
        else:
            deadman_sec = parsed

    try:
        alert = record_run(config, task.name, ok=ok, deadman_sec=deadman_sec, quiet_streak=task.quiet_streak)
    except Exception as e:
        log.warning("Silence tracking failed for task %r: %s", task.name, e)
        return

    if alert is None:
        return

    body = "; ".join(alert.reasons)
    log.warning("Schedule %r stalled: %s", task.name, body)
    try:
        from . import notifications

        await notifications.notify(
            config,
            event_bus,
            category="schedule",
            title=f"Scheduled task stalled: {task.name}",
            body=body,
            priority="high",
            conv_id=conv_id or None,
        )
    except Exception as e:
        log.warning("Failed to emit stall alert for %r: %s", task.name, e)


def _resolve_tool_policy(task: ScheduleTask, skill_dir: str):
    """Return ``(allowed_tools_set, preapproved, shell_patterns, email_recipients)``.

    Frontmatter always RESTRICTS which tools are visible. It only GRANTS
    pre-approval at a human-controlled tier — an agent-writable schedule
    must not be able to approve its own shell commands (#731). Shared by
    the single-turn and stage-pipeline run paths so the grant logic lives
    in exactly one place.
    """
    trusted = task.source in _PREAPPROVAL_TIERS

    allowed_tools_set = None
    preapproved = set()
    if task.allowed_tools or task.shell_patterns:
        allowed_tools_set = set(task.allowed_tools)
        if task.shell_patterns:
            allowed_tools_set.add("shell")  # ensure shell tool is visible
        # Keep tool_search / activate_skill reachable so the model has
        # an escape hatch if the task is under-spec'd. They don't grant
        # capabilities on their own.
        allowed_tools_set |= _SCHEDULE_ESCAPE_HATCH_TOOLS
        if trusted:
            preapproved = set(task.allowed_tools)

    shell_patterns = None
    if trusted and task.shell_patterns:
        shell_patterns = [p.replace("$SKILL_DIR", skill_dir) for p in task.shell_patterns]

    email_recipients = (task.email_recipients or None) if trusted else None
    return allowed_tools_set, preapproved, shell_patterns, email_recipients


async def _activate_required_skills(ctx: "Context", config, required_skills: list[str], task_name: str) -> None:
    """Pre-activate a scheduled task's required skills, with the #731 gate.

    Shared by the single-turn and stage-pipeline run paths. Each skill
    still passes ``grants_schedule_capability`` — a denied skill is
    recorded on ``ctx.skills.activation_denials`` and skipped.
    """
    if not required_skills:
        return
    discovered = config.discovered_skills
    skill_map = {s.name: s for s in discovered}
    from .tools.skill_tools import activate_skill_internal

    for skill_name in required_skills:
        skill_info = skill_map.get(skill_name)
        if skill_info and not grants_schedule_capability(skill_info):
            # Activation imports and execs the skill's tools.py, so
            # `required-skills` is a code-execution grant (#731).
            # `workspace/skills/` is agent-writable AND the
            # highest-precedence scan entry, so an agent-authored
            # skill shadows a bundled one of the same name — which
            # makes this reachable from a *trusted* schedule too.
            # activate_skill already refuses workspace tier on an
            # unattended turn (#649); this is the same rule for the
            # path that never went through it. The one exception is
            # an explicit name-based promotion via
            # config.trusted_workspace_skills (#2099): the user
            # listed this frontmatter name as trusted to run
            # unattended, so `grants_schedule_capability` admits it.
            log.warning(
                "Skipping workspace-tier skill '%s' required by task "
                "'%s': workspace skills are not activated on "
                "scheduled turns (list the name in "
                "config.trusted_workspace_skills to promote it)",
                skill_name,
                task_name,
            )
            ctx.skills.activation_denials.append(skill_name)
            continue
        if skill_info:
            try:
                await activate_skill_internal(ctx, skill_info)
            except Exception as e:
                log.error(f"Failed to activate skill '{skill_name}' for task '{task_name}': {e}")
                ctx.skills.activation_denials.append(skill_name)
            # The task prompt carries this skill's body in
            # <loaded_skills>; skip it in <activated_skills> (#1823).
            ctx.skills.body_in_prompt.add(skill_name)


_VAULT_SNAPSHOT_SKILLS = frozenset({"dream", "garden"})


def _vault_snapshot_skill(task: ScheduleTask) -> str | None:
    """Skill name when this task runs dream/garden and should snapshot the vault (#2738).

    Matches the task's required skills first (the bundled schedules declare
    them), then the task name, so a custom task named ``dream``/``garden``
    still snapshots. Returns None for every other task.
    """
    for name in (*task.required_skills, task.name):
        if name in _VAULT_SNAPSHOT_SKILLS:
            return name
    return None


async def run_schedule_task(config, event_bus, manager, task: ScheduleTask, conv_id: str | None = None) -> dict:
    """Run a single scheduled task as an agent turn via ConversationManager.

    If conv_id is provided, use it; otherwise generate from task.name + now.
    Returns {"task_name", "channel", "response", "is_ok", "context_id"}.

    A task declaring ``stages:`` (#2169) runs as a stage pipeline instead:
    each stage becomes its own scheduled turn, stages sharing an integer
    group run concurrently, and groups advance in ascending order.
    """
    if task.stages:
        return await _run_stage_pipeline(config, event_bus, manager, task)

    from .context import TaskMode
    from .conversation_manager import TurnKind

    if conv_id is None:
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        conv_id = f"schedule-{task.name}-{timestamp}"
    channel = task.channel or f"schedule:{task.name}"

    skill_dir = _resolve_skill_dir(config, task)
    allowed_tools_set, preapproved, shell_patterns, email_recipients = _resolve_tool_policy(task, skill_dir)

    # Per-task settings applied after the manager creates the context
    required_skills = list(task.required_skills)
    task_model = task.model

    # Effective run mode for this turn (#2654): pipeline override > most
    # restrictive skill override > global default. Reported in the prompt
    # and turn metadata; dispatch gating lands in a later slice. Skills
    # named by the task contribute their overrides whether or not they
    # survive the activation gate below — a denied skill must not be able
    # to loosen the mode, and counting it errs toward stricter.
    skill_map = {s.name: s for s in config.discovered_skills}
    task_skills = [skill_map[name] for name in required_skills if name in skill_map]
    effective_run_mode = resolve_run_mode(config, task=task, skills=task_skills)

    # Dream/garden runs snapshot vault/agent around the turn (#2738).
    snap_skill = _vault_snapshot_skill(task)

    async def setup_schedule_ctx(ctx: "Context") -> None:
        """Apply per-task settings (model, tools, skills) to the context."""
        if task_model:
            ctx.active_model = task_model
        if allowed_tools_set is not None:
            ctx.tools.allowed = allowed_tools_set
            ctx.tools.preapproved = preapproved
        if task.disallowed_tools:
            ctx.tools.disallowed = set(task.disallowed_tools)
        if shell_patterns:
            ctx.tools.preapproved_shell_patterns = shell_patterns
        if email_recipients is not None:
            ctx.tools.preapproved_email_recipients = email_recipients
        # Override channel info so events land in the right place
        ctx.channel_id = channel
        ctx.channel_name = channel
        # Pre-activate required skills (#731 capability gate inside)
        await _activate_required_skills(ctx, config, required_skills, task.name)

    try:
        if task.required_servers:
            from .mcp_client import MCPReadinessError, get_registry

            registry = get_registry()
            if not registry:
                raise MCPReadinessError(
                    f"Required MCP server(s) {task.required_servers} declared for task {task.name!r}, but MCP is not initialized"
                )
            await registry.wait_for_servers(task.required_servers, timeout=task.server_timeout)

        from .polling import build_task_preamble

        preamble = build_task_preamble("scheduled task", task.name)
        # A semantic (non-cron) `schedule:` string is advisory: carry it into
        # the prompt so the turn can honour or deliberately decline it
        # (e.g. via [SILENT]). Cron schedules and condition-driven tasks
        # without a semantic string add nothing here.
        condition = semantic_condition(task.schedule)
        condition_block = f"Activation condition: {condition}\n\n" if condition else ""
        # No user arguments on a scheduled turn; the shared helper expands them.
        body = substitute_skill_placeholders(task.body, skill_dir=skill_dir)
        loaded_skills = _render_required_skill_bodies(config, required_skills)
        pre_output = await _run_pre_script(config, task)
        pre_block = f"<pre_script_output>\n{pre_output.rstrip()}\n</pre_script_output>\n\n" if pre_output else ""
        run_mode_block = run_mode_prompt_block(effective_run_mode)
        prompt = (
            preamble
            + condition_block
            + run_mode_block
            + (f"{loaded_skills}\n\n" if loaded_skills else "")
            + pre_block
            + body
        )
        if snap_skill:
            # Snapshot manual state before the run so a rollback can return to
            # the exact pre-run vault (#2738). Fail-open inside vault_history.
            await vault_history.snapshot_if_dirty(config, skill=snap_skill, conv_id=conv_id, phase="pre-run")
        future = await manager.enqueue_turn(
            conv_id=conv_id,
            kind=TurnKind.SCHEDULED_TASK,
            prompt=prompt,
            history=[],
            task_mode=TaskMode.SCHEDULED,
            user_id=f"schedule-{task.source}",
            context_setup=setup_schedule_ctx,
            metadata={"task_name": task.name, "channel": channel, "run_mode": effective_run_mode},
        )
        result = await future
        if snap_skill:
            # Capture everything the run wrote, including partial writes on a
            # crash path (#2738). Fail-open inside vault_history.
            await vault_history.snapshot_if_dirty(config, skill=snap_skill, conv_id=conv_id, phase="post-run")
        from .sentinels import is_heartbeat_ok, response_starts_with_sentinel

        ok = is_heartbeat_ok(result)
        await _record_silence(config, event_bus, task, ok=ok, conv_id=conv_id)
        result_text = result.text if result else "(no response)"
        # The heartbeat_status tool's structured summary (#553), when the turn
        # called it — preferred as the quiet-cycle notification body.
        summary = ""
        if result is not None and isinstance(result.data, dict):
            summary = str(result.data.get("summary") or "")
        if response_starts_with_sentinel(result_text, SILENT_SENTINEL) and result and result.termination_reason is None:
            # Suppressed cycles must stay distinguishable from crashed ones in
            # the log — the notification that didn't happen is otherwise the
            # only trace, and an absence isn't diagnosable.
            log.info("Scheduled task %r returned %s — suppressing notification", task.name, SILENT_SENTINEL)
        else:
            await _notify_task_complete(
                config,
                event_bus,
                task.name,
                result_text,
                ok,
                conv_id,
                summary=summary,
            )
        return {
            "task_name": task.name,
            "channel": channel,
            "response": result_text,
            "is_ok": ok,
            "context_id": None,
        }
    except Exception as e:
        log.error(f"Scheduled task '{task.name}' failed: {e}", exc_info=True)
        if snap_skill:
            # A crashed run may have written partial vault state — capture it
            # so the damage is inspectable and revertable (#2738).
            await vault_history.snapshot_if_dirty(config, skill=snap_skill, conv_id=conv_id, phase="post-run")
        # A crashed run is not silence — it already alerts loudly via the
        # error notification below. Record it as non-quiet so it resets any
        # quiet streak / dead-man baseline (#958).
        await _record_silence(config, event_bus, task, ok=False, conv_id=conv_id)
        await _notify_task_complete(
            config,
            event_bus,
            task.name,
            f"[error: {e}]",
            ok=False,
            conv_id=conv_id,
        )
        return {
            "task_name": task.name,
            "channel": channel,
            "response": f"[error: scheduled task failed: {e}]",
            "is_ok": False,
            "context_id": None,
        }


async def _run_stage_pipeline(config, event_bus, manager, task: ScheduleTask) -> dict:
    """Run a staged pipeline task (#2169): groups ascend, stages within
    each group run concurrently under ``schedules.stage_concurrency``.

    Each stage becomes its own scheduled turn:

    - ``runtime: local`` stages run via the agent loop, exactly like a
      single-turn task (same tool policy, skill gates, run-mode block).
    - ``runtime: scavenger`` stages dispatch through the executor
      registered for that runtime
      (``schedule_stages.register_stage_runtime``); with no executor
      registered, the stage fails with an explicit error instead of
      silently running locally.

    Any stage failure halts the pipeline: later groups do not run, and
    the failure context (stage, group, error) rides the response and
    notification.
    """
    from .context import TaskMode
    from .conversation_manager import TurnKind

    channel = task.channel or f"schedule:{task.name}"
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    skill_dir = _resolve_skill_dir(config, task)
    allowed_tools_set, preapproved, shell_patterns, email_recipients = _resolve_tool_policy(task, skill_dir)

    # Effective run mode for this run (#2654): pipeline override > most
    # restrictive skill override > global default — same resolution as
    # the single-turn path.
    skill_map = {s.name: s for s in config.discovered_skills}
    task_skills = [skill_map[name] for name in task.required_skills if name in skill_map]
    effective_run_mode = resolve_run_mode(config, task=task, skills=task_skills)

    # Dream/garden pipelines snapshot vault/agent around the whole run (#2738).
    snap_skill = _vault_snapshot_skill(task)
    snap_conv_id = f"schedule-{task.name}-{timestamp}"

    try:
        if task.required_servers:
            from .mcp_client import MCPReadinessError, get_registry

            registry = get_registry()
            if not registry:
                raise MCPReadinessError(
                    f"Required MCP server(s) {task.required_servers} declared for task {task.name!r}, but MCP is not initialized"
                )
            await registry.wait_for_servers(task.required_servers, timeout=task.server_timeout)

        from .polling import build_task_preamble

        preamble = build_task_preamble("scheduled task", task.name)
        # Pre-script runs once per pipeline (not per stage) so a script
        # with side effects isn't N-executed; its output rides every
        # stage prompt like the single-turn path.
        pre_output = await _run_pre_script(config, task)
        pre_block = f"<pre_script_output>\n{pre_output.rstrip()}\n</pre_script_output>\n\n" if pre_output else ""
        run_mode_block = run_mode_prompt_block(effective_run_mode)

        async def _run_local_stage(stage: Stage) -> str:
            """Run one stage as a local scheduled turn; raise on failure."""
            stage_name = stage_do(stage)
            stage_conv = f"schedule-{task.name}-{timestamp}-stage-{uuid4().hex[:8]}"
            stage_model = stage_with(stage) or task.model
            # The stage's `do` skill joins the task's required skills for
            # this turn only — same #731 capability gate as before.
            stage_skills = list(task.required_skills)
            if stage_name and stage_name not in stage_skills:
                stage_skills.append(stage_name)

            async def setup_stage_ctx(ctx: "Context") -> None:
                if stage_model:
                    ctx.active_model = stage_model
                if allowed_tools_set is not None:
                    ctx.tools.allowed = allowed_tools_set
                    ctx.tools.preapproved = preapproved
                if task.disallowed_tools:
                    ctx.tools.disallowed = set(task.disallowed_tools)
                if shell_patterns:
                    ctx.tools.preapproved_shell_patterns = shell_patterns
                if email_recipients is not None:
                    ctx.tools.preapproved_email_recipients = email_recipients
                # Override channel info so events land in the right place
                ctx.channel_id = channel
                ctx.channel_name = channel
                await _activate_required_skills(ctx, config, stage_skills, task.name)

            body = substitute_skill_placeholders(stage_prompt(stage) or task.body, skill_dir=skill_dir)
            loaded_skills = _render_required_skill_bodies(config, stage_skills)
            prompt = preamble + run_mode_block + (f"{loaded_skills}\n\n" if loaded_skills else "") + pre_block + body
            future = await manager.enqueue_turn(
                conv_id=stage_conv,
                kind=TurnKind.SCHEDULED_TASK,
                prompt=prompt,
                history=[],
                task_mode=TaskMode.SCHEDULED,
                user_id=f"schedule-{task.source}",
                context_setup=setup_stage_ctx,
                metadata={
                    "task_name": task.name,
                    "channel": channel,
                    "run_mode": effective_run_mode,
                    "stage_do": stage_name,
                    "stage_group": stage_group(stage),
                    "stage_runtime": stage_runtime(stage),
                },
            )
            result = await future
            if result is None:
                raise StageFailure(f"stage {stage_name!r} produced no result")
            termination = getattr(result, "termination_reason", None)
            if termination is not None:
                raise StageFailure(f"stage {stage_name!r} ended abnormally: {termination}")
            return result.text or ""

        async def _execute(stage: Stage) -> str:
            runtime = stage_runtime(stage)
            if runtime == RUNTIME_LOCAL:
                return await _run_local_stage(stage)
            executor = get_stage_runtime(runtime)
            if executor is None:
                raise StageFailure(
                    f"no stage runtime executor registered for {runtime!r}; "
                    f"the runtime that owns it must be loaded before stage {stage_do(stage)!r} can run"
                )
            return await executor(stage)

        try:
            stage_concurrency = int(config.schedules.stage_concurrency)
        except (TypeError, ValueError):
            log.warning("schedules.stage_concurrency is not a usable int; using %d", DEFAULT_STAGE_CONCURRENCY)
            stage_concurrency = DEFAULT_STAGE_CONCURRENCY
        if snap_skill:
            # Snapshot manual state before the pipeline runs (#2738).
            await vault_history.snapshot_if_dirty(config, skill=snap_skill, conv_id=snap_conv_id, phase="pre-run")
        pipeline = await run_stage_pipeline(task.stages, _execute, concurrency=stage_concurrency)
        if snap_skill:
            # Capture everything the pipeline wrote (#2738).
            await vault_history.snapshot_if_dirty(config, skill=snap_skill, conv_id=snap_conv_id, phase="post-run")

        if pipeline.ok:
            parts = [
                f"[stage {stage_do(outcome.stage)}] {outcome.text.strip() or '(no response)'}"
                for outcome in pipeline.outcomes
            ]
            response_text = "\n".join(parts) if parts else "(no stages ran)"
            ok = True
        else:
            failed = pipeline.failure
            detail = failed.error if failed is not None else "unknown error"
            failed_do = stage_do(failed.stage) if failed is not None else "?"
            response_text = (
                f"[error: stage {failed_do!r} (group {pipeline.halted_group}) failed: {detail}; "
                f"pipeline halted — later groups were not run]"
            )
            ok = False
        # A halted pipeline is not silence — record it so any dead-man
        # baseline resets and the quiet streak breaks (#958).
        await _record_silence(config, event_bus, task, ok=ok)
        await _notify_task_complete(config, event_bus, task.name, response_text, ok)
        return {
            "task_name": task.name,
            "channel": channel,
            "response": response_text,
            "is_ok": ok,
            "context_id": None,
        }
    except Exception as e:
        log.error(f"Scheduled task '{task.name}' failed: {e}", exc_info=True)
        if snap_skill:
            # A crashed pipeline may have written partial vault state (#2738).
            await vault_history.snapshot_if_dirty(config, skill=snap_skill, conv_id=snap_conv_id, phase="post-run")
        # A crashed run is not silence — it already alerts loudly via the
        # error notification below. Record it as non-quiet so it resets any
        # quiet streak / dead-man baseline (#958).
        await _record_silence(config, event_bus, task, ok=False)
        await _notify_task_complete(
            config,
            event_bus,
            task.name,
            f"[error: {e}]",
            ok=False,
        )
        return {
            "task_name": task.name,
            "channel": channel,
            "response": f"[error: scheduled task failed: {e}]",
            "is_ok": False,
            "context_id": None,
        }


async def _notify_task_complete(
    config,
    event_bus,
    task_name: str,
    response: str,
    ok: bool,
    conv_id: str = "",
    summary: str = "",
) -> None:
    """Append an inbox notification for a scheduled-task run.

    ``summary`` is the structured reason recorded by the ``heartbeat_status``
    tool (#553), carried on the turn result's ``data``. On a quiet cycle the
    body prefers that summary and otherwise strips the legacy ``HEARTBEAT_OK``
    sentinel, so the sentinel text never leaks into the user-visible body.
    """
    from . import notifications
    from .sentinels import strip_leading_sentinel

    title = f"Scheduled: {task_name}" if ok else f"Scheduled task alert: {task_name}"
    summary = summary.strip()
    if ok:
        # Quiet cycle: structured summary if present, else the response with
        # the legacy sentinel removed so it can't leak into the body (#553).
        body = summary or strip_leading_sentinel(response.strip(), "HEARTBEAT_OK")
        if not body:
            body = "Nothing to report."
    else:
        body = summary or (response.strip().splitlines()[0] if response.strip() else "")
    if len(body) > 160:
        body = body[:157] + "..."
    try:
        await notifications.notify(
            config,
            event_bus,
            category="schedule",
            title=title,
            body=body,
            priority="high" if not ok else "normal",
            conv_id=conv_id or None,
        )
    except Exception as e:
        log.warning(f"Failed to emit schedule notification: {e}")


# -- Timer loop ---------------------------------------------------------------


_SCHEDULE_POLL_INTERVAL = 60

# A mise section reports usable capacity when it is healthy (``ok``) or
# actively reporting work (``ripe``). ``waiting``/``idle``/``fault`` and an
# absent section all mean "no capacity verifiable right now" (#2164).
_CAPACITY_READY_STATUSES = frozenset({STATUS_OK, STATUS_RIPE})


def _capacity_deferral(
    task: ScheduleTask,
    *,
    active_count: int,
    max_concurrent: int,
    heavy_locked: bool,
    snapshot: "MiseSnapshot | None",
) -> str | None:
    """Return the reason a due task must defer, or ``None`` to launch it.

    Pure decision function for the three capacity rules of the dispatch
    loop (#2164), so tests exercise the gate without running a timer:

    - **Concurrency cap** — at most ``max_concurrent`` scheduled turns run
      at once; a burst of staggered cron slots defers instead of stampeding.
    - **Heavy serialization** — a ``heavy: true`` task defers while another
      heavy task holds the timer's lock.
    - **Declared capacity** — ``requires-capacity: <section>`` defers unless
      the collected snapshot carries that section in a ready status. A
      missing section fails closed: an unverifiable precondition is an
      unmet one.
    """
    if active_count >= max_concurrent:
        return f"concurrency cap reached ({active_count}/{max_concurrent} running)"
    if task.heavy and heavy_locked:
        return "another heavy task is already running"
    if task.requires_capacity:
        section = snapshot.section(task.requires_capacity) if snapshot is not None else None
        if section is None:
            return f"mise section {task.requires_capacity!r} is unavailable"
        if section.status not in _CAPACITY_READY_STATUSES:
            return f"mise section {task.requires_capacity!r} status is {section.status!r} — {section.summary or 'no summary'}"
    return None


async def run_schedule_timer(config, event_bus, manager, shutdown_event, on_result=None, poll_interval=None):
    """Run the schedule timer loop.

    Discovers schedule files, checks if tasks are due, and runs them — with
    capacity-aware dispatch (#2164): a concurrency cap, heavy-task
    serialization, and mise-section capacity gates defer tasks whose
    resources are not verifiably available instead of launching them blind.
    """
    from .polling import run_polling_loop

    interval = poll_interval or _SCHEDULE_POLL_INTERVAL
    running_tasks: set[str] = set()
    in_flight: set[asyncio.Task] = set()
    heavy_lock = asyncio.Lock()
    mise_ctx = None

    def _mise_context():
        """Lazily build the throwaway context capacity-gate probes collect through."""
        nonlocal mise_ctx
        if mise_ctx is None:
            from .context import Context

            mise_ctx = Context(config=config, event_bus=event_bus)
        return mise_ctx

    log.info("Schedule timer starting")

    async def _tick():
        tasks = discover_schedules(config)
        if not tasks:
            return

        try:
            max_concurrent = max(1, int(config.schedules.max_concurrent_tasks))
        except (TypeError, ValueError):
            log.warning("schedules.max_concurrent_tasks is not a usable int; using 2")
            max_concurrent = 2

        pending = [t for t in tasks if t.enabled and t.name not in running_tasks]

        # Condition-driven tasks evaluate against a fresh snapshot (#2163).
        # Collect at most once per tick, and only when a predicate-bearing
        # task can actually use it (cooldown elapsed) — cooldown-only and
        # clock-driven setups pay nothing.
        snapshot: MiseSnapshot | None = None
        now = time.time()
        needs_board = False
        for t in pending:
            if not t.trigger:
                continue
            spec = parse_trigger(t.trigger)
            if spec is None or not spec.has_predicates:
                continue
            if cooldown_elapsed(read_last_run(config, t.name), spec.cooldown_sec, now):
                needs_board = True
                break
        if needs_board:
            snapshot = await _snapshot_for_triggers(config, event_bus)

        # Capacity gates (#2164): one mise collection per tick, shared by
        # every capacity-gated task that came due; only attempted when such
        # a task is actually due. Kept separate from the trigger snapshot,
        # which collects the full board only when a predicate needs it.
        needed_sections = sorted({task.requires_capacity for task in pending if task.requires_capacity})
        capacity_state: "MiseSnapshot | None" = None
        capacity_failed = False

        async def capacity_snapshot():
            nonlocal capacity_state, capacity_failed
            if capacity_failed:
                return None
            if capacity_state is None:
                try:
                    capacity_state = await collect_mise(_mise_context(), sections=needed_sections)
                except Exception as exc:  # noqa: BLE001 - a broken collector must not break the timer
                    capacity_failed = True
                    log.warning("Mise collection for capacity gates failed; gated tasks will defer: %s", exc)
            return capacity_state

        for task in pending:
            if task.trigger:
                # A trigger task may still carry a cron expression; when it
                # does, both gates must pass (AND) — cron sets the earliest
                # fire time, the trigger the readiness.
                if is_cron_expression(task.schedule) and not is_due(config, task):
                    continue
                decision = trigger_decision(config, task, snapshot, now=now)
                if not decision.ripe:
                    if decision.reasons:
                        log.debug("Trigger for '%s' not met: %s", task.name, "; ".join(decision.reasons))
                    continue
            elif not is_due(config, task):
                continue

            gate_snapshot = await capacity_snapshot() if task.requires_capacity else None
            deferral = _capacity_deferral(
                task,
                active_count=len(running_tasks),
                max_concurrent=max_concurrent,
                heavy_locked=heavy_lock.locked(),
                snapshot=gate_snapshot,
            )
            if deferral:
                log.info(f"Schedule '{task.name}' is due but deferred: {deferral}")
                continue

            log.info(f"Schedule '{task.name}' is due, executing")
            running_tasks.add(task.name)

            async def _run(t=task):
                try:
                    if t.heavy:
                        # Serialize heavy turns: the lock is held for the
                        # whole run, and last_run is written only once this
                        # task actually starts executing.
                        async with heavy_lock:
                            write_last_run(config, t.name)
                            await _dispatch(t)
                    else:
                        write_last_run(config, t.name)
                        await _dispatch(t)
                except Exception as e:
                    log.error(f"Schedule '{t.name}' execution failed: {e}")
                finally:
                    running_tasks.discard(t.name)

            async def _dispatch(t=task):
                result = await run_schedule_task(config, event_bus, manager, t)
                if on_result:
                    try:
                        await on_result(result)
                    except Exception as e:
                        log.error(f"Schedule result callback failed: {e}")
                elif result["is_ok"]:
                    log.info(f"Schedule '{t.name}': HEARTBEAT_OK")
                else:
                    log.info(f"Schedule '{t.name}' response: {result['response'][:200]}")

            t = asyncio.create_task(_run())
            in_flight.add(t)
            t.add_done_callback(in_flight.discard)

    try:
        await run_polling_loop(
            interval=interval,
            shutdown_event=shutdown_event,
            on_tick=_tick,
            label="Schedule",
        )
    finally:
        # Await in-flight tasks on shutdown
        if in_flight:
            log.info(f"Waiting for {len(in_flight)} in-flight scheduled task(s)")
            await asyncio.gather(*in_flight, return_exceptions=True)

    log.info("Schedule timer stopped")
