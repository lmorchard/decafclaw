"""Mise en Place — deterministic state collection for DecafClaw (#2161).

Autonomous turns currently start blind and spend several exploratory tool
calls discovering whether there is anything to do. This module compiles the
house state into one unified status board: a registry of *probes*, each
returning a small :class:`MiseSection`, executed concurrently with per-probe
timeouts and error isolation. No LLM calls, no raw payloads — sections carry
counts, short summaries, and pointers.

Core owns only what core knows about: ``resources`` (host gauges and active
background jobs), ``temporal`` (clock, timezone, upcoming calendar wakes),
``vault_cadence`` (dream/garden staleness and unprocessed journal depth),
``schedules`` (cron inventory plus degraded/failed runs), ``events`` (recent
out-of-band telemetry from the rolling event buffer, #2166), and ``backlog``
(unified work items from the registered work-item adapters, #2168).
Everything else is contributed by trusted skills through ``MISE_PROBES`` /
``get_mise_probes`` in their ``tools.py``; core never imports or names an
external integration.

The snapshot shape is stable JSON so callers can persist it as ``mise.json``
and inject slices into a prompt::

    {
      "schema_version": 1,
      "generated_at": "...",
      "attention_count": 2,
      "sections": [
        {"name": "resources", "status": "ok", "attention_count": 0, ...}
      ]
    }

Status vocabulary: ``ok`` (healthy), ``ripe`` (work available), ``idle``
(nothing to do), ``waiting`` (blocked on something external), ``fault``
(probe or underlying source failed).
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import inspect
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from .scheduled_activity import collect_scheduled_activity, collection_cache

if TYPE_CHECKING:
    from .context import Context

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1

STATUS_OK = "ok"
STATUS_RIPE = "ripe"
STATUS_IDLE = "idle"
STATUS_WAITING = "waiting"
STATUS_FAULT = "fault"

STATUSES = (STATUS_OK, STATUS_RIPE, STATUS_IDLE, STATUS_WAITING, STATUS_FAULT)

# Section ids core owns. Kept in display/execution order.
CORE_SECTIONS = ("resources", "temporal", "vault_cadence", "schedules", "events", "backlog")

#: Core sections a lightweight wake (unattended system turn, scheduled task,
#: or ordinary background wake) asks for (#2162). Omits ``temporal`` because
#: the wake prompt already carries its own clock/calendar reason, and keeps
#: the collection cheap without running every registered skill probe.
#: ``events`` rides along (#2166): reading the rolling buffer is one file
#: read, and the scheduler should see out-of-band telemetry without paying
#: for a wake.
LIGHTWEIGHT_SECTIONS = ("resources", "vault_cadence", "schedules", "events")

DEFAULT_PROBE_TIMEOUT_SEC = 5.0
DEFAULT_MAX_CONCURRENCY = 8

#: An exited ``error`` background job counts toward the resources attention
#: only within this window after it finishes (#2450). Older failures are
#: history, not live pressure — the completion wake already reported them,
#: and holding the board in ``ripe`` until the next daemon restart confused
#: a historical command failure with work ready to pick up.
FAILED_JOB_ATTENTION_WINDOW_SEC = 900.0  # 15 minutes

# Skill tools.py modules are only imported when their source advertises a mise
# contract. This keeps collection from executing every bundled skill's module
# (and, more importantly, never imports an untrusted workspace skill).
_MISE_PROBE_MARKERS = ("MISE_PROBES", "get_mise_probes")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class MiseSection:
    """One probe's uniform result envelope.

    ``pointers`` carry references only (vault/workspace paths or issue/PR
    URLs), never raw transcripts or message bodies. ``data`` is a compact
    structured dict for callers that need counts or metadata.
    """

    name: str
    status: str = STATUS_OK
    attention_count: int = 0
    summary: str = ""
    pointers: list[str] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    duration_ms: int = 0
    collected_at: str = field(default_factory=_now_iso)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("MiseSection.name must be a non-empty string")
        self.name = self.name.strip()
        if self.status not in STATUSES:
            raise ValueError(f"MiseSection.status must be one of {STATUSES}, got {self.status!r}")
        if isinstance(self.attention_count, bool) or not isinstance(self.attention_count, int):
            raise ValueError("MiseSection.attention_count must be an int")
        if self.attention_count < 0:
            raise ValueError("MiseSection.attention_count must be >= 0")
        if not isinstance(self.pointers, list):
            self.pointers = list(self.pointers)
        if not isinstance(self.data, dict):
            raise ValueError("MiseSection.data must be a dict")
        if not self.collected_at:
            self.collected_at = _now_iso()

    @classmethod
    def from_mapping(cls, name: str, payload: Mapping[str, Any]) -> MiseSection:
        """Build a section from a probe's dict result, ignoring unknown keys."""
        known = {f.name for f in fields(cls)}
        values = {key: value for key, value in payload.items() if key in known}
        values.setdefault("name", name)
        if not values.get("name"):
            values["name"] = name
        return cls(**values)

    def to_dict(self) -> dict[str, Any]:
        # asdict preserves field order and picks up future envelope fields
        # automatically — no hand-maintained key list to drift.
        return asdict(self)


