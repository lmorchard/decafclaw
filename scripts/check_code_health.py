#!/usr/bin/env python3
"""Ratchet Python file size and function complexity (#2442).

Several core modules grew into multi-thousand-line files (`shell_tools.py`
near 4,000 lines, `conversation_manager.py` over 3,500) because nothing in
`make check` objected: new features appended to already oversized files
instead of extracting cohesive modules. This gate raises the floor:

- **New files** must stay under the line cap (default 2,000 lines) and the
  per-function cyclomatic-complexity cap (default 20). Exceeding either is a
  hard failure: extract a cohesive module or split the function.
- **Legacy oversized files** are recorded in the checked-in baseline manifest
  (`scripts/code_health_baseline.json`). The ratchet is shrink-only: a
  baselined file fails when it grows past its recorded count, passes (with a
  reminder to tighten the baseline) when it shrinks.
- **Exemptions** are explicit manifest entries with a reason, so legitimate
  edge cases stay auditable instead of hidden in code.

Complexity is computed with `ast`: 1 + branches (if/elif, loops, except
handlers, `and`/`or` chains, ternaries, comprehension filters). Nested
functions count separately. Docstrings and comments are free.

Remedy when the gate fires: split the file/function, or — for genuinely
unavoidable cases — record an exemption in the manifest with a reason.
Ratchet entries only ever move down: run `--update-baseline` after a
refactor to tighten (or drop) an entry; it refuses to raise one or to
baseline a brand-new oversized file. Passing specific files updates only
those entries — every other entry is preserved verbatim.

Run via: make check-code-health (composed into `make check`, so CI gates it).
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BASELINE = REPO_ROOT / "scripts" / "code_health_baseline.json"
SCAN_ROOTS = ("src", "tests", "scripts", "contrib")
DEFAULT_LINE_CAP = 2000
DEFAULT_CC_CAP = 20


@dataclass(frozen=True)
class FileHealth:
    """Measured size and worst-function complexity of one Python file."""

    lines: int
    max_cc: int
    worst_function: str
    breakdown: Counter = field(default_factory=Counter)


@dataclass(frozen=True)
class Entry:
    """One ratchet record: the counts a baselined file is allowed to keep."""

    lines: int | None = None
    cc: int | None = None


@dataclass(frozen=True)
class Manifest:
    line_cap: int
    cc_cap: int
    baseline: dict[str, Entry]
    exemptions: dict[str, str]


def complexity_breakdown(func: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[int, Counter]:
    """Cyclomatic complexity of one function: 1 + its branch points.

    Nested function and lambda bodies are skipped here; each nested function
    is measured separately when its own `FunctionDef` is visited.
    """
    counts: Counter = Counter()

    def walk(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            if isinstance(child, ast.If):
                counts["if"] += 1
            elif isinstance(child, ast.IfExp):
                counts["ternary"] += 1
            elif isinstance(child, (ast.For, ast.AsyncFor, ast.While)):
                counts["loop"] += 1
            elif isinstance(child, ast.ExceptHandler):
                counts["except"] += 1
            elif isinstance(child, ast.BoolOp):
                counts["boolop"] += len(child.values) - 1
            elif isinstance(child, ast.comprehension):
                counts["comprehension"] += len(child.ifs)
            walk(child)

    walk(func)
    return 1 + sum(counts.values()), counts


def measure_source(src: str) -> FileHealth:
    """Parse one module and return its line count and worst function."""
    tree = ast.parse(src)
    max_cc, worst, breakdown = 0, "", Counter()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            cc, counts = complexity_breakdown(node)
            if cc > max_cc:
                max_cc, worst, breakdown = cc, node.name, counts
    return FileHealth(lines=len(src.splitlines()), max_cc=max_cc, worst_function=worst, breakdown=breakdown)


def measure_file(path: Path) -> FileHealth:
    return measure_source(path.read_text(encoding="utf-8"))


def load_manifest(path: Path) -> Manifest:
    if not path.exists():
        return Manifest(DEFAULT_LINE_CAP, DEFAULT_CC_CAP, {}, {})
    data = json.loads(path.read_text(encoding="utf-8"))
    baseline = {key: Entry(lines=val.get("lines"), cc=val.get("cc")) for key, val in data.get("baseline", {}).items()}
    return Manifest(
        line_cap=data.get("line_cap", DEFAULT_LINE_CAP),
        cc_cap=data.get("cc_cap", DEFAULT_CC_CAP),
        baseline=baseline,
        exemptions=dict(data.get("exemptions", {})),
    )


def candidate_keys(path: Path) -> list[str]:
    """Manifest keys this path could be recorded under, most specific first."""
    keys: list[str] = []
    try:
        keys.append(str(path.resolve().relative_to(REPO_ROOT)))
    except ValueError:
        pass
    raw = str(path)
    if raw not in keys:
        keys.append(raw)
    return keys


def check_file(health: FileHealth, keys: list[str], manifest: Manifest) -> tuple[list[str], str | None]:
    """Return (violations, reminder) for one measured file."""
    display_key = keys[0] if keys else "<unknown>"
    entry: Entry | None = None
    for key in keys:
        if key in manifest.exemptions:
            return [], None  # explicit exemption: skip entirely
        if key in manifest.baseline:
            entry = manifest.baseline[key]
            break

    violations: list[str] = []
    line_limit = entry.lines if entry is not None and entry.lines is not None else manifest.line_cap
    if health.lines > line_limit:
        if entry is not None and entry.lines is not None:
            violations.append(
                f"{display_key}: {health.lines} lines grew past baseline {entry.lines} "
                "(the ratchet is shrink-only; refactor, or hand-edit the manifest with a reason)"
            )
        else:
            violations.append(
                f"{display_key}: {health.lines} lines exceeds the {line_limit}-line cap; "
                "extract a cohesive module or record an explicit exemption in the baseline manifest"
            )

    cc_limit = entry.cc if entry is not None and entry.cc is not None else manifest.cc_cap
    if health.max_cc > cc_limit:
        where = f"function {health.worst_function}()" if health.worst_function else "a function"
        detail = ", ".join(f"{name}×{count}" for name, count in sorted(health.breakdown.items()))
        grew = entry is not None and entry.cc is not None
        violations.append(
            f"{display_key}: {where} has complexity {health.max_cc} > {cc_limit}"
            f" ({'grew past baseline' if grew else 'over the cap'}; {detail})"
        )

    reminder = None
    if entry is not None and not violations and health.lines <= manifest.line_cap and health.max_cc <= manifest.cc_cap:
        reminder = (
            f"{display_key}: now within the caps ({health.lines} lines, max complexity {health.max_cc}); "
            "run scripts/check_code_health.py --update-baseline to tighten or drop its entry"
        )
    return violations, reminder


def scan_files() -> list[Path]:
    files: list[Path] = []
    for root in SCAN_ROOTS:
        base = REPO_ROOT / root
        if base.is_dir():
            files.extend(sorted(p for p in base.rglob("*.py") if "__pycache__" not in p.parts))
    return files


def _plan_entry(
    key: str, health: FileHealth, entry: Entry | None, line_cap: int, cc_cap: int
) -> tuple[dict | None, str | None]:
    """Decide the manifest record for one file: (record, error).

    A record of None means "no entry" (within the caps or dropped). An error
    means the ratchet would have to move up, which is refused.
    """
    old_lines = entry.lines if entry is not None else None
    old_cc = entry.cc if entry is not None else None

    # Values are only kept while the file is over the corresponding cap; once
    # it drops under, the entry dimension is cleared (and dropped if both go).
    lines_value = None
    if health.lines > line_cap:
        if old_lines is not None and health.lines > old_lines:
            return (
                None,
                f"{key}: {health.lines} lines grew past baseline {old_lines}; --update-baseline may only shrink entries",
            )
        lines_value = health.lines if old_lines is None else min(old_lines, health.lines)
    if health.max_cc > cc_cap:
        if old_cc is not None and health.max_cc > old_cc:
            return (
                None,
                f"{key}: complexity {health.max_cc} grew past baseline {old_cc}; --update-baseline may only shrink entries",
            )
        cc_value = health.max_cc if old_cc is None else min(old_cc, health.max_cc)
    else:
        cc_value = None

    # A new entry for a file that is not yet baselined would defeat the gate
    # for brand-new oversized files; refuse and point at exemptions.
    if entry is None and (lines_value is not None or cc_value is not None):
        return None, (
            f"{key}: new oversized file ({health.lines} lines, max complexity {health.max_cc}); "
            "--update-baseline will not baseline it — refactor it, or record an explicit exemption "
            "in the manifest with a reason"
        )

    if lines_value is None and cc_value is None:
        return None, None
    record: dict = {}
    if lines_value is not None:
        record["lines"] = lines_value
    if cc_value is not None:
        record["cc"] = cc_value
    return record, None


def update_baseline(paths: list[Path], manifest_path: Path) -> int:
    """Rewrite the manifest, tightening or dropping entries; never raising them.

    Merge semantics: only the files named on the command line are
    recomputed; every other existing entry is preserved verbatim. A scoped
    invocation (the documented remedy after a single-file refactor) must not
    destroy the rest of the manifest — and it cannot be undone, because
    _plan_entry refuses to re-baseline a dropped entry.
    """
    manifest = load_manifest(manifest_path)
    raw = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    # Start from the on-disk baseline so entries for files not passed here
    # survive; a no-args invocation still recomputes every scanned file.
    updated: dict[str, dict] = dict(raw.get("baseline", {}))
    errors: list[str] = []
    changes: list[str] = []

    for path in paths:
        key = str(path.resolve().relative_to(REPO_ROOT)) if _under_root(path) else str(path)
        try:
            health = measure_file(path)
        except (SyntaxError, UnicodeDecodeError, ValueError) as exc:
            errors.append(f"{key}: cannot read/parse ({exc})")
            continue
        record, error = _plan_entry(key, health, manifest.baseline.get(key), manifest.line_cap, manifest.cc_cap)
        if error:
            errors.append(error)
            continue
        if record is None:
            if key in updated:
                del updated[key]
                changes.append(f"{key}: dropped entry (now within the caps)")
            continue
        updated[key] = record
        if key in manifest.baseline:
            changes.append(f"{key}: tightened to {record}")

    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        print(f"update-baseline aborted; manifest unchanged ({len(errors)} error(s)).", file=sys.stderr)
        return 1

    raw["baseline"] = dict(sorted(updated.items()))
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    for change in changes:
        print(change)
    print(
        f"baseline updated: {manifest_path} "
        f"({len(changes)} change(s); {len(updated)} entr{'y' if len(updated) == 1 else 'ies'} total)"
    )
    return 0


def _under_root(path: Path) -> bool:
    try:
        path.resolve().relative_to(REPO_ROOT)
        return True
    except ValueError:
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ratchet Python file size and function complexity (see #2442).")
    parser.add_argument("paths", nargs="*", type=Path, help="files to check (default: every .py under the scan roots)")
    parser.add_argument(
        "--baseline",
        type=Path,
        default=DEFAULT_BASELINE,
        help=f"ratchet manifest (default: {DEFAULT_BASELINE.relative_to(REPO_ROOT)})",
    )
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="tighten or drop entries after a refactor; refuses to raise one or baseline a new oversized file",
    )
    args = parser.parse_args(argv)

    paths = args.paths or scan_files()
    if args.update_baseline:
        return update_baseline(paths, args.baseline)

    manifest = load_manifest(args.baseline)
    violations: list[str] = []
    for path in paths:
        keys = candidate_keys(path)
        try:
            health = measure_file(path)
        except (SyntaxError, UnicodeDecodeError, ValueError) as exc:
            violations.append(f"{keys[0]}: cannot read/parse ({exc})")
            continue
        file_violations, reminder = check_file(health, keys, manifest)
        violations.extend(file_violations)
        if reminder:
            print(reminder)

    if violations:
        for violation in violations:
            print(violation, file=sys.stderr)
        print(f"{len(violations)} code-health violation(s); see scripts/check_code_health.py --help", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
