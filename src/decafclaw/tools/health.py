"""Health/diagnostic status tool — reports agent operational state.

Provides both structured data (dicts for JSON API) and markdown formatting
(for the agent tool). The HTTP health endpoint uses the data functions directly.
"""

import asyncio
import json
import logging
import os
import re
import resource
import subprocess
import sys
import time
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

from ..state import default_path as _state_default_path

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)

# Captured at import time for uptime calculation
_start_time = time.monotonic()

# ``src/decafclaw/tools/health.py`` -> repository root. The SHA is read from
# here only when the process was not launched with a stamped value.
_REPO_ROOT = Path(__file__).resolve().parents[3]

# Set this in the launch environment (for example, a systemd unit) to avoid
# depending on a Git checkout at runtime.
COMMIT_SHA_ENV = "DECAFCLAW_COMMIT_SHA"


def _git_commit_sha() -> str | None:
    """Read HEAD from the checkout that contains this module, or None."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("Could not read git commit SHA: %s", exc)
        return None
    sha = result.stdout.strip()
    if result.returncode != 0 or not sha:
        log.debug("git rev-parse HEAD failed: %s", result.stderr.strip())
        return None
    return sha


@lru_cache(maxsize=1)
def read_commit_sha() -> str | None:
    """Return the commit the process is running from, or None.

    The value comes from ``DECAFCLAW_COMMIT_SHA`` when the launch environment
    stamps it, otherwise from ``git rev-parse HEAD``. Read once per process:
    a deploy gate compares it against the target commit to tell a fresh
    process from a stale one.
    """
    stamped = os.environ.get(COMMIT_SHA_ENV, "").strip()
    if stamped:
        return stamped
    return _git_commit_sha()


def _format_uptime(seconds: float) -> str:
    """Format seconds into human-readable uptime like '2h 14m 32s'."""
    parts = []
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    parts.append(f"{secs}s")
    return " ".join(parts)


def _humanize_bytes(value: int | None) -> str | None:
    """Format a byte count as a compact binary-prefix string.

    ``GiB``/``MiB``/``KiB`` match what ``df -h`` and a human operator say, which
    is what an agent deciding "will this fit?" wants to read. ``None`` passes
    through so an unreadable gauge stays visibly unknown rather than ``0``.
    """
    if value is None:
        return None
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(size) < 1024.0 or unit == "TiB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{size:.1f} TiB"


def _format_relative_time(seconds: float) -> str:
    """Format a time delta as 'in 25m' (future) or 'overdue by 5m' (past)."""
    abs_secs = abs(seconds)
    if abs_secs < 60:
        label = f"{int(abs_secs)}s"
    elif abs_secs < 3600:
        label = f"{int(abs_secs // 60)}m"
    else:
        h = int(abs_secs // 3600)
        m = int((abs_secs % 3600) // 60)
        label = f"{h}h {m}m" if m else f"{h}h"

    if seconds < 0:
        return f"overdue by {label}"
    return f"in {label}"


# -- Structured data gatherers (for JSON API) ---------------------------------


def get_process_data() -> dict:
    """Return process health data as a dict."""
    uptime = time.monotonic() - _start_time

    ru = resource.getrusage(resource.RUSAGE_SELF)
    if sys.platform == "darwin":
        rss_mb = ru.ru_maxrss / (1024 * 1024)
    else:
        rss_mb = ru.ru_maxrss / 1024

    return {
        "uptime_seconds": round(uptime, 1),
        "memory_rss_mb": round(rss_mb, 1),
    }


def get_host_resources_data() -> dict:
    """Return live host capacity metrics as a JSON-serializable dict.

    Reuses :mod:`decafclaw.host_metrics`, the same in-process gauges that feed
    ``/api/host`` and the web control bar. No subprocess is spawned and no
    shell command is executed: ``/proc`` and ``statvfs`` are read directly.

    The sampler's ``snapshot()`` refreshes the cheap host-wide fields while
    preserving the last CPU delta, so this call also reports ``cpu_percent``
    when the sampler has ticked at least twice. It costs a few ``/proc`` reads
    and never advances the CPU window on its own.
    """
    from ..host_metrics import get_sampler

    snapshot = get_sampler().snapshot()

    memory = snapshot.get("memory")
    disk_root = snapshot.get("disk_root")
    disk_tmpfs = snapshot.get("disk_tmpfs")
    load = snapshot.get("load")

    human: dict = {}
    if memory is not None:
        human["memory"] = {
            "total": _humanize_bytes(memory.get("total_bytes")),
            "available": _humanize_bytes(memory.get("available_bytes")),
            "used": _humanize_bytes(memory.get("used_bytes")),
            "swap_total": _humanize_bytes(memory.get("swap_total_bytes")),
            "swap_used": _humanize_bytes(memory.get("swap_used_bytes")),
        }
    if disk_root is not None:
        human["disk_root"] = {
            "total": _humanize_bytes(disk_root.get("total_bytes")),
            "available": _humanize_bytes(disk_root.get("available_bytes")),
            "used": _humanize_bytes(disk_root.get("used_bytes")),
        }
    if disk_tmpfs is not None:
        human["disk_tmpfs"] = {
            "total": _humanize_bytes(disk_tmpfs.get("total_bytes")),
            "available": _humanize_bytes(disk_tmpfs.get("available_bytes")),
            "used": _humanize_bytes(disk_tmpfs.get("used_bytes")),
        }

    return {
        "timestamp": snapshot.get("timestamp"),
        "cpu_count": snapshot.get("cpu_count"),
        "cpu_percent": snapshot.get("cpu_percent"),
        "memory": memory,
        "disk_root": disk_root,
        "disk_tmpfs": disk_tmpfs,
        "load": load,
        "process_count": snapshot.get("process_count"),
        "uptime_seconds": snapshot.get("uptime_seconds"),
        "human": human,
    }


def _host_resources_section(data: dict) -> list[str]:
    """Render the host capacity snapshot as readable markdown."""
    lines = ["## Host Resources", ""]

    cpu_count = data.get("cpu_count")
    cpu_percent = data.get("cpu_percent")
    cpu = "unknown" if cpu_count is None else str(cpu_count)
    busy = "unknown (warming up)" if cpu_percent is None else f"{cpu_percent}%"
    lines.append(f"- **CPU:** {cpu} logical cores, busy {busy}")

    load = data.get("load")
    if load is None:
        lines.append("- **Load average:** unavailable")
    else:
        running = load.get("running")
        total_tasks = load.get("total")
        tasks = ""
        if running is not None and total_tasks is not None:
            tasks = f" ({running}/{total_tasks} runnable)"
        lines.append(f"- **Load average:** {load['one']} / {load['five']} / {load['fifteen']} (1m / 5m / 15m){tasks}")

    uptime = data.get("uptime_seconds")
    if uptime is not None:
        lines.append(f"- **Uptime:** {_format_uptime(uptime)}")

    process_count = data.get("process_count")
    if process_count is not None:
        lines.append(f"- **Processes:** {process_count}")

    lines.append("")

    memory = data.get("memory")
    human = data.get("human") or {}
    if memory is None:
        lines.extend(["### Memory", "- unavailable", ""])
    else:
        mem_human = human.get("memory", {})
        lines.extend(
            [
                "### Memory",
                f"- **RAM:** {mem_human.get('used')} used of {mem_human.get('total')} "
                f"({memory['used_percent']}%), {mem_human.get('available')} available",
                f"- **Swap:** {mem_human.get('swap_used')} used of "
                f"{mem_human.get('swap_total')} ({memory['swap_used_percent']}%)",
                "",
            ]
        )

    disk_root = data.get("disk_root")
    if disk_root is None:
        lines.extend(["### Root Disk (/)", "- unavailable", ""])
    else:
        root_human = human.get("disk_root", {})
        lines.extend(
            [
                "### Root Disk (/)",
                f"- **Capacity:** {root_human.get('used')} used of {root_human.get('total')} "
                f"({disk_root['used_percent']}%), {root_human.get('available')} available",
                "",
            ]
        )

    disk_tmpfs = data.get("disk_tmpfs")
    if disk_tmpfs is None:
        lines.extend(["### Tmpfs (/tmp)", "- unavailable", ""])
    else:
        tmpfs_human = human.get("disk_tmpfs", {})
        lines.extend(
            [
                "### Tmpfs (/tmp)",
                f"- **Capacity:** {tmpfs_human.get('used')} used of {tmpfs_human.get('total')} "
                f"({disk_tmpfs['used_percent']}%), {tmpfs_human.get('available')} available",
                "- Note: /tmp is RAM-backed on the host VM; filling it consumes memory.",
                "",
            ]
        )

    return lines


def get_mcp_data() -> dict:
    """Return MCP server status as a dict.

    Counts alone hide a configured server that is neither connected nor
    failed. The payload reports the configured total, the connected set by
    name, and the total tool count so a deploy gate can compare sets before
    and after a restart instead of asserting ``failed == 0``.

    ``required_servers`` names the servers declared ``required: true`` (#2385).
    An MCP server is an external resource, so a deploy gate consults this list
    rather than the connected set: only a server that claimed reliability may
    turn "unreachable" into "the release is bad". The connected set stays in
    the payload as observation, not as an assertion.
    """
    from ..mcp_client import ConnState, get_registry

    registry = get_registry()
    if not registry or not registry.servers:
        return {
            "configured": 0,
            "connected": 0,
            "failed": 0,
            "connecting": 0,
            "disconnected": 0,
            "connected_servers": [],
            "required_servers": [],
            "tool_count": 0,
            "servers": {},
        }

    connected = 0
    failed = 0
    connecting = 0
    disconnected = 0
    connected_servers: list[str] = []
    required_servers: list[str] = []
    tool_count = 0
    servers = {}
    for name, state in registry.servers.items():
        status = state.status
        tools = len(state.tools)
        if status == ConnState.CONNECTED:
            connected += 1
            connected_servers.append(name)
            tool_count += tools
        elif status == ConnState.CONNECTING:
            connecting += 1
        elif status == ConnState.FAILED:
            failed += 1
        else:
            disconnected += 1
        is_required = bool(getattr(state.config, "required", False))
        if is_required:
            required_servers.append(name)
        servers[name] = {
            "status": status.value,
            "tools": tools,
            "retries": state.retry_count,
            "required": is_required,
        }

    return {
        "configured": len(registry.servers),
        "connected": connected,
        "failed": failed,
        "connecting": connecting,
        "disconnected": disconnected,
        "connected_servers": sorted(connected_servers),
        "required_servers": sorted(required_servers),
        "tool_count": tool_count,
        "servers": servers,
    }


def get_busy_data(manager) -> dict:
    """Return whether any conversation has an active turn.

    The HTTP app supplies its ``ConversationManager`` through ``app.state``;
    no per-conversation ``Context`` is available on the health route. A
    missing manager reports ``known: false`` so a deploy gate does not read
    "not busy" from an unreadable state.
    """
    if manager is None:
        return {"known": False, "active": False, "conversations": []}
    busy = list(manager.get_busy_conversations())
    return {"known": True, "active": bool(busy), "conversations": busy}


def get_heartbeat_data(config) -> dict:
    """Return heartbeat timing data as a dict."""
    from ..heartbeat import parse_interval, read_last_heartbeat

    interval = parse_interval(config.heartbeat.interval)
    if interval is None:
        return {"enabled": False}

    data: dict = {
        "enabled": True,
        "interval": config.heartbeat.interval,
    }

    last_run = read_last_heartbeat(config)
    if last_run > 0:
        from datetime import datetime, timezone

        dt = datetime.fromtimestamp(last_run, tz=timezone.utc)
        data["last_run"] = dt.isoformat()
        elapsed = time.time() - last_run
        remaining = interval - elapsed
        next_due = datetime.fromtimestamp(time.time() + remaining, tz=timezone.utc)
        data["next_run"] = next_due.isoformat()
    else:
        data["last_run"] = None
        data["next_run"] = None

    return data


def get_embeddings_data(config) -> dict:
    """Return embedding index stats as a dict."""
    import sqlite3

    db_path = config.workspace_path / "embeddings.db"
    if not db_path.exists():
        return {"total": 0, "memory": 0, "conversation": 0}

    try:
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN source_type = 'journal' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN source_type = 'page' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN source_type = 'user' THEN 1 ELSE 0 END)
                FROM memory_embeddings
                """
            ).fetchone()
            total, journal, page, user = row
            journal = journal or 0
            page = page or 0
            user = user or 0
        finally:
            conn.close()
    except sqlite3.Error as exc:
        log.exception("Failed to read embeddings database at %s", db_path)
        return {"total": 0, "journal": 0, "page": 0, "user": 0, "error": str(exc)}

    return {"total": total, "journal": journal, "page": page, "user": user}


