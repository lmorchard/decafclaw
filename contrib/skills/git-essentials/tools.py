"""Read-only Git probe tools for the git-essentials contrib skill.

Structured situational-awareness over a workspace's Git repository: status,
diff, and recent history. Read-only by construction — every tool runs a
fixed, non-mutating ``git`` command with ``--no-textconv``/``--no-ext-diff``
hardening and never invokes a shell. Mutations (commit, checkout, rebase,
config writes) stay in the shell where the user can inspect them.
"""

import asyncio
import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from decafclaw.media import ToolResult
from decafclaw.web.workspace_paths import PathContainmentError, resolve_contained

if TYPE_CHECKING:
    from decafclaw.context import Context

_GIT_TIMEOUT_SEC = 30
_LOG_FORMAT = "%H%x1f%s%x1f%an%x1f%aI"
_AHEAD_BEHIND_RE = re.compile(r"# branch\.ab \+(\d+) -(\d+)")


def _resolve_workspace_path(ctx: "Context", path: str) -> Path | ToolResult:
    """Resolve ``path`` inside the workspace, or return a labeled error."""
    try:
        return resolve_contained(Path(ctx.config.workspace_path), path, label="the workspace")
    except PathContainmentError as exc:
        return ToolResult(text=f"[error: {exc}]")


