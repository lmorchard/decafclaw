"""Admin file tools — confirmation-gated file operations for the agent's data directory.

Rooted strictly at config.agent_path (~/.decafclaw/{agent_id}/).
Excludes config.workspace_path (use workspace_* tools for workspace files).
All mutations require interactive user confirmation with a unified diff preview.
Categorically blocked on unattended runs and child agents.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from ..media import ToolResult, ToolStatus, WidgetRequest
from ..restart_wake import new_restart_wake
from ..secret_policy import (
    is_redactable,
    is_refused,
    marker_in,
    marker_message,
    redact_text,
    refusal_message,
)
from ..text_patching import (
    AmbiguousMatch,
    InvalidLineRange,
    PatchError,
    TextNotFound,
    patch_exact_match,
    patch_line_range,
    split_physical_lines,
    unified_diff,
)
from ..web.workspace_paths import PathContainmentError, resolve_contained
from ._file_common import (
    MAX_DIFF_WIDGET_CHARS,
    MAX_DIFF_WIDGET_LINES,
    MAX_READ_LINES,
    _file_error,
    _is_cancelled,
)
from .confirmation import request_confirmation
from .file_locks import file_lock

if TYPE_CHECKING:
    from decafclaw.confirmations import ConfirmationRequest, ConfirmationResponse
    from decafclaw.context import Context

log = logging.getLogger(__name__)


def _resolve_admin_path(config, path_str: str, *, allow_root: bool = False) -> tuple[Path | None, str | None]:
    """Resolve a path within the agent admin directory, rejecting escapes and workspace paths.

    Returns (resolved_path, error_message).
    If valid, error_message is None.
    If invalid, resolved_path is None and error_message explains why.
    """
    agent_dir = config.agent_path.resolve()
    cleaned = path_str.strip()
    if not cleaned or cleaned == ".":
        if allow_root:
            return agent_dir, None
        return None, f"[error: path '{path_str}' refers to the agent directory root, not a file]"

    try:
        target = resolve_contained(agent_dir, cleaned, label="the agent directory")
    except PathContainmentError as exc:
        return None, f"[error: {exc}]"

    if target == agent_dir and not allow_root:
        return None, f"[error: path '{path_str}' refers to the agent directory root, not a file]"

    workspace_dir = config.workspace_path.resolve()
    if target == workspace_dir or target.is_relative_to(workspace_dir):
        return None, f"[error: path '{path_str}' is inside the workspace; use workspace_* tools instead]"

    return target, None


def _agent_rel(resolved: Path, config: Any) -> str:
    """Forward-slash path of ``resolved`` relative to ``config.agent_path``.

    Admin tools resolve the raw tool path through ``_resolve_admin_path`` (which calls
    ``.resolve()``), then consult the secret rule on this *resolved* relative form —
    not the raw string. Matching on the resolved location is what closes the evasion
    where a path that resolves to a secret store is spelled so its lexical form misses
    the default globs (``subdir/../web_tokens.json``, a symlink named innocently, ...).
    """
    agent_dir = config.agent_path.resolve()
    try:
        rel = resolved.resolve().relative_to(agent_dir)
    except ValueError:
        return ""
    return "/".join(rel.parts)


def _refuse_if_secret(resolved: Path, config: Any, display: str) -> ToolResult | None:
    """Return a refusal ToolResult if the *resolved* path is a protected secret.

    Every admin tool calls this after ``_resolve_admin_path`` (including the mutation
    *recovery* path), before confirmation, reading, or mutation, so a secret store can
    neither be read nor modified through admin tools. The check runs on the resolved
    location, so spelling evasions (``..``, symlinks) don't under-match the rule; the raw
    ``display`` string is only used in the user-facing message. See decafclaw.secret_policy.
    """
    if is_refused(_agent_rel(resolved, config), config):
        return ToolResult(text=refusal_message(display))
    return None


def _redaction_envelope(base_data: dict, redacted_paths: list[str]) -> dict:
    """Attach redaction diagnostics to a read envelope (only when something was redacted)."""
    if redacted_paths:
        base_data = {**base_data, "redacted": True, "redacted_fields": sorted(set(redacted_paths))}
    return base_data


def _dir_manifest(dir_path: Path) -> dict[str, tuple[int, int]]:
    """Generate a manifest of relative paths and their (size, mtime_ns) for directory trees."""
    manifest = {}
    try:
        for p in sorted(dir_path.rglob("*")):
            try:
                st = p.stat()
                rel = str(p.relative_to(dir_path))
                manifest[rel] = (st.st_size if p.is_file() else -1, st.st_mtime_ns)
            except OSError:
                continue
    except OSError:
        pass
    return manifest


@dataclass
class _AdminFileSnapshot:
    resolved: Path
    exists: bool
    is_dir: bool
    content: str | None = None
    size: int | None = None
    mtime_ns: int | None = None
    dir_manifest: dict[str, tuple[int, int]] | None = None

    def to_dict(self) -> dict:
        return {
            "resolved": str(self.resolved),
            "exists": self.exists,
            "is_dir": self.is_dir,
            "content": self.content,
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "dir_manifest": self.dir_manifest,
        }

    @classmethod
    def from_dict(cls, data: dict, default_path: Path | None = None) -> "_AdminFileSnapshot":
        resolved_str = data.get("resolved")
        resolved = Path(resolved_str) if resolved_str else (default_path or Path())
        return cls(
            resolved=resolved,
            exists=data.get("exists", False),
            is_dir=data.get("is_dir", False),
            content=data.get("content"),
            size=data.get("size"),
            mtime_ns=data.get("mtime_ns"),
            dir_manifest=data.get("dir_manifest"),
        )


def _capture_snapshot(resolved: Path) -> tuple[_AdminFileSnapshot | None, ToolResult | None]:
    """Capture a snapshot of the file's current on-disk state prior to confirmation."""
    exists = resolved.exists()
    is_dir = resolved.is_dir() if exists else False
    content = None
    size = None
    mtime_ns = None
    dir_manifest = None
    if exists:
        try:
            stat = resolved.stat()
            size = stat.st_size
            mtime_ns = stat.st_mtime_ns
            if not is_dir:
                content = resolved.read_text(encoding="utf-8")
            else:
                dir_manifest = _dir_manifest(resolved)
        except (UnicodeDecodeError, PermissionError) as e:
            return None, _file_error(e, str(resolved))
    return (
        _AdminFileSnapshot(
            resolved=resolved,
            exists=exists,
            is_dir=is_dir,
            content=content,
            size=size,
            mtime_ns=mtime_ns,
            dir_manifest=dir_manifest,
        ),
        None,
    )