def get_schedule_data(config) -> dict:
    """Return scheduled task stats as a dict."""
    from ..schedules import discover_schedules, read_last_run

    tasks = discover_schedules(config)
    admin = sum(1 for t in tasks if t.source in ("admin", "bundled"))
    workspace = sum(1 for t in tasks if t.source == "workspace")
    enabled = sum(1 for t in tasks if t.enabled)

    from datetime import datetime, timezone

    from croniter import croniter

    task_list = []
    for t in tasks:
        last_run = read_last_run(config, t.name)
        entry: dict = {
            "name": t.name,
            "schedule": t.schedule,
            "source": t.source,
            "enabled": t.enabled,
        }
        if last_run > 0:
            entry["last_run"] = datetime.fromtimestamp(last_run, tz=timezone.utc).isoformat()
        else:
            entry["last_run"] = None

        # Next run: based on last_run or now if never run
        try:
            base = datetime.fromtimestamp(last_run if last_run > 0 else time.time(), tz=timezone.utc)
            cron = croniter(t.schedule, base)
            next_fire = cron.get_next(datetime)
            entry["next_run"] = next_fire.isoformat()
        except Exception:
            entry["next_run"] = None

        task_list.append(entry)

    return {
        "total": len(tasks),
        "admin": admin,
        "workspace": workspace,
        "enabled": enabled,
        "tasks": task_list,
    }