ProbeResult = MiseSection | Mapping[str, Any] | None
ProbeFn = Callable[["Context"], Awaitable[ProbeResult] | ProbeResult]
# Public alias so embedders/tests can annotate a probe without importing the
# internal `ProbeFn` name.
MiseProbe = ProbeFn


@dataclass
class MiseSnapshot:
    """The complete collected board — the payload persisted as ``mise.json``."""

    sections: list[MiseSection] = field(default_factory=list)
    generated_at: str = field(default_factory=_now_iso)
    schema_version: int = SCHEMA_VERSION

    @property
    def attention_count(self) -> int:
        return sum(section.attention_count for section in self.sections)

    @property
    def faults(self) -> list[MiseSection]:
        return [section for section in self.sections if section.status == STATUS_FAULT]

    def section(self, name: str) -> MiseSection | None:
        for section in self.sections:
            if section.name == name:
                return section
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "generated_at": self.generated_at,
            "attention_count": self.attention_count,
            "sections": [section.to_dict() for section in self.sections],
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=False)


@dataclass
class _ProbeEntry:
    name: str
    probe: ProbeFn
    timeout: float | None = None


class MiseRegistry:
    """An expandable registry of state probes.

    ``MiseRegistry()`` starts with the core probes. Pass
    ``include_core=False`` for isolated tests or embedders that only want
    their own probes. ``collect()`` discovers trusted skill probes on every
    run, filters by ``sections``, and gathers everything concurrently.
    """

    def __init__(
        self,
        *,
        include_core: bool = True,
        timeout: float | None = None,
        max_concurrency: int | None = None,
    ) -> None:
        self._probes: dict[str, _ProbeEntry] = {}
        self.timeout = timeout
        self.max_concurrency = max_concurrency
        if include_core:
            register_core_probes(self)

    # -- registration -----------------------------------------------------

    def register(self, name: str, probe: ProbeFn, *, timeout: float | None = None) -> None:
        """Register ``probe`` under the stable section id ``name``."""
        if not isinstance(name, str) or not name.strip():
            raise ValueError("probe name must be a non-empty string")
        name = name.strip()
        if not callable(probe):
            raise ValueError(f"probe for {name!r} must be callable")
        if name in self._probes:
            raise ValueError(f"a mise probe named {name!r} is already registered")
        self._probes[name] = _ProbeEntry(name=name, probe=probe, timeout=timeout)

    def register_mise_probe(self, name: str, probe: ProbeFn, *, timeout: float | None = None) -> None:
        """Alias for :meth:`register`."""
        self.register(name, probe, timeout=timeout)

    def unregister(self, name: str) -> bool:
        return self._probes.pop(name, None) is not None

    def names(self) -> list[str]:
        return list(self._probes)

    def __contains__(self, name: object) -> bool:
        return name in self._probes

    # -- collection -------------------------------------------------------

    async def collect(
        self,
        ctx: "Context",
        sections: Sequence[str] | str | None = None,
    ) -> MiseSnapshot:
        """Run selected probes concurrently and return the assembled snapshot.

        One failing probe never fails the collection: its section becomes
        ``status="fault"`` with the error attached, and every other probe
        still contributes. Unknown section ids are ignored.
        """
        entries = dict(self._probes)
        for name, probe in _discover_skill_probes(getattr(ctx, "config", None)):
            entries.setdefault(name, _ProbeEntry(name=name, probe=probe))

        requested = _normalize_sections(sections)
        if requested is None:
            selected = list(entries.values())
        else:
            selected = [entries[name] for name in requested if name in entries]

        config = getattr(ctx, "config", None)
        default_timeout = self.timeout
        if default_timeout is None:
            default_timeout = float(
                getattr(getattr(config, "mise", None), "probe_timeout_sec", DEFAULT_PROBE_TIMEOUT_SEC)
            )
        limit = self.max_concurrency
        if limit is None:
            limit = int(getattr(getattr(config, "mise", None), "max_concurrency", DEFAULT_MAX_CONCURRENCY))
        semaphore = asyncio.Semaphore(max(1, limit))

        async def run(entry: _ProbeEntry) -> MiseSection:
            started = time.perf_counter()
            timeout = entry.timeout if entry.timeout is not None else default_timeout
            async with semaphore:
                try:
                    async with asyncio.timeout(timeout):
                        section = _coerce_section(entry.name, await _invoke_probe(entry.probe, ctx))
                    if section is None:
                        raise RuntimeError("probe returned no section")
                    section.duration_ms = int((time.perf_counter() - started) * 1000)
                    return section
                except TimeoutError:
                    log.warning("mise probe %r timed out after %ss", entry.name, timeout)
                    return _fault_section(entry.name, f"probe timed out after {timeout:g}s", started)
                except Exception as exc:  # noqa: BLE001 - isolation is the contract
                    log.warning("mise probe %r failed: %s", entry.name, exc)
                    return _fault_section(entry.name, f"{type(exc).__name__}: {exc}", started)

        # One cache per collection pass (#2401): probes that need scheduled
        # activity share parsed records instead of each re-reading the same
        # sessions/*/archive.jsonl files.
        with collection_cache():
            results = await asyncio.gather(*(run(entry) for entry in selected))
        return MiseSnapshot(sections=list(results))


