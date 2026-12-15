"""Soundness of the preloaded-skill-definition cache (#2521 evidence).

``_skill_def_cache`` keys its entries by ``id(config)`` — a memory address.
A Config that is garbage-collected frees its address, and a later Config
can reuse it; a cache keyed only by the address then serves the dead
config's stale tool definitions. Under a full-suite run this made two
hermetic ``build_stock_surface()`` renders in one process disagree
(38/61 vs 39/127 active/deferred tools): the first render hit a stale
entry left by an unrelated test, the second recomputed.

Each entry therefore pairs the cached list with a weak reference to its
Config: an entry whose Config has been collected is dropped on sight,
never served.
"""

import gc

import pytest

from decafclaw.config import Config
from decafclaw.config_types import AgentConfig, ReflectionConfig
from decafclaw.context import Context
from decafclaw.events import EventBus
from decafclaw.skills import discover_skills
from decafclaw.tool_definitions import _preloaded_skill_defs
from decafclaw.tools import native_tools


def _primed_config(tmp_path, agent_id: str) -> Config:
    config = Config(
        agent=AgentConfig(data_home=str(tmp_path), id=agent_id, user_id="t"),
        reflection=ReflectionConfig(enabled=False),
    )
    config.discovered_skills = discover_skills(config)
    return config


def _ctx(config: Config) -> Context:
    context: Context = Context(config=config, event_bus=EventBus(), context_id=f"cache-{id(config)}")
    context.conv_id = "cache-conv"
    return context


@pytest.fixture(autouse=True)
def _clean_cache():
    native_tools._skill_def_cache.clear()
    yield
    native_tools._skill_def_cache.clear()


def test_live_config_still_hits_the_cache(tmp_path):
    """The cache keeps its purpose: a live config is served its own list."""
    config = _primed_config(tmp_path, "agent-live")
    first = _preloaded_skill_defs(_ctx(config))
    assert first, "bundled skill tools should preload"
    assert _preloaded_skill_defs(_ctx(config)) is first


def test_stale_entry_is_dropped_not_served(tmp_path):
    """The exact state address reuse produces: a collected config's entry
    sitting under a live config's id. Its defs must never be served — the
    lookup drops the entry and recomputes for the live config."""
    config_a = _primed_config(tmp_path, "agent-a")
    defs_a = _preloaded_skill_defs(_ctx(config_a))
    assert defs_a, "primed the cache with skill defs"
    freed_id = id(config_a)

    del config_a
    gc.collect()

    # Move the now-stale entry under a live config's id — what the
    # allocator does when a new Config reuses the freed address — and
    # assert the lookup never serves it.
    config_b = _primed_config(tmp_path, "agent-b")
    native_tools._skill_def_cache[id(config_b)] = native_tools._skill_def_cache.pop(freed_id)

    served = _preloaded_skill_defs(_ctx(config_b))
    assert served is not defs_a, "stale defs were served to the new config"
    assert served, "the new config's own defs were computed"
