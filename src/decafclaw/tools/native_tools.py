"""Import a skill's native ``tools.py`` module.

Kept separate from ``skill_tools`` so consumers that only load/inspect skill
tools — the tool registry, tool-definition assembly, discovery, and the eval
loadout — can import the loader at module level without pulling in the skill
activation machinery and closing the ``tools/__init__`` ↔ ``skill_tools``
cycle (#1339).
"""

import importlib.util
import sys
import weakref
from pathlib import Path


class SkillContractError(Exception):
    """A skill's tools.py exports don't match the native-tool contract.

    Raised at load time so the failure names the contract instead of
    surfacing downstream as an opaque `dict.update()` TypeError (#675).
    """


def check_tools_contract(module) -> list[str]:
    """Return contract violations in a skill's imported tools.py module.

    The loader requires `TOOLS` to be a dict mapping tool name -> callable
    and `TOOL_DEFINITIONS` to be a list of OpenAI function schemas; a skill
    exporting only `get_tools(ctx)` has neither and is fine. Both an empty
    list of problems and the absence of the exports mean "no violations".

    Shared by `skill_validate` (reports them as a check) and
    `_load_native_tools` (raises), so the validator can never green-light a
    skill the loader will reject.
    """
    problems: list[str] = []

    tools = getattr(module, "TOOLS", None)
    if tools is not None:
        if not isinstance(tools, dict):
            problems.append(
                "TOOLS must be a dict mapping tool name -> function "
                f"(e.g. {{'my_tool': my_tool}}), got {type(tools).__name__}"
            )
        else:
            for key, value in tools.items():
                if not isinstance(key, str):
                    problems.append(f"TOOLS keys must be str tool names, got {type(key).__name__}")
                elif not callable(value):
                    problems.append(f"TOOLS[{key!r}] must be callable, got {type(value).__name__}")

    tool_defs = getattr(module, "TOOL_DEFINITIONS", None)
    if tool_defs is not None:
        if not isinstance(tool_defs, list | tuple):
            problems.append(
                "TOOL_DEFINITIONS must be a list of function schemas "
                "(e.g. [{'type': 'function', 'function': {'name': 'my_tool'}}]), "
                f"got {type(tool_defs).__name__}"
            )
        else:
            for i, td in enumerate(tool_defs):
                if not isinstance(td, dict):
                    problems.append(f"TOOL_DEFINITIONS[{i}] must be a dict, got {type(td).__name__}")
                    continue
                fn = td.get("function")
                if not isinstance(fn, dict) or not isinstance(fn.get("name"), str) or not fn["name"]:
                    problems.append(f"TOOL_DEFINITIONS[{i}] needs a non-empty function.name string")

    return problems


def _import_tools_module(module_name: str, tools_path: Path):
    """Import a skill's tools.py from source, bypassing the bytecode cache.

    Skill modules are edited live and re-imported in-process, which is
    exactly the workload CPython's bytecode cache handles badly: a cached
    .pyc is validated against the source's size and its mtime *truncated to
    whole seconds*, so an edit that keeps the file the same size and lands
    in the same second as the previous import re-executes the STALE
    bytecode. The edit then appears to have had no effect at all — a
    symptom indistinguishable from a reload that never ran, and one that
    sends the author looking for the bug in code that isn't executing.

    Compiling the source ourselves takes the cache out of the picture. It
    also stops littering the agent-writable workspace with `__pycache__`
    directories, which the agent cannot remove with `workspace_delete`.
    """
    spec = importlib.util.spec_from_file_location(module_name, tools_path)
    if spec is None:
        raise ImportError(f"Could not load module spec for {tools_path}")
    module = importlib.util.module_from_spec(spec)
    had_module = module_name in sys.modules
    prev_module = sys.modules.get(module_name)
    sys.modules[module_name] = module
    try:
        code = compile(tools_path.read_text(), str(tools_path), "exec")
        exec(code, module.__dict__)  # noqa: S102 — skill tools are trusted code by placement
    except Exception:
        if had_module and prev_module is not None:
            sys.modules[module_name] = prev_module
        else:
            sys.modules.pop(module_name, None)
        raise
    return module