def _normalize_sections(sections: Sequence[str] | str | None) -> list[str] | None:
    if sections is None:
        return None
    if isinstance(sections, str):
        return [sections] if sections else []
    return [str(name) for name in sections]


async def _invoke_probe(probe: ProbeFn, ctx: "Context") -> ProbeResult:
    """Call a probe, awaiting coroutines and running sync probes in a thread.

    A probe may declare either ``(ctx)`` (the common case, matching
    ``get_tools(ctx)``) or no arguments; registration stays simple.
    """
    accepts_ctx = _probe_accepts_argument(probe)
    callable_probe = cast(Any, probe)
    if inspect.iscoroutinefunction(probe):
        return await (callable_probe(ctx) if accepts_ctx else callable_probe())
    result = await asyncio.to_thread(callable_probe, ctx) if accepts_ctx else await asyncio.to_thread(callable_probe)
    if inspect.isawaitable(result):
        return await result
    return result


def _probe_accepts_argument(probe: ProbeFn) -> bool:
    try:
        signature = inspect.signature(probe)
    except (TypeError, ValueError):
        return True
    for parameter in signature.parameters.values():
        if parameter.kind in (parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD, parameter.VAR_POSITIONAL):
            return True
    return False


def _coerce_section(name: str, result: ProbeResult) -> MiseSection:
    if result is None:
        raise RuntimeError("probe returned no section")
    if isinstance(result, MiseSection):
        if not result.name:
            result.name = name
        return result
    if isinstance(result, Mapping):
        return MiseSection.from_mapping(name, result)
    raise TypeError(f"probe must return MiseSection, dict, or None; got {type(result).__name__}")


def _fault_section(name: str, error: str, started: float) -> MiseSection:
    return MiseSection(
        name=name,
        status=STATUS_FAULT,
        summary="probe failed",
        error=error,
        duration_ms=int((time.perf_counter() - started) * 1000),
    )


# ---------------------------------------------------------------------------
# Trusted skill discovery
# ---------------------------------------------------------------------------


def _discover_skill_probes(config: Any) -> list[tuple[str, ProbeFn]]:
    """Collect ``MISE_PROBES`` / ``get_mise_probes`` from trusted skills.

    Applies ``tools_grant_capability`` exactly like the tool loader: a
    workspace-tier (agent-authorable) skill's ``tools.py`` is never imported
    before activation, so it cannot inject a probe into the collector (#741).
    """
    if config is None:
        return []
    from .skills import tools_grant_capability
    from .tools.native_tools import _load_native_tools

    discovered = config.discovered_skills if hasattr(config, "discovered_skills") else []
    found: list[tuple[str, ProbeFn]] = []
    for info in discovered:
        if not getattr(info, "has_native_tools", False):
            continue
        if not tools_grant_capability(info):
            log.warning("Skipping mise probes from untrusted skill %r", getattr(info, "name", "?"))
            continue
        tools_dir = getattr(info, "tools_location", None) or getattr(info, "location", None)
        if tools_dir is None:
            continue
        tools_path = Path(tools_dir) / "tools.py"
        try:
            source = tools_path.read_text(encoding="utf-8")
        except OSError:
            continue
        if not any(marker in source for marker in _MISE_PROBE_MARKERS):
            continue
        try:
            _, _, module = _load_native_tools(info)
        except Exception as exc:  # noqa: BLE001 - a broken skill must not break the board
            log.warning("Failed to load mise probes for skill %r: %s", getattr(info, "name", "?"), exc)
            continue
        found.extend(_probe_entries_from_module(getattr(info, "name", "?"), module, config))
    return found


