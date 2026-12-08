#!/usr/bin/env python3
"""Check that `async def` functions cannot reach a blocking call.

An `async def` that calls a blocking function directly never yields, so the whole
asyncio event loop stalls for the duration of that call: the HTTP server stops
answering, heartbeat and scheduler timers never fire, and SIGTERM goes unhandled
until the service manager gives up and SIGKILLs the process.

That is exactly what happened in issue #2216. `scavenger_env_exec` was declared
`async def` but its foreground path called `env_exec()` inline. `env_exec` lives
in a sibling module (`scavenger.py`) and bottoms out in `subprocess.run()` over
ssh. None of it looked wrong at the call site — the direct call was to a local
helper, not to subprocess. The daemon froze for up to 248s at a time, eleven
times in six hours, and two restarts were SIGKILLed because shutdown could not
run. A denylist of "don't call subprocess in async code" would not have caught it.

Since then the same bug class showed up outside skill tools: session listing
walked the archive with ``Path.iterdir``/``stat``, ntfy built an
``httpx.AsyncClient`` (and its synchronous SSL setup) per delivery, telemetry
rotated full JSONL files inline, and vault helpers did ``rglob`` scans on the
loop. Issue #2328 widened this gate to scan the daemon's core modules, use
explicit blocking leaves for those primitives, and resolve imports across the
package instead of only within one skill directory.

So this gate resolves the module's call graph across imports and flags an async
function that can reach a known blocking leaf, directly or through helpers. It
parses with `ast`, so a docstring or comment mentioning `subprocess` is not
flagged. Calls to the callable argument of ``asyncio.to_thread(...)`` are off
the loop and are deliberately not followed; neither are nested sync helpers
passed to ``to_thread``.

Remedy: keep the blocking work off the loop.

    proc = await asyncio.to_thread(env_exec, fleet, res, command)

This is a heuristic, not a proof. It cannot follow dynamic dispatch, aliased
callables stored in variables, or calls through `getattr`. False negatives are
expected; it raises the floor rather than establishing absence.

Run via: make check-async-blocking (part of `make check`, so CI gates it).
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ROOTS = [
    REPO_ROOT / "src" / "decafclaw",
    REPO_ROOT / "contrib" / "skills",
]
SCAN_ROOTS = ROOTS

# Leaf calls that block the thread they run on.
BLOCKING_QUALIFIED = {
    "subprocess.run",
    "subprocess.Popen",
    "subprocess.call",
    "subprocess.check_output",
    "subprocess.check_call",
    "os.system",
    "os.popen",
    "os.walk",
    "time.sleep",
    "sqlite3.connect",
    "requests.get",
    "requests.post",
    "requests.put",
    "requests.delete",
    "requests.patch",
    "requests.request",
    "httpx.get",
    "httpx.post",
    "httpx.put",
    "httpx.delete",
    "httpx.patch",
    "httpx.request",
    "httpx.Client",
    "httpx.stream",
    "urllib.request.urlopen",
    "socket.create_connection",
    "http.client.HTTPConnection",
}
BLOCKING_SIMPLE = {
    "urlopen",
    "urlretrieve",
    "rglob",
    "rotate_if_needed",
    "resolve_page",
    "collect_all_tags",
    "search_similar_sync",
    "search_fts_sync",
    "discover_child_convs",
}

# Calls whose first argument is a sync helper handed to a worker thread.
OFFLOAD_SIMPLE = {"to_thread", "run_in_executor"}
OFFLOAD_QUALIFIED = {"asyncio.to_thread", "anyio.to_thread.run_sync", "loop.run_in_executor"}

REMEDIATION = "offload it with `await asyncio.to_thread(...)`; see #2216"


@dataclass(frozen=True)
class ImportRef:
    """One name bound by an import in a module."""

    module: str
    name: str | None
    level: int


def qualified_name(node: ast.AST) -> str | None:
    """Return a dotted name for a Name/Attribute chain, else None."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def is_blocking_leaf(raw: str) -> bool:
    if raw in BLOCKING_QUALIFIED:
        return True
    base = raw.rsplit(".", 1)[-1]
    return base in BLOCKING_SIMPLE


