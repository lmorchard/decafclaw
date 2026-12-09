"""Workspace-containment checks for the read-only classifier (#1641).

A read-only verb still needs every argument that could be a path to resolve
inside the workspace. Symlinks that escape are rejected here, because the
classifier runs commands that no human or model reviews.

Operator-approved read-only roots (#2290) extend containment beyond the
workspace for inspected runtime/state directories. They are expanded and
resolved at check time, and a path inside one is still rejected when it names
a built-in secret (``.env``, ``*.token``, ``.git/config``, a ``secrets/``
directory, ...) so credentials cannot be read silently.
"""

import os
import re
from collections.abc import Sequence
from pathlib import Path

from decafclaw.secret_policy import is_read_only_external_secret

_ATTACHED_PATH_RE = re.compile(r"^-([A-Za-z]+)(.+)$")


def path_values(token: str) -> list[str]:
    """Values in one token that could name a filesystem path."""
    if not token.startswith("-"):
        return [token]
    if "=" in token:
        value = token.split("=", 1)[1]
        return [value] if value else []
    if token.startswith("--"):
        return []
    attached = _ATTACHED_PATH_RE.match(token)
    if attached and attached.group(2)[:1] in "/~.":
        return [attached.group(2)]
    return []


def resolve_read_only_roots(roots: Sequence[str | Path] | None) -> tuple[Path, ...]:
    """Expand ``~``/environment references and resolve configured roots.

    Resolution happens at check time, so a ``~`` entry follows the current
    ``HOME`` and a symlinked root is compared by its real target. Unusable
    entries are skipped rather than widening containment.
    """
    resolved: list[Path] = []
    for raw in roots or ():
        try:
            expanded = os.path.expandvars(os.path.expanduser(str(raw)))
            if not expanded:
                continue
            resolved.append(Path(expanded).resolve())
        except (OSError, RuntimeError, ValueError):
            continue
    return tuple(resolved)


def matching_read_only_root(path: Path, roots: Sequence[Path]) -> Path | None:
    """The configured root containing an already-resolved path, if any."""
    for root in roots:
        if path.is_relative_to(root):
            return root
    return None


def _resolve_candidate(value: str, cwd: Path) -> Path | None:
    if value.startswith("~"):
        value = os.path.expanduser(value)
    try:
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = cwd / candidate
        return candidate.resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def contained(
    value: str,
    cwd: Path,
    workspace: Path,
    read_only_allowed_roots: Sequence[str | Path] | None = None,
    read_only_secret_patterns: Sequence[str] = (),
) -> bool:
    """True when ``value`` resolves inside the workspace or an allowed root."""
    if value in ("", "-"):
        return True
    # Dynamic expansion cannot be resolved deterministically; fail closed. A
    # leading ``~`` is safe to expand because the result is still checked.
    if "$" in value or "`" in value:
        return False
    resolved = _resolve_candidate(value, cwd)
    if resolved is None:
        return False
    if resolved.is_relative_to(workspace):
        return True
    roots = resolve_read_only_roots(read_only_allowed_roots)
    root = matching_read_only_root(resolved, roots)
    if root is None:
        return False
    return not is_read_only_external_secret(resolved, root, read_only_secret_patterns)


def paths_contained(
    args: list[str],
    cwd: Path,
    workspace: Path,
    read_only_allowed_roots: Sequence[str | Path] | None = None,
    read_only_secret_patterns: Sequence[str] = (),
) -> bool:
    roots = resolve_read_only_roots(read_only_allowed_roots)
    after_double_dash = False
    for token in args:
        if token == "--":
            after_double_dash = True
            continue
        values = [token] if after_double_dash else path_values(token)
        for value in values:
            if not contained(value, cwd, workspace, roots, read_only_secret_patterns):
                return False
    return True