async def _revalidate_snapshot(
    config,
    path: str,
    snapshot: _AdminFileSnapshot,
    *,
    allow_root: bool = False,
) -> tuple[Path | None, ToolResult | None]:
    """Re-resolve path and verify that on-disk state matches pre-confirmation snapshot."""
    re_resolved, err = _resolve_admin_path(config, path, allow_root=allow_root)
    if err:
        return None, ToolResult(
            text=f"[error: target path '{path}' became invalid while confirmation was pending: {err}]"
        )
    assert re_resolved is not None
    if re_resolved != snapshot.resolved:
        return None, ToolResult(
            text=(
                f"[error: target path '{path}' changed destination while confirmation was pending; "
                "aborting. A fresh confirmation is required.]"
            )
        )

    if not snapshot.exists:
        if re_resolved.exists():
            return None, ToolResult(
                text=(
                    f"[error: file '{path}' was created on disk while confirmation was pending; "
                    "aborting. A fresh confirmation is required.]"
                )
            )
        return re_resolved, None

    if not re_resolved.exists():
        return None, ToolResult(
            text=(
                f"[error: target '{path}' was deleted while confirmation was pending; "
                "aborting. A fresh confirmation is required.]"
            )
        )

    if re_resolved.is_dir() != snapshot.is_dir:
        return None, ToolResult(
            text=(
                f"[error: target '{path}' changed type while confirmation was pending; "
                "aborting. A fresh confirmation is required.]"
            )
        )

    if not snapshot.is_dir:
        try:
            current_content = await asyncio.to_thread(re_resolved.read_text, encoding="utf-8")
        except (UnicodeDecodeError, PermissionError) as e:
            return None, _file_error(e, path)
        if current_content != snapshot.content:
            return None, ToolResult(
                text=(
                    f"[error: file '{path}' was modified on disk while confirmation was pending; "
                    "aborting. A fresh confirmation is required.]"
                )
            )
    else:
        current_manifest = await asyncio.to_thread(_dir_manifest, re_resolved)
        if current_manifest != (snapshot.dir_manifest or {}):
            return None, ToolResult(
                text=(
                    f"[error: directory '{path}' was modified on disk while confirmation was pending; "
                    "aborting. A fresh confirmation is required.]"
                )
            )

    return re_resolved, None


async def _confirm_admin_mutation(
    ctx: "Context",
    tool_name: str,
    path_str: str,
    preview: str,
    *,
    payload: dict | None = None,
    snapshot: _AdminFileSnapshot | None = None,
) -> ToolResult | None:
    """Run interactive confirmation for an admin mutation.

    Returns ToolResult with error if blocked or denied, or None if approved.
    """
    if ctx.is_unattended or getattr(ctx, "is_child", False):
        return ToolResult(
            text=(
                f"[error: {tool_name} requires interactive user confirmation; "
                "not available on unattended turns or child agents]"
            )
        )

    if ctx.request_confirmation is None:
        return ToolResult(
            text=(f"[error: {tool_name} requires interactive user confirmation; not available from this context]")
        )

    command = f"{tool_name} '{path_str}'\n\n{preview}"
    action_data = {
        "tool_name": tool_name,
        "path": path_str,
        "command": command,
        "payload": payload or {},
        "snapshot": snapshot.to_dict() if snapshot else {},
    }
    approval = await request_confirmation(
        ctx,
        tool_name=tool_name,
        command=command,
        message=preview,
        force=True,
        approve_label="Approve",
        deny_label="Deny",
        action_data=action_data,
    )
    if not approval.get("approved"):
        return ToolResult(text=f"[error: {tool_name} for '{path_str}' was denied by user]")
    return None


async def _apply_confirmed_mutation(
    ctx: "Context",
    tool_name: str,
    path_str: str,
    *,
    snapshot: _AdminFileSnapshot,
    apply: Callable[[Path], Awaitable[str | ToolResult]],
) -> str | ToolResult:
    """Post-confirmation part of the admin mutation ritual, shared by every path.

    Locks the target (on ``snapshot.resolved``), checks for turn cancellation,
    revalidates the pre-confirmation snapshot against on-disk state, then runs
    ``apply`` with the revalidated path. The interactive executor
    (:func:`_run_admin_mutation`) and the post-restart recovery path
    (``AdminMutationHandler._apply_mutation``, issue #1343) both route through
    here, so a guard added to the ritual is inherited by both.
    """
    async with file_lock(snapshot.resolved):
        if _is_cancelled(ctx):
            return ToolResult(text="[tool interrupted: agent turn cancelled]")

        re_resolved, reval_err = await _revalidate_snapshot(ctx.config, path_str, snapshot)
        if reval_err:
            return reval_err
        assert re_resolved is not None

        try:
            return await apply(re_resolved)
        except PermissionError as e:
            return _file_error(e, path_str)


async def _run_admin_mutation(
    ctx: "Context",
    tool_name: str,
    path_str: str,
    preview: str,
    *,
    payload: dict | None = None,
    snapshot: _AdminFileSnapshot,
    apply: Callable[[Path], Awaitable[str | ToolResult]],
) -> str | ToolResult:
    """Shared executor for confirmation-gated admin mutations (issue #1342).

    Runs the write ritual every mutating admin tool shares: interactive
    confirmation gate, then :func:`_apply_confirmed_mutation` (per-file lock,
    cancellation check, snapshot revalidation, mutation). ``apply`` receives
    the revalidated path and performs the tool-specific write or delete,
    returning the user-facing result (a summary string or a ToolResult with a
    diff widget).

    The pre-confirmation guards (path resolution, secret refusal, marker guard,
    snapshot capture) stay in each tool because they vary per mutation; this
    executor owns everything from the confirmation prompt onward. The recovery
    path (``AdminMutationHandler._apply_mutation``, issue #1343) skips the
    confirmation gate — the user already approved before the restart — and calls
    :func:`_apply_confirmed_mutation` directly with the same ``apply`` bodies.
    """
    gate = await _confirm_admin_mutation(
        ctx,
        tool_name,
        path_str,
        preview,
        payload=payload,
        snapshot=snapshot,
    )
    if gate is not None:
        return gate

    return await _apply_confirmed_mutation(ctx, tool_name, path_str, snapshot=snapshot, apply=apply)