def is_offload_call(raw: str) -> bool:
    return raw in OFFLOAD_QUALIFIED or raw.rsplit(".", 1)[-1] in OFFLOAD_SIMPLE


def _imported_qualified(raw: str, module: Module) -> str | None:
    """Expand an imported alias to its source name, e.g. ``get`` -> ``httpx.get``."""
    head, _, rest = raw.partition(".")
    ref = module.imports.get(head)
    if ref is None or ref.level != 0:
        return None
    if ref.name is None:
        # `import httpx as hx` / `import os` binds a module: rewrite the head.
        return f"{ref.module}.{rest}" if rest else ref.module
    return f"{ref.module}.{ref.name}" if not rest else f"{ref.module}.{ref.name}.{rest}"


def blocking_leaf_name(raw: str, module: Module) -> str | None:
    """Return the offending leaf name, expanding import aliases, else None."""
    if is_blocking_leaf(raw):
        return raw
    imported = _imported_qualified(raw, module)
    if imported is not None and (imported in BLOCKING_QUALIFIED or imported.rsplit(".", 1)[-1] in BLOCKING_SIMPLE):
        return imported
    return None


def is_blocking_call(raw: str, module: Module) -> bool:
    """Whether a call made from ``module`` reaches a known blocking leaf."""
    return blocking_leaf_name(raw, module) is not None


def _offload_target(raw: str, module: Module) -> str | None:
    """Return the offload primitive this call refers to, if any."""
    if is_offload_call(raw):
        return raw
    imported = _imported_qualified(raw, module)
    if imported is not None and is_offload_call(imported):
        return imported
    return None


class _CallCollector(ast.NodeVisitor):
    """Collect calls executed by one function body.

    Nested function/class bodies are collected separately (or not at all, for
    sync helpers) rather than attributed to the enclosing async function. The
    callable argument of ``asyncio.to_thread`` is evaluated in a worker thread,
    so calls nested inside a lambda there are not on the event loop either.
    """

    def __init__(self, module: Module | None = None) -> None:
        self.module = module
        self.calls: list[tuple[str, int]] = []

    def visit_Call(self, node: ast.Call) -> None:
        raw = qualified_name(node.func)
        offload = _offload_target(raw, self.module) if raw and self.module is not None else None
        if offload is not None:
            # run_in_executor(executor, func, ...) puts the callable second;
            # to_thread(func, ...) and run_sync(func, ...) put it first.
            callable_index = 1 if offload.rsplit(".", 1)[-1] == "run_in_executor" else 0
            for index, arg in enumerate(node.args):
                # A callable Name/Attribute has no call to follow; a lambda body
                # runs in the worker thread. Any other expression is evaluated
                # on the loop before the offload.
                if index == callable_index and isinstance(arg, (ast.Attribute, ast.Name, ast.Lambda)):
                    continue
                self.visit(arg)
            for keyword in node.keywords:
                self.visit(keyword.value)
            return
        if raw:
            self.calls.append((raw, node.lineno))
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        # Nested sync helpers are registered as their own functions. Do not
        # attribute their calls to the enclosing async body.
        return

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        return

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        return


class Module:
    """One parsed .py file: its functions, their calls, and its imports."""

    def __init__(self, path: Path, key: str | None = None, module_name: str | None = None) -> None:
        self.path = path
        self.is_package = path.name == "__init__.py"
        self.key = key or (module_name if module_name is not None else path.stem)
        self.module_name = module_name if module_name is not None else self.key
        self.functions: dict[str, ast.AsyncFunctionDef | ast.FunctionDef] = {}
        self.calls: dict[str, list[tuple[str, int]]] = {}
        self.imports: dict[str, ImportRef] = {}
        self.parse_error: str | None = None
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError as exc:
            self.parse_error = f"{path}:{exc.lineno}: cannot parse ({exc.msg})"
            return

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    self.imports[alias.asname or alias.name] = ImportRef(
                        module=node.module or "",
                        name=alias.name,
                        level=node.level,
                    )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    local = alias.asname or alias.name.split(".", 1)[0]
                    # With an alias the whole dotted path is bound; without one
                    # only the first segment is, and attribute access extends it.
                    self.imports[local] = ImportRef(
                        module=alias.name if alias.asname else local,
                        name=None,
                        level=0,
                    )
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.functions[node.name] = node
                collector = _CallCollector(self)
                for statement in node.body:
                    collector.visit(statement)
                self.calls[node.name] = collector.calls


