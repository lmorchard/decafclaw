"""Workspace file tools — sandboxed to the agent's workspace directory.

Concurrency boundary: mutations are serialized by per-file locks within this
process. These guards coordinate participating tools, not arbitrary shell
commands, external editors, or other processes.
"""

from __future__ import annotations

import difflib
import fnmatch
import logging
import os
import re
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from ..media import ToolResult, WidgetRequest, media_render_kind, media_uploads_to_platform
from ..output_truncation import format_size
from ..text_patching import (
    AmbiguousMatch,
    InvalidLineRange,
    PatchError,
    TextNotFound,
    content_version,
    edit_not_found_hint,
    patch_exact_match,
    patch_line_range,
    split_physical_lines,
    unified_diff,
)
from ..util import find_fuzzy_matches
from ..web.workspace_paths import PathContainmentError, resolve_contained, workspace_allowed_roots
from ..workspace_index import invalidate_workspace_file_cache
from ._file_common import (
    MAX_DIFF_WIDGET_CHARS,
    MAX_DIFF_WIDGET_LINES,
    MAX_READ_LINES,
    _file_error,
    _is_cancelled,
)
from .file_locks import file_lock
from .workspace_outlines import (
    find_section,
    flatten_items,
    format_outline,
    get_outline,
)

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)


def _resolve_workspace(ctx: "Context", path: str | Path, *, label: str = "the workspace") -> Path:
    """Resolve a workspace path, admitting symlinks into skill roots (#1810)."""
    return resolve_contained(
        ctx.config.workspace_path,
        path,
        label=label,
        allow_roots=workspace_allowed_roots(ctx.config),
    )


# Upper bound on files examined when looking for "Did you mean" suggestions,
# so a typo in a huge workspace stays cheap.
MAX_SUGGESTION_CANDIDATES = 5000
# Top-level directories that hold bookkeeping, not files the agent reads.
# Mirrors the prune list in workspace_index._scan_workspace_files.
_SUGGESTION_PRUNE_ROOT_DIRS = frozenset({"conversations", ".schedule_last_run", ".schedule_silence", "attachments"})

# Tooling caches, VCS metadata, and dependency trees. Search and glob skip
# these so a query at the workspace root does not walk tens of thousands of
# package files. An explicit `path` still targets them.
DEFAULT_IGNORED_DIRS = frozenset(
    {
        ".venv",
        ".git",
        ".worktree",
        ".worktrees",
        ".pytest_cache",
        ".ruff_cache",
        "__pycache__",
        "node_modules",
        ".cache",
        "target",
    }
)

# Runtime conversation archive trees at workspace root (#2425). Pruned only
# when walking from workspace_path itself; an explicit `path="sessions"` still
# searches them, and subproject directories of the same name are untouched.
WORKSPACE_ROOT_IGNORED_DIRS = frozenset({"sessions", "conversations"})

# Skip files above this size in workspace_search. Ingesting multi-megabyte
# logs and database blobs line by line exhausts the turn and the tool timeout.
MAX_SEARCH_FILE_BYTES = 1024 * 1024

# Extensions that are binary even when a peek finds no NUL byte in the head.
_BINARY_EXTENSIONS = frozenset(
    {
        ".bin",
        ".db",
        ".gif",
        ".gz",
        ".ico",
        ".jpeg",
        ".jpg",
        ".mp3",
        ".mp4",
        ".npy",
        ".npz",
        ".onnx",
        ".pdf",
        ".png",
        ".pt",
        ".pyc",
        ".so",
        ".sqlite",
        ".sqlite3",
        ".tar",
        ".webp",
        ".whl",
        ".woff",
        ".woff2",
        ".zip",
    }
)

_BINARY_PEEK_BYTES = 8192


def _walk_workspace(root: Path, *, workspace_root: Path | None = None):
    """Yield paths under ``root``, pruning ignored directories in place."""
    for dirpath, dirnames, filenames in os.walk(root):
        base = Path(dirpath)
        skip = DEFAULT_IGNORED_DIRS
        if workspace_root is not None and base == workspace_root:
            skip = skip | WORKSPACE_ROOT_IGNORED_DIRS
        dirnames[:] = sorted(d for d in dirnames if d not in skip)
        for name in dirnames:
            yield base / name
        for name in sorted(filenames):
            yield base / name


def _is_probably_binary(path: Path) -> bool:
    """Report whether ``path`` looks binary, by extension or a NUL-byte peek."""
    if path.suffix.lower() in _BINARY_EXTENSIONS:
        return True
    try:
        with path.open("rb") as fh:
            return b"\x00" in fh.read(_BINARY_PEEK_BYTES)
    except OSError:
        return True


# Bounded so repeated globs over a long-lived process do not retain every
# path segment tuple they have seen.
@lru_cache(maxsize=4096)
def _glob_parts_match(path_parts: tuple[str, ...], pattern_parts: tuple[str, ...]) -> bool:
    """Match path segments against pattern segments; ``**`` matches zero or more."""
    if not pattern_parts:
        return not path_parts
    head, rest = pattern_parts[0], pattern_parts[1:]
    if head == "**":
        return _glob_parts_match(path_parts, rest) or (
            bool(path_parts) and _glob_parts_match(path_parts[1:], pattern_parts)
        )
    if not path_parts:
        return False
    return fnmatch.fnmatchcase(path_parts[0], head) and _glob_parts_match(path_parts[1:], rest)


def _rglob_pattern_parts(pattern: str) -> tuple[str, ...]:
    """Split a glob for ``rglob`` semantics: patterns match at any depth."""
    parts = tuple(p for p in pattern.split("/") if p and p != ".")
    if not parts or parts[0] != "**":
        return ("**", *parts)
    return parts


def _glob_matches_relative(rel_path: str, pattern_parts: tuple[str, ...]) -> bool:
    parts = tuple(p for p in rel_path.split("/") if p and p != ".")
    return _glob_parts_match(parts, pattern_parts)


def _workspace_file_candidates(workspace: Path) -> list[str]:
    """List workspace-relative file paths to compare against a missing path.

    Skips hidden entries and node_modules, and stops after
    MAX_SUGGESTION_CANDIDATES files.
    """
    candidates: list[str] = []
    for dirpath, dirnames, filenames in os.walk(workspace):
        is_root = Path(dirpath) == workspace
        dirnames[:] = sorted(
            d
            for d in dirnames
            if not d.startswith(".") and d != "node_modules" and not (is_root and d in _SUGGESTION_PRUNE_ROOT_DIRS)
        )
        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            candidates.append((Path(dirpath) / fname).relative_to(workspace).as_posix())
            if len(candidates) >= MAX_SUGGESTION_CANDIDATES:
                return candidates
    return candidates


def _file_not_found_with_suggestions(config, path: str) -> ToolResult:
    """File-not-found error that lists up to three close workspace paths.

    Suggestions only. The caller never reads or writes a suggested path.
    """
    workspace = config.workspace_path.resolve()
    target = PurePosixPath(path).as_posix()
    matches = find_fuzzy_matches(target, _workspace_file_candidates(workspace))
    hint = _misplaced_workspace_prefix_hint(config, path)
    if not matches:
        return ToolResult(text=f"[error: file not found: {path}{hint}]")
    return ToolResult(text=f"[error: file not found: {path}. Did you mean: {', '.join(matches)}?{hint}]")