def get_health_data(config, *, manager=None) -> dict:
    """Gather all health data as a JSON-serializable dict.

    Used by the HTTP /health endpoint. Does not require a per-conversation
    context, so tool stats are omitted. ``manager`` is the HTTP app's
    ``ConversationManager`` (``app.state.manager``); omit it when no
    conversation state is available.
    """
    data: dict = {"status": "ok", "commit": read_commit_sha()}
    errors: list[str] = []

    try:
        data["busy"] = get_busy_data(manager)
    except Exception as exc:
        log.exception("Failed to gather busy-conversation state")
        data["busy"] = None
        errors.append(f"busy: {exc}")

    try:
        data["process"] = get_process_data()
    except Exception as exc:
        log.exception("Failed to gather process health data")
        data["process"] = None
        errors.append(f"process: {exc}")

    try:
        data["mcp_servers"] = get_mcp_data()
    except Exception as exc:
        log.exception("Failed to gather MCP health data")
        data["mcp_servers"] = None
        errors.append(f"mcp_servers: {exc}")

    try:
        data["heartbeat"] = get_heartbeat_data(config)
    except Exception as exc:
        log.exception("Failed to gather heartbeat health data")
        data["heartbeat"] = None
        errors.append(f"heartbeat: {exc}")

    try:
        data["embeddings"] = get_embeddings_data(config)
    except Exception as exc:
        log.exception("Failed to gather embeddings health data")
        data["embeddings"] = None
        errors.append(f"embeddings: {exc}")

    try:
        data["schedules"] = get_schedule_data(config)
    except Exception as exc:
        log.exception("Failed to gather schedule health data")
        data["schedules"] = None
        errors.append(f"schedules: {exc}")

    if errors:
        data["status"] = "degraded"
        data["errors"] = errors

    return data