async def _run_git(cwd: Path, args: list[str]) -> subprocess.CompletedProcess | ToolResult:
    """Run a fixed git command off the event loop; errors become ToolResults."""
    try:
        return await asyncio.to_thread(
            subprocess.run,
            ["git", "-c", "core.quotePath=false", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return ToolResult(text=f"[error: git {args[0]} failed: {exc}]")


def _error(proc: subprocess.CompletedProcess, verb: str) -> ToolResult:
    detail = (proc.stderr or proc.stdout or "").strip() or f"exit {proc.returncode}"
    return ToolResult(text=f"[error: git {verb} failed: {detail}]")


def _parse_porcelain_v2(stdout: str) -> dict:
    """Parse ``git status --porcelain=v2 --branch`` output into a dict."""
    branch: str | None = None
    ahead: int | None = None
    behind: int | None = None
    staged: list[str] = []
    unstaged: list[str] = []
    untracked: list[str] = []

    for line in stdout.splitlines():
        if line.startswith("# branch.head "):
            head = line[len("# branch.head ") :]
            branch = None if head == "(detached)" else head
        elif line.startswith("# branch.ab "):
            match = _AHEAD_BEHIND_RE.match(line)
            if match:
                ahead = int(match.group(1))
                behind = int(match.group(2))
        elif line.startswith("? "):
            untracked.append(line[2:])
        elif line.startswith(("1 ", "2 ", "u ")):
            fields = line.split(" ", 8)
            if len(fields) < 9:
                continue
            xy, path = fields[1], fields[8]
            if line.startswith("2 "):
                # Rename/copy: "<score> <new path>\t<original path>".
                remainder = fields[8].split(" ", 1)
                path = remainder[1].split("\t", 1)[0] if len(remainder) == 2 else remainder[0]
            if xy[0] != ".":
                staged.append(path)
            if xy[1] != ".":
                unstaged.append(path)

    return {
        "branch": branch,
        "clean": not staged and not unstaged and not untracked,
        "ahead": ahead,
        "behind": behind,
        "staged": staged,
        "unstaged": unstaged,
        "untracked": untracked,
    }


async def git_status(ctx: "Context", path: str = ".") -> ToolResult:
    """Return structured Git status for a workspace path.

    Runs ``git status --porcelain=v2 --branch`` and reports the branch,
    upstream ahead/behind counts (``None`` when no upstream is configured),
    and the staged, unstaged, and untracked file lists.
    """
    resolved = _resolve_workspace_path(ctx, path)
    if isinstance(resolved, ToolResult):
        return resolved
    proc = await _run_git(resolved, ["status", "--porcelain=v2", "--branch"])
    if isinstance(proc, ToolResult):
        return proc
    if proc.returncode != 0:
        return _error(proc, "status")

    data = _parse_porcelain_v2(proc.stdout)
    if data["branch"] is None:
        summary = "HEAD detached"
    elif data["clean"]:
        summary = f"Branch {data['branch']}: clean"
    else:
        summary = (
            f"Branch {data['branch']}: {len(data['staged'])} staged, "
            f"{len(data['unstaged'])} unstaged, {len(data['untracked'])} untracked"
        )
    return ToolResult(text=summary, data=data)


async def git_diff(ctx: "Context", path: str = ".", staged: bool = False, file: str | None = None) -> ToolResult:
    """Return the unified diff of unstaged (or staged) changes.

    Runs ``git diff --no-textconv --no-ext-diff`` so no external filter
    program executes; ``file`` limits the diff to one workspace file.
    """
    resolved = _resolve_workspace_path(ctx, path)
    if isinstance(resolved, ToolResult):
        return resolved
    args = ["diff", "--no-textconv", "--no-ext-diff"]
    if staged:
        args.append("--cached")
    if file is not None:
        resolved_file = _resolve_workspace_path(ctx, file)
        if isinstance(resolved_file, ToolResult):
            return resolved_file
        args += ["--", str(resolved_file)]
    proc = await _run_git(resolved, args)
    if isinstance(proc, ToolResult):
        return proc
    if proc.returncode != 0:
        return _error(proc, "diff")

    diff = proc.stdout
    return ToolResult(
        text=diff if diff.strip() else "(no changes)",
        data={"path": path},
    )


async def git_log(ctx: "Context", path: str = ".", limit: int = 5) -> ToolResult:
    """Return recent commits under a workspace path as structured records.

    Each record carries ``hash``, ``subject``, ``author``, and ``date``
    (ISO 8601), newest first.
    """
    if not isinstance(limit, int) or limit < 1:
        return ToolResult(text="[error: limit must be a positive integer]")
    resolved = _resolve_workspace_path(ctx, path)
    if isinstance(resolved, ToolResult):
        return resolved
    proc = await _run_git(resolved, ["log", f"-n{limit}", f"--format={_LOG_FORMAT}"])
    if isinstance(proc, ToolResult):
        return proc
    if proc.returncode != 0:
        return _error(proc, "log")

    commits = []
    for record in proc.stdout.splitlines():
        if not record.strip():
            continue
        parts = record.split("\x1f")
        if len(parts) != 4:
            continue
        commits.append(
            {
                "hash": parts[0],
                "subject": parts[1],
                "author": parts[2],
                "date": parts[3],
            }
        )
    if commits:
        text = "\n".join(
            f"{entry['hash'][:8]} {entry['subject']} ({entry['author']}, {entry['date']})" for entry in commits
        )
    else:
        text = "(no commits)"
    return ToolResult(text=text, data={"commits": commits, "count": len(commits)})


TOOLS = {
    "git_status": git_status,
    "git_diff": git_diff,
    "git_log": git_log,
}


TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "git_status",
            "description": (
                "Return structured Git repository status for a workspace path: current branch, "
                "upstream ahead/behind counts, and the staged, unstaged, and untracked file lists. "
                "Read-only and fast; prefer this over shell `git status` for situational awareness."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Workspace-relative directory to inspect (default: workspace root).",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "git_diff",
            "description": (
                "Return the unified diff of unstaged (or staged) changes under a workspace path. "
                "No textconv or external diff program runs. Prefer this over shell `git diff` for "
                "reading pending changes."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Workspace-relative directory to diff (default: workspace root).",
                    },
                    "staged": {
                        "type": "boolean",
                        "description": "True to diff the staged changes (git diff --cached); False for unstaged.",
                    },
                    "file": {
                        "type": "string",
                        "description": "Optional workspace-relative file to limit the diff to.",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "git_log",
            "description": (
                "Return the most recent commits under a workspace path as structured records "
                "(hash, subject, author, date), newest first. Prefer this over shell `git log` "
                "when you need machine-readable history."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Workspace-relative directory to inspect (default: workspace root).",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of commits to return (default: 5).",
                    },
                },
                "required": [],
            },
        },
    },
]


def get_tools(ctx: "Context") -> tuple[dict, list]:
    """Dynamic-tool entrypoint required by the skill loader."""
    return TOOLS, TOOL_DEFINITIONS