async def _apply_write(resolved: Path, path: str, content: str, snapshot: _AdminFileSnapshot) -> str | ToolResult:
    """admin_write's mutation body — the single implementation shared by the interactive and recovery paths."""
    await asyncio.to_thread(resolved.parent.mkdir, parents=True, exist_ok=True)
    await asyncio.to_thread(resolved.write_text, content, encoding="utf-8")
    summary = f"Wrote {len(content)} characters to admin file '{path}'"
    if snapshot.exists:
        diff = unified_diff(snapshot.content or "", content, path)
        oversized = (
            len(snapshot.content or "") > MAX_DIFF_WIDGET_CHARS
            or len(content) > MAX_DIFF_WIDGET_CHARS
            or (snapshot.content or "").count("\n") > MAX_DIFF_WIDGET_LINES
            or content.count("\n") > MAX_DIFF_WIDGET_LINES
        )
        if diff and not oversized:
            return ToolResult(
                text=f"{summary}\n\n{diff}",
                widget=WidgetRequest(
                    widget_type="diff_view",
                    data={
                        "before": snapshot.content or "",
                        "after": content,
                        "filename": path,
                        "view": "unified",
                    },
                    target="inline",
                ),
            )
    return summary


async def _apply_append(
    resolved: Path, path: str, content: str, new_content: str, snapshot: _AdminFileSnapshot
) -> str | ToolResult:
    """admin_append's mutation body — shared by the interactive and recovery paths."""
    await asyncio.to_thread(resolved.parent.mkdir, parents=True, exist_ok=True)
    await asyncio.to_thread(resolved.write_text, new_content, encoding="utf-8")
    summary = f"Appended {len(content)} characters to admin file '{path}'"
    if snapshot.exists:
        existing = snapshot.content or ""
        diff = unified_diff(existing, new_content, path)
        oversized = (
            len(existing) > MAX_DIFF_WIDGET_CHARS
            or len(new_content) > MAX_DIFF_WIDGET_CHARS
            or existing.count("\n") > MAX_DIFF_WIDGET_LINES
            or new_content.count("\n") > MAX_DIFF_WIDGET_LINES
        )
        if diff and not oversized:
            return ToolResult(
                text=f"{summary}\n\n{diff}",
                widget=WidgetRequest(
                    widget_type="diff_view",
                    data={
                        "before": existing,
                        "after": new_content,
                        "filename": path,
                        "view": "unified",
                    },
                    target="inline",
                ),
            )
    return summary


async def _apply_replace_lines(
    resolved: Path,
    path: str,
    new_content: str,
    start_line: int,
    end_line: int,
    replacement_count: int,
    snapshot: _AdminFileSnapshot,
) -> str | ToolResult:
    """admin_replace_lines's mutation body — shared by the interactive and recovery paths."""
    await asyncio.to_thread(resolved.write_text, new_content, encoding="utf-8")
    if replacement_count == 0:
        summary = f"Deleted lines {start_line}-{end_line} from admin file '{path}'"
    else:
        summary = f"Replaced lines {start_line}-{end_line} with {replacement_count} line(s) in admin file '{path}'"
    existing = snapshot.content or ""
    diff = unified_diff(existing, new_content, path)
    if diff:
        oversized = (
            len(existing) > MAX_DIFF_WIDGET_CHARS
            or len(new_content) > MAX_DIFF_WIDGET_CHARS
            or existing.count("\n") > MAX_DIFF_WIDGET_LINES
            or new_content.count("\n") > MAX_DIFF_WIDGET_LINES
        )
        if not oversized:
            return ToolResult(
                text=f"{summary}\n\n{diff}",
                widget=WidgetRequest(
                    widget_type="diff_view",
                    data={
                        "before": existing,
                        "after": new_content,
                        "filename": path,
                        "view": "unified",
                    },
                    target="inline",
                ),
            )
    return summary


async def _apply_edit(
    resolved: Path, path: str, new_content: str, count: int, snapshot: _AdminFileSnapshot
) -> str | ToolResult:
    """admin_edit's mutation body — shared by the interactive and recovery paths."""
    await asyncio.to_thread(resolved.write_text, new_content, encoding="utf-8")
    summary = f"Edited admin file '{path}': replaced {count} occurrence(s)"
    existing = snapshot.content or ""
    diff = unified_diff(existing, new_content, path)
    if diff:
        oversized = (
            len(existing) > MAX_DIFF_WIDGET_CHARS
            or len(new_content) > MAX_DIFF_WIDGET_CHARS
            or existing.count("\n") > MAX_DIFF_WIDGET_LINES
            or new_content.count("\n") > MAX_DIFF_WIDGET_LINES
        )
        if not oversized:
            return ToolResult(
                text=f"{summary}\n\n{diff}",
                widget=WidgetRequest(
                    widget_type="diff_view",
                    data={
                        "before": existing,
                        "after": new_content,
                        "filename": path,
                        "view": "unified",
                    },
                    target="inline",
                ),
            )
    return summary


async def _apply_delete(resolved: Path, path: str, recursive: bool) -> str | ToolResult:
    """admin_delete's mutation body — shared by the interactive and recovery paths."""
    if resolved.is_dir():
        if recursive:
            await asyncio.to_thread(shutil.rmtree, resolved)
        else:
            await asyncio.to_thread(resolved.rmdir)
        return f"Deleted admin directory '{path}'"
    await asyncio.to_thread(resolved.unlink)
    return f"Deleted admin file '{path}'"