# -- Markdown formatters (for agent tool) --------------------------------------


def _process_section() -> list[str]:
    """Gather process uptime and memory usage."""
    data = get_process_data()
    uptime_str = _format_uptime(data["uptime_seconds"])
    return [
        "### Process",
        f"- **Uptime:** {uptime_str}",
        f"- **Memory (RSS):** {data['memory_rss_mb']:.1f} MB",
    ]


def _mcp_section() -> list[str]:
    """Gather MCP server connection status."""
    from ..mcp_client import get_registry

    registry = get_registry()
    if not registry or not registry.servers:
        return ["### MCP Servers", "No MCP servers configured."]

    lines = [
        "### MCP Servers",
        "| Server | Status | Tools | Retries |",
        "|--------|--------|-------|---------|",
    ]
    for name, state in registry.servers.items():
        tool_count = len(state.tools)
        lines.append(f"| {name} | {state.status.value} | {tool_count} | {state.retry_count} |")
    return lines


def _heartbeat_section(config) -> list[str]:
    """Gather heartbeat timing status."""
    from ..heartbeat import parse_interval, read_last_heartbeat

    interval = parse_interval(config.heartbeat.interval)
    if interval is None:
        return ["### Heartbeat", "- **Status:** disabled"]

    lines = [
        "### Heartbeat",
        "- **Status:** enabled",
        f"- **Interval:** {config.heartbeat.interval}",
    ]

    last_run = read_last_heartbeat(config)
    if last_run > 0:
        from datetime import datetime, timezone

        dt = datetime.fromtimestamp(last_run, tz=timezone.utc).astimezone()
        elapsed = time.time() - last_run
        elapsed_str = _format_uptime(elapsed)
        lines.append(f"- **Last run:** {dt.strftime('%Y-%m-%d %H:%M:%S')} ({elapsed_str} ago)")

        remaining = interval - elapsed
        lines.append(f"- **Next due:** {_format_relative_time(remaining)}")
    else:
        lines.append("- **Last run:** never")

    return lines


def _tools_section(ctx: "Context") -> list[str]:
    """Gather tool deferral stats."""
    from . import TOOL_DEFINITIONS
    from .tool_registry import classify_tools, estimate_tool_tokens, get_fetched_tools

    # Collect all tool definitions the agent currently has
    all_defs = TOOL_DEFINITIONS + ctx.tools.extra_definitions
    # Add MCP tool definitions if available
    from ..mcp_client import get_registry

    registry = get_registry()
    if registry:
        for state in registry.servers.values():
            all_defs = all_defs + state.tool_definitions

    fetched = get_fetched_tools(ctx)
    model_name = ctx.active_model
    active, deferred, budget = classify_tools(all_defs, ctx.config, fetched, model_name=model_name)
    active_tokens = estimate_tool_tokens(active)

    return [
        "### Tools",
        f"- **Active:** {len(active)} | **Deferred:** {len(deferred)}",
        f"- **Token usage:** ~{active_tokens:,} / {budget:,} budget",
    ]


def _embeddings_section(config) -> list[str]:
    """Gather embedding index stats."""
    data = get_embeddings_data(config)
    if "error" in data:
        return ["### Embeddings", f"- [error reading database: {data['error']}]"]
    if data["total"] == 0:
        db_path = config.workspace_path / "embeddings.db"
        if not db_path.exists():
            return ["### Embeddings", "No embedding database found."]

    return [
        "### Embeddings",
        f"- **Total entries:** {data['total']}",
        f"- **Journal:** {data['journal']} | **Page:** {data['page']} | **User:** {data['user']}",
    ]