# Code-block language by file extension (workspace_read code_block widget, #1172)
_CODE_EXT_LANGUAGES = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".json": "json",
    ".css": "css",
    ".html": "html",
    ".sh": "bash",
    ".bash": "bash",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".md": "markdown",
    ".sql": "sql",
}


def _redundant_prefix_note(path: str) -> str:
    """Flag a leading 'workspace/' on an already-workspace-relative path.

    Writing to 'workspace/skills/x/SKILL.md' silently lands at
    <workspace>/workspace/skills/x/SKILL.md — one level too deep, and for a
    skill that means somewhere discovery never looks. The write still goes
    where it was asked: 'workspace' is a legal directory name inside a
    workspace, so silently stripping the prefix would make a legitimate path
    unreachable and hide the mistake. A note is the honest middle ground, and
    the write result is the earliest place the author can notice.

    Only a *leading* segment counts — 'notes/workspace/plan.md' is ordinary.
    """
    parts = PurePosixPath(path).parts
    if len(parts) < 2 or parts[0] != "workspace":
        return ""
    suggested = "/".join(parts[1:])
    return (
        f"\n\nNote: this path starts with 'workspace/', but paths are already "
        f"relative to the workspace root, so it was written one level deeper "
        f"than you may have intended. Did you mean '{suggested}'?"
    )


def _misplaced_workspace_prefix_hint(config, path: str) -> str:
    """Explain a leading 'workspace/' segment when the path is not found.

    Workspace tools take paths relative to the workspace root, so
    ``workspace/notes.md`` resolves to ``<root>/workspace/notes.md``. The
    doubled segment is easy to miss when the error repeats only the path the
    caller supplied, so name the resolved location. When the unprefixed path
    exists, say so. Mirrors `_redundant_prefix_note` for writes without
    redirecting the call: 'workspace' is a legal directory name inside a
    workspace, so a silent rewrite could serve a different file.

    Returns ``""`` for paths without a leading 'workspace/' segment.
    """
    parts = PurePosixPath(path).parts
    if len(parts) < 2 or parts[0] != "workspace":
        return ""
    root = Path(config.workspace_path)
    suggested = "/".join(parts[1:])
    resolved = (root / path).resolve()
    hint = f" Paths are relative to the workspace root; '{path}' resolved to {resolved}."
    if (root / suggested).exists():
        hint += f" Did you mean '{suggested}'?"
    return hint


def tool_workspace_read(
    ctx: "Context",
    path: str,
    start_line: int | None = None,
    end_line: int | None = None,
    section: str | None = None,
) -> str | ToolResult:
    """Read a file from the agent's workspace, optionally a line range or section."""
    log.info(f"[tool:workspace_read] {path}")
    try:
        resolved = _resolve_workspace(ctx, path, label="the workspace")
    except PathContainmentError as exc:
        return ToolResult(text=f"[error: {exc}]")
    try:
        content = resolved.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _file_not_found_with_suggestions(ctx.config, path)
    except (IsADirectoryError, PermissionError, UnicodeDecodeError) as e:
        return _file_error(e, path)

    all_lines = split_physical_lines(content)
    total = len(all_lines)
    base_data: dict = {
        "path": path,
        "size": len(content.encode("utf-8")),
        "lines": total,
        "version": content_version(content),
    }

    if section is not None:
        if start_line is not None or end_line is not None:
            return ToolResult(text="[error: cannot specify both 'section' and 'start_line'/'end_line']")
        outline_res = get_outline(resolved, content)
        if not outline_res.is_supported:
            ext = resolved.suffix.lower()
            return ToolResult(
                text=f"[error: cannot retrieve section '{section}': file does not have a structural outline (unsupported type '{ext}')]"
            )
        if outline_res.error:
            return ToolResult(
                text=f"[error: cannot retrieve section '{section}': file contains syntax error ({outline_res.error})]"
            )
        if not outline_res.items:
            return ToolResult(
                text=f"[error: cannot retrieve section '{section}': no classes, functions, or headings found in '{path}']"
            )

        match_item, ambig_matches, known_sections = find_section(outline_res.items, section)
        if match_item is None:
            if ambig_matches:
                return ToolResult(
                    text=f"[error: section '{section}' is ambiguous in '{path}'. Matching candidates:\n  "
                    + "\n  ".join(ambig_matches)
                    + "]"
                )
            if known_sections:
                return ToolResult(
                    text=f"[error: section '{section}' not found in '{path}'. Known sections:\n  "
                    + "\n  ".join(known_sections)
                    + "]"
                )
            return ToolResult(text=f"[error: section '{section}' not found in '{path}']")

        start = match_item.start_line
        end = match_item.end_line
        selected = all_lines[start - 1 : end]
        section_count = len(selected)
        width = len(str(end))

        if section_count > MAX_READ_LINES:
            showing_end = start + MAX_READ_LINES - 1
            selected = all_lines[start - 1 : showing_end]
            numbered = [f"{str(start + i).rjust(width)}| {line}" for i, line in enumerate(selected)]
            header = (
                f"Section '{match_item.name}' has {section_count} lines (lines {start}-{end} of {total}), "
                f"showing first {MAX_READ_LINES}. Use start_line/end_line to read specific ranges.\n"
            )
            return ToolResult(
                text=header + "\n".join(numbered),
                data={**base_data, "range": [start, showing_end], "section": match_item.name, "truncated": True},
            )

        numbered = [f"{str(start + i).rjust(width)}| {line}" for i, line in enumerate(selected)]
        header = f"Lines {start}-{end} of {total} (section '{match_item.name}'):\n"
        return ToolResult(
            text=header + "\n".join(numbered),
            data={**base_data, "range": [start, end], "section": match_item.name, "truncated": False},
        )

    partial = start_line is not None or end_line is not None

    # Large file guard: cap full reads at MAX_READ_LINES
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

    # Determine range (1-based, inclusive)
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
    widget = None
    if not partial and total <= MAX_READ_LINES:
        if resolved.suffix.lower() in (".md", ".markdown"):
            widget = WidgetRequest(
                widget_type="markdown_document",
                data={"content": content},
                target="inline",
            )
        else:
            widget = WidgetRequest(
                widget_type="code_block",
                data={
                    "code": content,
                    "language": _CODE_EXT_LANGUAGES.get(resolved.suffix.lower(), "text"),
                    "filename": path,
                },
                target="inline",
            )
    return ToolResult(
        text="\n".join(numbered),
        data={**base_data, "range": [1, total], "truncated": False},
        widget=widget,
    )