def _probe_entries_from_module(skill_name: str, module: Any, config: Any) -> list[tuple[str, ProbeFn]]:
    entries: list[tuple[str, ProbeFn]] = []

    exported = getattr(module, "MISE_PROBES", None)
    if callable(exported) and not isinstance(exported, Mapping):
        try:
            exported = exported(config)
        except Exception as exc:  # noqa: BLE001
            log.warning("Skill %r MISE_PROBES callable failed: %s", skill_name, exc)
            exported = None
    entries.extend(_coerce_probe_entries(exported))

    getter = getattr(module, "get_mise_probes", None)
    if callable(getter):
        try:
            produced = getter(config)
        except Exception as exc:  # noqa: BLE001
            log.warning("Skill %r get_mise_probes failed: %s", skill_name, exc)
            produced = None
        entries.extend(_coerce_probe_entries(produced))

    unique: list[tuple[str, ProbeFn]] = []
    seen: set[str] = set()
    for name, probe in entries:
        if name in seen or not callable(probe):
            continue
        seen.add(name)
        unique.append((name, probe))
    return unique


def _coerce_probe_entries(value: Any) -> list[tuple[str, ProbeFn]]:
    if not value:
        return []
    if isinstance(value, Mapping):
        return [(str(name), cast(ProbeFn, probe)) for name, probe in value.items() if callable(probe)]
    if isinstance(value, (list, tuple)):
        out: list[tuple[str, ProbeFn]] = []
        for item in value:
            if isinstance(item, (list, tuple)) and len(item) == 2 and callable(item[1]):
                out.append((str(item[0]), cast(ProbeFn, item[1])))
        return out
    return []


# ---------------------------------------------------------------------------
# Core probes
# ---------------------------------------------------------------------------


def register_core_probes(registry: MiseRegistry) -> None:
    """Register the probes core DecafClaw owns."""
    registry.register("resources", probe_resources)
    registry.register("temporal", probe_temporal)
    registry.register("vault_cadence", probe_vault_cadence)
    registry.register("schedules", probe_schedules)
    registry.register("events", probe_events)
    registry.register("backlog", probe_backlog)


async def probe_resources(ctx: "Context") -> MiseSection:
    """Host capacity plus background-job pressure.

    Thresholds are deliberately conservative: the point is to warn before a
    build or test run falls over, not to narrate every gauge. Background
    jobs are split into currently running (counted in the summary) and
    finished history (#2450): hours-old ``completed`` jobs no longer inflate
    the count, and an ``error`` job only flags attention while it is fresh
    enough to be unattended — within ``FAILED_JOB_ATTENTION_WINDOW_SEC`` of
    finishing — so stale history cannot pin the board in ``ripe``.
    """
    from . import host_metrics

    static = await asyncio.to_thread(host_metrics.collect_static)
    memory = static.get("memory") or {}
    load = static.get("load") or {}
    disk = static.get("disk_root") or {}
    cpu_count = static.get("cpu_count") or 1
    jobs = _active_background_jobs()
    running_jobs = [job for job in jobs if job["status"] == "running"]
    finished_jobs = [job for job in jobs if job["status"] != "running"]

    attention: list[str] = []
    critical = False
    mem_pct = memory.get("used_percent")
    if isinstance(mem_pct, (int, float)):
        if mem_pct >= 90:
            critical = True
            attention.append(f"memory {mem_pct:.0f}%")
        elif mem_pct >= 80:
            attention.append(f"memory {mem_pct:.0f}%")
    load_one = load.get("one")
    if isinstance(load_one, (int, float)):
        if load_one >= cpu_count * 1.5:
            critical = True
            attention.append(f"load {load_one:.1f}")
        elif load_one >= cpu_count:
            attention.append(f"load {load_one:.1f}")
    disk_pct = disk.get("used_percent")
    if isinstance(disk_pct, (int, float)):
        if disk_pct >= 95:
            critical = True
            attention.append(f"disk {disk_pct:.0f}%")
        elif disk_pct >= 85:
            attention.append(f"disk {disk_pct:.0f}%")

    window_ms = FAILED_JOB_ATTENTION_WINDOW_SEC * 1000
    failed_jobs = [
        job for job in finished_jobs if job["status"] == "error" and (job.get("finished_ms_ago") or 0) <= window_ms
    ]
    attention.extend(f"job {job['job_id']} error" for job in failed_jobs)

    if critical:
        status = STATUS_FAULT
    elif attention:
        status = STATUS_RIPE
    else:
        status = STATUS_OK

    parts = []
    if isinstance(mem_pct, (int, float)):
        parts.append(f"mem {mem_pct:.0f}%")
    if isinstance(load_one, (int, float)):
        parts.append(f"load {load_one:.1f}/{cpu_count}")
    if isinstance(disk_pct, (int, float)):
        parts.append(f"disk {disk_pct:.0f}%")
    parts.append(f"{len(running_jobs)} running bg job{'s' if len(running_jobs) != 1 else ''}")

    return MiseSection(
        name="resources",
        status=status,
        attention_count=len(attention),
        summary=" · ".join(parts),
        data={
            "cpu_count": cpu_count,
            "memory": memory,
            "load": load,
            "disk_root": disk,
            "process_count": static.get("process_count"),
            "uptime_seconds": static.get("uptime_seconds"),
            "background_jobs": running_jobs,
            "finished_jobs": finished_jobs,
        },
    )