def _schedule_section(config) -> list[str]:
    """Gather scheduled task stats."""
    data = get_schedule_data(config)
    if data["total"] == 0:
        return ["### Scheduled Tasks", "No scheduled tasks found."]

    lines = [
        "### Scheduled Tasks",
        f"- **Total:** {data['total']} ({data['enabled']} enabled)",
        f"- **Admin:** {data['admin']} | **Workspace:** {data['workspace']}",
    ]
    for t in data["tasks"]:
        status = "enabled" if t["enabled"] else "disabled"
        last = t["last_run"] or "never"
        next_run = t.get("next_run") or "unknown"
        lines.append(f"- `{t['name']}` ({t['schedule']}) — {status}, last: {last}, next: {next_run}")
    return lines


async def tool_health_status(ctx: "Context") -> str:
    """Show agent health and diagnostic status."""
    log.info("[tool:health_status]")

    sections = ["## Agent Health", ""]

    # Process
    try:
        sections.extend(_process_section())
        # Add model info (per-conversation state)
        active_model = ctx.active_model
        if active_model:
            sections.append(f"- **Active model:** {active_model}")
        else:
            from ..model_catalog import effective_default_model

            default_name = effective_default_model(ctx.config)
            if default_name:
                sections.append(f"- **Active model:** {default_name} (default)")
            else:
                sections.append(f"- **Active model:** {ctx.config.llm.model} (legacy config.llm)")
    except Exception as e:
        sections.append(f"### Process\n- [error: {e}]")

    sections.append("")

    # MCP Servers
    try:
        sections.extend(_mcp_section())
    except Exception as e:
        sections.append(f"### MCP Servers\n- [error: {e}]")

    sections.append("")

    # Heartbeat
    try:
        sections.extend(_heartbeat_section(ctx.config))
    except Exception as e:
        sections.append(f"### Heartbeat\n- [error: {e}]")

    sections.append("")

    # Tools
    try:
        sections.extend(_tools_section(ctx))
    except Exception as e:
        sections.append(f"### Tools\n- [error: {e}]")

    sections.append("")

    # Embeddings
    try:
        sections.extend(_embeddings_section(ctx.config))
    except Exception as e:
        sections.append(f"### Embeddings\n- [error: {e}]")

    sections.append("")

    # Schedules
    try:
        sections.extend(_schedule_section(ctx.config))
    except Exception as e:
        sections.append(f"### Scheduled Tasks\n- [error: {e}]")

    return "\n".join(sections)


async def tool_host_resources(ctx: "Context") -> str:
    """Report live host capacity: memory, swap, disk, tmpfs, load, CPU."""
    log.info("[tool:host_resources]")
    try:
        # get_host_resources_data() reads /proc and statvfs synchronously;
        # off the loop or the tool call stalls the whole server (#2366).
        data = await asyncio.to_thread(get_host_resources_data)
    except Exception as e:
        return f"[error: host metrics unavailable: {e}]"
    return "\n".join(_host_resources_section(data)).rstrip()


# -- Read-only watchdog/lifecycle diagnostics (#2291) --------------------------
#
# ``scripts/watchdog.py`` writes freeze captures outside ``workspace_path``
# (``~/.local/state/decafclaw/watchdog/``), and the daemon announces its
# lifecycle in ``state.jsonl`` (also outside the workspace). Reading either
# through the shell trips out-of-workspace containment (#2272), so this tool
# reads them in-process with bounded, redacted output instead. It never
# imports ``scripts/watchdog.py`` and never spawns a subprocess; the evidence
# directory contract (``DECAFCLAW_WATCHDOG_EVIDENCE_DIR``, falling back to
# ``~/.local/state/decafclaw/watchdog``) is mirrored here, not shared.

#: Env override for the freeze evidence directory, matching scripts/watchdog.py.
_WATCHDOG_EVIDENCE_ENV = "DECAFCLAW_WATCHDOG_EVIDENCE_DIR"

#: Freeze capture filenames look like ``freeze-20261208T073000Z.txt``.
_FREEZE_NAME_RE = re.compile(r"^freeze-(\d{8}T\d{6}Z)\.txt$")

#: Bounds. Every one exists so a diagnostic tool that reads out-of-workspace
#: state cannot itself become an unbounded read or a secret leak.
_STATE_TAIL_BYTES = 64 * 1024  # bounded tail read of the 1 MB-capped state log
_MAX_TRANSITIONS = 100  # cap on reported lifecycle transitions
_DEFAULT_TRANSITIONS = 20
_MAX_CAPTURES = 20  # freeze captures listed, newest first
_MAX_CAPTURE_LINES = 400  # matches the watchdog's journalctl window
_MAX_CAPTURE_CHARS = 16 * 1024