def tool_workspace_outline(ctx: "Context", path: str, section: str | None = None) -> ToolResult:
    """Show a structural outline of a workspace file or retrieve a specific section."""
    log.info(f"[tool:workspace_outline] {path} section={section!r}")
    try:
        resolved = _resolve_workspace(ctx, path, label="the workspace")
    except PathContainmentError as exc:
        return ToolResult(text=f"[error: {exc}]")
    try:
        content = resolved.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _file_not_found_with_suggestions(ctx.config, path)
    except IsADirectoryError:
        return ToolResult(text=f"[error: '{path}' is a directory, not a file]")
    except (PermissionError, UnicodeDecodeError) as e:
        return _file_error(e, path)

    all_lines = split_physical_lines(content)
    total_lines = len(all_lines)
    base_data: dict = {
        "path": path,
        "size": len(content.encode("utf-8")),
        "lines": total_lines,
    }

    if not content.strip():
        return ToolResult(text="(empty file)", data={**base_data, "symbols": 0})

    outline_res = get_outline(resolved, content)

    if section is not None:
        if not outline_res.is_supported:
            ext = resolved.suffix.lower()
            return ToolResult(
                text=f"[error: cannot retrieve section '{section}': file does not have a structural outline (unsupported type '{ext}')]"
            )
        if outline_res.error:
            return ToolResult(
                text=f"[error: cannot retrieve section '{section}': file contains syntax error ({outline_res.error})]"
            )
        if not outline_res.items:
            return ToolResult(
                text=f"[error: cannot retrieve section '{section}': no classes, functions, or headings found in '{path}']"
            )

        match_item, ambig_matches, known_sections = find_section(outline_res.items, section)
        if match_item is None:
            if ambig_matches:
                return ToolResult(
                    text=f"[error: section '{section}' is ambiguous in '{path}'. Matching candidates:\n  "
                    + "\n  ".join(ambig_matches)
                    + "]"
                )
            if known_sections:
                return ToolResult(
                    text=f"[error: section '{section}' not found in '{path}'. Known sections:\n  "
                    + "\n  ".join(known_sections)
                    + "]"
                )
            return ToolResult(text=f"[error: section '{section}' not found in '{path}']")

        start = match_item.start_line
        end = match_item.end_line
        selected = all_lines[start - 1 : end]
        section_count = len(selected)
        width = len(str(end))

        if section_count > MAX_READ_LINES:
            showing_end = start + MAX_READ_LINES - 1
            selected = all_lines[start - 1 : showing_end]
            numbered = [f"{str(start + i).rjust(width)}| {line}" for i, line in enumerate(selected)]
            header = (
                f"Section '{match_item.name}' has {section_count} lines (lines {start}-{end} of {total_lines}), "
                f"showing first {MAX_READ_LINES}. Use workspace_read with start_line/end_line to read specific ranges.\n"
            )
            return ToolResult(
                text=header + "\n".join(numbered),
                data={**base_data, "range": [start, showing_end], "section": match_item.name, "truncated": True},
            )

        numbered = [f"{str(start + i).rjust(width)}| {line}" for i, line in enumerate(selected)]
        header = f"Lines {start}-{end} of {total_lines} (section '{match_item.name}'):\n"
        return ToolResult(
            text=header + "\n".join(numbered),
            data={**base_data, "range": [start, end], "section": match_item.name, "truncated": False},
        )

    if not outline_res.is_supported:
        ext = resolved.suffix.lower()
        showing = min(total_lines, MAX_READ_LINES)
        width = len(str(showing))
        numbered = [f"{str(i + 1).rjust(width)}| {line}" for i, line in enumerate(all_lines[:showing])]
        text = (
            f"[File type '{ext}' does not have a structural outline parser. "
            f"Showing first {showing} of {total_lines} lines:]\n" + "\n".join(numbered)
        )
        return ToolResult(
            text=text,
            data={**base_data, "supported": False, "symbols": 0, "truncated": total_lines > MAX_READ_LINES},
        )

    if outline_res.error:
        showing = min(total_lines, MAX_READ_LINES)
        width = len(str(showing))
        numbered = [f"{str(i + 1).rjust(width)}| {line}" for i, line in enumerate(all_lines[:showing])]
        text = (
            f"[Could not parse outline: {outline_res.error}. Showing first {showing} of {total_lines} lines:]\n"
            + "\n".join(numbered)
        )
        return ToolResult(
            text=text,
            data={**base_data, "error": outline_res.error, "symbols": 0, "truncated": total_lines > MAX_READ_LINES},
        )

    if not outline_res.items:
        showing = min(total_lines, MAX_READ_LINES)
        width = len(str(showing))
        numbered = [f"{str(i + 1).rjust(width)}| {line}" for i, line in enumerate(all_lines[:showing])]
        trunc_note = (
            f"\n[Showing first {showing} of {total_lines} lines. "
            f"Use workspace_read with start_line/end_line to read specific ranges.]"
            if total_lines > MAX_READ_LINES
            else ""
        )
        text = (
            f"[No classes, functions, or headings found in '{path}'. Showing {showing} of {total_lines} lines:]\n"
            + "\n".join(numbered)
            + trunc_note
        )
        return ToolResult(
            text=text,
            data={**base_data, "symbols": 0, "truncated": total_lines > MAX_READ_LINES},
        )

    flat = flatten_items(outline_res.items)
    text, truncated = format_outline(outline_res.items)
    return ToolResult(
        text=text,
        data={
            **base_data,
            "symbols": len(flat),
            "truncated": truncated,
        },
    )


_MARKDOWN_EXTS = (".md", ".markdown")


def tool_workspace_preview_markdown(ctx: "Context", path: str) -> ToolResult:
    """Read a workspace markdown file and return it as an inline markdown widget.

    The web UI renders the content as rich markdown via the
    ``markdown_document`` widget; non-web channels see the raw markdown
    text. Use this when you want to show the user a formatted preview
    of a markdown file (notes, docs, drafts) rather than dump raw
    markdown into chat.

    Capped at ``MAX_READ_LINES`` lines (same as ``workspace_read``); for
    larger documents the widget shows the first N lines and a notice.
    """
    config = ctx.config
    if not any(path.lower().endswith(ext) for ext in _MARKDOWN_EXTS):
        return ToolResult(text=f"[error: workspace_preview_markdown requires a .md or .markdown file; got '{path}']")
    try:
        safe = resolve_contained(config.workspace_path, path, label="the workspace")
    except PathContainmentError as exc:
        return ToolResult(text=f"[error: {exc}]")
    if not safe.exists() or not safe.is_file():
        return ToolResult(text=f"[error: file not found: '{path}'{_misplaced_workspace_prefix_hint(ctx.config, path)}]")
    # Read line-by-line up to MAX_READ_LINES + 1 so memory/time scale with
    # the cap rather than file size. The +1 lets us detect overflow without
    # measuring the whole file.
    try:
        kept: list[str] = []
        truncated = False
        with safe.open("r", encoding="utf-8") as fh:
            for i, line in enumerate(fh):
                if i >= MAX_READ_LINES:
                    truncated = True
                    break
                kept.append(line.rstrip("\n"))
    except (OSError, UnicodeDecodeError) as e:
        return _file_error(e, path)
    body = "\n".join(kept)
    if truncated:
        notice = (
            f"\n\n_(file has more than {MAX_READ_LINES} lines; showing first "
            f"{MAX_READ_LINES}. Use `workspace_read` with `start_line`/"
            f"`end_line` for specific ranges.)_"
        )
        widget_content = body + notice
        text = f"[file truncated: showing first {MAX_READ_LINES} lines]\n" + body
    else:
        widget_content = body
        text = body
    return ToolResult(
        text=text,
        widget=WidgetRequest(
            widget_type="markdown_document",
            data={"content": widget_content},
            target="inline",
        ),
    )