def _active_background_jobs() -> list[dict[str, Any]]:
    """Aggregate jobs from every conversation's manager, without creating one.

    Every retained job is reported — running and finished alike — so callers
    can tell live work from history. Running jobs carry ``elapsed_ms`` from
    start; jobs that left RUNNING also carry ``finished_ms_ago``, measured
    from ``finished_at`` rather than ``started_at`` (#2450), so a finished
    job's age reflects how long ago it ended, not how long it ran.
    """
    try:
        from .skills.background._registry import _managers
    except Exception:  # noqa: BLE001 - optional subsystem
        return []
    now = time.monotonic()
    jobs: list[dict[str, Any]] = []
    for manager in list(_managers.values()):
        for job in list(getattr(manager, "jobs", {}).values()):
            status = getattr(job.status, "value", str(job.status))
            started_at = getattr(job, "started_at", now)
            entry: dict[str, Any] = {
                "job_id": getattr(job, "job_id", ""),
                "status": status,
                "command": getattr(job, "command", "")[:120],
                "pid": getattr(job, "pid", None),
                "conv_id": getattr(job, "conv_id", ""),
                "elapsed_ms": max(0, int((now - started_at) * 1000)),
            }
            finished_at = getattr(job, "finished_at", None)
            if finished_at is not None:
                entry["finished_ms_ago"] = max(0, int((now - finished_at) * 1000))
            jobs.append(entry)
    jobs.sort(key=lambda item: (item["conv_id"], item["job_id"]))
    return jobs


async def probe_temporal(ctx: "Context") -> MiseSection:
    """Clock, timezone, quiet-hours setting, and upcoming calendar wakes."""
    from .calendar_events import load_all_calendar_events

    now = datetime.now().astimezone()
    events = await asyncio.to_thread(load_all_calendar_events, ctx.config)
    horizon = now.timestamp() + 7 * 86400
    upcoming = [
        event
        for event in events
        if getattr(event, "status", "pending") == "pending"
        and getattr(event, "fire_at_ts", 0) >= now.timestamp()
        and getattr(event, "fire_at_ts", 0) <= horizon
    ]
    upcoming.sort(key=lambda event: event.fire_at_ts)

    quiet_hours = getattr(getattr(ctx.config, "agent", None), "quiet_hours", "") or ""
    offset = now.utcoffset()

    return MiseSection(
        name="temporal",
        status=STATUS_OK,
        attention_count=0,
        summary=f"{now:%Y-%m-%d %H:%M %Z} · {len(upcoming)} upcoming wake{'s' if len(upcoming) != 1 else ''}",
        data={
            "now": now.isoformat(),
            "timezone": str(now.tzinfo),
            "utc_offset_seconds": int(offset.total_seconds()) if offset is not None else 0,
            "quiet_hours": quiet_hours,
            "upcoming_wakes": [
                {
                    "event_id": event.event_id,
                    "title": event.title,
                    "fire_at": event.fire_at,
                    "conv_id": event.conv_id,
                }
                for event in upcoming[:10]
            ],
        },
    )


async def probe_vault_cadence(ctx: "Context") -> MiseSection:
    """Dream/garden staleness and unprocessed journal depth.

    Thresholds are cadence defaults, not policy: nightly dream and weekly
    garden. A never-run schedule is stale by definition, so the board shows
    it as ripe work rather than an error.
    """
    from . import schedules
    from .skills.vault._journal import read_recent_journal_entries

    config = ctx.config
    now = time.time()
    last_dream = schedules.read_last_run(config, "dream")
    last_garden = schedules.read_last_run(config, "garden")

    window_hours = 24 * 14
    if last_dream:
        window_hours = int(min(24 * 30, max(1, (now - last_dream) / 3600)))
    entries = await asyncio.to_thread(
        read_recent_journal_entries,
        config,
        now=datetime.now(),
        max_hours=window_hours,
        max_entries=2000,
    )
    unprocessed = [entry for entry in entries if entry.timestamp.timestamp() > last_dream]

    pages_modified = await asyncio.to_thread(_count_modified_pages, config.vault_agent_pages_dir, last_dream)

    dream_stale = bool(unprocessed) and (not last_dream or now - last_dream >= 36 * 3600)
    garden_stale = bool(pages_modified) and (not last_garden or now - last_garden >= 7 * 86400)

    if dream_stale or garden_stale:
        status = STATUS_RIPE
    elif unprocessed or pages_modified:
        status = STATUS_OK
    else:
        status = STATUS_IDLE

    attention = 0
    if dream_stale:
        attention += min(len(unprocessed), 100)
    if garden_stale:
        attention += min(pages_modified, 100)

    summary_parts = [
        f"dream {_humanize_age(last_dream, now)}",
        f"garden {_humanize_age(last_garden, now)}",
        f"{len(unprocessed)} unprocessed journal entr{'y' if len(unprocessed) == 1 else 'ies'}",
    ]

    return MiseSection(
        name="vault_cadence",
        status=status,
        attention_count=attention,
        summary=" · ".join(summary_parts),
        pointers=_recent_journal_pointers(config, unprocessed, limit=3),
        data={
            "last_dream_ts": last_dream,
            "last_dream_at": _iso_from_ts(last_dream),
            "last_garden_ts": last_garden,
            "last_garden_at": _iso_from_ts(last_garden),
            "unprocessed_journal_entries": len(unprocessed),
            "pages_modified_since_dream": pages_modified,
            "dream_stale": dream_stale,
            "garden_stale": garden_stale,
        },
    )