class Program:
    """All parsed modules in a scan, keyed by a unique module key."""

    def __init__(self, modules: list[Module]) -> None:
        self.modules: dict[str, Module] = {module.key: module for module in modules}
        self.by_name: dict[str, set[str]] = {}
        self.by_short_name: dict[str, set[str]] = {}
        for module in modules:
            self.by_name.setdefault(module.module_name, set()).add(module.key)
            # Short-name aliases make explicit-file invocations and temp-dir
            # fixtures resolve imports the way the old per-directory units did.
            self.by_short_name.setdefault(module.key.rsplit(".", 1)[-1], set()).add(module.key)

    def lookup(self, name: str) -> str | None:
        matches = self.by_name.get(name)
        if matches and len(matches) == 1:
            return next(iter(matches))
        tail = name.rsplit(".", 1)[-1]
        for index in (self.by_name, self.by_short_name):
            matches = index.get(tail)
            if matches and len(matches) == 1:
                return next(iter(matches))
        return None


def _repo_module_name(path: Path) -> str | None:
    try:
        rel = path.resolve().relative_to(REPO_ROOT)
    except ValueError:
        return None
    parts = list(rel.with_suffix("").parts)
    if not parts:
        return None
    if parts[0] == "src":
        parts = parts[1:]
    elif parts[0] != "contrib":
        return None
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def module_for_path(path: Path) -> Module:
    module_name = _repo_module_name(path)
    if module_name is None:
        # Explicit fixture files keep their stem as the importable name.
        module_name = path.parent.name if path.name == "__init__.py" else path.stem
        return Module(path, key=f"{path.parent}::{path.stem}", module_name=module_name)
    return Module(path, key=module_name, module_name=module_name)


def _imported_module(module: Module, ref: ImportRef) -> str:
    if ref.level == 0:
        return ref.module
    package = module.module_name.split(".")
    if not module.is_package:
        package = package[:-1]
    if ref.level > 1:
        package = package[: -(ref.level - 1)]
    if ref.module:
        package.extend(ref.module.split("."))
    return ".".join(part for part in package if part)


def _resolve_module_chain(base: str, attrs: list[str], program: Program) -> tuple[str, str] | None:
    """Resolve ``base.attr.attr`` to a function in a known module."""
    for index, attr in enumerate(attrs):
        candidate = ".".join([base, *attrs[:index]]) if index else base
        key = program.lookup(candidate)
        if key is None:
            continue
        target = program.modules[key]
        if attr in target.functions:
            return (key, attr)
    return None


def resolve(raw: str, module: Module, program: Program) -> tuple[str, str] | None:
    """Map a call target to (module_key, function_name) when it is known."""
    head, _, rest = raw.partition(".")
    attrs = rest.split(".") if rest else []

    if head in module.functions:
        return (module.key, head)

    ref = module.imports.get(head)
    if ref is None:
        return None

    base = _imported_module(module, ref)
    if ref.name is not None:
        key = program.lookup(base)
        if key is not None and ref.name in program.modules[key].functions:
            return (key, ref.name)
        submodule = f"{base}.{ref.name}" if base else ref.name
        found = _resolve_module_chain(submodule, attrs, program)
        if found is not None:
            return found
        return None

    return _resolve_module_chain(base, attrs, program)