def tool_workspace_write(ctx: "Context", path: str, content: str) -> str | ToolResult:
    """Write content to a file in the agent's workspace."""
    log.info(f"[tool:workspace_write] {path}")
    try:
        resolved = _resolve_workspace(ctx, path, label="the workspace")
    except PathContainmentError as exc:
        return ToolResult(text=f"[error: {exc}]")
    with file_lock(resolved):
        if _is_cancelled(ctx):
            return ToolResult(text="[tool interrupted: agent turn cancelled]")
        try:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            resolved.write_text(content)
            invalidate_workspace_file_cache(ctx.config)
            return f"Wrote {len(content)} characters to {path}{_redundant_prefix_note(path)}"
        except PermissionError as e:
            return _file_error(e, path)


def tool_workspace_list(ctx: "Context", path: str = ".") -> str | ToolResult:
    """List files and directories in the agent's workspace."""
    log.info(f"[tool:workspace_list] {path}")
    try:
        resolved = _resolve_workspace(ctx, path, label="the workspace")
    except PathContainmentError as exc:
        return ToolResult(text=f"[error: {exc}]")
    if not resolved.exists():
        return ToolResult(text=f"[error: path not found: {path}{_misplaced_workspace_prefix_hint(ctx.config, path)}]")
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
            caption = f"workspace_list: {path} ({count_str})"
            table_rows = [
                {
                    "name": f"{e['name']}/" if e["is_dir"] else e["name"],
                    "type": "directory" if e["is_dir"] else "file",
                    "size": e["size"],
                }
                for e in data_entries
            ]
            widget = WidgetRequest(
                widget_type="data_table",
                data={
                    "caption": caption,
                    "columns": [
                        {"key": "name", "label": "Name"},
                        {"key": "type", "label": "Type"},
                        {"key": "size", "label": "Size (bytes)", "type": "bytes"},
                    ],
                    "rows": table_rows,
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


def tool_file_share(ctx: "Context", path: str, message: str = "") -> "ToolResult":
    """Share a file from the workspace as an attachment."""
    import mimetypes

    log.info(f"[tool:file_share] {path}")
    try:
        resolved = _resolve_workspace(ctx, path, label="the workspace")
    except PathContainmentError as exc:
        return ToolResult(text=f"[error: {exc}]")
    if not resolved.exists():
        return ToolResult(text=f"[error: file not found: {path}{_misplaced_workspace_prefix_hint(ctx.config, path)}]")
    if resolved.is_dir():
        return ToolResult(text=f"[error: '{path}' is a directory, not a file]")

    try:
        size = resolved.stat().st_size
    except OSError as e:
        return ToolResult(text=f"[error: cannot read '{path}': {e}]")
    max_bytes = ctx.config.max_file_share_bytes
    if max_bytes is not None and size > max_bytes:
        return ToolResult(
            text=f"[error: '{path}' is {format_size(size)}; the file_share limit is {format_size(max_bytes)}]"
        )

    try:
        data = resolved.read_bytes()
        content_type = mimetypes.guess_type(str(resolved))[0] or "application/octet-stream"
        # The web UI renders descriptors against the workspace's own raw route,
        # so point at the original file rather than copying it into uploads.
        # A resolved path outside the workspace (a permitted skill-root symlink)
        # cannot be served that way; fall back to the saved-copy path.
        try:
            rel_path = resolved.relative_to(ctx.config.workspace_path.resolve()).as_posix()
        except ValueError:
            rel_path = None
        media_items = []
        if rel_path is not None:
            media_items.append(
                {
                    "type": media_render_kind(content_type),
                    "filename": resolved.name,
                    "content_type": content_type,
                    "path": rel_path,
                    "size": size,
                }
            )
        # Upload channels (Mattermost) still need the bytes; in-place channels
        # (web, terminal) render the descriptor without a duplicate copy.
        media = []
        if rel_path is None or media_uploads_to_platform(ctx.media_handler):
            media.append(
                {
                    "type": "file",
                    "filename": resolved.name,
                    "data": data,
                    "content_type": content_type,
                }
            )
        return ToolResult(
            text=message or f"Sharing {path}",
            media=media,
            media_items=media_items,
        )
    except PermissionError as e:
        return _file_error(e, path)
    except OSError as e:
        return ToolResult(text=f"[error: cannot read '{path}': {e}]")


def tool_workspace_move(ctx: "Context", path: str, destination: str) -> str | ToolResult:
    """Move or rename a file within the workspace."""
    log.info(f"[tool:workspace_move] {path} -> {destination}")
    try:
        resolved_src = _resolve_workspace(ctx, path, label="the workspace")
    except PathContainmentError as exc:
        return ToolResult(text=f"[error: {exc}]")
    try:
        resolved_dst = _resolve_workspace(ctx, destination, label="the workspace")
    except PathContainmentError as exc:
        return ToolResult(text=f"[error: {exc}]")
    with file_lock(resolved_src, resolved_dst):
        if _is_cancelled(ctx):
            return ToolResult(text="[tool interrupted: agent turn cancelled]")
        if not resolved_src.exists():
            return ToolResult(
                text=f"[error: file not found: {path}{_misplaced_workspace_prefix_hint(ctx.config, path)}]"
            )
        if resolved_dst.exists():
            return ToolResult(text=f"[error: destination already exists: {destination}]")
        try:
            resolved_dst.parent.mkdir(parents=True, exist_ok=True)
            resolved_src.rename(resolved_dst)
            invalidate_workspace_file_cache(ctx.config)
            return f"Moved {path} -> {destination}"
        except PermissionError as e:
            return _file_error(e, path)


def tool_workspace_mkdir(ctx: "Context", path: str) -> str | ToolResult:
    """Create an empty directory (and parents) in the workspace."""
    log.info(f"[tool:workspace_mkdir] {path}")
    try:
        resolved = _resolve_workspace(ctx, path, label="the workspace")
    except PathContainmentError as exc:
        return ToolResult(text=f"[error: {exc}]")
    try:
        if resolved.exists():
            return f"Directory {path} already exists"
        resolved.mkdir(parents=True, exist_ok=True)
        invalidate_workspace_file_cache(ctx.config)
        return f"Created directory {path}"
    except PermissionError as e:
        return _file_error(e, path)


def tool_workspace_copy(ctx: "Context", source: str, destination: str) -> str | ToolResult:
    """Copy a file within the workspace."""
    import shutil

    log.info(f"[tool:workspace_copy] {source} -> {destination}")
    try:
        resolved_src = _resolve_workspace(ctx, source, label="the workspace")
    except PathContainmentError as exc:
        return ToolResult(text=f"[error: {exc}]")
    try:
        resolved_dst = _resolve_workspace(ctx, destination, label="the workspace")
    except PathContainmentError as exc:
        return ToolResult(text=f"[error: {exc}]")
    with file_lock(resolved_src, resolved_dst):
        if _is_cancelled(ctx):
            return ToolResult(text="[tool interrupted: agent turn cancelled]")
        if not resolved_src.exists():
            return ToolResult(
                text=f"[error: source file not found: {source}{_misplaced_workspace_prefix_hint(ctx.config, source)}]"
            )
        if resolved_src.is_dir():
            return ToolResult(text=f"[error: source '{source}' is a directory, workspace_copy only copies files]")
        if resolved_dst.exists():
            return ToolResult(text=f"[error: destination already exists: {destination}]")
        try:
            resolved_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(resolved_src, resolved_dst)
            invalidate_workspace_file_cache(ctx.config)
            return f"Copied {source} -> {destination}"
        except PermissionError as e:
            return _file_error(e, destination)


def tool_workspace_delete(ctx: "Context", path: str, recursive: bool = False) -> str | ToolResult:
    """Delete a file or directory from the workspace."""
    import shutil

    log.info(f"[tool:workspace_delete] {path} recursive={recursive}")
    try:
        resolved = _resolve_workspace(ctx, path, label="the workspace")
    except PathContainmentError as exc:
        return ToolResult(text=f"[error: {exc}]")
    with file_lock(resolved):
        if _is_cancelled(ctx):
            return ToolResult(text="[tool interrupted: agent turn cancelled]")
        if not resolved.exists():
            return ToolResult(
                text=f"[error: file not found: {path}{_misplaced_workspace_prefix_hint(ctx.config, path)}]"
            )
        try:
            if resolved.is_dir():
                is_empty = not any(resolved.iterdir())
                if not is_empty and not recursive:
                    return ToolResult(
                        text=f"[error: '{path}' is a directory. Use recursive=true to remove non-empty directories, or use shell to remove directories.]"
                    )
                if not is_empty:
                    shutil.rmtree(resolved)
                else:
                    resolved.rmdir()
                invalidate_workspace_file_cache(ctx.config)
                return f"Deleted directory {path}"
            else:
                resolved.unlink()
                invalidate_workspace_file_cache(ctx.config)
                return f"Deleted {path}"
        except PermissionError as e:
            return _file_error(e, path)


def tool_workspace_edit(
    ctx: "Context",
    path: str,
    old_text: str,
    new_text: str,
    replace_all: bool = False,
    expected_version: str | None = None,
) -> str | ToolResult:
    """Edit a file by replacing exact text matches."""
    log.info(f"[tool:workspace_edit] {path}")
    if old_text == new_text:
        return ToolResult(text="[error: old_text and new_text are identical; no changes were made]")
    try:
        resolved = _resolve_workspace(ctx, path, label="the workspace")
    except PathContainmentError as exc:
        return ToolResult(text=f"[error: {exc}]")
    with file_lock(resolved):
        if _is_cancelled(ctx):
            return ToolResult(text="[tool interrupted: agent turn cancelled]")
        try:
            # newline="" keeps the file's line endings (CRLF or LF) intact;
            # the default universal-newline read would convert CRLF to LF.
            content = resolved.read_text(newline="")
        except (FileNotFoundError, PermissionError, UnicodeDecodeError) as e:
            return _file_error(e, path)

        version = content_version(content)
        if expected_version is not None and expected_version != version:
            return ToolResult(
                text=(
                    f"[error: stale version for {path}: expected {expected_version}, but the file has "
                    f"changed since the last read (current version: {version}). "
                    "Re-read the file with workspace_read and retry the edit with the version "
                    "returned by the fresh read.]"
                )
            )

        normalized = content.replace("\r\n", "\n")
        old = old_text.replace("\r\n", "\n")
        try:
            new_content, diff = patch_exact_match(content, old_text, new_text, replace_all)
        except TextNotFound:
            hint = edit_not_found_hint(normalized, old)
            text = (
                f"[error: text not found in {path}. "
                "Make sure old_text matches exactly, including whitespace and indentation."
            )
            if hint:
                text += f" {hint}"
            return ToolResult(text=text)
        except AmbiguousMatch as exc:
            return ToolResult(
                text=f"[error: found {exc.count} matches in {path}. "
                "Use replace_all=true for bulk replacement, "
                "or provide more surrounding context to make old_text unique.]"
            )
        except PatchError as exc:
            return ToolResult(text=f"[error: {exc} in {path}]")

        count = normalized.count(old)
        new_normalized = new_content.replace("\r\n", "\n")
        # newline="" writes the bytes exactly as given — no re-conversion.
        resolved.write_text(new_content, newline="")
        summary = f"Edited {path}: replaced {count} occurrence(s)"
        text = f"{summary}\n\n{diff}" if diff else summary
        has_diff = bool(diff)
        new_version = content_version(new_content)
        oversized = (
            len(normalized) > MAX_DIFF_WIDGET_CHARS
            or len(new_normalized) > MAX_DIFF_WIDGET_CHARS
            or normalized.count("\n") > MAX_DIFF_WIDGET_LINES
            or new_normalized.count("\n") > MAX_DIFF_WIDGET_LINES
        )
        widget = (
            WidgetRequest(
                widget_type="diff_view",
                data={
                    "before": normalized,
                    "after": new_normalized,
                    "filename": path,
                    "view": "unified",
                },
                target="inline",
            )
            if has_diff and not oversized
            else None
        )
        return ToolResult(
            text=f"{text}\n\nVersion: {new_version}",
            widget=widget,
        )


def tool_workspace_insert(ctx: "Context", path: str, line_number: int, content: str) -> str | ToolResult:
    """Insert text at a specific line number in a workspace file."""
    log.info(f"[tool:workspace_insert] {path} at line {line_number}")
    try:
        resolved = _resolve_workspace(ctx, path, label="the workspace")
    except PathContainmentError as exc:
        return ToolResult(text=f"[error: {exc}]")
    with file_lock(resolved):
        if _is_cancelled(ctx):
            return ToolResult(text="[tool interrupted: agent turn cancelled]")
        try:
            existing = resolved.read_text()
        except (FileNotFoundError, PermissionError) as e:
            return _file_error(e, path)

        lines = split_physical_lines(existing, keepends=True)
        if line_number < 1 or line_number > len(lines) + 1:
            return ToolResult(
                text=f"[error: line_number {line_number} is out of range. "
                f"File has {len(lines)} lines, valid range is 1-{len(lines) + 1}.]"
            )

        # Ensure content ends with newline for clean insertion
        if content and not content.endswith("\n"):
            content += "\n"
        insert_lines = split_physical_lines(content, keepends=True)
        new_lines = list(lines)
        new_lines[line_number - 1 : line_number - 1] = insert_lines
        new_content = "".join(new_lines)
        resolved.write_text(new_content)
        summary = f"Inserted {len(insert_lines)} line(s) at line {line_number} in {path}"
        diff = unified_diff(existing, new_content, path)
        if diff:
            return f"{summary}\n\n{diff}"
        return summary


def tool_workspace_replace_lines(
    ctx: "Context", path: str, start_line: int, end_line: int, content: str = ""
) -> str | ToolResult:
    """Replace a range of lines in a workspace file."""
    log.info(f"[tool:workspace_replace_lines] {path} lines {start_line}-{end_line}")
    try:
        resolved = _resolve_workspace(ctx, path, label="the workspace")
    except PathContainmentError as exc:
        return ToolResult(text=f"[error: {exc}]")
    with file_lock(resolved):
        if _is_cancelled(ctx):
            return ToolResult(text="[tool interrupted: agent turn cancelled]")
        try:
            existing = resolved.read_text()
        except (FileNotFoundError, PermissionError) as e:
            return _file_error(e, path)

        try:
            new_content, diff = patch_line_range(existing, start_line, end_line, content)
        except InvalidLineRange as exc:
            return ToolResult(text=f"[error: {exc}]")

        resolved.write_text(new_content)
        if not content:
            summary = f"Deleted lines {start_line}-{end_line} from {path}"
        else:
            replacement_text = content if content.endswith("\n") else content + "\n"
            replacement_count = len(split_physical_lines(replacement_text, keepends=True))
            summary = f"Replaced lines {start_line}-{end_line} with {replacement_count} line(s) in {path}"
        if diff:
            return f"{summary}\n\n{diff}"
        return summary


def tool_workspace_append(ctx: "Context", path: str, content: str) -> str | ToolResult:
    """Append content to a file in the agent's workspace."""
    log.info(f"[tool:workspace_append] {path}")
    try:
        resolved = _resolve_workspace(ctx, path, label="the workspace")
    except PathContainmentError as exc:
        return ToolResult(text=f"[error: {exc}]")
    with file_lock(resolved):
        if _is_cancelled(ctx):
            return ToolResult(text="[tool interrupted: agent turn cancelled]")
        try:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            if resolved.exists():
                existing = resolved.read_text()
                if existing and not existing.endswith("\n"):
                    content = "\n" + content
                resolved.write_text(existing + content)
            else:
                resolved.write_text(content)
            invalidate_workspace_file_cache(ctx.config)
            return f"Appended {len(content)} characters to {path}"
        except PermissionError as e:
            return _file_error(e, path)


def tool_workspace_diff(ctx: "Context", path1: str, path2: str, context_lines: int = 3) -> str | ToolResult:
    """Show a unified diff between two workspace files."""
    log.info(f"[tool:workspace_diff] {path1} vs {path2}")
    try:
        resolved1 = _resolve_workspace(ctx, path1, label="the workspace")
    except PathContainmentError as exc:
        return ToolResult(text=f"[error: {exc}]")
    try:
        resolved2 = _resolve_workspace(ctx, path2, label="the workspace")
    except PathContainmentError as exc:
        return ToolResult(text=f"[error: {exc}]")
    try:
        lines1 = resolved1.read_text().splitlines(keepends=True)
    except (FileNotFoundError, PermissionError, UnicodeDecodeError) as e:
        return _file_error(e, path1)
    try:
        lines2 = resolved2.read_text().splitlines(keepends=True)
    except (FileNotFoundError, PermissionError, UnicodeDecodeError) as e:
        return _file_error(e, path2)

    diff = list(
        difflib.unified_diff(
            lines1,
            lines2,
            fromfile=path1,
            tofile=path2,
            n=context_lines,
        )
    )
    if not diff:
        return f"Files are identical: {path1} and {path2}"
    before_text = "".join(lines1)
    after_text = "".join(lines2)
    oversized = (
        len(before_text) > MAX_DIFF_WIDGET_CHARS
        or len(after_text) > MAX_DIFF_WIDGET_CHARS
        or len(lines1) > MAX_DIFF_WIDGET_LINES
        or len(lines2) > MAX_DIFF_WIDGET_LINES
    )
    widget = (
        WidgetRequest(
            widget_type="diff_view",
            data={
                "before": before_text,
                "after": after_text,
                "filename": f"{path1} ↔ {path2}",
                "view": "unified",
            },
            target="inline",
        )
        if not oversized
        else None
    )
    return ToolResult(
        text="".join(diff),
        widget=widget,
    )


def tool_workspace_search(
    ctx: "Context", pattern: str, path: str = ".", glob: str = "*", context_lines: int = 2
) -> str | ToolResult:
    """Search for a regex pattern across workspace files."""
    log.info(f"[tool:workspace_search] pattern={pattern!r} path={path} glob={glob}")
    try:
        resolved = _resolve_workspace(ctx, path, label="the workspace")
    except PathContainmentError as exc:
        return ToolResult(text=f"[error: {exc}]")
    if not resolved.exists():
        return ToolResult(text=f"[error: path not found: {path}{_misplaced_workspace_prefix_hint(ctx.config, path)}]")

    try:
        regex = re.compile(pattern)
    except re.error as e:
        return ToolResult(text=f"[error: invalid regex pattern: {e}]")

    workspace = ctx.config.workspace_path.resolve()
    max_matches = 50
    total_matches = 0
    output_sections = []
    # Structured per-file match list for programmatic callers — path
    # plus 1-based line numbers. Excerpts stay in .text only so .data
    # doesn't duplicate large bodies.
    data_files: list[dict] = []

    # Collect files to search
    explicit_file = resolved.is_file()
    if explicit_file:
        files = [resolved]
    else:
        files = sorted(
            f
            for f in _walk_workspace(resolved, workspace_root=workspace)
            if f.is_file() and fnmatch.fnmatch(f.name, glob)
        )

    for fpath in files:
        try:
            if not explicit_file:
                if fpath.stat().st_size > MAX_SEARCH_FILE_BYTES:
                    continue
                if _is_probably_binary(fpath):
                    continue
            content = fpath.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue

        lines = split_physical_lines(content)
        file_matches = []
        for i, line in enumerate(lines):
            if regex.search(line):
                file_matches.append(i)

        if not file_matches:
            continue

        rel_path = fpath.relative_to(workspace)
        section_lines = [f"--- {rel_path} ---"]
        shown = set()  # track which lines we've already output

        for match_idx in file_matches:
            if total_matches >= max_matches:
                break
            total_matches += 1
            start = max(0, match_idx - context_lines)
            end = min(len(lines), match_idx + context_lines + 1)
            # Add separator if there's a gap from previous context
            if shown and start > max(shown) + 1:
                section_lines.append("  ...")
            for j in range(start, end):
                if j in shown:
                    continue
                shown.add(j)
                lineno = j + 1
                prefix = ">" if j == match_idx else " "
                section_lines.append(f"{prefix} {lineno:>4}| {lines[j]}")

        output_sections.append("\n".join(section_lines))
        data_files.append(
            {
                "path": str(rel_path),
                "match_lines": [i + 1 for i in file_matches],  # 1-based
            }
        )
        if total_matches >= max_matches:
            break

    truncated = total_matches >= max_matches
    base_data = {
        "pattern": pattern,
        "path": path,
        "total_matches": total_matches,
        "truncated": truncated,
        "files": data_files,
    }

    if not output_sections:
        return ToolResult(text="(no matches)", data=base_data)

    result = "\n\n".join(output_sections)
    if truncated:
        result += f"\n\n(truncated — showing first {max_matches} matches)"
    return ToolResult(text=result, data=base_data)


def tool_workspace_glob(ctx: "Context", pattern: str, path: str = ".") -> str | ToolResult:
    """Find files by glob pattern in the workspace."""
    log.info(f"[tool:workspace_glob] pattern={pattern!r} path={path}")
    try:
        resolved = _resolve_workspace(ctx, path, label="the workspace")
    except PathContainmentError as exc:
        return ToolResult(text=f"[error: {exc}]")
    if not resolved.exists():
        return ToolResult(text=f"[error: path not found: {path}{_misplaced_workspace_prefix_hint(ctx.config, path)}]")
    if not resolved.is_dir():
        return ToolResult(text=f"[error: '{path}' is not a directory]")

    workspace = ctx.config.workspace_path.resolve()
    max_results = 200
    text_lines: list[str] = []
    data_matches: list[dict] = []
    pattern_parts = _rglob_pattern_parts(pattern)
    for fpath in sorted(
        f
        for f in _walk_workspace(resolved, workspace_root=workspace)
        if _glob_matches_relative(f.relative_to(resolved).as_posix(), pattern_parts)
    ):
        rel = fpath.relative_to(workspace)
        is_dir = fpath.is_dir()
        if fpath.is_file():
            size = fpath.stat().st_size
            text_lines.append(f"{rel} ({size}B)")
            data_matches.append(
                {
                    "path": str(rel),
                    "is_dir": False,
                    "size": size,
                }
            )
        elif is_dir:
            text_lines.append(f"{rel}/")
            data_matches.append(
                {
                    "path": str(rel),
                    "is_dir": True,
                    "size": None,
                }
            )
        if len(text_lines) >= max_results:
            break

    truncated = len(text_lines) >= max_results
    base_data = {
        "pattern": pattern,
        "path": path,
        "matches": data_matches,
        "truncated": truncated,
    }

    if not text_lines:
        return ToolResult(text="(no matches)", data=base_data)

    result = "\n".join(text_lines)
    if truncated:
        result += f"\n\n(truncated — showing first {max_results} results)"
    return ToolResult(text=result, data=base_data)


WORKSPACE_TOOLS = {
    "workspace_read": tool_workspace_read,
    "workspace_outline": tool_workspace_outline,
    "workspace_preview_markdown": tool_workspace_preview_markdown,
    "workspace_write": tool_workspace_write,
    "workspace_list": tool_workspace_list,
    "file_share": tool_file_share,
    "workspace_append": tool_workspace_append,
    "workspace_edit": tool_workspace_edit,
    "workspace_insert": tool_workspace_insert,
    "workspace_replace_lines": tool_workspace_replace_lines,
    "workspace_search": tool_workspace_search,
    "workspace_glob": tool_workspace_glob,
    "workspace_move": tool_workspace_move,
    "workspace_mkdir": tool_workspace_mkdir,
    "workspace_copy": tool_workspace_copy,
    "workspace_delete": tool_workspace_delete,
    "workspace_diff": tool_workspace_diff,
}

WORKSPACE_TOOL_DEFINITIONS = [
    {
        "type": "function",
        "priority": "critical",
        "prompt_guidelines": [
            "Use workspace_read to see the exact current content and line numbers before modifying a file."
        ],
        "writes": False,
        "function": {
            "name": "workspace_read",
            "description": "Read a file from your workspace filesystem (blog posts, code, configs, scripts, project files). NOT for vault knowledge pages (use vault_read for those). Returns content with line numbers. Optionally read a specific line range with start_line/end_line (1-based, inclusive) or a targeted section by name/symbol. Paths are relative to the workspace root — do NOT prefix with 'workspace/'. Each read returns a content version token; pass it as expected_version to workspace_edit to reject edits against a stale read.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path within the workspace",
                    },
                    "start_line": {
                        "type": "integer",
                        "description": "First line to read (1-based, inclusive). Omit to start from beginning.",
                    },
                    "end_line": {
                        "type": "integer",
                        "description": "Last line to read (1-based, inclusive). Omit to read to end of file.",
                    },
                    "section": {
                        "type": "string",
                        "description": "Optional section name or symbol to read (e.g. 'MyClass', 'my_func', 'Overview'). Mutually exclusive with start_line/end_line.",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "prompt_guidelines": [
            "Use workspace_outline to inspect classes, functions, and headings before reading specific sections of large files."
        ],
        "writes": False,
        "summary": "Show a file's structure or read one named section.",
        "function": {
            "name": "workspace_outline",
            "description": "Show a structural outline of a workspace file (Python classes/functions or Markdown headings) with line numbers, or retrieve a specific section. Use this on large files before reading full contents to identify relevant code or documentation.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path within the workspace",
                    },
                    "section": {
                        "type": "string",
                        "description": "Optional section name or symbol to retrieve directly (e.g. 'MyClass', 'my_func', 'Overview')",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "prompt_guidelines": ["Use workspace_search and workspace_glob to find files first."],
        "writes": False,
        "summary": "Search the workspace for a regex pattern.",
        "function": {
            "name": "workspace_search",
            "description": "Search for a regex pattern across files in the workspace. Returns matching lines with line numbers and surrounding context, grouped by file. Use the glob parameter to filter file types (e.g. '*.py'). Pass a specific file path to search within one file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {
                        "type": "string",
                        "description": "Regex pattern to search for",
                    },
                    "path": {
                        "type": "string",
                        "description": "Directory or file to search in (default: workspace root)",
                    },
                    "glob": {
                        "type": "string",
                        "description": "Filename glob filter (default: '*' for all files). Examples: '*.py', '*.md', '*.json'",
                    },
                    "context_lines": {
                        "type": "integer",
                        "description": "Lines of context to show around each match (default: 2)",
                    },
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "prompt_guidelines": ["Use workspace_search and workspace_glob to find files first."],
        "writes": False,
        "summary": "Find workspace files by glob pattern.",
        "function": {
            "name": "workspace_glob",
            "description": "Find files by name/glob pattern, recursively. Returns matching file paths relative to workspace root with file sizes. Useful for finding files by extension or name pattern.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {
                        "type": "string",
                        "description": "Glob pattern to match filenames (e.g. '*.py', 'config*', '*.md')",
                    },
                    "path": {
                        "type": "string",
                        "description": "Directory to search from (default: workspace root)",
                    },
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "writes": False,
        "summary": "List files and directories in the workspace.",
        "function": {
            "name": "workspace_list",
            "description": "List files and directories in your workspace. Paths are relative to the workspace root — do NOT prefix with 'workspace/'.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative directory path (default: workspace root)",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "prompt_guidelines": ["Use workspace_diff to compare two files."],
        "writes": False,
        "summary": "Show a unified diff between two workspace files.",
        "function": {
            "name": "workspace_diff",
            "description": "Show a unified diff between two workspace files. Useful for comparing versions, checking what changed, or reviewing differences.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path1": {
                        "type": "string",
                        "description": "Relative path to the first file",
                    },
                    "path2": {
                        "type": "string",
                        "description": "Relative path to the second file",
                    },
                    "context_lines": {
                        "type": "integer",
                        "description": "Lines of context around each change (default: 3)",
                    },
                },
                "required": ["path1", "path2"],
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "writes": False,
        "summary": "Render a workspace Markdown file as a preview for the user.",
        "function": {
            "name": "workspace_preview_markdown",
            "description": (
                "Read a workspace markdown file (.md or .markdown) and "
                "show it to the user as a rendered preview. The agent and "
                "non-web channels see the raw markdown text; the web UI "
                "renders it richly via the markdown_document widget. Use "
                "for showing formatted notes, docs, or drafts rather than "
                "dumping raw markdown into chat."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Workspace-relative path to a markdown file.",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "priority": "critical",
        "prompt_guidelines": ["Use workspace_write for new files or full rewrites only."],
        "execution": "shared",
        "writes": True,
        "loop_mutates": "local",
        "function": {
            "name": "workspace_write",
            "description": "Write content to a file in your workspace filesystem. Use this for blog posts, code, configs, scripts, and any project files. NOT for vault knowledge pages (use vault_write for those). NOT for HTML/CSS/JS demos the user wants to SEE — when the user asks you to 'show', 'display', 'render', or 'demo' interactive web content, use canvas_new_tab with widget_type='iframe_sandbox' so it renders directly in their UI instead of forcing them to open a saved file. Creates parent directories as needed. Paths are relative to the workspace root — do NOT prefix with 'workspace/' (use 'blog/post.md' not 'workspace/blog/post.md').",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path within the workspace",
                    },
                    "content": {
                        "type": "string",
                        "description": "Content to write to the file",
                    },
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "prompt_guidelines": ["Use workspace_append to add to the end of a file."],
        "execution": "shared",
        "writes": True,
        "summary": "Append content to the end of a workspace file.",
        "function": {
            "name": "workspace_append",
            "description": "Append content to the end of a file in your workspace. Creates the file (and parent directories) if it doesn't exist. Adds a newline separator if the file doesn't end with one.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path within the workspace",
                    },
                    "content": {
                        "type": "string",
                        "description": "Content to append to the file",
                    },
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "priority": "critical",
        "prompt_guidelines": [
            (
                "Use workspace_edit as the default for surgical edits where "
                "you have the text in view: single-line or multi-line. Replace "
                "an exact block with another; no line-number arithmetic. Copy "
                "old_text from a fresh workspace_read (or a prior edit's "
                "diff) — never reconstruct it from memory. Fails if the text "
                "isn't found or matches more than once."
            ),
            (
                "Pass expected_version from the most recent workspace_read of the "
                "same file on every edit to reject stale-content edits; on stale "
                "the tool returns an error and no write happens."
            ),
        ],
        "execution": "shared",
        "writes": True,
        "loop_mutates": "local",
        "function": {
            "name": "workspace_edit",
            "description": (
                "The default tool for surgical file edits — single-line or "
                "multi-line. Replace an exact block of text with another in "
                "any file under the workspace, including git checkouts like "
                "decafclaw/src/decafclaw/foo.py. Works across lines; no "
                "line-number arithmetic or repeated re-reads.\n\n"
                "Copy old_text from a fresh workspace_read (or a prior edit's "
                "diff) so the match is exact; never reconstruct it from memory "
                "— matching is character-for-character, every space, tab, and "
                "newline, and reconstructed text fails.\n\n"
                "For edits by line number, use workspace_replace_lines or "
                "workspace_insert; for a new file or full rewrite, use "
                "workspace_write. Fails if old_text is not found or matches "
                "more than once; set replace_all=true for bulk replacement."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path within the workspace",
                    },
                    "old_text": {
                        "type": "string",
                        "description": (
                            "Exact text currently in the file to replace, "
                            "single-line or multi-line. Copy it from a fresh "
                            "workspace_read (or a previous edit's diff) so it "
                            "matches the file character-for-character, "
                            "including every space, tab, and newline. Do not "
                            "reconstruct it from memory."
                        ),
                    },
                    "new_text": {
                        "type": "string",
                        "description": "Text to replace old_text with",
                    },
                    "replace_all": {
                        "type": "boolean",
                        "description": "Replace all occurrences instead of requiring a unique match (default: false)",
                    },
                    "expected_version": {
                        "type": "string",
                        "description": "Content version from a fresh workspace_read; when stale the edit is rejected and not written.",
                    },
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
    },
    {
        "type": "function",
        "priority": "low",
        "prompt_guidelines": ["Use workspace_insert for insertions by line number."],
        "execution": "shared",
        "writes": True,
        "loop_mutates": "local",
        "summary": "Insert text at a line number in a workspace file.",
        "function": {
            "name": "workspace_insert",
            "description": "Insert text at a specific line number in a workspace file, pushing existing content down. Line numbers are 1-based. Use workspace_read first to see line numbers.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path within the workspace",
                    },
                    "line_number": {
                        "type": "integer",
                        "description": "Line number to insert at (1-based). Existing content at this line moves down.",
                    },
                    "content": {
                        "type": "string",
                        "description": "Text to insert",
                    },
                },
                "required": ["path", "line_number", "content"],
            },
        },
    },
    {
        "type": "function",
        "priority": "low",
        "prompt_guidelines": [
            ("Use workspace_replace_lines for edits by line number (boundary rewrites, deletions by range).")
        ],
        "execution": "shared",
        "writes": True,
        "loop_mutates": "local",
        "summary": "Replace a line range in a workspace file.",
        "function": {
            "name": "workspace_replace_lines",
            "description": "Replace a range of lines (1-based, inclusive) with new content. Pass empty content to delete lines. Use workspace_read first to see line numbers.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path within the workspace",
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
                        "description": "Replacement text (empty string to delete lines)",
                    },
                },
                "required": ["path", "start_line", "end_line"],
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "prompt_guidelines": ["Use workspace_move and workspace_delete to rename or remove files."],
        "execution": "shared",
        "writes": True,
        "loop_mutates": "local",
        "summary": "Move or rename a workspace file.",
        "function": {
            "name": "workspace_move",
            "description": "Move or rename a file within the workspace. Fails if the destination already exists.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Current relative path of the file",
                    },
                    "destination": {
                        "type": "string",
                        "description": "New relative path for the file",
                    },
                },
                "required": ["path", "destination"],
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "execution": "shared",
        "writes": True,
        "summary": "Create a directory and its parents in the workspace.",
        "function": {
            "name": "workspace_mkdir",
            "description": "Create an empty directory (and its parents) in the workspace. No-op if it exists. Useful for scaffolding project layouts up front.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path of the directory to create",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "execution": "shared",
        "writes": True,
        "loop_mutates": "local",
        "summary": "Copy a file within the workspace.",
        "function": {
            "name": "workspace_copy",
            "description": "Copy a file within the workspace. Fails if the destination already exists.",
            "parameters": {
                "type": "object",
                "properties": {
                    "source": {
                        "type": "string",
                        "description": "Current relative path of the file",
                    },
                    "destination": {
                        "type": "string",
                        "description": "New relative path for the copied file",
                    },
                },
                "required": ["source", "destination"],
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "prompt_guidelines": ["Use workspace_move and workspace_delete to rename or remove files."],
        "execution": "shared",
        "writes": True,
        "loop_mutates": "local",
        "summary": "Delete a file or directory from the workspace.",
        "function": {
            "name": "workspace_delete",
            "description": "Delete a file or directory from the workspace. By default, it will only delete files or empty directories. To delete a non-empty directory and its contents, you must set recursive to true. NEVER guess a filename if a target is described ambiguously (e.g. 'the Q1 report' with multiple matching files) — use workspace_list to check existing files or ask the user for clarification first.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path of the file or directory to delete",
                    },
                    "recursive": {
                        "type": "boolean",
                        "description": "If true, delete directory and all its contents recursively. Default is false.",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "execution": "shared",
        "writes": True,
        "summary": "Share a workspace file as a conversation attachment.",
        "function": {
            "name": "file_share",
            "description": "Share a file from the workspace as an attachment in the conversation. The file will be uploaded and displayed inline (images) or as a download (other files). Use this to share reports, images, logs, or any workspace file with the user.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path within the workspace",
                    },
                    "message": {
                        "type": "string",
                        "description": "Optional message to include with the file",
                    },
                },
                "required": ["path"],
            },
        },
    },
]