def _count_modified_pages(pages_dir: Path, since_ts: float) -> int:
    if not since_ts or not pages_dir.exists():
        return 0
    count = 0
    try:
        for path in pages_dir.rglob("*.md"):
            try:
                if path.stat().st_mtime > since_ts:
                    count += 1
            except OSError:
                continue
    except OSError:
        return 0
    return count


def _recent_journal_pointers(config: Any, entries: list[Any], *, limit: int) -> list[str]:
    """Vault wiki-link pointers for the newest unprocessed journal days (#2448).

    Emits ``[[agent/journal/YYYY/YYYY-MM-DD]]`` links following the vault
    wiki-link convention, so the Web inspector opens the in-session wiki
    viewer instead of rendering raw host paths. When the journal lives
    outside the vault root there is no wiki-link form; fall back to the
    absolute path.
    """
    if not entries:
        return []
    journal_dir = Path(config.vault_agent_journal_dir)
    try:
        journal_rel = journal_dir.resolve().relative_to(config.vault_root.resolve())
    except (OSError, ValueError):
        journal_rel = None
    seen: list[str] = []
    for entry in reversed(entries):
        try:
            day = entry.timestamp.date()
        except AttributeError:
            continue
        if journal_rel is not None:
            rel = journal_rel / str(day.year) / f"{day:%Y-%m-%d}"
            value = f"[[{rel}]]"
        else:
            value = str(journal_dir / str(day.year) / f"{day:%Y-%m-%d}.md")
        if value not in seen:
            seen.append(value)
        if len(seen) >= limit:
            break
    return seen


def _scheduled_fault_pointer(record: dict) -> str:
    """Pointer for a scheduled-run fault: a ``conv://<conv_id>`` link that
    navigates to the run's conversation transcript when the id is known,
    else the archive path (#2448)."""
    conv_id = record.get("conv_id")
    if conv_id:
        return f"conv://{conv_id}"
    return str(record.get("archive_path") or "")


def _humanize_age(timestamp: float, now: float) -> str:
    if not timestamp:
        return "never"
    seconds = max(0, now - timestamp)
    if seconds < 90:
        return f"{int(seconds)}s ago"
    if seconds < 90 * 60:
        return f"{int(seconds // 60)}m ago"
    if seconds < 48 * 3600:
        return f"{int(seconds // 3600)}h ago"
    return f"{int(seconds // 86400)}d ago"


def _iso_from_ts(timestamp: float) -> str | None:
    if not timestamp:
        return None
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat()


