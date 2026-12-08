"""Toolsmith skill tools — catalog and audit reusable CLI helper scripts.

Borrows the toolsmith pattern (prime-radiant-inc/toolsmith): standalone
helper scripts live in a persistent catalog directory with machine-readable
metadata headers, so recurring one-off scripts get promoted instead of
re-written. See docs/skills/toolsmith.md for the full reference.

No `from __future__ import annotations` here: the skill loader execs this
module in a fresh object that can leave sys.modules, and postponed dataclass
annotations then crash loading (see docs/skills/overview.md). Quote them instead.
"""

import json
import logging
import re
import stat
from pathlib import Path
from typing import TYPE_CHECKING

from decafclaw.media import ToolResult

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)

# Header contract: one metadata key per comment line, near the top of the
# script: `# toolsmith-v1: key=value` (a `key: value` separator also parses).
# `name` and `purpose` are required; the rest are optional.
_HEADER_RE = re.compile(
    r"^\s*#\s*toolsmith-v1:\s*([A-Za-z][A-Za-z0-9_-]*)\s*[=:]\s*(.*?)\s*$",
    re.MULTILINE,
)

REQUIRED_KEYS = ("name", "purpose")
_TRUTHY = {"true", "yes", "1"}
# Files the scan generates itself — never catalog them as tools.
_GENERATED = {"CATALOG.md", "catalog.json"}
# Cap the read so a stray binary or huge file can't stall the scan.
_MAX_READ_BYTES = 512 * 1024


def _resolve_scan_root(ctx: "Context", path: str = "") -> Path:
    """Resolve the catalog directory: empty -> <workspace>/tools, relative -> under workspace."""
    if not path or not path.strip():
        return Path(ctx.config.workspace_path) / "tools"
    p = Path(path.strip()).expanduser()
    if not p.is_absolute():
        p = Path(ctx.config.workspace_path) / p
    return p


def _parse_header(text: str) -> dict[str, str]:
    """Extract toolsmith-v1 metadata keys from a script's source text."""
    meta: dict[str, str] = {}
    for match in _HEADER_RE.finditer(text):
        key, value = match.group(1), match.group(2)
        if value:
            meta[key] = value
    return meta


def _supports_help(text: str) -> bool:
    return ("--help" in text) or ("argparse" in text) or ("click" in text) or ("typer" in text)


def _supports_dry_run(text: str) -> bool:
    lowered = text.lower()
    return ("--dry-run" in lowered) or ("dry_run" in lowered) or ("dry-run" in lowered)


def _is_executable(path: Path) -> bool:
    try:
        return bool(path.stat().st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH))
    except OSError:
        return False


def scan_tools(root: Path) -> tuple[list[dict], list[dict]]:
    """Scan a catalog directory. Returns (cataloged, violations).

    A file is a catalog candidate when it carries at least one
    ``toolsmith-v1:`` header line. Files missing required keys or
    duplicating an earlier tool's ``name`` are violations, not entries.
    Contract shortfalls (--dry-run on mutators, --help, executable bit)
    are violations but still cataloged, so the catalog reflects reality
    and the report drives the fix.
    """
    cataloged: list[dict] = []
    violations: list[dict] = []
    if not root.is_dir():
        return cataloged, violations

    seen_names: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.name in _GENERATED:
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                text = fh.read(_MAX_READ_BYTES)
        except OSError:
            continue
        meta = _parse_header(text)
        if not meta:
            continue  # not a toolsmith tool

        rel = path.relative_to(root).as_posix()
        missing = [k for k in REQUIRED_KEYS if not meta.get(k)]
        if missing:
            violations.append({"path": rel, "problem": f"missing required toolsmith-v1 key(s): {', '.join(missing)}"})
            continue
        name = meta["name"]
        if name in seen_names:
            violations.append(
                {"path": rel, "problem": f"duplicate tool name {name!r} (already declared by {seen_names[name]})"}
            )
            continue
        seen_names[name] = rel

        if meta.get("mutates", "").lower() in _TRUTHY and not _supports_dry_run(text):
            violations.append({"path": rel, "problem": "mutates=true but no --dry-run support found in source"})
        if not _supports_help(text):
            violations.append({"path": rel, "problem": "no --help support found (add argparse or a --help flag)"})
        if not _is_executable(path):
            violations.append({"path": rel, "problem": "not executable (chmod +x required for catalog tools)"})

        cataloged.append(
            {
                "name": name,
                "purpose": meta.get("purpose", ""),
                "io": meta.get("io", ""),
                "mutates": meta.get("mutates", "").lower() in _TRUTHY,
                "example": meta.get("example", ""),
                "tags": [t.strip() for t in meta.get("tags", "").split(",") if t.strip()],
                "version": meta.get("version", ""),
                "path": rel,
            }
        )

    cataloged.sort(key=lambda t: t["name"])
    return cataloged, violations


