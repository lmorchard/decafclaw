"""``_skill_def_cache`` must be bound to the config object, not its address.

The cache is keyed by ``id(config)`` — a value that is only unique among
*live* objects. CPython reuses the address of a freed Config, so a later
Config can land on an address whose cache entry was computed for a
different (now dead) config and be served its stale tool definitions.

That is exactly how the stock-surface determinism guard (#2441) failed in
CI for PR #2599: two hermetic ``build_stock_surface()`` renders in one
process diverged (39 active/127 deferred vs 38/61) because one render hit
a stale entry left by an earlier test in the same xdist worker.

The entries carry a weakref to their config and are honored only while
that config is still the same live object; a stale entry is dropped and
recomputed.
"""

import gc

from decafclaw.config import Config
from decafclaw.context import Context
from decafclaw.events import EventBus
from decafclaw.skills import SkillInfo
from decafclaw.tool_definitions import _preloaded_skill_defs, _skill_def_cache


def _planted_skill(tmp_path, name: str, tool: str) -> SkillInfo:
    """A bundled-tier skill whose tools.py exports exactly one tool def."""
    skill_dir = tmp_path / name
    skill_dir.mkdir()
    (skill_dir / "tools.py").write_text(
        "TOOLS = {}\n"
        "TOOL_DEFINITIONS = [{'type': 'function', 'function': {"
        f"'name': {tool!r}, 'description': 'planted tool', "
        "'parameters': {'type': 'object', 'properties': {}}} }]\n"
    )
    return SkillInfo(
        name=name,
        description="",
        location=skill_dir,
        trust_tier="bundled",
        has_native_tools=True,
    )


def _names(defs) -> set:
    return {td.get("function", {}).get("name") for td in defs if isinstance(td, dict)}


def _ctx(config) -> Context:
    return Context(config=config, event_bus=EventBus())


def test_cached_skill_defs_are_served_to_their_own_config(tmp_path):
    """Positive control — the cache still avoids re-executing tools.py."""
    cfg = Config()
    cfg.discovered_skills = [_planted_skill(tmp_path, "one", "tool_one")]
    defs1 = _preloaded_skill_defs(_ctx(cfg))
    defs2 = _preloaded_skill_defs(_ctx(cfg))
    assert _names(defs2) == {"tool_one"}
    assert defs2 is defs1, "the same config must get the cached list, not a recompute"


def test_cached_skill_defs_do_not_follow_a_reused_config_address(tmp_path):
    """A stale entry must not be served to a different config at the same id().

    Simulates the allocator reusing a freed Config's address: the entry
    computed for the dead config is transplanted under the new config's
    id, exactly the state CPython produces when ``id()`` collides. The
    lookup must reject it and recompute from the requesting config's own
    ``discovered_skills``.
    """
    cfg1 = Config()
    cfg1.discovered_skills = [_planted_skill(tmp_path, "one", "tool_one")]
    defs1 = _preloaded_skill_defs(_ctx(cfg1))
    assert _names(defs1) == {"tool_one"}
    assert id(cfg1) in _skill_def_cache

    entry = _skill_def_cache.pop(id(cfg1))
    del cfg1
    gc.collect()

    cfg2 = Config()
    cfg2.discovered_skills = [_planted_skill(tmp_path, "two", "tool_two")]
    _skill_def_cache[id(cfg2)] = entry

    defs2 = _preloaded_skill_defs(_ctx(cfg2))
    assert _names(defs2) == {"tool_two"}, (
        "a cache entry computed for a dead config was served to a different "
        "config at a reused id() — stale tool definitions leak across configs"
    )