async def _apply_tool_mutation(
    ctx: Any, tool_name: str, resolved: Path, path: str, payload: dict, snapshot: _AdminFileSnapshot
) -> str | ToolResult:
    """Dispatch a confirmed admin mutation to its apply body (issue #1343).

    The recovery path has no live tool call to re-invoke, so it rebuilds the
    mutation from the confirmation's stored payload. File mutations route to
    the same ``_apply_*`` bodies the interactive tools use — one write
    implementation per tool, so a guard or behavior added to a body is
    inherited by both paths. Unknown tools yield an error, not a silent no-op.
    """
    if tool_name == "admin_write":
        return await _apply_write(resolved, path, payload.get("content", ""), snapshot)

    if tool_name == "admin_append":
        return await _apply_append(resolved, path, payload.get("content", ""), payload.get("new_content", ""), snapshot)

    if tool_name == "admin_replace_lines":
        return await _apply_replace_lines(
            resolved,
            path,
            payload.get("new_content", ""),
            payload.get("start_line", 1),
            payload.get("end_line", 1),
            payload.get("replacement_count", 0),
            snapshot,
        )

    if tool_name == "admin_edit":
        return await _apply_edit(resolved, path, payload.get("new_content", ""), payload.get("count", 1), snapshot)

    if tool_name == "admin_delete":
        return await _apply_delete(resolved, path, payload.get("recursive", False))

    if tool_name == "admin_restart":
        reason = payload.get("reason", "Admin requested restart")
        on_idle = payload.get("on_idle", True)
        wake_on_restart = payload.get("wake_on_restart", True)
        restart_coord = getattr(ctx, "restart_coordinator", None)
        if not restart_coord and ctx.manager:
            restart_coord = getattr(ctx.manager, "restart_coordinator", None)
        if not restart_coord:
            return ToolResult(text="[error: restart coordinator is not available]")
        wake = _restart_wake_for_ctx(ctx, reason) if wake_on_restart else None
        await restart_coord.request_restart(reason=reason, on_idle=on_idle, wake=wake)
        if on_idle:
            busy = restart_coord.get_busy_conversations()
            if busy:
                return f"Restart scheduled on idle. Waiting for {len(busy)} active conversation(s) to finish ({', '.join(busy)})..."
        return "Restarting DecafClaw service..."

    return ToolResult(text=f"[error: unknown admin mutation tool '{tool_name}']")


def tool_admin_read(
    ctx: "Context",
    path: str,
    start_line: int | None = None,
    end_line: int | None = None,
) -> str | ToolResult:
    """Read a file from the agent admin directory (config.agent_path)."""
    log.info(f"[tool:admin_read] {path}")
    resolved, err = _resolve_admin_path(ctx.config, path)
    if err:
        return ToolResult(text=err)
    assert resolved is not None

    refusal = _refuse_if_secret(resolved, ctx.config, path)
    if refusal is not None:
        return refusal

    if not resolved.exists():
        return ToolResult(text=f"[error: file not found: {path}]")
    if resolved.is_dir():
        return ToolResult(text=f"[error: path is a directory, not a file: {path}]")

    try:
        content = resolved.read_text(encoding="utf-8")
    except (PermissionError, UnicodeDecodeError) as e:
        return _file_error(e, path)

    # Redactable config files (config.json / mcp_servers.json) have their secret
    # values replaced before the content is returned; the envelope (size/lines)
    # is computed from the *redacted* text so the agent cannot infer secret length
    # from the byte count. A JSON parse failure is treated as a refusal (fail-closed).
    redacted_paths: list[str] = []
    rel = _agent_rel(resolved, ctx.config)
    if is_redactable(rel):
        outcome = redact_text(content, ctx.config)
        if outcome is None:
            # Refuse rather than leak an unparseable-but-possibly-valid secret store's bytes.
            return ToolResult(
                text=(
                    f"[error: file '{path}' could not be parsed as JSON; "
                    "refusing to return it without redacting (fail-closed). "
                    "Fix the file's JSON or add it to secret_policy.redact_paths explicitly.]"
                )
            )
        content, redacted_paths = outcome

    all_lines = content.splitlines()
    total = len(all_lines)
    partial = start_line is not None or end_line is not None
    base_data: dict = _redaction_envelope(
        {
            "path": path,
            "size": len(content.encode("utf-8")),
            "lines": total,
        },
        redacted_paths,
    )

    widget = None
    if not partial and total <= MAX_READ_LINES:
        if any(path.lower().endswith(ext) for ext in (".md", ".markdown")):
            widget = WidgetRequest(widget_type="markdown_document", data={"content": content}, target="inline")
        else:
            widget = WidgetRequest(widget_type="code_block", data={"code": content, "filename": path}, target="inline")

    if not partial and total > MAX_READ_LINES:
        end = MAX_READ_LINES
        selected = all_lines[:end]
        width = len(str(end))
        numbered = [f"{str(i + 1).rjust(width)}| {line}" for i, line in enumerate(selected)]
        header = (
            f"File has {total} lines, showing first {MAX_READ_LINES}. "
            f"Use start_line/end_line to read specific sections.\n"
        )
        return ToolResult(
            text=header + "\n".join(numbered),
            data={**base_data, "range": [1, end], "truncated": True},
        )

    start = max(1, start_line or 1)
    end = min(total, end_line or total)
    selected = all_lines[start - 1 : end]
    width = len(str(end))
    numbered = [f"{str(start + i).rjust(width)}| {line}" for i, line in enumerate(selected)]
    if partial:
        header = f"Lines {start}-{end} of {total}:\n"
        return ToolResult(
            text=header + "\n".join(numbered),
            data={**base_data, "range": [start, end], "truncated": False},
        )
    return ToolResult(
        text="\n".join(numbered),
        data={**base_data, "range": [1, total], "truncated": False},
        widget=widget,
    )