#: Common secret shapes scrubbed from capture bodies before they are returned.
#: Harm reduction in the spirit of ``secret_policy`` — not a watertight
#: boundary — but enough to keep a journal excerpt from laundering a token
#: into conversation history.
_SECRET_PATTERNS = (
    re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE),
    re.compile(r"(Authorization\s*:\s*)\S[^\n]*", re.IGNORECASE),
    re.compile(
        r"((?:pass(?:word|wd)?|token|api[-_]?key|secret|credential)[a-z_]*\s*[:=]\s*)[^\s,;'\"\]]+", re.IGNORECASE
    ),
)


def _redact_secrets(text: str) -> str:
    """Scrub common secret shapes (bearer tokens, auth headers, assignments)."""
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(r"\1<redacted>", text)
    return text


def _watchdog_evidence_dir() -> Path:
    """Where scripts/watchdog.py writes freeze captures, per the same contract.

    ``DECAFCLAW_WATCHDOG_EVIDENCE_DIR`` wins; otherwise the XDG-ish default
    under the user's state home. Mirrored from scripts/watchdog.py rather
    than imported: that script imports nothing from decafclaw by design, and
    this tool must stay pure in-process.
    """
    override = os.environ.get(_WATCHDOG_EVIDENCE_ENV, "").strip()
    if override:
        return Path(os.path.expanduser(override))
    return Path(os.path.expanduser("~/.local/state/decafclaw/watchdog"))


