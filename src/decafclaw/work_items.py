"""Normalized work-item adapters (#2168).

DecafClaw tracks work across several silos — GitHub Issues, the improvement
inbox, daily-note checklists — each with bespoke reading and completion
logic. This module defines one minimal contract that bridges them all:

- **``sync``** — an executable command (argv list or shell string) that
  prints a normalized NDJSON stream of work items::

      {"id": "...", "title": "...", "source": "...", "status": "open",
       "priority": "...", "url": "...", "tags": ["..."]}

- **``done <id>``** — an executable command that marks one item complete
  in its source system. The item id arrives as the command's last
  argument.

Adapters are registered in ``config.json`` under ``work_items.adapters``::

    {
      "work_items": {
        "adapters": [
          {"name": "ghflow", "sync": ["decafclaw-work-item-ghflow", "--repo", "OWNER/NAME"],
           "done": ["decafclaw-work-item-ghflow", "--repo", "OWNER/NAME", "done"]}
        ]
      }
    }

The ``backlog`` Mise en Place probe (:func:`decafclaw.mise.probe_backlog`)
runs every registered ``sync`` command concurrently and unifies the items
into one ``backlog`` list in ``mise.json``, so scheduling and triage skills
evaluate work items generically without source-specific branching.
Marking an item done goes through :func:`mark_work_item_done` (or the
``decafclaw work-item done NAME ID`` CLI), which invokes the matching
adapter's ``done`` hook.

Collection fails open per adapter: a missing binary, a timeout, or a
non-zero exit becomes a per-adapter fault report while every other
adapter still contributes items.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shlex
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .context import Context

log = logging.getLogger(__name__)

#: Default per-adapter sync budget. Keep at or below ``mise.probe_timeout_sec``
#: so a slow adapter faults on its own instead of taking the probe down.
DEFAULT_SYNC_TIMEOUT_SEC = 4.0

DEFAULT_MAX_CONCURRENCY = 8


class WorkItemError(RuntimeError):
    """An adapter lookup, ``done`` hook, or source command failed."""


@dataclass
class WorkItem:
    """One normalized work item, whatever its source system."""

    id: str
    title: str
    source: str = ""
    status: str = "open"
    priority: str = ""
    url: str = ""
    tags: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("WorkItem.id must be a non-empty string")
        if not isinstance(self.title, str) or not self.title.strip():
            raise ValueError("WorkItem.title must be a non-empty string")
        self.id = self.id.strip()
        self.title = self.title.strip()
        if not isinstance(self.source, str):
            self.source = str(self.source or "")
        if not isinstance(self.status, str) or not self.status.strip():
            self.status = "open"
        if not isinstance(self.priority, str):
            self.priority = str(self.priority or "")
        if not isinstance(self.url, str):
            self.url = str(self.url or "")
        if self.tags is None:
            self.tags = []
        elif isinstance(self.tags, str):
            self.tags = [self.tags]
        elif not isinstance(self.tags, list):
            raise ValueError("WorkItem.tags must be a list of strings")
        else:
            self.tags = [str(tag) for tag in self.tags]

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any], *, default_source: str = "") -> WorkItem:
        """Build an item from an adapter's NDJSON record, ignoring unknown keys."""
        if not isinstance(payload, Mapping):
            raise ValueError("work item record must be a JSON object")
        known = {f.name for f in fields(cls)}
        values = {key: value for key, value in payload.items() if key in known}
        if not isinstance(values.get("id"), str) or not values["id"].strip():
            raise ValueError("work item record needs a non-empty id")
        if not isinstance(values.get("title"), str) or not values["title"].strip():
            raise ValueError("work item record needs a non-empty title")
        values.setdefault("source", default_source)
        if not values.get("source"):
            values["source"] = default_source
        return cls(**values)

    def to_dict(self) -> dict[str, Any]:
        # asdict picks up future fields automatically — no hand-maintained list.
        return asdict(self)


