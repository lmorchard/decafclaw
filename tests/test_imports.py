"""Import smoke tests — verify all modules load without errors."""

import ast
import importlib
import pathlib

import pytest

_TOOLS_DIR = pathlib.Path(__file__).resolve().parent.parent / "src" / "decafclaw" / "tools"


def _module_level_tool_imports(path: pathlib.Path) -> set[str]:
    """Resolve a module's *module-level* imports that point into the tools package.

    Function-level imports are intentionally ignored: they exist to break
    cycles that are not this test's concern. What must stay acyclic is the
    import graph the package builds while loading, because that is where a
    cycle surfaces as a partially initialized module at import time (#1339).
    """
    deps: set[str] = set()
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.level:
            if node.level == 1:
                base = "decafclaw.tools"
            elif node.level == 2:
                base = "decafclaw"
            else:
                continue
            target = f"{base}.{node.module}" if node.module else base
            if target == "decafclaw.tools" or target.startswith("decafclaw.tools."):
                deps.add(target)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "decafclaw.tools" or alias.name.startswith("decafclaw.tools."):
                    deps.add(alias.name)
    return deps


def _tools_import_graph() -> dict[str, set[str]]:
    graph: dict[str, set[str]] = {}
    for path in sorted(_TOOLS_DIR.glob("*.py")):
        module = "decafclaw.tools" if path.name == "__init__.py" else f"decafclaw.tools.{path.stem}"
        graph[module] = _module_level_tool_imports(path)
    return graph


def test_tools_package_has_no_module_level_import_cycles():
    """Break the `tools/__init__ ↔ skill_tools ↔ tool_registry ↔ search_tools` cycle.

    Module boundaries must make the tools package load in one pass. A
    reintroduced module-level back-edge (for example, having `skill_tools`
    import the package root to read ``TOOL_DEFINITIONS``) fails here with the
    cycle path instead of only failing when some import order happens to hit
    a partially initialized module.
    """
    graph = _tools_import_graph()
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(module: str, stack: list[str]) -> None:
        if module in visiting:
            cycle = stack[stack.index(module) :] + [module]
            pytest.fail("Module-level import cycle in decafclaw.tools: " + " -> ".join(cycle))
        if module in visited:
            return
        visiting.add(module)
        for dep in sorted(graph.get(module, ())):
            visit(dep, [*stack, module])
        visiting.remove(module)
        visited.add(module)

    for module in sorted(graph):
        visit(module, [])


@pytest.mark.parametrize("filename", ["__init__.py", "skill_tools.py", "tool_registry.py"])
def test_no_deferred_aggregate_tool_imports(filename):
    """The registry aggregate must be imported through its leaf module.

    `skill_tools` and `tool_registry` used to reach back into the tools
    package (``from . import TOOL_DEFINITIONS``) inside functions. Reading the
    per-module sources directly (``tool_sources`` / ``native_tools``) removes
    those cycle-breaking imports for good.
    """
    tree = ast.parse((_TOOLS_DIR / filename).read_text(encoding="utf-8"))
    aggregate = {"TOOLS", "TOOL_DEFINITIONS", "SEARCH_TOOLS"}
    offenders = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module is None:
            named = {alias.name for alias in node.names} & aggregate
            if named:
                offenders.append(f"line {node.lineno}: from . import {', '.join(sorted(named))}")
    assert not offenders, f"{filename} still defers aggregate tool imports: {offenders}"


@pytest.mark.parametrize(
    ("module", "symbol"),
    [
        ("decafclaw.events", "EventBus"),
        ("decafclaw.context", "Context"),
        ("decafclaw.agent", "run_agent_turn"),
        ("decafclaw.tools", "execute_tool"),
        ("decafclaw.llm", "call_llm"),
        ("decafclaw.llm", "call_llm_streaming"),
        ("decafclaw.skills.vault.tools", "TOOLS"),
        ("decafclaw.archive", "append_message"),
        ("decafclaw.compaction", "compact_history"),
        ("decafclaw.compaction.decisions", "format_slice"),
        ("decafclaw.compaction.cleanup", "clear_old_tool_results"),
        ("decafclaw.mattermost", "ConversationDisplay"),
    ],
)
def test_module_imports(module, symbol):
    imported = importlib.import_module(module)
    assert getattr(imported, symbol) is not None


def test_tool_registries_are_not_empty():
    from decafclaw.skills.vault.tools import TOOL_DEFINITIONS as VAULT_DEFINITIONS
    from decafclaw.skills.vault.tools import TOOLS as VAULT_TOOLS
    from decafclaw.tools import TOOL_DEFINITIONS

    assert TOOL_DEFINITIONS
    assert VAULT_TOOLS
    assert VAULT_DEFINITIONS


def test_import_mattermost_client_methods():
    """Verify MattermostClient has all expected methods (catches class boundary issues)."""
    from decafclaw.mattermost import MattermostClient

    assert hasattr(MattermostClient, "run")
    assert hasattr(MattermostClient, "send")
    assert hasattr(MattermostClient, "close")
    assert hasattr(MattermostClient, "_make_heartbeat_cycle")
    assert hasattr(MattermostClient, "_resolve_heartbeat_channel")
    assert hasattr(MattermostClient, "_poll_confirmation_manager")