async def probe_schedules(ctx: "Context") -> MiseSection:
    """Cron inventory plus degraded/failed runs in the last 24 hours.

    Only genuine run failures count as faults (#2451): terminal assistant
    errors, high-priority alerts, unattended denials (``degraded``), and tool
    errors with no successful recovery. Recovered intermediate tool errors are
    reported as ``recovered_retries`` telemetry instead. Policy/confirmation
    denials a run routes around are healthy, not faults (#2623): they surface
    as ``policy_denials`` telemetry.
    """
    from . import schedules

    config = ctx.config
    tasks = await asyncio.to_thread(schedules.discover_schedules, config)
    activity = await asyncio.to_thread(collect_scheduled_activity, config, 24)

    task_rows = []
    due: list[str] = []
    enabled_count = 0
    for task in tasks:
        if not task.enabled:
            continue
        enabled_count += 1
        last_run = schedules.read_last_run(config, task.name)
        try:
            task_due = schedules.is_due(config, task)
        except Exception:  # noqa: BLE001 - a bad cron string must not break the board
            task_due = False
        if task_due:
            due.append(task.name)
        task_rows.append(
            {
                "name": task.name,
                "schedule": task.schedule,
                "source": task.source,
                "last_run_ts": last_run,
                "last_run_at": _iso_from_ts(last_run),
                "due": task_due,
            }
        )

    # #2451: has_error now carries only genuine run-level failure evidence
    # (terminal assistant errors, high-priority alerts, unrecovered tool
    # errors); recovered intermediate tool errors are separate telemetry.
    # #2623: policy/confirmation denials the run routes around are healthy,
    # not faults — they surface as typed policy_denials telemetry instead.
    faults = [record for record in activity if record.get("has_error") or record.get("degraded")]
    recovered_retries = sum(len(record.get("recovered_errors") or []) for record in activity)
    policy_denials = [
        {
            "schedule": record.get("skill_name"),
            "conv_id": record.get("conv_id"),
            "kind": denial.get("kind", "policy"),
            "denial": denial.get("refusal"),
            "tool": denial.get("tool"),
            "resumed_via": denial.get("later_tools"),
        }
        for record in activity
        for denial in record.get("policy_denials") or []
    ]

    if faults:
        status = STATUS_FAULT
    elif due:
        status = STATUS_RIPE
    elif enabled_count:
        status = STATUS_WAITING
    else:
        status = STATUS_IDLE

    return MiseSection(
        name="schedules",
        status=status,
        attention_count=len(faults) + len(due),
        summary=(
            f"{enabled_count} enabled · {len(due)} due · {len(faults)} fault run{'s' if len(faults) != 1 else ''}/24h"
        ),
        pointers=[p for p in (_scheduled_fault_pointer(record) for record in faults) if p][:5],
        data={
            "enabled_count": enabled_count,
            "due": due,
            "tasks": sorted(task_rows, key=lambda row: row["name"]),
            "recovered_retries": recovered_retries,
            "policy_denials": policy_denials,
            "recent_faults": [
                {
                    "schedule": record.get("skill_name"),
                    "conv_id": record.get("conv_id"),
                    "started_at": record.get("started_at"),
                    "has_error": record.get("has_error", False),
                    "degraded": record.get("degraded", False),
                    "errors": record.get("errors", [])[:5],
                }
                for record in faults
            ],
        },
    )


async def probe_events(ctx: "Context") -> MiseSection:
    """Recent out-of-band telemetry from the rolling event buffer (#2166).

    External scripts and daemon hooks append lightweight events with
    ``decafclaw event emit`` / :func:`decafclaw.event_buffer.emit_event`.
    Events never trigger a turn on their own; this probe rolls the most
    recent ones into the board so scheduled passes weigh them calmly
    alongside regular backlog work. Attention-worthy types (``ci.failed``,
    ``backup.failed``, ``alert.firing``, ``stage.failed``, ``merge.conflict``)
    count toward ``attention_count`` and flip the section to ripe.
    """
    from . import event_buffer

    events = await asyncio.to_thread(
        functools.partial(event_buffer.read_events, ctx.config, limit=event_buffer.RECENT_EVENTS_LIMIT)
    )
    attention = [event for event in events if event.event_type in event_buffer.ATTENTION_EVENT_TYPES]

    if not events:
        status = STATUS_IDLE
    elif attention:
        status = STATUS_RIPE
    else:
        status = STATUS_OK

    return MiseSection(
        name="events",
        status=status,
        attention_count=len(attention),
        summary=(
            f"{len(events)} recent · {len(attention)} need{'s' if len(attention) == 1 else ''} attention"
            if events
            else "no events"
        ),
        data={
            "event_count": len(events),
            "recent_events": [event.to_dict() for event in events],
            "attention_types": sorted(event_buffer.ATTENTION_EVENT_TYPES),
        },
    )


async def probe_backlog(ctx: "Context") -> MiseSection:
    """Unified backlog from the registered work-item adapters (#2168).

    Each adapter in ``config.work_items.adapters`` is an executable ``sync``
    command printing normalized NDJSON items; this probe runs them
    concurrently and unifies their items into one ``backlog`` list so
    triage and scheduling skills evaluate work items without per-source
    branching. Marking an item done invokes the adapter's ``done`` hook via
    :func:`decafclaw.work_items.mark_work_item_done`.
    """
    from .work_items import collect_work_items, registry_from_config

    registry = registry_from_config(ctx.config)
    if not registry.names():
        return MiseSection(
            name="backlog",
            status=STATUS_IDLE,
            summary="no work-item adapters registered",
            data={"backlog": [], "adapters": [], "item_count": 0},
        )

    timeout = float(ctx.config.work_items.sync_timeout_sec)
    collection = await collect_work_items(registry, sync_timeout_sec=timeout)
    items = collection.items
    faults = collection.faults

    if faults:
        status = STATUS_FAULT
        error = "; ".join(f"{report.name}: {report.error}" for report in faults)[:300]
    elif items:
        status = STATUS_RIPE
    else:
        status = STATUS_IDLE

    parts = [
        f"{len(items)} open item{'s' if len(items) != 1 else ''}",
        f"{len(collection.reports)} adapter{'s' if len(collection.reports) != 1 else ''}",
    ]
    if faults:
        parts.append(f"{len(faults)} fault{'s' if len(faults) != 1 else ''}")

    return MiseSection(
        name="backlog",
        status=status,
        attention_count=min(len(items), 100),
        summary=" · ".join(parts),
        error=error if faults else None,
        pointers=[item.url for item in items if item.url][:5],
        data={
            "backlog": [item.to_dict() for item in items],
            "adapters": [report.to_dict() for report in collection.reports],
            "item_count": len(items),
        },
    )