def parse_work_items(text: str, *, default_source: str = "") -> tuple[list[WorkItem], list[str]]:
    """Parse an adapter's NDJSON stdout into items; malformed lines become errors.

    Returns ``(items, errors)``. A malformed line never discards the rest of
    the stream: it is logged and reported so the collector can surface it.
    """
    items: list[WorkItem] = []
    errors: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            message = f"line {lineno}: invalid JSON: {exc}"
            log.warning("work item sync (%s): %s", default_source or "adapter", message)
            errors.append(message)
            continue
        if not isinstance(record, dict):
            message = f"line {lineno}: expected a JSON object, got {type(record).__name__}"
            log.warning("work item sync (%s): %s", default_source or "adapter", message)
            errors.append(message)
            continue
        try:
            items.append(WorkItem.from_mapping(record, default_source=default_source))
        except ValueError as exc:
            message = f"line {lineno}: {exc}"
            log.warning("work item sync (%s): %s", default_source or "adapter", message)
            errors.append(message)
    return items, errors


def _to_argv(value: Any, *, what: str) -> list[str]:
    """Coerce a config command (argv list or shell string) to a non-empty argv."""
    if value is None:
        raise ValueError(f"work item adapter {what} is required")
    if isinstance(value, str):
        argv = shlex.split(value)
    elif isinstance(value, (list, tuple)):
        argv = [str(part) for part in value]
    else:
        raise ValueError(f"work item adapter {what} must be an argv list or a command string")
    if not argv or any(not part.strip() for part in argv):
        raise ValueError(f"work item adapter {what} must be a non-empty command")
    return argv


@dataclass
class WorkItemAdapter:
    """One source's registration: a ``sync`` command and an optional ``done`` hook."""

    name: str
    sync: list[str]
    done: list[str] | None = None

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> WorkItemAdapter:
        if not isinstance(payload, Mapping):
            raise ValueError("work item adapter entry must be an object")
        name = str(payload.get("name", "")).strip()
        if not name:
            raise ValueError("work item adapter needs a non-empty name")
        sync = _to_argv(payload.get("sync"), what=f"{name!r} sync")
        done_raw = payload.get("done")
        done = _to_argv(done_raw, what=f"{name!r} done") if done_raw is not None else None
        return cls(name=name, sync=sync, done=done)

    def done_argv(self, item_id: str) -> list[str]:
        """The ``done`` command with ``item_id`` appended as its last argument."""
        if self.done is None:
            raise WorkItemError(f"work item adapter {self.name!r} has no done hook")
        if not str(item_id).strip():
            raise WorkItemError("done requires a non-empty item id")
        return [*self.done, str(item_id)]


class WorkItemRegistry:
    """An expandable registry of work-item adapters, in registration order."""

    def __init__(self, adapters: Sequence[WorkItemAdapter] = ()) -> None:
        self._adapters: dict[str, WorkItemAdapter] = {}
        for adapter in adapters:
            self.register(adapter)

    def register(self, adapter: WorkItemAdapter) -> None:
        if not isinstance(adapter, WorkItemAdapter):
            raise ValueError("work item adapters must be WorkItemAdapter instances")
        if adapter.name in self._adapters:
            raise ValueError(f"a work item adapter named {adapter.name!r} is already registered")
        self._adapters[adapter.name] = adapter

    def unregister(self, name: str) -> bool:
        return self._adapters.pop(name, None) is not None

    def names(self) -> list[str]:
        return list(self._adapters)

    def get(self, name: str) -> WorkItemAdapter | None:
        return self._adapters.get(name)

    def adapters(self) -> list[WorkItemAdapter]:
        return list(self._adapters.values())

    def __contains__(self, name: object) -> bool:
        return name in self._adapters


def registry_from_config(config: Any) -> WorkItemRegistry:
    """Build the adapter registry declared in ``config.work_items``.

    Invalid entries are skipped with a warning — one bad adapter row must
    not break the board.
    """
    registry = WorkItemRegistry()
    work_items = getattr(config, "work_items", None)
    entries = getattr(work_items, "adapters", None) or []
    if not isinstance(entries, (list, tuple)):
        log.warning("config.work_items.adapters must be a list; got %s", type(entries).__name__)
        return registry
    for entry in entries:
        if not isinstance(entry, Mapping):
            log.warning("Skipping non-object work item adapter entry: %r", entry)
            continue
        try:
            adapter = WorkItemAdapter.from_mapping(entry)
            registry.register(adapter)
        except ValueError as exc:
            log.warning("Skipping work item adapter entry: %s", exc)
    return registry


