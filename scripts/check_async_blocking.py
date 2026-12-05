#!/usr/bin/env python3
"""Check that `async def` functions in skill tool modules cannot reach a blocking call.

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

So this gate resolves the module's own call graph across the sibling `.py` files
in the same skill directory and flags an async function that can reach a known
blocking leaf, directly or through local helpers. It parses with `ast`, so a
docstring or comment mentioning `subprocess` is not flagged.

Remedy: keep the blocking work off the loop.

    proc = await asyncio.to_thread(env_exec, fleet, res, command)

This is a heuristic, not a proof. It cannot follow dynamic dispatch, aliased
callables stored in variables, or calls through `getattr`. False negatives are
expected; it raises the floor rather than establishing absence.

Run via: make check-async-blocking (part of `make check`, so CI gates it).
"""

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ROOTS = [
    REPO_ROOT / "src" / "decafclaw" / "skills",
    REPO_ROOT / "contrib" / "skills",
]

# Leaf calls that block the thread they run on.
BLOCKING_QUALIFIED = {
    "subprocess.run",
    "subprocess.Popen",
    "subprocess.call",
    "subprocess.check_output",
    "subprocess.check_call",
    "os.system",
    "os.popen",
    "time.sleep",
    "requests.get",
    "requests.post",
    "requests.put",
    "requests.delete",
    "requests.patch",
    "requests.request",
    "urllib.request.urlopen",
    "socket.create_connection",
    "http.client.HTTPConnection",
}
BLOCKING_SIMPLE = {"urlopen", "urlretrieve"}

REMEDIATION = "offload it with `await asyncio.to_thread(...)`; see #2216"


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


class Module:
    """One parsed .py file: its functions, their calls, and its imports."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.key = path.stem
        self.functions: dict[str, ast.AsyncFunctionDef | ast.FunctionDef] = {}
        self.calls: dict[str, list[tuple[str, int]]] = {}
        self.imports: dict[str, tuple[str, str]] = {}
        self.parse_error: str | None = None
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError as exc:
            self.parse_error = f"{path}:{exc.lineno}: cannot parse ({exc.msg})"
            return
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                for alias in node.names:
                    self.imports[alias.asname or alias.name] = (node.module.rsplit(".", 1)[-1], alias.name)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.functions[node.name] = node
                found: list[tuple[str, int]] = []
                for inner in ast.walk(node):
                    if isinstance(inner, ast.Call):
                        raw = qualified_name(inner.func)
                        if raw:
                            found.append((raw, inner.lineno))
                self.calls[node.name] = found


def resolve(raw: str, module: Module, unit: dict[str, Module]) -> tuple[str, str] | None:
    """Map a call target to (module_key, function_name) within this unit, if local."""
    head = raw.split(".", 1)[0]
    if head in module.functions:
        return (module.key, head)
    if head in module.imports:
        origin_module, origin_name = module.imports[head]
        if origin_module in unit and origin_name in unit[origin_module].functions:
            return (origin_module, origin_name)
    return None


def reaches_blocking(
    key: tuple[str, str],
    unit: dict[str, Module],
    memo: dict[tuple[str, str], bool],
    seen: frozenset[tuple[str, str]] = frozenset(),
) -> bool:
    if key in memo:
        return memo[key]
    if key in seen:  # recursion — assume clean; a real cycle will be caught elsewhere
        return False
    module = unit.get(key[0])
    if module is None:
        return False
    for raw, _line in module.calls.get(key[1], []):
        if is_blocking_leaf(raw):
            memo[key] = True
            return True
        target = resolve(raw, module, unit)
        if target and reaches_blocking(target, unit, memo, seen | {key}):
            memo[key] = True
            return True
    memo[key] = False
    return False


def scan_unit(py_files: list[Path]) -> list[str]:
    unit = {p.stem: Module(p) for p in py_files}
    violations: list[str] = []
    memo: dict[tuple[str, str], bool] = {}

    for module in unit.values():
        if module.parse_error:
            violations.append(module.parse_error)
            continue
        for name, node in module.functions.items():
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            for raw, lineno in module.calls.get(name, []):
                offending = raw if is_blocking_leaf(raw) else None
                if offending is None:
                    target = resolve(raw, module, unit)
                    if target and reaches_blocking(target, unit, memo):
                        offending = f"{raw}() -> {target[1]}()"
                if offending:
                    key = violation_key(module.path, lineno, name)
                    violations.append(
                        f"{key}::{module.path}:{lineno}: `{offending}` in `async def {name}` can block "
                        f"the event loop (freezes HTTP, heartbeat, scheduler, and shutdown). {REMEDIATION}"
                    )
    return violations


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
    def siblings(directory: Path) -> list[Path]:
        # Test modules are excluded: their async test bodies legitimately call
        # blocking fixtures, and they never run on the daemon's event loop.
        return sorted(p for p in directory.glob("*.py") if not p.name.startswith("test_"))

    if argv:
        groups: dict[Path, list[Path]] = {}
        for arg in argv:
            path = Path(arg).resolve()
            groups.setdefault(path.parent, []).append(path)
        units = [sorted(files) for files in groups.values()]
    else:
        units = []
        for root in ROOTS:
            if not root.is_dir():
                continue
            for tools_path in sorted(root.rglob("tools.py")):
                units.append(siblings(tools_path.parent))

    violations: list[str] = []
    scanned = 0
    for files in units:
        scanned += len(files)
        violations.extend(scan_unit(files))

    show_baseline = "--show-baseline" in argv
    baseline = load_baseline()
    new: list[str] = []
    known: list[str] = []
    for violation in violations:
        (known if violation.split("::", 1)[0] in baseline else new).append(violation)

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