def tool_admin_list(ctx: "Context", path: str = ".") -> str | ToolResult:
    """List files and directories in the agent admin directory (config.agent_path)."""
    log.info(f"[tool:admin_list] {path}")
    resolved, err = _resolve_admin_path(ctx.config, path, allow_root=True)
    if err:
        return ToolResult(text=err)
    assert resolved is not None

    # Listing into a protected secret directory is refused. The *file name* of a
    # refused file may still appear when listing its parent (a name is not its
    # contents), per the issue; only descending *into* the secret store is blocked.
    refusal = _refuse_if_secret(resolved, ctx.config, path)
    if refusal is not None:
        return refusal

    if not resolved.exists():
        return ToolResult(text=f"[error: path not found: {path}]")
    if not resolved.is_dir():
        return ToolResult(text=f"[error: '{path}' is not a directory]")

    try:
        entries = sorted(resolved.iterdir())
        lines = []
        data_entries: list[dict] = []
        for entry in entries:
            rel = entry.relative_to(resolved)
            is_dir = entry.is_dir()
            suffix = "/" if is_dir else ""
            size_bytes = entry.stat().st_size if entry.is_file() else None
            size = f" ({size_bytes}B)" if size_bytes is not None else ""
            lines.append(f"{rel}{suffix}{size}")
            data_entries.append(
                {
                    "name": str(rel),
                    "is_dir": is_dir,
                    "size": size_bytes,
                }
            )
        text = "\n".join(lines) if lines else "(empty directory)"
        widget = None
        if data_entries:
            count_str = f"{len(data_entries)} item" if len(data_entries) == 1 else f"{len(data_entries)} items"
            widget = WidgetRequest(
                widget_type="data_table",
                data={
                    "caption": f"admin_list: {path} ({count_str})",
                    "columns": [
                        {"key": "name", "label": "Name"},
                        {"key": "type", "label": "Type"},
                        {"key": "size", "label": "Size (bytes)", "type": "bytes"},
                    ],
                    "rows": data_entries,
                },
                target="inline",
            )
        return ToolResult(
            text=text,
            data={"path": path, "entries": data_entries},
            widget=widget,
        )
    except PermissionError as e:
        return _file_error(e, path)


async def tool_admin_write(ctx: "Context", path: str, content: str) -> str | ToolResult:
    """Create or overwrite a file in the agent admin directory."""
    log.info(f"[tool:admin_write] {path}")
    resolved, err = _resolve_admin_path(ctx.config, path)
    if err:
        return ToolResult(text=err)
    assert resolved is not None

    refusal = _refuse_if_secret(resolved, ctx.config, path)
    if refusal is not None:
        return refusal
    # Marker guard: refuse to write the redaction placeholder — it would clobber
    # a real secret with the fixed string if the agent round-trips a redacted
    # read back through a mutation.
    if marker_in(content):
        return ToolResult(text=marker_message(path))

    if resolved.is_dir():
        return ToolResult(text=f"[error: '{path}' is a directory, not a file]")

    snapshot, snap_err = _capture_snapshot(resolved)
    if snap_err:
        return snap_err
    assert snapshot is not None

    if snapshot.exists:
        existing = snapshot.content or ""
        diff = unified_diff(existing, content, path)
        preview = diff if diff else "(no changes)"
    else:
        diff = unified_diff("", content, path)
        preview = f"(new file, {len(content)} characters)\n\n" + (diff if diff else content)

    async def apply(re_resolved: Path) -> str | ToolResult:
        return await _apply_write(re_resolved, path, content, snapshot)

    return await _run_admin_mutation(
        ctx,
        "admin_write",
        path,
        preview,
        payload={"content": content},
        snapshot=snapshot,
        apply=apply,
    )


async def tool_admin_append(ctx: "Context", path: str, content: str) -> str | ToolResult:
    """Append text to a file in the agent admin directory."""
    log.info(f"[tool:admin_append] {path}")
    resolved, err = _resolve_admin_path(ctx.config, path)
    if err:
        return ToolResult(text=err)
    assert resolved is not None

    refusal = _refuse_if_secret(resolved, ctx.config, path)
    if refusal is not None:
        return refusal
    if marker_in(content):
        return ToolResult(text=marker_message(path))

    if resolved.is_dir():
        return ToolResult(text=f"[error: '{path}' is a directory, not a file]")

    snapshot, snap_err = _capture_snapshot(resolved)
    if snap_err:
        return snap_err
    assert snapshot is not None

    existing = snapshot.content or ""
    separator = "\n" if existing and not existing.endswith("\n") else ""
    new_content = existing + separator + content
    diff = unified_diff(existing, new_content, path)
    if snapshot.exists:
        preview = diff if diff else "(no changes)"
    else:
        preview = f"(new file, {len(content)} characters)\n\n" + (diff if diff else content)

    async def apply(re_resolved: Path) -> str | ToolResult:
        return await _apply_append(re_resolved, path, content, new_content, snapshot)

    return await _run_admin_mutation(
        ctx,
        "admin_append",
        path,
        preview,
        payload={"content": content, "new_content": new_content},
        snapshot=snapshot,
        apply=apply,
    )


async def tool_admin_replace_lines(
    ctx: "Context", path: str, start_line: int, end_line: int, content: str = ""
) -> str | ToolResult:
    """Replace a range of lines in an admin file. Pass empty content to delete lines."""
    log.info(f"[tool:admin_replace_lines] {path} lines {start_line}-{end_line}")
    resolved, err = _resolve_admin_path(ctx.config, path)
    if err:
        return ToolResult(text=err)
    assert resolved is not None

    refusal = _refuse_if_secret(resolved, ctx.config, path)
    if refusal is not None:
        return refusal
    if marker_in(content):
        return ToolResult(text=marker_message(path))

    if not resolved.exists():
        return ToolResult(text=f"[error: file not found: {path}]")
    if resolved.is_dir():
        return ToolResult(text=f"[error: '{path}' is a directory, not a file]")

    snapshot, snap_err = _capture_snapshot(resolved)
    if snap_err:
        return snap_err
    assert snapshot is not None
    existing = snapshot.content or ""

    try:
        new_content, diff = patch_line_range(existing, start_line, end_line, content)
    except InvalidLineRange as exc:
        return ToolResult(text=f"[error: {exc}]")

    replacement_count = 0
    if content:
        replacement_text = content if content.endswith("\n") else content + "\n"
        replacement_count = len(split_physical_lines(replacement_text, keepends=True))

    payload = {
        "new_content": new_content,
        "start_line": start_line,
        "end_line": end_line,
        "replacement_count": replacement_count,
    }

    async def apply(re_resolved: Path) -> str | ToolResult:
        return await _apply_replace_lines(
            re_resolved, path, new_content, start_line, end_line, replacement_count, snapshot
        )

    return await _run_admin_mutation(
        ctx,
        "admin_replace_lines",
        path,
        diff or "(no changes)",
        payload=payload,
        snapshot=snapshot,
        apply=apply,
    )