def _load_native_tools(skill_info) -> tuple[dict, list, object]:
    """Import tools.py from a skill directory and return (TOOLS, TOOL_DEFINITIONS, module).

    If the module exports a get_tools(ctx) function, it can be retrieved
    via getattr(module, "get_tools", None) by the caller.
    """
    tools_loc = skill_info.tools_location or skill_info.location
    tools_path = tools_loc / "tools.py"
    if not tools_path.exists():
        raise RuntimeError(f"Skill {skill_info.name} has native tools but {tools_path} does not exist")
    module = _import_tools_module(f"decafclaw_skill_{skill_info.name}", tools_path)

    # Reject wrong-shaped exports here rather than letting them surface
    # downstream as `cannot convert dictionary update sequence element #0`
    # from ctx.tools.extra.update() or `'str' object has no attribute 'get'`
    # from a consumer iterating TOOL_DEFINITIONS (#675). Callers that
    # already guard _load_native_tools (activation, build_skill_tool_owners)
    # get an actionable message and skip the skill instead of crashing.
    problems = check_tools_contract(module)
    if problems:
        raise SkillContractError(
            f"{tools_path} does not match the native-tool contract "
            f"(TOOLS: dict[str, callable], TOOL_DEFINITIONS: list of function "
            f"schemas) — {'; '.join(problems)}"
        )

    tools = getattr(module, "TOOLS", {})
    tool_defs = getattr(module, "TOOL_DEFINITIONS", [])
    return tools, tool_defs, module


def skill_tool_names(skill_info) -> set[str]:
    """The tool names a skill's ``tools.py`` provides, without activating it.

    Names come from both ``TOOLS`` keys and ``TOOL_DEFINITIONS`` entries,
    matching the registration bookkeeping in ``_register_skill_tools``.
    Callers that need to resolve a profile's declared tool set use this to
    see what a pinned skill can supply.
    """
    tools, tool_defs, _ = _load_native_tools(skill_info)
    declared = {td.get("function", {}).get("name") for td in tool_defs}
    return set(tools) | {name for name in declared if name}


# Cache preloaded skill definitions by config id, avoiding Config mutation.
# Cleared by `invalidate_skill_cache` after `refresh_skills`. Lives here so
# `skill_tools` can invalidate it without importing `tool_definitions` (the
# cycle-breaking boundary, #1339).
#
# Each entry pairs the cached list with a weak reference to the Config it
# was built for. The key is a memory address, and a collected Config frees
# its address for a later Config to reuse; without the weakref guard the
# stale entry would be served to an unrelated live config (#2521 evidence:
# two hermetic prompt-surface renders in one process disagreed under a
# full-suite run because the first hit such a stale entry).
_skill_def_cache: dict[int, tuple[weakref.ReferenceType, list]] = {}


def cached_skill_defs(config) -> list | None:
    """This config's cached skill defs, or None when absent or stale.

    A stale entry — its Config was garbage-collected, so the address may
    now belong to a different Config — is dropped on sight, never served:
    the caller recomputes defs for the live config.
    """
    config_id = id(config)
    entry = _skill_def_cache.get(config_id)
    if entry is None:
        return None
    ref, cached = entry
    if ref() is config:
        return cached
    _skill_def_cache.pop(config_id, None)
    return None


def remember_skill_defs(config, defs: list) -> None:
    """Cache ``defs`` for ``config``, guarded by a weak reference to it."""
    _skill_def_cache[id(config)] = (weakref.ref(config), defs)


def invalidate_skill_cache(config) -> None:
    """Clear the cached skill definitions for a config. Call after refresh_skills."""
    _skill_def_cache.pop(id(config), None)