# ---------------------------------------------------------------------------
# Default registry + snapshot persistence
# ---------------------------------------------------------------------------

_default_registry: MiseRegistry | None = None


def default_registry() -> MiseRegistry:
    """Process-wide registry of core probes plus programmatic additions."""
    global _default_registry
    if _default_registry is None:
        _default_registry = MiseRegistry()
    return _default_registry


def reset_default_registry() -> None:
    """Drop the process-wide registry (tests and hot reloads)."""
    global _default_registry
    _default_registry = None


def register_mise_probe(name: str, probe: ProbeFn, *, timeout: float | None = None) -> None:
    """Register a probe on the process-wide :func:`default_registry`."""
    default_registry().register(name, probe, timeout=timeout)


async def collect_mise(
    ctx: "Context",
    sections: Sequence[str] | str | None = None,
    *,
    registry: MiseRegistry | None = None,
) -> MiseSnapshot:
    """Convenience wrapper around ``(registry or default_registry()).collect``."""
    return await (registry or default_registry()).collect(ctx, sections)


def mise_json_path(config: Any) -> Path:
    """Default persisted snapshot location inside the agent workspace."""
    return Path(config.workspace_path) / "mise.json"


def write_snapshot(snapshot: MiseSnapshot, path: Path) -> Path:
    """Write the snapshot atomically as JSON and return the path."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(snapshot.to_json() + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def render_summary(snapshot: MiseSnapshot) -> str:
    """Render a compact, human-readable terminal board."""
    lines = [f"Mise en Place — {snapshot.generated_at} (attention: {snapshot.attention_count})"]
    if not snapshot.sections:
        lines.append("  (no sections selected)")
        return "\n".join(lines)
    width = max(len(section.name) for section in snapshot.sections)
    for section in snapshot.sections:
        marker = "!" if section.status == STATUS_FAULT else " "
        lines.append(f"{marker} {section.name:<{width}}  {section.status:<7}  {section.summary}")
        if section.error:
            lines.append(f"    error: {section.error}")
        for pointer in section.pointers[:3]:
            lines.append(f"    -> {pointer}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI: decafclaw mise [--json] [--section NAME]...
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="decafclaw mise",
        description="Collect a deterministic snapshot of DecafClaw's current state (no LLM calls).",
    )
    parser.add_argument(
        "command",
        nargs="?",
        default=None,
        choices=["review"],
        help=(
            "Run 'review': deterministic morning triage (#2652) — bins every "
            "attention item ACT/STAGE/ESCALATE/SUPPRESS, writes the review "
            "digest under workspace/mise-review/, and exits non-zero on failure."
        ),
    )
    parser.add_argument("--json", action="store_true", help="Print the snapshot as JSON.")
    parser.add_argument(
        "--section",
        action="append",
        default=None,
        metavar="NAME",
        help="Only run this section. Repeatable (e.g. --section resources --section schedules).",
    )
    parser.add_argument(
        "--output",
        default=None,
        metavar="PATH",
        help="Where to write mise.json (default: <workspace>/mise.json).",
    )
    parser.add_argument("--no-write", action="store_true", help="Do not persist mise.json.")
    parser.add_argument(
        "--unsuppress",
        default=None,
        metavar="SECTION:ITEM_KEY",
        help="With 'review': clear one ledger suppression entry (the operator never hand-edits ledger.json).",
    )
    parser.add_argument(
        "--no-act",
        action="store_true",
        help="With 'review': classify ACT items without executing them (dry run).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``decafclaw mise``."""
    args = build_parser().parse_args(list(argv) if argv is not None else None)

    if args.command == "review":
        from .mise_review import review_main

        return review_main(args)

    from .config import load_config
    from .context import Context
    from .events import EventBus
    from .skills import discover_skills

    config = load_config()
    if not getattr(config, "discovered_skills", None):
        config.discovered_skills = discover_skills(config)
    ctx = Context(config=config, event_bus=EventBus())

    snapshot = asyncio.run(default_registry().collect(ctx, sections=args.section))

    if not args.no_write:
        path = Path(args.output) if args.output else mise_json_path(config)
        try:
            write_snapshot(snapshot, path)
        except OSError as exc:
            log.warning("mise: failed to write %s: %s", path, exc)

    if args.json:
        print(snapshot.to_json())
    else:
        print(render_summary(snapshot))
    return 0


if __name__ == "__main__":  # pragma: no cover - module CLI convenience
    raise SystemExit(main())