@dataclass
class AdapterReport:
    """Per-adapter outcome of one sync pass."""

    name: str
    status: str  # "ok" | "fault"
    count: int = 0
    error: str | None = None
    duration_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class WorkItemCollection:
    """The unified result of one sync pass across every registered adapter."""

    items: list[WorkItem] = field(default_factory=list)
    reports: list[AdapterReport] = field(default_factory=list)

    @property
    def faults(self) -> list[AdapterReport]:
        return [report for report in self.reports if report.status == "fault"]


async def _run_adapter_command(argv: list[str], *, timeout: float) -> str:
    """Run one adapter command, returning stdout; failures raise :class:`WorkItemError`."""
    started = time.perf_counter()
    try:
        proc = await asyncio.to_thread(
            subprocess.run,
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        raise WorkItemError(f"command not found: {argv[0]}") from None
    except subprocess.TimeoutExpired:
        raise WorkItemError(f"command timed out after {timeout:g}s: {' '.join(argv)}") from None
    except OSError as exc:
        raise WorkItemError(f"cannot run {' '.join(argv)}: {exc}") from None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        suffix = f": {detail[:200]}" if detail else ""
        raise WorkItemError(f"command exited {proc.returncode} ({time.perf_counter() - started:.2f}s): {suffix}")
    return proc.stdout


async def collect_work_items(
    registry: WorkItemRegistry,
    *,
    sync_timeout_sec: float = DEFAULT_SYNC_TIMEOUT_SEC,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
) -> WorkItemCollection:
    """Run every adapter's ``sync`` command concurrently and unify the items.

    Adapters are isolated: a raising, timing-out, or non-zero-exiting adapter
    becomes a ``fault`` report while the others still contribute items.
    """
    semaphore = asyncio.Semaphore(max(1, max_concurrency))

    async def run_one(adapter: WorkItemAdapter) -> tuple[list[WorkItem], AdapterReport]:
        started = time.perf_counter()
        async with semaphore:
            try:
                stdout = await _run_adapter_command(adapter.sync, timeout=sync_timeout_sec)
            except WorkItemError as exc:
                return [], AdapterReport(
                    name=adapter.name,
                    status="fault",
                    error=str(exc),
                    duration_ms=int((time.perf_counter() - started) * 1000),
                )
        items, errors = parse_work_items(stdout, default_source=adapter.name)
        if errors:
            log.warning(
                "work item adapter %r emitted %d malformed line(s); kept %d item(s)",
                adapter.name,
                len(errors),
                len(items),
            )
        return items, AdapterReport(
            name=adapter.name,
            status="ok",
            count=len(items),
            duration_ms=int((time.perf_counter() - started) * 1000),
        )

    # gather preserves result order, so items stay in registration order.
    results = await asyncio.gather(*(run_one(adapter) for adapter in registry.adapters()))
    items: list[WorkItem] = [item for pair_items, _ in results for item in pair_items]
    reports = [report for _, report in results]
    return WorkItemCollection(items=items, reports=reports)


async def mark_work_item_done(
    registry: WorkItemRegistry,
    name: str,
    item_id: str,
    *,
    timeout: float = DEFAULT_SYNC_TIMEOUT_SEC,
) -> str:
    """Invoke adapter ``name``'s ``done`` hook with ``item_id``; return its stdout.

    Raises :class:`WorkItemError` when the adapter is unknown, has no ``done``
    hook, or the hook fails (missing binary, timeout, non-zero exit).
    """
    adapter = registry.get(name)
    if adapter is None:
        known = ", ".join(registry.names()) or "(none)"
        raise WorkItemError(f"no work item adapter named {name!r}; registered adapters: {known}")
    argv = adapter.done_argv(item_id)
    return await _run_adapter_command(argv, timeout=timeout)


def main(argv: Sequence[str] | None = None, *, config: Any = None) -> int:
    """CLI entry point: ``decafclaw work-item done <adapter> <item-id>``."""
    args = [str(arg) for arg in (argv if argv is not None else sys.argv[1:])]
    if len(args) == 3 and args[0] == "done":
        if config is None:
            from .config import load_config

            config = load_config()
        registry = registry_from_config(config)
        try:
            output = asyncio.run(mark_work_item_done(registry, args[1], args[2]))
        except WorkItemError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        if output.strip():
            print(output.rstrip("\n"))
        return 0
    print("usage: decafclaw work-item done <adapter> <item-id>", file=sys.stderr)
    return 2


if __name__ == "__main__":  # pragma: no cover - module CLI convenience
    raise SystemExit(main())