async def tool_admin_edit(
    ctx: "Context", path: str, old_text: str, new_text: str, replace_all: bool = False
) -> str | ToolResult:
    """Edit an admin file by replacing exact text matches."""
    log.info(f"[tool:admin_edit] {path}")
    resolved, err = _resolve_admin_path(ctx.config, path)
    if err:
        return ToolResult(text=err)
    assert resolved is not None

    refusal = _refuse_if_secret(resolved, ctx.config, path)
    if refusal is not None:
        return refusal
    # Guard on new_text (what actually gets written). old_text may legitimately
    # contain the marker as the anchor for a restore — refusing on *that* would
    # prevent an admin from ever replacing a placeholder their tool round-tripped.
    if marker_in(new_text):
        return ToolResult(text=marker_message(path))

    if not resolved.exists():
        return ToolResult(text=f"[error: file not found: {path}]")
    if resolved.is_dir():
        return ToolResult(text=f"[error: '{path}' is a directory, not a file]")

    snapshot, snap_err = _capture_snapshot(resolved)
    if snap_err:
        return snap_err
    assert snapshot is not None
    content = snapshot.content or ""

    try:
        new_content, diff = patch_exact_match(content, old_text, new_text, replace_all)
    except TextNotFound:
        return ToolResult(
            text=f"[error: text not found in {path}. "
            "Make sure old_text matches exactly, including whitespace and indentation.]"
        )
    except AmbiguousMatch as exc:
        return ToolResult(
            text=f"[error: found {exc.count} matches in {path}. "
            "Use replace_all=true for bulk replacement, "
            "or provide more surrounding context to make old_text unique.]"
        )
    except PatchError as exc:
        return ToolResult(text=f"[error: {exc} in {path}]")

    count = content.replace("\r\n", "\n").count(old_text.replace("\r\n", "\n"))

    payload = {
        "new_content": new_content,
        "count": count,
    }

    async def apply(re_resolved: Path) -> str | ToolResult:
        return await _apply_edit(re_resolved, path, new_content, count, snapshot)

    return await _run_admin_mutation(
        ctx,
        "admin_edit",
        path,
        diff or "(no changes)",
        payload=payload,
        snapshot=snapshot,
        apply=apply,
    )


async def tool_admin_delete(ctx: "Context", path: str, recursive: bool = False) -> str | ToolResult:
    """Delete a file or directory in the agent admin directory."""
    log.info(f"[tool:admin_delete] {path} recursive={recursive}")
    resolved, err = _resolve_admin_path(ctx.config, path)
    if err:
        return ToolResult(text=err)
    assert resolved is not None

    refusal = _refuse_if_secret(resolved, ctx.config, path)
    if refusal is not None:
        return refusal

    if not resolved.exists():
        return ToolResult(text=f"[error: file not found: {path}]")

    snapshot, snap_err = _capture_snapshot(resolved)
    if snap_err:
        return snap_err
    assert snapshot is not None

    if snapshot.is_dir:
        is_empty = not any(resolved.iterdir())
        if not is_empty and not recursive:
            return ToolResult(
                text=f"[error: '{path}' is a directory. Set recursive=true to delete non-empty directories.]"
            )
        preview = f"Delete directory: {path} (recursive={recursive})"
    else:
        preview = f"Delete file: {path} ({snapshot.size} bytes)"

    payload = {
        "recursive": recursive,
    }

    async def apply(re_resolved: Path) -> str | ToolResult:
        return await _apply_delete(re_resolved, path, recursive)

    return await _run_admin_mutation(
        ctx,
        "admin_delete",
        path,
        preview,
        payload=payload,
        snapshot=snapshot,
        apply=apply,
    )


def _restart_wake_for_ctx(ctx: "Context", reason: str):
    """Build a post-restart wake record for the calling conversation (#1554)."""
    conv_id = getattr(ctx, "conv_id", "") or ""
    if not conv_id:
        log.warning("[tool:admin_restart] no conversation id; post-restart wake skipped")
        return None
    return new_restart_wake(
        conv_id=conv_id,
        reason=reason,
        user_id=getattr(ctx, "user_id", "") or "",
        channel_id=getattr(ctx, "channel_id", "") or "",
        thread_id=getattr(ctx, "thread_id", "") or "",
        transport=getattr(ctx, "transport", "") or "",
    )


async def tool_admin_restart(
    ctx: "Context",
    reason: str = "Admin requested restart",
    on_idle: bool = True,
    wake_on_restart: bool = True,
) -> str | ToolResult:
    """Request a restart of the DecafClaw service, optionally waiting for active turns to finish.

    When ``wake_on_restart`` is true, the calling conversation is woken after
    the daemon comes back so the agent can verify the restart and report back.

    REQUIRES USER CONFIRMATION before execution.
    """
    log.info(f"[tool:admin_restart] reason={reason!r} on_idle={on_idle} wake_on_restart={wake_on_restart}")
    restart_coord = getattr(ctx, "restart_coordinator", None)
    if not restart_coord and ctx.manager:
        restart_coord = getattr(ctx.manager, "restart_coordinator", None)
    if not restart_coord:
        return ToolResult(text="[error: restart coordinator is not available]")

    preview = f"Restart DecafClaw service (reason: {reason!r}, on_idle={on_idle}, wake_on_restart={wake_on_restart})"
    payload = {"reason": reason, "on_idle": on_idle, "wake_on_restart": wake_on_restart}

    gate = await _confirm_admin_mutation(
        ctx,
        "admin_restart",
        "system",
        preview,
        payload=payload,
    )
    if gate is not None:
        return gate

    if _is_cancelled(ctx):
        return ToolResult(text="[tool interrupted: agent turn cancelled]")

    wake = _restart_wake_for_ctx(ctx, reason) if wake_on_restart else None
    try:
        await restart_coord.request_restart(reason=reason, on_idle=on_idle, wake=wake)
    except OSError as exc:
        return ToolResult(text=f"[error: could not record post-restart wake; restart not requested: {exc}]")
    if on_idle:
        busy = restart_coord.get_busy_conversations()
        if busy:
            return f"Restart scheduled on idle. Waiting for {len(busy)} active conversation(s) to finish ({', '.join(busy)})..."
    return "Restarting DecafClaw service..."