def _read_state_records(path: Path) -> tuple[list[dict], int | None]:
    """Parse valid lifecycle records from a bounded tail of the state log.

    Mirrors scripts/watchdog.py's ``read_claim`` discipline: read the last
    chunk rather than the whole (1 MB-capped) file, and skip blank or torn
    lines instead of treating them as corruption — a torn final append is
    expected, and the claim before it is still the daemon's last word.
    Returns ``(records in file order, file size or None when unreadable)``.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return [], None
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            block = min(size, _STATE_TAIL_BYTES)
            handle.seek(size - block)
            raw = handle.read().decode("utf-8", errors="replace")
    except OSError as exc:
        log.debug("watchdog_status: could not read %s: %s", path, exc)
        return [], size
    records: list[dict] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue  # torn or partial line; the ones before it still count
        if isinstance(record, dict) and "state" in record:
            records.append(record)
    return records, size


def _summarize_claim(record: dict, now: float) -> dict:
    """Reduce one lifecycle record to the fields a diagnosis reads."""
    summary: dict = {"state": record.get("state"), "pid": record.get("pid")}
    t = record.get("t")
    if isinstance(t, (int, float)):
        summary["t"] = t
        summary["age_seconds"] = round(max(0.0, now - t), 1)
    for field in ("startup_s", "stop_s", "reason"):
        if field in record:
            summary[field] = record[field]
    return summary


def _capture_stamp(filename: str) -> str | None:
    """The UTC capture instant embedded in a freeze filename, if parseable."""
    match = _FREEZE_NAME_RE.match(filename)
    if not match:
        return None
    try:
        stamp = datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ")
    except ValueError:
        return None
    return stamp.replace(tzinfo=timezone.utc).isoformat()


def _list_freeze_captures(evidence_dir: Path) -> list[dict]:
    """``freeze-*.txt`` captures newest-first, bounded to _MAX_CAPTURES entries."""
    try:
        paths = list(evidence_dir.glob("freeze-*.txt"))
    except OSError:
        return []
    decorated: list[tuple[float, int, str, Path]] = []
    for path in paths:
        try:
            stat = path.stat()
        except OSError:
            continue  # vanished between glob and stat
        decorated.append((stat.st_mtime, stat.st_size, path.name, path))
    decorated.sort(key=lambda item: (item[0], item[2]), reverse=True)
    entries: list[dict] = []
    for mtime, size, name, _path in decorated[:_MAX_CAPTURES]:
        entries.append(
            {
                "filename": name,
                "timestamp": _capture_stamp(name) or datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(),
                "size_bytes": size,
            }
        )
    return entries


def _read_capture_body(path: Path) -> tuple[str, bool]:
    """Read a bounded head of a capture file. Returns ``(body, truncated)``."""
    lines: list[str] = []
    chars = 0
    truncated = False
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if len(lines) >= _MAX_CAPTURE_LINES or chars >= _MAX_CAPTURE_CHARS:
                    truncated = True
                    break
                lines.append(line)
                chars += len(line)
    except OSError as exc:
        log.debug("watchdog_status: could not read capture %s: %s", path, exc)
        return f"[unreadable: {exc}]", False
    return "".join(lines), truncated


def _resolve_capture(evidence_dir: Path, name: str) -> Path | None:
    """Resolve a requested evidence file, refusing anything outside the directory.

    ``name`` must be a plain basename: separators and parent references are
    rejected outright, and the resolved path must still be an existing file
    whose parent is the resolved evidence directory. That blocks ``../``
    traversal and symlink escapes alike. Returns None when the name is valid
    but no such file exists, so the caller can degrade to an informational
    line instead of an error.
    """
    if not name or "/" in name or "\\" in name or ".." in name:
        raise ValueError(f"evidence_file must be a plain basename inside the evidence directory, got {name!r}")
    try:
        resolved_dir = evidence_dir.resolve()
        candidate = (resolved_dir / name).resolve()
    except (OSError, ValueError) as exc:
        raise ValueError(f"evidence_file {name!r} could not be resolved: {exc}") from exc
    if not candidate.is_file():
        return None
    if candidate.parent != resolved_dir:
        raise ValueError(f"evidence_file {name!r} resolves outside the evidence directory and was refused")
    return candidate


def get_watchdog_data(*, evidence_file: str | None = None, limit: int = _DEFAULT_TRANSITIONS) -> dict:
    """Read watchdog freeze evidence and the lifecycle state.jsonl, in-process.

    Fail-open by design: a missing file, an empty directory, or a malformed
    line becomes an informational field rather than an exception. The only
    refusal is a requested ``evidence_file`` that is not a plain basename
    contained in the resolved evidence directory (raised as ValueError),
    which is the traversal/symlink boundary. Nothing here touches the
    unauthenticated ``/health`` endpoint or spawns a subprocess.
    """
    try:
        limit_int = int(limit)
    except (TypeError, ValueError):
        limit_int = _DEFAULT_TRANSITIONS
    limit = max(1, min(limit_int, _MAX_TRANSITIONS))

    data: dict = {"evidence_dir": str(_watchdog_evidence_dir())}

    # -- lifecycle state.jsonl (latest claim + recent transitions) -----------
    state_path = _state_default_path()
    records, size = _read_state_records(state_path)
    state_info: dict = {"path": str(state_path)}
    if size is None:
        state_info["missing"] = True
    else:
        now = time.time()
        state_info["size_bytes"] = size
        state_info["latest"] = _summarize_claim(records[-1], now) if records else None
        state_info["transitions"] = [_summarize_claim(record, now) for record in records[-limit:][::-1]]
        rotated = state_path.with_name(state_path.name + ".1")
        try:
            rotated_size = rotated.stat().st_size
        except OSError:
            rotated_size = None
        state_info["rotated"] = {"path": str(rotated), "size_bytes": rotated_size} if rotated_size is not None else None
    data["state"] = state_info

    # -- watchdog freeze evidence ---------------------------------------------
    evidence_dir = _watchdog_evidence_dir()
    if not evidence_dir.is_dir():
        data["captures"] = []
        data["captures_missing"] = True
    else:
        data["captures"] = _list_freeze_captures(evidence_dir)

    name = evidence_file.strip() if isinstance(evidence_file, str) else ""
    if name:
        resolved = _resolve_capture(evidence_dir, name)
        if resolved is None:
            data["selected"] = {"filename": name, "missing": True}
        else:
            body, truncated = _read_capture_body(resolved)
            try:
                size_bytes = resolved.stat().st_size
            except OSError:
                size_bytes = None
            data["selected"] = {
                "filename": name,
                "path": str(resolved),
                "size_bytes": size_bytes,
                "body": _redact_secrets(body),
                "truncated": truncated,
            }

    return data


def _format_claim(claim: dict) -> str:
    """One lifecycle claim as a compact line, e.g. 'ready, pid 42, 5s ago (startup_s=1.2)'."""
    parts = [str(claim.get("state") or "unknown")]
    if claim.get("pid") is not None:
        parts.append(f"pid {claim['pid']}")
    if claim.get("age_seconds") is not None:
        parts.append(f"{_format_uptime(claim['age_seconds'])} ago")
    extras = [f"{field}={claim[field]}" for field in ("startup_s", "stop_s", "reason") if claim.get(field) is not None]
    text = ", ".join(parts)
    if extras:
        text += f" ({', '.join(extras)})"
    return text


def _watchdog_status_section(data: dict) -> list[str]:
    """Render the watchdog/lifecycle diagnostics as readable markdown."""
    lines = ["## Watchdog & Lifecycle Diagnostics", ""]

    state = data.get("state") or {}
    lines.append("### Lifecycle State (state.jsonl)")
    if state.get("missing"):
        lines.append(f"- **State file:** not found at {state.get('path')} — the daemon has not announced yet.")
    else:
        lines.append(f"- **Path:** {state.get('path')}")
        latest = state.get("latest")
        if latest:
            lines.append(f"- **Latest claim:** {_format_claim(latest)}")
        else:
            lines.append("- **Latest claim:** none (file holds no valid records)")
        if state.get("size_bytes") is not None:
            lines.append(f"- **File size:** {_humanize_bytes(state['size_bytes'])}")
        rotated = state.get("rotated")
        if rotated:
            lines.append(f"- **Rotated copy:** {rotated['path']} present ({_humanize_bytes(rotated['size_bytes'])})")
        transitions = state.get("transitions") or []
        if transitions:
            lines.append(f"- **Recent transitions** (newest first, {len(transitions)}):")
            for claim in transitions:
                lines.append(f"  - {_format_claim(claim)}")
    lines.append("")

    lines.append("### Watchdog Evidence")
    lines.append(f"- **Evidence directory:** {data.get('evidence_dir')}")
    if data.get("captures_missing"):
        lines.append(
            "- **Captures:** evidence directory not found — no freeze captured yet, or the watchdog has not run."
        )
    else:
        captures = data.get("captures") or []
        if not captures:
            lines.append("- **Captures:** none (no freeze-*.txt files found)")
        else:
            lines.append(f"- **Captures:** {len(captures)} freeze capture(s), newest first:")
            for capture in captures:
                lines.append(
                    f"  - {capture['filename']} — {capture['timestamp']}, {_humanize_bytes(capture['size_bytes'])}"
                )
    lines.append("")

    selected = data.get("selected")
    if selected:
        if selected.get("missing"):
            lines.append(f"### Capture: {selected['filename']}")
            lines.append("- not found in the evidence directory (nothing to read)")
        else:
            header = f"### Capture: {selected['filename']}"
            if selected.get("size_bytes") is not None:
                header += f" ({_humanize_bytes(selected['size_bytes'])})"
            lines.append(header)
            lines.append("```text")
            lines.append((selected.get("body") or "").rstrip("\n"))
            lines.append("```")
            if selected.get("truncated"):
                lines.append(
                    f"- [truncated: showing first {_MAX_CAPTURE_LINES} lines / "
                    f"{_humanize_bytes(_MAX_CAPTURE_CHARS)} of the capture]"
                )
        lines.append("")

    return lines


async def tool_watchdog_status(
    ctx: "Context", evidence_file: str | None = None, limit: int = _DEFAULT_TRANSITIONS
) -> str:
    """Report watchdog freeze evidence and lifecycle state.jsonl, read-only."""
    log.info("[tool:watchdog_status]")
    try:
        data = get_watchdog_data(evidence_file=evidence_file, limit=limit)
    except ValueError as exc:
        return f"[error: {exc}]"
    except OSError as exc:
        return f"[error: watchdog diagnostics unavailable: {exc}]"
    return "\n".join(_watchdog_status_section(data)).rstrip()


HEALTH_TOOLS = {
    "health_status": tool_health_status,
    "host_resources": tool_host_resources,
    "watchdog_status": tool_watchdog_status,
}

HEALTH_TOOL_DEFINITIONS = [
    {
        "type": "function",
        "priority": "low",
        "writes": False,
        "summary": "Show agent health and diagnostic status.",
        "function": {
            "name": "health_status",
            "description": (
                "Show agent health and diagnostic status. "
                "Reports process uptime, memory usage, MCP server connections, "
                "heartbeat timing, tool deferral stats, and embedding index size. "
                "Use when asked about agent status, health, diagnostics, or uptime."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "priority": "low",
        "writes": False,
        "summary": "Read live host capacity: memory, swap, root disk, /tmp tmpfs usage, load, and CPU.",
        "function": {
            "name": "host_resources",
            "description": (
                "Read live host capacity for the VM DecafClaw runs on, with no shell "
                "command. Reports available and total memory, memory used percent, "
                "swap usage, root disk (/) capacity, /tmp tmpfs capacity (RAM-backed "
                "on the host), load average (1m/5m/15m) with the runnable task count, "
                "CPU count and busy percent, process count, and uptime. Values are "
                "given in MiB/GiB. Use this before writing large temporary artifacts, "
                "running builds or downloads, or deciding whether local resources are "
                "sufficient; do not call free, df, or top through the shell for this."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "priority": "low",
        "writes": False,
        "summary": "Read watchdog freeze evidence and lifecycle state.jsonl without shell access.",
        "function": {
            "name": "watchdog_status",
            "description": (
                "Read-only diagnostics for freeze and restart incidents. Reports the "
                "daemon's latest lifecycle claim (state, pid, age, startup_s/stop_s/"
                "reason), recent transitions, state.jsonl size and .1 rotation "
                "presence, and the newest freeze-*.txt captures written by the "
                "external watchdog. Pass evidence_file (a plain basename) to read one "
                "capture's body; it is returned bounded and with common secret "
                "patterns redacted. Use this instead of shelling out to cat, tail, or "
                "journalctl when diagnosing a freeze, a stuck shutdown, or a restart."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "evidence_file": {
                        "type": "string",
                        "description": (
                            "Optional plain basename of a freeze-*.txt capture in the "
                            "evidence directory to read in full (bounded, redacted). "
                            "Paths, separators, and '..' are rejected."
                        ),
                    },
                    "limit": {
                        "type": "integer",
                        "description": "How many recent lifecycle transitions to report (default 20, max 100).",
                    },
                },
                "required": [],
            },
        },
    },
]