def reaches_blocking(
    key: tuple[str, str],
    program: Program,
    memo: dict[tuple[str, str], bool],
    seen: frozenset[tuple[str, str]] = frozenset(),
) -> bool:
    if key in memo:
        return memo[key]
    if key in seen:  # recursion — assume clean; a real cycle will be caught elsewhere
        return False
    module = program.modules.get(key[0])
    if module is None:
        return False
    # An async callee is reached through `await`, which yields back to the loop;
    # that callee is scanned (and reported) on its own. Only synchronous helpers
    # run to completion inside the caller's current event-loop step.
    if isinstance(module.functions.get(key[1]), ast.AsyncFunctionDef):
        memo[key] = False
        return False
    for raw, _line in module.calls.get(key[1], []):
        if is_blocking_call(raw, module):
            memo[key] = True
            return True
        target = resolve(raw, module, program)
        if target and reaches_blocking(target, program, memo, seen | {key}):
            memo[key] = True
            return True
    memo[key] = False
    return False


def scan_modules(program: Program, keys: set[str] | None = None) -> list[str]:
    violations: list[str] = []
    memo: dict[tuple[str, str], bool] = {}
    selected = sorted(keys if keys is not None else program.modules)

    for key in selected:
        module = program.modules[key]
        if module.parse_error:
            violations.append(module.parse_error)
            continue
        for name, node in module.functions.items():
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            for raw, lineno in module.calls.get(name, []):
                offending = blocking_leaf_name(raw, module)
                if offending is None:
                    target = resolve(raw, module, program)
                    if target and reaches_blocking(target, program, memo):
                        offending = f"{raw}() -> {target[1]}()"
                if offending:
                    key_name = violation_key(module.path, lineno, name)
                    violations.append(
                        f"{key_name}::{module.path}:{lineno}: `{offending}` in `async def {name}` can block "
                        f"the event loop (freezes HTTP, heartbeat, scheduler, and shutdown). {REMEDIATION}"
                    )
    return violations


def scan_unit(py_files: list[Path]) -> list[str]:
    """Compatibility helper: scan exactly these files as one unit."""
    program = Program([module_for_path(path) for path in py_files])
    return scan_modules(program)


def _default_files() -> list[Path]:
    files: list[Path] = []
    for root in ROOTS:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.py")):
            if "__pycache__" in path.parts or path.name.startswith("test_"):
                continue
            files.append(path)
    return files


def load_baseline() -> set[str]:
    """Known, reviewed violations carried in the baseline file.

    They predate this gate and are not hidden: `--show-baseline` lists them.
    Anything NOT in the baseline is a new instance and fails the build.
    """
    path = REPO_ROOT / "scripts" / "check_async_blocking_baseline.txt"
    if not path.is_file():
        return set()
    keys: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            keys.add(line)
    return keys


def violation_key(path: Path, lineno: int, name: str) -> str:
    rel = path.relative_to(REPO_ROOT) if path.is_relative_to(REPO_ROOT) else path
    return f"{rel}:{name}"


def main(argv: list[str]) -> int:
    show_baseline = "--show-baseline" in argv
    args = [arg for arg in argv if arg != "--show-baseline"]

    default_files = _default_files()
    if args:
        targets = [Path(arg).resolve() for arg in args]
        files = list(default_files)
        seen = {path.resolve() for path in files}
        for path in targets:
            if path.resolve() not in seen:
                files.append(path)
                seen.add(path.resolve())
        target_keys = {module_for_path(path).key for path in targets}
    else:
        files = default_files
        target_keys = None

    program = Program([module_for_path(path) for path in files])
    violations = scan_modules(program, target_keys)

    baseline = load_baseline()
    new: list[str] = []
    known: list[str] = []
    for violation in violations:
        (known if violation.split("::", 1)[0] in baseline else new).append(violation)

    scanned = len(target_keys) if target_keys is not None else len(program.modules)

    if show_baseline:
        for violation in known:
            print(f"  (baseline) {violation}")
    if new:
        print(f"async blocking check FAILED — {len(new)} new violation(s):", file=sys.stderr)
        for violation in new:
            print(f"  {violation.split('::', 1)[-1]}", file=sys.stderr)
        if known:
            print(
                f"  ({len(known)} pre-existing baseline violation(s) not re-reported; --show-baseline to list)",
                file=sys.stderr,
            )
        return 1
    print(
        f"async blocking check: OK — {scanned} module(s) scanned, "
        f"no new blocking call reachable from `async def` ({len(known)} baselined)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