def render_catalog_md(tools: list[dict], root_display: str) -> str:
    """Render the human-readable CATALOG.md. Deterministic (no timestamps)."""
    lines = [
        "# Tools catalog",
        "",
        f"Generated by `toolsmith_scan` from `{root_display}` — do not edit by hand;",
        "fix the script headers and re-scan instead.",
        "",
        "Search this catalog before writing a new throwaway script. Third time a",
        "one-off proves useful, promote it here (see the `toolsmith` skill).",
        "",
    ]
    if not tools:
        lines.append("_No cataloged tools yet._")
        lines.append("")
        return "\n".join(lines) + "\n"

    lines.append("| Tool | Purpose | IO | Mutates | Example | Tags | Path |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for t in tools:
        example = f"`{t['example']}`" if t["example"] else "—"
        lines.append(
            "| `{name}` | {purpose} | {io} | {mutates} | {example} | {tags} | `{path}` |".format(
                name=t["name"],
                purpose=t["purpose"] or "—",
                io=t["io"] or "—",
                mutates="yes" if t["mutates"] else "no",
                example=example,
                tags=", ".join(f"`{x}`" for x in t["tags"]) or "—",
                path=t["path"],
            )
        )
    lines.append("")
    return "\n".join(lines) + "\n"


def render_catalog_json(tools: list[dict], violations: list[dict], root_display: str) -> str:
    """Render the machine-readable catalog.json. Deterministic (no timestamps)."""
    payload = {
        "version": 1,
        "scan_root": root_display,
        "tools": tools,
        "violations": violations,
    }
    return json.dumps(payload, indent=2, sort_keys=False) + "\n"


def tool_toolsmith_scan(ctx: "Context", path: str = "", write_catalog: bool = True) -> ToolResult:
    """Scan the toolsmith catalog directory and (re)generate CATALOG.md + catalog.json."""
    root = _resolve_scan_root(ctx, path)
    if not root.is_dir():
        return ToolResult(
            text=(
                f"No tools catalog at `{root}` yet. Create the directory and add helper "
                "scripts with `toolsmith-v1:` metadata headers (see the toolsmith skill "
                "or docs/skills/toolsmith.md), then re-scan."
            ),
            data={"exists": False, "scan_root": str(root), "tools": [], "violations": []},
        )

    cataloged, violations = scan_tools(root)

    root_display = str(root)
    try:
        root_display = str(root.relative_to(Path(ctx.config.workspace_path)))
    except ValueError:
        pass

    catalog_md_path = None
    catalog_json_path = None
    if write_catalog:
        catalog_md_path = root / "CATALOG.md"
        catalog_json_path = root / "catalog.json"
        try:
            catalog_md_path.write_text(render_catalog_md(cataloged, root_display), encoding="utf-8")
            catalog_json_path.write_text(render_catalog_json(cataloged, violations, root_display), encoding="utf-8")
        except OSError as e:
            log.warning(f"toolsmith_scan: could not write catalog files under {root}: {e}")
            catalog_md_path = None
            catalog_json_path = None

    lines = [f"Tools catalog scan: {len(cataloged)} tool(s), {len(violations)} violation(s) in `{root}`."]
    if cataloged:
        lines.append("")
        lines.append("Cataloged tools:")
        for t in cataloged:
            flag = " (mutates)" if t["mutates"] else ""
            lines.append(f"- `{t['name']}`{flag} — {t['purpose']} [{t['path']}]")
    if violations:
        lines.append("")
        lines.append("Violations (fix the scripts, then re-scan):")
        for v in violations:
            lines.append(f"- {v['path']}: {v['problem']}")
    if catalog_md_path and catalog_json_path:
        lines.append("")
        lines.append(f"Catalog written: `{catalog_md_path.name}` + `{catalog_json_path.name}` in `{root}`.")
    elif write_catalog:
        lines.append("")
        lines.append(f"[error: could not write catalog files under `{root}` — see server logs.]")

    return ToolResult(
        text="\n".join(lines),
        data={
            "exists": True,
            "scan_root": str(root),
            "tools": cataloged,
            "violations": violations,
            "catalog_md": str(catalog_md_path) if catalog_md_path else None,
            "catalog_json": str(catalog_json_path) if catalog_json_path else None,
        },
    )


TOOLS = {"toolsmith_scan": tool_toolsmith_scan}

TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "toolsmith_scan",
            "description": (
                "Scan the reusable-tools catalog (default: workspace `tools/`) for standalone CLI "
                "helper scripts marked with `toolsmith-v1:` metadata headers, check each against "
                "the authoring contract (--help, --dry-run for mutators, unique names, executable "
                "bit), and regenerate CATALOG.md + catalog.json. Search the catalog BEFORE writing "
                "a new throwaway script: when a one-off has proven useful twice, promote it here "
                "instead of re-writing it."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": (
                            "Catalog directory to scan. Defaults to the agent's workspace `tools/` "
                            "directory. Relative paths resolve against the workspace root; absolute "
                            "paths (e.g. a shared ~/.local/share directory) are used as-is."
                        ),
                    },
                    "write_catalog": {
                        "type": "boolean",
                        "description": (
                            "Regenerate CATALOG.md and catalog.json in the scan root (default true). "
                            "Pass false for an audit-only pass that changes nothing."
                        ),
                    },
                },
                "required": [],
            },
        },
        # Writes CATALOG.md/catalog.json into the scan root when write_catalog is true.
        "writes": True,
    },
]


def get_tools(ctx: "Context") -> tuple[dict, list]:
    return TOOLS, TOOL_DEFINITIONS