class AdminMutationHandler:
    """Confirmation handler for ``ADMIN_MUTATION`` actions.

    Invoked only by the recovery path (when a pending confirmation is resolved
    after server restart or when no agent loop is running).
    """

    async def on_approve(self, ctx: Any, request: "ConfirmationRequest", response: "ConfirmationResponse") -> dict:
        action_data = request.action_data or {}
        tool_name = action_data.get("tool_name")
        path = action_data.get("path")
        payload = action_data.get("payload") or {}
        snapshot_data = action_data.get("snapshot") or {}

        if not tool_name or not path:
            return await self._cancel(ctx, path or "unknown", "missing mutation payload")

        # Attempt to apply the mutation safely with snapshot revalidation
        try:
            result = await self._apply_mutation(ctx, tool_name, path, payload, snapshot_data)
        except Exception as exc:
            log.exception("Error executing recovered admin mutation for %s: %s", path, exc)
            return await self._cancel(ctx, path, str(exc))

        text = result.text if isinstance(result, ToolResult) else str(result)

        if isinstance(result, ToolResult) and result.status is not ToolStatus.SUCCESS:
            # Revalidation failed, a guard refused the mutation, or the turn was cancelled.
            return await self._cancel(ctx, path, text)

        # Success: write synthetic assistant message documenting the recovery mutation
        if ctx is not None and getattr(ctx, "conv_id", None):
            from ..archive import append_message

            append_message(
                ctx.config,
                ctx.conv_id,
                {
                    "role": "assistant",
                    "content": f"[Admin operation completed on recovery: {text}]",
                },
            )
        return {"inject_message": text, "continue_loop": False}

    async def on_deny(self, ctx: Any, request: "ConfirmationRequest", response: "ConfirmationResponse") -> dict:
        action_data = request.action_data or {}
        path = action_data.get("path", "file")
        tool_name = action_data.get("tool_name", "admin mutation")
        msg = f"[{tool_name} for '{path}' was denied by user]"
        if ctx is not None and getattr(ctx, "conv_id", None):
            from ..archive import append_message

            append_message(
                ctx.config,
                ctx.conv_id,
                {
                    "role": "assistant",
                    "content": msg,
                },
            )
        return {"inject_message": msg, "continue_loop": False}

    async def _cancel(self, ctx: Any, path: str, reason: str) -> dict:
        msg = f"[Admin operation cancelled: {reason}. The requested mutation was not applied. Please retry.]"
        if ctx is not None and getattr(ctx, "conv_id", None):
            from ..archive import append_message

            append_message(
                ctx.config,
                ctx.conv_id,
                {
                    "role": "assistant",
                    "content": msg,
                },
            )
        return {"error": reason, "continue_loop": False}

    async def _apply_mutation(
        self, ctx: Any, tool_name: str, path: str, payload: dict, snapshot_data: dict
    ) -> str | ToolResult:
        """Apply a previously-confirmed admin mutation after a server restart.

        MUST inherit every guard the interactive tools have (secret-path refusal +
        marker guard), not just the interactive-path check — a pending confirmation
        is re-applied here after a restart, and without these guards this path is
        a direct bypass of the interactive refusal (see issue #1013; the guard
        was specifically designed to be inherited here).

        After those pre-confirmation guards, the mutation routes through the same
        shared executor as the interactive path (issue #1343): the post-confirmation
        ritual (lock, cancellation check, snapshot revalidation) and the tool's
        mutation body run through :func:`_apply_confirmed_mutation` with the same
        ``_apply_*`` bodies, so a guard added to either path is inherited by both.
        """
        resolved, err = _resolve_admin_path(ctx.config, path, allow_root=False)
        if err:
            return ToolResult(text=err)
        assert resolved is not None

        # Secret-path refusal: the same rule every other tool consults.
        refusal = _refuse_if_secret(resolved, ctx.config, path)
        if refusal is not None:
            return refusal

        # Marker guard (per tool): content/new_content are the write payloads;
        # admin_delete and admin_restart have no content to guard.
        if tool_name == "admin_write" and marker_in(payload.get("content", "")):
            return ToolResult(text=marker_message(path))
        if tool_name == "admin_replace_lines" and marker_in(payload.get("new_content", "")):
            return ToolResult(text=marker_message(path))
        if tool_name == "admin_edit" and marker_in(payload.get("new_content", "")):
            return ToolResult(text=marker_message(path))
        if tool_name == "admin_append" and marker_in(payload.get("content", "")):
            return ToolResult(text=marker_message(path))

        snapshot = _AdminFileSnapshot.from_dict(snapshot_data, default_path=resolved)

        async def apply(re_resolved: Path) -> str | ToolResult:
            return await _apply_tool_mutation(ctx, tool_name, re_resolved, path, payload, snapshot)

        return await _apply_confirmed_mutation(ctx, tool_name, path, snapshot=snapshot, apply=apply)


ADMIN_TOOLS = {
    "admin_read": tool_admin_read,
    "admin_list": tool_admin_list,
    "admin_write": tool_admin_write,
    "admin_append": tool_admin_append,
    "admin_replace_lines": tool_admin_replace_lines,
    "admin_edit": tool_admin_edit,
    "admin_delete": tool_admin_delete,
    "admin_restart": tool_admin_restart,
}

