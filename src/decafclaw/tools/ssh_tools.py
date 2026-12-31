"""Native SSH tools (#1750).

`ssh_exec` and `ssh_copy` replace ad-hoc `shell("ssh ...")` calls with
non-interactive, host-resolved operations. Hosts must be aliases in
``~/.ssh/config``; raw IPs and unknown aliases require an explicit
confirmation before the model can retry with ``allow_unlisted_host=True``.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
import shlex
import time
from pathlib import Path
from typing import TYPE_CHECKING

from ..media import EndTurnConfirm, ToolResult
from ..ssh_rules import decide as ssh_rule_decision
from ..ssh_rules import format_rule, load_rules, rules_path, validate_rule

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)

_SSH_OPTIONS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=5")

# Mirrors the wire values of background.tools.JobStatus. That module imports
# shell_tools, so importing it at module load closes a cycle through the tool
# registry; keep this string in sync instead (tests assert the match, #2171).
_BACKGROUND_STATUS_VALUES = "running/completed/error/expired/stopped/unknown"


def _ssh_config_hosts(path: Path | None = None) -> set[str]:
    """Return concrete Host aliases from an OpenSSH config file."""
    config_path = path or (Path.home() / ".ssh" / "config")
    hosts: set[str] = set()
    try:
        lines = config_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return hosts
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = shlex.split(stripped, comments=True)
        if len(parts) < 2 or parts[0].lower() != "host":
            continue
        for alias in parts[1:]:
            if any(ch in alias for ch in "*?[]!"):
                continue
            hosts.add(alias)
    return hosts


def _is_raw_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _host_allowed(host: str, hosts: set[str] | None = None) -> bool:
    return host in (hosts if hosts is not None else _ssh_config_hosts()) and not _is_raw_ip(host)


def _confirmation(host: str) -> EndTurnConfirm:
    return EndTurnConfirm(
        message=(
            f"**Unlisted SSH host `{host}`**\n\n"
            f"`{host}` is not a concrete alias in `~/.ssh/config`. "
            "Add it there, or approve to allow this host for this call and "
            "retry with `allow_unlisted_host=True`."
        ),
        approve_label="Allow this host",
        deny_label="Cancel",
    )


async def _run_process(args: list[str], timeout: float) -> tuple[int | None, str, str, bool]:
    """Run a subprocess with a bounded wait; return (code, stdout, stderr, timed_out)."""
    process = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
        return process.returncode, stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace"), False
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        return None, "", f"timed out after {timeout}s", True


async def tool_ssh_exec(
    ctx: "Context",
    host: str,
    command: str,
    timeout: float = 30,
    allow_unlisted_host: bool = False,
) -> ToolResult:
    """Run a non-interactive command on an SSH host alias."""
    host = str(host or "").strip()
    command = str(command or "").strip()
    if not host:
        return ToolResult(text="[error: host is required]")
    if not command:
        return ToolResult(text="[error: command is required]")
    rule = ssh_rule_decision(ctx.config, "ssh_exec", host)
    if rule == "deny":
        return ToolResult(
            text=f"[error: host '{host}' is denied by the SSH rulebook]",
            data={"error": "ssh_rule_denied", "host": host},
        )
    if rule != "allow" and not allow_unlisted_host and not _host_allowed(host):
        return ToolResult(
            text=(
                f"[error: host '{host}' is not a concrete alias in ~/.ssh/config. "
                "Add it there or approve and retry with allow_unlisted_host=True.]"
            ),
            end_turn=_confirmation(host),
            data={"error": "unlisted_host", "host": host},
        )

    timeout = max(1.0, min(float(timeout), 300.0))
    args = ["ssh", *_SSH_OPTIONS, host, command]
    try:
        code, stdout, stderr, timed_out = await _run_process(args, timeout)
    except Exception as exc:  # noqa: BLE001 - spawn failure is a tool error
        return ToolResult(text=f"[error: ssh failed to start: {exc}]", data={"error": str(exc), "host": host})
    if timed_out:
        return ToolResult(
            text=f"[error: ssh command timed out after {timeout:g}s on {host}]",
            data={"host": host, "exit_code": None, "stdout": stdout, "stderr": stderr, "timed_out": True},
        )
    text = stdout
    if stderr:
        text = f"{text}\n[stderr]\n{stderr}" if text else stderr
    if code != 0:
        text = f"[error: ssh exited {code} on {host}]\n{text}" if text else f"[error: ssh exited {code} on {host}]"
    return ToolResult(
        text=text or "(no output)",
        data={"host": host, "exit_code": code, "stdout": stdout, "stderr": stderr},
    )


async def tool_ssh_copy(
    ctx: "Context",
    host: str,
    local_path: str,
    remote_path: str,
    direction: str = "up",
    timeout: float = 60,
    allow_unlisted_host: bool = False,
) -> ToolResult:
    """Copy one file to or from an SSH host with scp."""
    host = str(host or "").strip()
    local_path = str(local_path or "").strip()
    remote_path = str(remote_path or "").strip()
    direction = str(direction or "up").strip().lower()
    if direction not in ("up", "down"):
        return ToolResult(text="[error: direction must be 'up' or 'down']")
    if not host or not local_path or not remote_path:
        return ToolResult(text="[error: host, local_path, and remote_path are required]")
    rule = ssh_rule_decision(ctx.config, "ssh_copy", host)
    if rule == "deny":
        return ToolResult(
            text=f"[error: host '{host}' is denied by the SSH rulebook]",
            data={"error": "ssh_rule_denied", "host": host},
        )
    if rule != "allow" and not allow_unlisted_host and not _host_allowed(host):
        return ToolResult(
            text=(
                f"[error: host '{host}' is not a concrete alias in ~/.ssh/config. "
                "Add it there or approve and retry with allow_unlisted_host=True.]"
            ),
            end_turn=_confirmation(host),
            data={"error": "unlisted_host", "host": host},
        )

    workspace = Path(ctx.config.workspace_path).resolve()
    local = Path(local_path).expanduser()
    if not local.is_absolute():
        local = workspace / local
    local = local.resolve()
    if not local.is_relative_to(workspace):
        return ToolResult(text="[error: local_path must be inside the workspace]")
    timeout = max(1.0, min(float(timeout), 300.0))
    source, target = (
        (str(local), f"{host}:{remote_path}") if direction == "up" else (f"{host}:{remote_path}", str(local))
    )
    args = ["scp", *_SSH_OPTIONS, source, target]
    try:
        code, stdout, stderr, timed_out = await _run_process(args, timeout)
    except Exception as exc:  # noqa: BLE001
        return ToolResult(text=f"[error: scp failed to start: {exc}]", data={"error": str(exc), "host": host})
    if timed_out:
        return ToolResult(
            text=f"[error: scp timed out after {timeout:g}s on {host}]",
            data={"host": host, "exit_code": None, "stdout": stdout, "stderr": stderr, "timed_out": True},
        )
    text = stdout
    if stderr:
        text = f"{text}\n[stderr]\n{stderr}" if text else stderr
    if code != 0:
        text = f"[error: scp exited {code} on {host}]\n{text}" if text else f"[error: scp exited {code} on {host}]"
    return ToolResult(
        text=text or "Copied.",
        data={"host": host, "exit_code": code, "stdout": stdout, "stderr": stderr, "direction": direction},
    )


def _raw_rule_lines(ctx) -> list[str]:
    try:
        return rules_path(ctx.config).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []


async def _write_rule_lines(ctx, lines: list[str]):
    """Write the rulebook through admin_write so the diff/confirmation path is kept."""
    from .admin_tools import tool_admin_write

    content = "\n".join(lines) + ("\n" if lines else "")
    result = await tool_admin_write(ctx, "ssh_rules.jsonl", content)
    return result if isinstance(result, ToolResult) else ToolResult(text=str(result))


async def tool_ssh_rule_list(ctx: "Context") -> ToolResult:
    """List valid SSH rules and malformed lines with line numbers."""
    valid = []
    malformed = []
    for index, line in enumerate(_raw_rule_lines(ctx), 1):
        text = line.strip()
        if not text:
            continue
        try:
            data = json.loads(text)
            rule = validate_rule(data.get("tool"), data.get("host"), data.get("action"))
        except (json.JSONDecodeError, AttributeError, ValueError):
            malformed.append({"line": index, "text": line})
            continue
        valid.append({"line": index, **rule.__dict__})
    lines = [f"SSH rules: {len(valid)} valid, {len(malformed)} malformed"]
    lines.extend(f"  {item['line']}: {item['tool']} {item['host']} -> {item['action']}" for item in valid)
    lines.extend(f"  {item['line']}: MALFORMED {item['text']}" for item in malformed)
    return ToolResult(
        text="\n".join(lines),
        data={"rules": valid, "malformed": malformed},
    )


async def tool_ssh_rule_add(ctx: "Context", tool: str, host: str, action: str) -> ToolResult:
    """Append a validated SSH rule; duplicates are rejected."""
    try:
        rule = validate_rule(tool, host, action)
    except ValueError as exc:
        return ToolResult(text=f"[error: {exc}]", data={"error": "invalid_rule"})
    if any(
        existing.tool == rule.tool and existing.host == rule.host and existing.action == rule.action
        for existing in load_rules(ctx.config)
    ):
        return ToolResult(text="[error: that SSH rule already exists]", data={"error": "duplicate_rule"})
    lines = _raw_rule_lines(ctx)
    lines.append(format_rule(rule))
    result = await _write_rule_lines(ctx, lines)
    return result


async def tool_ssh_rule_remove(ctx: "Context", tool: str, host: str, action: str = "") -> ToolResult:
    """Remove exact matching SSH rules, preserving malformed and unrelated lines."""
    try:
        target = validate_rule(tool, host, action, allow_empty_action=True)
    except ValueError as exc:
        return ToolResult(text=f"[error: {exc}]", data={"error": "invalid_rule"})
    lines = _raw_rule_lines(ctx)
    kept = []
    removed = 0
    for line in lines:
        text = line.strip()
        if text:
            try:
                data = json.loads(text)
                existing = validate_rule(data.get("tool"), data.get("host"), data.get("action"))
            except (json.JSONDecodeError, AttributeError, ValueError):
                kept.append(line)
                continue
            if (
                existing.tool == target.tool
                and existing.host == target.host
                and (not target.action or existing.action == target.action)
            ):
                removed += 1
                continue
        kept.append(line)
    if removed == 0:
        return ToolResult(text="[error: no matching SSH rule]", data={"error": "not_found"})
    return await _write_rule_lines(ctx, kept)


def _host_access_error(
    ctx: "Context",
    tool: str,
    host: str,
    allow_unlisted_host: bool,
) -> ToolResult | None:
    """Return the rulebook/host-access refusal, or None when the call may run."""
    rule = ssh_rule_decision(ctx.config, tool, host)
    if rule == "deny":
        return ToolResult(
            text=f"[error: host '{host}' is denied by the SSH rulebook]",
            data={"error": "ssh_rule_denied", "host": host},
        )
    if rule != "allow" and not allow_unlisted_host and not _host_allowed(host):
        return ToolResult(
            text=(
                f"[error: host '{host}' is not a concrete alias in ~/.ssh/config. "
                "Add it there or approve and retry with allow_unlisted_host=True.]"
            ),
            end_turn=_confirmation(host),
            data={"error": "unlisted_host", "host": host},
        )
    return None


# -- Background execution (#2171) ---------------------------------------------


async def tool_ssh_background_start(
    ctx: "Context",
    host: str,
    command: str,
    cwd: str = "",
    max_lifetime_sec: float | None = None,
    purpose: str = "",
    allow_unlisted_host: bool = False,
) -> ToolResult:
    """Start a long-running remote command through the conversation job manager."""
    # Imported lazily: background.tools imports shell_tools, so a module-level
    # import cycles back through the tool registry (#2171). The registry lives
    # in _registry — a canonical module the skill loader never re-execs — so
    # ssh jobs and the skill-loaded shell_background_* tools share one
    # _managers dict (#2271).
    from decafclaw.skills.background._registry import get_job_manager

    host = str(host or "").strip()
    command = str(command or "").strip()
    cwd = str(cwd or "").strip()
    if not host:
        return ToolResult(text="[error: host is required]")
    if not command:
        return ToolResult(text="[error: command is required]")
    denied = _host_access_error(ctx, "ssh_background_start", host, allow_unlisted_host)
    if denied is not None:
        return denied

    if max_lifetime_sec is None:
        max_lifetime = ctx.config.background.default_max_lifetime_sec
    else:
        max_lifetime = float(max_lifetime_sec)
    if max_lifetime < 0 or not math.isfinite(max_lifetime):
        return ToolResult(
            text="[error: max_lifetime_sec must be a finite number >= 0 (0 disables expiry)]",
            data={"status": "error"},
        )
    if max_lifetime == 0:
        max_lifetime = math.inf

    remote_command = f"cd {shlex.quote(cwd)} && {command}" if cwd else command
    ssh_command = shlex.join(["ssh", *_SSH_OPTIONS, host, remote_command])
    manager = get_job_manager(ctx)
    await manager.cleanup_expired()
    try:
        job = await manager.start(
            ssh_command,
            str(ctx.config.workspace_path),
            max_lifetime=max_lifetime,
            config=ctx.config,
            conv_id=ctx.conv_id,
            event_bus=ctx.event_bus,
            attended=not ctx.is_unattended,
            completion_tail_lines=ctx.config.background.default_completion_tail_lines,
            manager=ctx.manager,
            kind="ssh",
        )
    except Exception as exc:  # noqa: BLE001 - spawn failure is a tool error
        return ToolResult(
            text=f"[error: failed to start SSH background process: {exc}]",
            data={"status": "error", "host": host},
        )

    lifetime = "none (expiry disabled)" if math.isinf(job.max_lifetime) else f"{job.max_lifetime:.0f}s"
    cwd_line = f"\n- **Remote CWD:** `{cwd}`" if cwd else ""
    return ToolResult(
        text=(
            f"SSH background command started.\n"
            f"- **Job ID:** `{job.job_id}`\n"
            f"- **Host:** `{host}`\n"
            f"- **Command:** `{command}`\n"
            f"- **PID:** {job.pid}\n"
            f"- **Max lifetime:** {lifetime}{cwd_line}"
        ),
        data={
            "job_id": job.job_id,
            "status": "running",
            "kind": "ssh",
            "host": host,
            "command": command,
            "pid": job.pid,
            "max_lifetime_sec": None if math.isinf(job.max_lifetime) else job.max_lifetime,
            "purpose": purpose,
        },
    )


async def tool_ssh_background_status(
    ctx: "Context",
    job_id: str,
    wait: float = 0.0,
    cursor: str = "",
    from_start: bool = False,
    tail_lines: int | None = None,
) -> ToolResult:
    """Check an SSH background job; shares the conversation job manager."""
    from decafclaw.skills.background import tools as background_tools

    log.info(f"[tool:ssh_background_status] job_id={job_id} wait={wait}")
    return await background_tools.tool_shell_background_status(
        ctx,
        job_id,
        wait=wait,
        cursor=cursor,
        from_start=from_start,
        tail_lines=tail_lines,
    )


async def tool_ssh_background_stop(ctx: "Context", job_id: str) -> ToolResult:
    """Terminate an SSH background job; shares the conversation job manager."""
    from decafclaw.skills.background import tools as background_tools

    log.info(f"[tool:ssh_background_stop] job_id={job_id}")
    return await background_tools.tool_shell_background_stop(ctx, job_id)


async def tool_ssh_background_list(ctx: "Context") -> ToolResult:
    """List only SSH background jobs for the current conversation."""
    # See tool_ssh_background_start: _registry is the shared, non-reloaded
    # home of the job registry (#2271).
    from decafclaw.skills.background._registry import get_job_manager
    from decafclaw.skills.background.tools import JobStatus, _unresolved_intent_jobs

    log.info("[tool:ssh_background_list]")
    manager = get_job_manager(ctx)
    await manager.cleanup_expired()
    jobs = [job for job in manager.list_jobs() if job.kind == "ssh"]
    # Unresolved pre-dispatch intents (#2212): ssh jobs dispatched before a
    # daemon restart/crash. The manager cannot know about them; the archive
    # can. Jobs the manager still tracks are excluded.
    live_ids = {job.job_id for job in jobs}
    unknown_jobs = [j for j in _unresolved_intent_jobs(ctx, kind="ssh") if j["job_id"] not in live_ids]
    if not jobs and not unknown_jobs:
        return ToolResult(text="No SSH background jobs.", data={"jobs": []})

    now = time.monotonic()
    lines = [f"**SSH background jobs:** ({len(jobs) + len(unknown_jobs)})\n"]
    job_list = []
    for job in jobs:
        elapsed = now - job.started_at
        lines.append(f"- `{job.job_id}` — {job.status} | `{job.command[:80]}` | pid={job.pid} | elapsed={elapsed:.0f}s")
        job_list.append(
            {
                "job_id": job.job_id,
                "command": job.command,
                "status": job.status,
                "pid": job.pid,
                "elapsed_ms": int(elapsed * 1000),
            }
        )
    for entry in unknown_jobs:
        lines.append(
            f"- `{entry['job_id']}` — {JobStatus.UNKNOWN} | `{entry['command'][:80]}` | "
            "dispatched before a daemon restart; outcome unknown — do not blindly re-run"
        )
        job_list.append(
            {
                "job_id": entry["job_id"],
                "command": entry["command"],
                "status": JobStatus.UNKNOWN,
                "pid": 0,
                "elapsed_ms": None,
            }
        )
    return ToolResult(text="\n".join(lines), data={"jobs": job_list})


SSH_TOOLS = {
    "ssh_exec": tool_ssh_exec,
    "ssh_copy": tool_ssh_copy,
    "ssh_background_start": tool_ssh_background_start,
    "ssh_background_status": tool_ssh_background_status,
    "ssh_background_stop": tool_ssh_background_stop,
    "ssh_background_list": tool_ssh_background_list,
    "ssh_rule_list": tool_ssh_rule_list,
    "ssh_rule_add": tool_ssh_rule_add,
    "ssh_rule_remove": tool_ssh_rule_remove,
}

SSH_TOOL_DEFINITIONS = [
    {
        "type": "function",
        "priority": "normal",
        "writes": True,
        "timeout": None,
        "loop_reads": "remote",
        "loop_mutates": "remote",
        "summary": "Run a command on an SSH host alias.",
        "function": {
            "name": "ssh_exec",
            "description": (
                "Run a non-interactive command on a host alias from ~/.ssh/config. "
                "Uses BatchMode=yes and ConnectTimeout=5. Unknown aliases and raw IPs "
                "require confirmation; after approval retry with allow_unlisted_host=true."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "host": {"type": "string", "description": "SSH config Host alias"},
                    "command": {"type": "string", "description": "Remote command"},
                    "timeout": {"type": "number", "description": "Seconds before the command is killed (default 30)"},
                    "allow_unlisted_host": {
                        "type": "boolean",
                        "description": "Set only after confirming an unlisted host",
                    },
                },
                "required": ["host", "command"],
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "writes": True,
        "timeout": None,
        "loop_reads": "local",
        "loop_mutates": "remote",
        "summary": "Copy a file to or from an SSH host alias.",
        "function": {
            "name": "ssh_copy",
            "description": (
                "Copy one file with scp between the workspace and a host alias from "
                "~/.ssh/config. local_path must stay inside the workspace. Unknown "
                "aliases and raw IPs require confirmation; retry with allow_unlisted_host=true."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "host": {"type": "string", "description": "SSH config Host alias"},
                    "local_path": {"type": "string", "description": "Workspace-relative local file"},
                    "remote_path": {"type": "string", "description": "Remote file path"},
                    "direction": {"type": "string", "enum": ["up", "down"], "description": "Upload or download"},
                    "timeout": {"type": "number", "description": "Seconds before the transfer is killed (default 60)"},
                    "allow_unlisted_host": {
                        "type": "boolean",
                        "description": "Set only after confirming an unlisted host",
                    },
                },
                "required": ["host", "local_path", "remote_path"],
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "writes": True,
        "summary": "Start a long-running command on an SSH host alias.",
        "function": {
            "name": "ssh_background_start",
            "description": (
                "Start a long-running command on a host alias from ~/.ssh/config and "
                "return a job_id immediately. Use for remote jobs that outlive "
                "ssh_exec's timeout (benchmarks, builds, recorders). The process is "
                "owned by the conversation background job manager: monitor with "
                "ssh_background_status, terminate with ssh_background_stop, list with "
                "ssh_background_list. Enforces ssh_rules.jsonl before starting. Unknown "
                "aliases and raw IPs require confirmation; after approval retry with "
                "allow_unlisted_host=true."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "host": {"type": "string", "description": "SSH config Host alias"},
                    "command": {"type": "string", "description": "Remote command to run"},
                    "cwd": {
                        "type": "string",
                        "description": "Optional remote working directory; prepended as `cd <cwd> && <command>`",
                    },
                    "max_lifetime_sec": {
                        "type": "number",
                        "description": (
                            "Maximum seconds before the remote job is terminated "
                            "(SIGTERM, then SIGKILL after 2s). Optional; defaults to "
                            "config.background.default_max_lifetime_sec. Set 0 to disable expiry."
                        ),
                    },
                    "purpose": {
                        "type": "string",
                        "description": (
                            "Brief explanation of what the remote command accomplishes. "
                            "Recorded with the job and useful in audit logs."
                        ),
                    },
                    "allow_unlisted_host": {
                        "type": "boolean",
                        "description": "Set only after confirming an unlisted host",
                    },
                },
                "required": ["host", "command"],
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "writes": False,
        "timeout": None,  # wait= can intentionally block past the default tool timeout
        "summary": "Check an SSH background job.",
        "function": {
            "name": "ssh_background_status",
            "description": (
                "Check the status and output of a job started with ssh_background_start. "
                f"Returns {_BACKGROUND_STATUS_VALUES} status, exit code, "
                "and recent stdout/stderr. While the job runs, the default is its last 20 "
                "lines (tail_lines overrides); a finished job returns its full buffered "
                "output. Use wait to block until it finishes, and cursor='auto' for only "
                "the output since the previous cursor read."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "job_id": {"type": "string", "description": "Job ID from ssh_background_start"},
                    "wait": {
                        "type": "number",
                        "description": "Seconds to block waiting for the job to leave running (default 0)",
                    },
                    "cursor": {
                        "type": "string",
                        "enum": ["auto"],
                        "description": "Return only output since this conversation's previous cursor read",
                    },
                    "from_start": {
                        "type": "boolean",
                        "description": "Re-read the entire buffered output without advancing the cursor",
                    },
                    "tail_lines": {
                        "type": "integer",
                        "description": "Trailing lines to return while the job is still running (default 20)",
                    },
                },
                "required": ["job_id"],
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "writes": True,
        "summary": "Stop an SSH background job.",
        "function": {
            "name": "ssh_background_stop",
            "description": (
                "Terminate a job started with ssh_background_start. Sends SIGTERM, then "
                "SIGKILL after 2 seconds if the remote command is still alive. Returns final output."
            ),
            "parameters": {
                "type": "object",
                "properties": {"job_id": {"type": "string", "description": "Job ID to stop"}},
                "required": ["job_id"],
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "writes": False,
        "summary": "List SSH background jobs.",
        "function": {
            "name": "ssh_background_list",
            "description": "List only the SSH background jobs for the current conversation.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "writes": False,
        "summary": "List SSH host approval rules.",
        "function": {
            "name": "ssh_rule_list",
            "description": "List valid SSH rules and malformed lines from ssh_rules.jsonl.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "writes": True,
        "summary": "Add a validated SSH host approval rule.",
        "function": {
            "name": "ssh_rule_add",
            "description": (
                "Append a validated rule to ssh_rules.jsonl through admin_write "
                "(diff + confirmation). Rejects invalid tools/actions, empty hosts, and duplicates."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tool": {"type": "string", "enum": ["ssh_exec", "ssh_copy", "ssh_background_start", "*"]},
                    "host": {"type": "string", "description": "fnmatch host pattern, e.g. scavenger-*"},
                    "action": {"type": "string", "enum": ["allow", "ask", "deny"]},
                },
                "required": ["tool", "host", "action"],
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "writes": True,
        "summary": "Remove an SSH host approval rule.",
        "function": {
            "name": "ssh_rule_remove",
            "description": (
                "Remove exact matching rules from ssh_rules.jsonl through admin_write. "
                "Unrelated and malformed lines are preserved. Omit action to remove all rules for tool+host."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tool": {"type": "string", "enum": ["ssh_exec", "ssh_copy", "ssh_background_start", "*"]},
                    "host": {"type": "string", "description": "Exact host pattern to remove"},
                    "action": {"type": "string", "enum": ["allow", "ask", "deny"]},
                },
                "required": ["tool", "host"],
            },
        },
    },
]