ADMIN_TOOL_DEFINITIONS = [
    {
        "type": "function",
        "priority": "low",
        "writes": False,
        "summary": "Read an agent admin file such as a skill, prompt, or config.",
        "function": {
            "name": "admin_read",
            "description": (
                "Read a file from the agent's administrative directory (config.agent_path) — "
                "e.g. admin skills, prompts, configuration, or admin schedules. "
                "NOT for workspace files (use workspace_read for those) or vault pages (use vault_read). "
                "Returns content with line numbers. Optionally read a specific line range with start_line/end_line (1-based, inclusive)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path within the agent admin directory (e.g. 'skills/my-skill/SKILL.md', 'config.json')",
                    },
                    "start_line": {
                        "type": "integer",
                        "description": "First line to read (1-based, inclusive). Omit to start from beginning.",
                    },
                    "end_line": {
                        "type": "integer",
                        "description": "Last line to read (1-based, inclusive). Omit to read to end of file.",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "priority": "low",
        "writes": False,
        "summary": "List files and directories under the agent admin root.",
        "function": {
            "name": "admin_list",
            "description": (
                "List files and directories in the agent's administrative directory (config.agent_path) "
                "or a subfolder (e.g. 'skills', 'prompts', 'schedules'). Paths are relative to the agent admin directory."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative directory path (default: '.' for agent admin root)",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "priority": "low",
        "timeout": None,
        "writes": True,
        "loop_mutates": "local",
        "summary": "Create or overwrite an agent admin file.",
        "function": {
            "name": "admin_write",
            "description": (
                "Create or overwrite a file in the agent's administrative directory (config.agent_path) — "
                "e.g. admin skills ('skills/...'), prompts ('prompts/...'), or configuration ('config.json'). "
                "REQUIRES INTERACTIVE USER CONFIRMATION showing a unified diff preview. "
                "Blocked on unattended turns and child agents. NOT for workspace files (use workspace_write)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path within the agent admin directory (e.g. 'skills/my-skill/SKILL.md')",
                    },
                    "content": {
                        "type": "string",
                        "description": "Full text content to write",
                    },
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "priority": "low",
        "timeout": None,
        "writes": True,
        "summary": "Append text to an agent admin file.",
        "function": {
            "name": "admin_append",
            "description": (
                "Append text to the end of a file in the agent's administrative directory (config.agent_path). "
                "Creates the file (and parent directories) if it doesn't exist, and adds a newline separator "
                "when the file doesn't end with one — so you can add to a file without reading it first. "
                "REQUIRES INTERACTIVE USER CONFIRMATION showing a unified diff preview. "
                "Blocked on unattended turns and child agents. NOT for workspace files (use workspace_append)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path within the agent admin directory (e.g. 'skills/my-skill/SKILL.md')",
                    },
                    "content": {
                        "type": "string",
                        "description": "Text to append to the file",
                    },
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "priority": "low",
        "timeout": None,
        "writes": True,
        "summary": "Replace a line range in an agent admin file.",
        "function": {
            "name": "admin_replace_lines",
            "description": (
                "Replace a range of lines (1-based, inclusive) in an admin file under config.agent_path with new content. "
                "Pass empty content to delete lines. Use admin_read first to inspect line numbers. "
                "REQUIRES INTERACTIVE USER CONFIRMATION showing a unified diff preview. "
                "Blocked on unattended turns and child agents."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path within the agent admin directory",
                    },
                    "start_line": {
                        "type": "integer",
                        "description": "First line to replace (1-based, inclusive)",
                    },
                    "end_line": {
                        "type": "integer",
                        "description": "Last line to replace (1-based, inclusive)",
                    },
                    "content": {
                        "type": "string",
                        "description": "New content to replace the lines with (pass empty string to delete)",
                    },
                },
                "required": ["path", "start_line", "end_line"],
            },
        },
    },
    {
        "type": "function",
        "priority": "low",
        "timeout": None,
        "writes": True,
        "loop_mutates": "local",
        "summary": "Replace exact text matches in an agent admin file.",
        "function": {
            "name": "admin_edit",
            "description": (
                "Edit a file in the agent admin directory (config.agent_path) by replacing exact text matches. "
                "Use admin_read first fresh from disk. "
                "REQUIRES INTERACTIVE USER CONFIRMATION showing a unified diff preview. "
                "Blocked on unattended turns and child agents."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path within the agent admin directory",
                    },
                    "old_text": {
                        "type": "string",
                        "description": "Exact text currently in the file",
                    },
                    "new_text": {
                        "type": "string",
                        "description": "Text to replace old_text with",
                    },
                    "replace_all": {
                        "type": "boolean",
                        "description": "Replace all occurrences instead of requiring a unique match (default: false)",
                    },
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
    },
    {
        "type": "function",
        "priority": "low",
        "timeout": None,
        "writes": True,
        "summary": "Delete a file or directory under the agent admin root.",
        "function": {
            "name": "admin_delete",
            "description": (
                "Delete a file or directory in the agent's administrative directory (config.agent_path). "
                "REQUIRES INTERACTIVE USER CONFIRMATION. Blocked on unattended turns and child agents."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path of file or directory within the agent admin directory to delete",
                    },
                    "recursive": {
                        "type": "boolean",
                        "description": "If true, delete directory and all its contents recursively (default: false)",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "priority": "low",
        "writes": True,
        "summary": "Request a restart of the DecafClaw service.",
        "function": {
            "name": "admin_restart",
            "description": (
                "Request a restart of the DecafClaw daemon/service. "
                "REQUIRES USER CONFIRMATION before execution. "
                "By default (on_idle=true), waits for active conversation turns to finish "
                "before triggering the restart so running work is not interrupted. "
                "By default (wake_on_restart=true), wakes this conversation after the "
                "daemon comes back so you can verify the restart and report the result."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {
                        "type": "string",
                        "description": "Brief explanation for why the restart is requested (e.g. 'Reload MCP servers', 'Apply config changes')",
                    },
                    "on_idle": {
                        "type": "boolean",
                        "description": "Wait for active conversation turns to finish before restarting (default: true). Set false for immediate restart.",
                    },
                    "wake_on_restart": {
                        "type": "boolean",
                        "description": "Wake this conversation with a follow-up turn once the daemon is back (default: true). Set false when no post-restart verification is needed.",
                    },
                },
            },
        },
    },
]
