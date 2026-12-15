"""Tests for tool registry — priority classification, token estimation, catalog."""

import gc
import logging
import weakref
from pathlib import Path

from decafclaw.skills import SkillInfo
from decafclaw.tools import TOOL_DEFINITIONS
from decafclaw.tools.tool_registry import (
    SUMMARY_MAX_CHARS,
    Priority,
    add_fetched_tools,
    build_deferred_list_text,
    build_mcp_catalog_text,
    build_tool_guidance_text,
    classify_tools,
    estimate_tool_tokens,
    get_active_floor,
    get_critical_names,
    get_description,
    get_fetched_tools,
    get_priority,
    get_tool_promotions,
    get_tool_summary,
    normalize_deferred_description,
    order_tools_by_promotions,
    record_active_floor,
    record_tool_promotions,
)


def _make_tool_def(name, description="A tool.", params=None, priority=None, prompt_guidelines=None):
    td = {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": params or {"type": "object", "properties": {}},
        },
    }
    if priority is not None:
        td["priority"] = priority
    if prompt_guidelines is not None:
        td["prompt_guidelines"] = prompt_guidelines
    return td


# -- Token estimation ---------------------------------------------------------


class TestEstimateToolTokens:
    def test_empty(self):
        assert estimate_tool_tokens([]) == 0

    def test_single_tool(self):
        td = _make_tool_def("test")
        tokens = estimate_tool_tokens([td])
        assert tokens > 0

    def test_proportional(self):
        small = _make_tool_def("s", "short")
        big = _make_tool_def("b", "a" * 400)
        assert estimate_tool_tokens([big]) > estimate_tool_tokens([small])

    def test_summary_not_counted(self):
        """Catalogue-only metadata never inflates the schema budget."""
        td = _make_tool_def("t", "short")
        before = estimate_tool_tokens([td])
        td["summary"] = "x" * SUMMARY_MAX_CHARS
        assert estimate_tool_tokens([td]) == before


# -- get_critical_names (env override + always-loaded skill tools) -------


class TestGetCriticalNames:
    def test_default_empty(self, config):
        """With no env override and no always-loaded skills, returns empty set."""
        config.agent.critical_tools = []
        names = get_critical_names(config)
        assert names == set()

    def test_env_override(self, config):
        config.agent.critical_tools = ["my_custom_tool", "another_one"]
        names = get_critical_names(config)
        assert "my_custom_tool" in names
        assert "another_one" in names


# -- get_priority -------------------------------------------------------------


class TestGetPriority:
    def test_declared_priority_respected(self, config):
        td = _make_tool_def("custom", priority="low")
        assert get_priority(td, config, set()) == "low"

    def test_declared_priority_critical(self, config):
        td = _make_tool_def("custom", priority="critical")
        assert get_priority(td, config, set()) == "critical"

    def test_force_critical_overrides_declaration(self, config):
        """Env override / activation forces critical even if tool declared low."""
        td = _make_tool_def("custom", priority="low")
        assert get_priority(td, config, {"custom"}) == "critical"

    def test_default_normal(self, config):
        """Undeclared tools default to normal (e.g. MCP tools)."""
        td = _make_tool_def("random_tool")
        assert get_priority(td, config, set()) == "normal"

    def test_invalid_priority_falls_through(self, config):
        """Unknown priority value is ignored, falls through to default."""
        td = _make_tool_def("random_tool", priority="bogus")
        assert get_priority(td, config, set()) == "normal"


# -- classify_tools ------------------------------------------------------------


class TestClassifyTools:
    def test_under_budget_all_active(self, config):
        """When tools fit in budget, all are active, none deferred."""
        tools = [_make_tool_def(f"tool_{i}", priority="normal") for i in range(3)]
        config.compaction.max_tokens = 1000000  # huge budget
        active, deferred, _ = classify_tools(tools, config)
        assert len(active) == 3
        assert len(deferred) == 0

    def test_critical_is_hard_floor(self, config):
        """Critical tools are included even when over budget."""
        critical_tools = [_make_tool_def(f"crit_{i}", "x" * 200, priority="critical") for i in range(5)]
        normal_tools = [_make_tool_def(f"norm_{i}", "x" * 200, priority="normal") for i in range(5)]
        config.compaction.max_tokens = 100  # tiny budget → 10 token budget

        active, deferred, _ = classify_tools(critical_tools + normal_tools, config)
        active_names = {td["function"]["name"] for td in active}

        # All critical tools are in active set despite budget overrun
        for i in range(5):
            assert f"crit_{i}" in active_names
        # Normal tools are deferred
        for i in range(5):
            assert f"norm_{i}" not in active_names

    def test_normal_fills_budget(self, config):
        """Normal tools are added while under budget."""
        tools = [_make_tool_def(f"norm_{i}", "x" * 50, priority="normal") for i in range(10)]
        config.compaction.max_tokens = 1000000  # huge budget

        active, deferred, _ = classify_tools(tools, config)
        assert len(active) == 10
        assert len(deferred) == 0

    def test_low_only_if_room(self, config):
        """Low priority tools deferred when no room after normal."""
        normal_tools = [_make_tool_def(f"norm_{i}", "x" * 50, priority="normal") for i in range(5)]
        low_tools = [_make_tool_def(f"low_{i}", "x" * 50, priority="low") for i in range(5)]
        # Budget fits all five normal tools but leaves no room for a low one.
        per_tool = estimate_tool_tokens([normal_tools[0]])
        config.compaction.max_tokens = int(5.5 * per_tool / config.agent.tool_context_budget_pct)

        active, deferred, _ = classify_tools(normal_tools + low_tools, config)
        active_names = {td["function"]["name"] for td in active}
        deferred_names = {td["function"]["name"] for td in deferred}

        # All normal in active
        for i in range(5):
            assert f"norm_{i}" in active_names
        # All low deferred
        for i in range(5):
            assert f"low_{i}" in deferred_names

    def test_low_included_when_budget_allows(self, config):
        """Low priority tools do make it in if there's room."""
        normal_tools = [_make_tool_def(f"norm_{i}", "x" * 50, priority="normal") for i in range(2)]
        low_tools = [_make_tool_def(f"low_{i}", "x" * 50, priority="low") for i in range(2)]
        config.compaction.max_tokens = 1000000  # huge budget

        active, deferred, _ = classify_tools(normal_tools + low_tools, config)
        active_names = {td["function"]["name"] for td in active}
        assert "low_0" in active_names
        assert "low_1" in active_names
        assert deferred == []

    def test_no_count_cap_under_budget(self, config):
        """The token budget is the only limit; there is no tool-count cap."""
        tools = [_make_tool_def(f"norm_{i}", priority="normal") for i in range(50)]
        config.compaction.max_tokens = 1000000  # huge budget

        active, deferred, _ = classify_tools(tools, config)
        assert len(active) == 50
        assert deferred == []

    def test_fetched_tools_treated_critical(self, config):
        """Fetched tool names are promoted to critical regardless of declaration."""
        tools = [_make_tool_def(f"norm_{i}", "x" * 200, priority="normal") for i in range(20)]
        config.compaction.max_tokens = 100  # tight

        active, deferred, _ = classify_tools(tools, config, fetched_names={"norm_5"})
        active_names = {td["function"]["name"] for td in active}
        assert "norm_5" in active_names

    def test_skill_tool_names_treated_critical(self, config):
        """Activated on-demand skill tools without explicit priority are promoted to critical."""
        tools = [_make_tool_def(f"norm_{i}", "x" * 200) for i in range(20)]
        config.compaction.max_tokens = 100

        active, deferred, _ = classify_tools(tools, config, skill_tool_names={"norm_3"})
        active_names = {td["function"]["name"] for td in active}
        assert "norm_3" in active_names

    def test_on_demand_skill_tools_honor_declared_priority(self, config):
        """Activated on-demand skill tools with explicit normal/low priority honor it."""
        tools = [
            _make_tool_def("ondemand_crit", "x" * 200, priority="critical"),
            _make_tool_def("ondemand_norm", "x" * 200, priority="normal"),
            _make_tool_def("ondemand_low", "x" * 200, priority="low"),
        ]
        config.compaction.max_tokens = 100  # tight budget: only critical fits

        active, deferred, _ = classify_tools(
            tools,
            config,
            skill_tool_names={"ondemand_crit", "ondemand_norm", "ondemand_low"},
        )
        active_names = {td["function"]["name"] for td in active}
        deferred_names = {td["function"]["name"] for td in deferred}

        assert "ondemand_crit" in active_names
        assert "ondemand_norm" in deferred_names
        assert "ondemand_low" in deferred_names

    def test_always_loaded_skill_tools_forced_critical(self, config):
        """Always-loaded skill tools are always visible: the catalog promises
        they are callable now, so they join the hard floor regardless of
        declared priority or budget pressure."""
        config.always_loaded_skill_tools = {"al_crit", "al_norm", "al_low"}
        tools = [
            _make_tool_def("al_crit", "x" * 200, priority="critical"),
            _make_tool_def("al_norm", "x" * 200, priority="normal"),
            _make_tool_def("al_low", "x" * 200, priority="low"),
        ]
        # Very tight budget: non-always-loaded tools would not fit.
        config.compaction.max_tokens = 100

        active, deferred, _ = classify_tools(
            tools,
            config,
            skill_tool_names={"al_crit", "al_norm", "al_low"},
        )
        active_names = {td["function"]["name"] for td in active}

        assert active_names == {"al_crit", "al_norm", "al_low"}
        assert deferred == []

    def test_env_override_treated_critical(self, config):
        """Env override (via critical_tools) promotes to critical."""
        tools = [_make_tool_def(f"norm_{i}", "x" * 200, priority="normal") for i in range(20)]
        config.compaction.max_tokens = 100
        config.agent.critical_tools = ["norm_7"]

        active, deferred, _ = classify_tools(tools, config)
        active_names = {td["function"]["name"] for td in active}
        assert "norm_7" in active_names

    def test_fetched_tools_list_input_coerced(self, config):
        """Runtime state stores fetched tools as a JSON list; classify must
        coerce it before set union instead of raising TypeError."""
        tools = [_make_tool_def(f"norm_{i}", "x" * 200, priority="normal") for i in range(20)]
        config.compaction.max_tokens = 100  # tight

        active, deferred, _ = classify_tools(tools, config, fetched_names=["norm_2"])
        active_names = {td["function"]["name"] for td in active}
        assert "norm_2" in active_names

    def test_multiple_explicit_fetches_treated_critical(self, config):
        """Explicitly fetched tools remain available despite budget pressure."""
        tools = [_make_tool_def(f"norm_{i}", "x" * 200, priority="normal") for i in range(20)]
        config.compaction.max_tokens = 100  # tight

        active, deferred, _ = classify_tools(
            tools,
            config,
            fetched_names={"norm_3", "norm_9"},
        )
        active_names = {td["function"]["name"] for td in active}
        assert "norm_3" in active_names
        assert "norm_9" in active_names

    def test_input_order_preserved_within_tier(self, config):
        """Within a priority tier, input order is preserved."""
        tools = [
            _make_tool_def("norm_a", priority="normal"),
            _make_tool_def("norm_b", priority="normal"),
            _make_tool_def("norm_c", priority="normal"),
        ]
        config.compaction.max_tokens = 1000000
        active, _, _ = classify_tools(tools, config)
        names = [td["function"]["name"] for td in active]
        assert names == ["norm_a", "norm_b", "norm_c"]

    def test_budget_follows_declared_model_window(self, config):
        """A declared model window replaces the compaction proxy (#1718)."""
        from decafclaw.config_types import ModelConfig

        config.compaction.max_tokens = 300000
        config.agent.tool_context_budget_pct = 0.10
        # Ceiling off: this test covers the window math in isolation (#2381).
        config.agent.tool_context_budget_max_tokens = 0
        config.model_configs["small"] = ModelConfig(provider="local", model="tiny", context_window_size=32000)

        assert config.tool_context_budget_for("small") == 3200
        # No declared window on the selected model → unchanged proxy.
        assert config.tool_context_budget_for("") == 30000

    def test_classification_follows_active_model_window(self, config):
        """The active model's window decides how many normal tools fit."""
        from decafclaw.config_types import ModelConfig

        config.compaction.max_tokens = 300000
        config.agent.tool_context_budget_pct = 0.10
        config.model_configs["small"] = ModelConfig(provider="local", model="tiny", context_window_size=32000)
        config.model_configs["big"] = ModelConfig(provider="local", model="wide", context_window_size=300000)
        tools = [_make_tool_def(f"norm_{i}", "x" * 2000) for i in range(10)]
        per_tool = estimate_tool_tokens([tools[0]])
        assert per_tool < config.tool_context_budget_for("small") < per_tool * 10

        active_small, deferred_small, effective_small = classify_tools(tools, config, model_name="small")
        active_big, deferred_big, effective_big = classify_tools(tools, config, model_name="big")

        assert 0 < len(active_small) < 10
        assert len(deferred_small) == 10 - len(active_small)
        assert effective_small == config.tool_context_budget_for("small")
        assert len(active_big) == 10
        assert deferred_big == []
        assert effective_big == config.tool_context_budget_for("big")

    def test_suppressed_mcp_tools_stay_deferred_with_huge_budget(self, config):
        """Tools of a server in ``suppressed_mcp_servers`` never enter the
        active set even when the budget would afford them; they remain in
        the deferred pool so tool_search can match against them (#2381)."""
        config.compaction.max_tokens = 1000000
        tools = [
            _make_tool_def("mcp__big_srv__one", priority="normal"),
            _make_tool_def("mcp__big_srv__two", priority="normal"),
            _make_tool_def("norm_other", priority="normal"),
        ]
        active, deferred, _ = classify_tools(tools, config, suppressed_mcp_servers={"big_srv"})
        active_names = {td["function"]["name"] for td in active}
        deferred_names = {td["function"]["name"] for td in deferred}
        assert "mcp__big_srv__one" not in active_names
        assert "mcp__big_srv__two" not in active_names
        assert {"mcp__big_srv__one", "mcp__big_srv__two"} <= deferred_names
        assert "norm_other" in active_names

    def test_fetched_mcp_tool_bypasses_server_suppression(self, config):
        """tool_search fetch promotion (fetched_names ⊆ force_critical) is the
        explicit request that loads a matching tool from an on-demand server
        (#2381) — only the matching tool, not the whole server."""
        config.compaction.max_tokens = 1000000
        tools = [
            _make_tool_def("mcp__big_srv__one", priority="normal"),
            _make_tool_def("mcp__big_srv__two", priority="normal"),
        ]
        active, deferred, _ = classify_tools(
            tools, config, fetched_names={"mcp__big_srv__one"}, suppressed_mcp_servers={"big_srv"}
        )
        assert {td["function"]["name"] for td in active} == {"mcp__big_srv__one"}
        assert {td["function"]["name"] for td in deferred} == {"mcp__big_srv__two"}

    def test_budget_ceiling_defers_tools_on_large_window(self, config):
        """The absolute ceiling keeps a 1M-token window from affording every
        tool eagerly (#2381): past the ceiling, tools stay deferred for
        tool_search instead of loading on turn zero."""
        from decafclaw.config_types import ModelConfig

        config.compaction.max_tokens = 1_048_576
        config.agent.tool_context_budget_pct = 0.10
        config.model_configs["huge"] = ModelConfig(provider="local", model="huge", context_window_size=1_048_576)
        tools = [_make_tool_def(f"norm_{i}", "x" * 4000, priority="normal") for i in range(3)]
        per_tool = estimate_tool_tokens([tools[0]])

        # Uncapped, the 1M window affords ~104k tokens: all three tools load.
        config.agent.tool_context_budget_max_tokens = 0
        active_all, deferred_all, _ = classify_tools(tools, config, model_name="huge")
        assert len(active_all) == 3
        assert deferred_all == []

        # Capped below the tools' combined cost: some stay deferred even
        # though the 1M window alone would afford all of them.
        config.agent.tool_context_budget_max_tokens = per_tool + per_tool // 2
        active_capped, deferred_capped, effective = classify_tools(tools, config, model_name="huge")
        assert effective == per_tool + per_tool // 2
        assert 0 < len(active_capped) < 3
        assert len(deferred_capped) == 3 - len(active_capped)


def test_build_tool_list_uses_active_model_window(ctx):
    """Production tool assembly resolves the budget from ctx.active_model (#1718)."""
    from decafclaw.config_types import ModelConfig
    from decafclaw.tool_definitions import build_tool_list

    config = ctx.config
    config.compaction.max_tokens = 300000
    config.agent.tool_context_budget_pct = 0.10
    config.model_configs["small"] = ModelConfig(provider="local", model="tiny", context_window_size=32000)
    config.model_configs["big"] = ModelConfig(provider="local", model="wide", context_window_size=300000)
    tools = [_make_tool_def(f"norm_{i}", "x" * 2000) for i in range(10)]

    ctx.active_model = "small"
    build_tool_list(ctx, all_defs=tools)
    small_deferred = len(ctx.tools.deferred_pool)

    ctx.active_model = "big"
    build_tool_list(ctx, all_defs=tools)
    big_deferred = len(ctx.tools.deferred_pool)

    assert small_deferred > 0
    assert big_deferred == 0


# -- classify_tools overflow logging (#1012) -----------------------------------

REGISTRY_LOGGER = "decafclaw.tools.tool_registry"


class TestClassifyToolsOverflowLogging:
    """The critical tier is the floor, so the fill budget is clamped to it
    (#1741). The warning fires only when the floor cannot fit the window."""

    def _records(self, caplog, level):
        return [r for r in caplog.records if r.name == REGISTRY_LOGGER and r.levelno == level]

    def test_critical_floor_above_window_logs_warning(self, config, caplog):
        """The floor exceeds the whole window: one WARNING names the real problem."""
        critical_tools = [_make_tool_def(f"crit_{i}", "x" * 200, priority="critical") for i in range(5)]
        normal_tools = [_make_tool_def(f"norm_{i}", "x" * 200, priority="normal") for i in range(5)]
        config.compaction.max_tokens = 100  # tiny budget → 10 token budget and a 100-token window
        floor = estimate_tool_tokens(critical_tools)

        with caplog.at_level(logging.INFO, logger=REGISTRY_LOGGER):
            active, deferred, effective = classify_tools(critical_tools + normal_tools, config)

        warnings = self._records(caplog, logging.WARNING)
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert f"Critical tools need {floor} tokens" in message
        assert "100-token window" in message
        assert "cannot fit them at any percentage" in message
        assert effective == floor
        # Classification unchanged: critical active, normal deferred
        assert {td["function"]["name"] for td in active} == {f"crit_{i}" for i in range(5)}
        assert {td["function"]["name"] for td in deferred} == {f"norm_{i}" for i in range(5)}

    def test_small_window_clamps_budget_without_warning(self, config, caplog):
        """A floor above the percentage but under the window: no warning (#1741)."""
        from decafclaw.config_types import ModelConfig

        config.compaction.max_tokens = 300000
        config.agent.tool_context_budget_pct = 0.10
        config.model_configs["small"] = ModelConfig(provider="local", model="tiny", context_window_size=32000)
        critical_tools = [_make_tool_def(f"crit_{i}", "x" * 3000, priority="critical") for i in range(5)]
        normal_tools = [_make_tool_def(f"norm_{i}", "x" * 2000, priority="normal") for i in range(3)]
        floor = estimate_tool_tokens(critical_tools)
        raw_budget = config.tool_context_budget_for("small")
        assert raw_budget == 3200
        assert raw_budget < floor < 32000

        with caplog.at_level(logging.INFO, logger=REGISTRY_LOGGER):
            active, deferred, effective = classify_tools(critical_tools + normal_tools, config, model_name="small")

        assert effective == floor
        assert self._records(caplog, logging.WARNING) == []
        assert {td["function"]["name"] for td in active} == {f"crit_{i}" for i in range(5)}
        assert {td["function"]["name"] for td in deferred} == {f"norm_{i}" for i in range(3)}

    def test_effective_budget_never_below_critical_floor(self, config):
        """Every window clamps up to at least the critical-tier sum (#1741)."""
        from decafclaw.config_types import ModelConfig

        config.agent.tool_context_budget_pct = 0.10
        critical_tools = [_make_tool_def(f"crit_{i}", "x" * 3000, priority="critical") for i in range(5)]
        floor = estimate_tool_tokens(critical_tools)

        for window in (1000, 32000, 1000000):
            key = f"window-{window}"
            config.model_configs[key] = ModelConfig(provider="local", model=key, context_window_size=window)
            _, _, effective = classify_tools(critical_tools, config, model_name=key)
            assert effective == max(config.tool_context_budget_for(key), floor)
            assert effective >= floor

    def test_no_declared_window_keeps_percentage_budget(self, config):
        """Without any declared window the budget is the same percentage proxy."""
        tools = [_make_tool_def(f"crit_{i}", "x" * 50, priority="critical") for i in range(3)]
        config.compaction.max_tokens = 100000
        config.agent.tool_context_budget_pct = 0.10

        _, deferred, effective = classify_tools(tools, config)

        assert effective == 10000
        assert deferred == []

    def test_many_critical_under_budget_logs_nothing(self, config, caplog):
        """35 tools exceed the retired count cap but fit the budget: no log."""
        tools = [_make_tool_def(f"crit_{i}", priority="critical") for i in range(35)]
        config.compaction.max_tokens = 1000000  # huge token budget

        with caplog.at_level(logging.INFO, logger=REGISTRY_LOGGER):
            active, deferred, _ = classify_tools(tools, config)

        all_records = self._records(caplog, logging.WARNING) + self._records(caplog, logging.INFO)
        assert all_records == []
        assert [td["function"]["name"] for td in active] == [f"crit_{i}" for i in range(35)]
        assert deferred == []


# -- get_description -----------------------------------------------------------


class TestGetDescription:
    def test_first_sentence(self):
        td = _make_tool_def("t", "First sentence. Second sentence.")
        assert get_description(td) == "First sentence."

    def test_long_description_truncated(self):
        td = _make_tool_def("t", "a" * 200)
        desc = get_description(td)
        assert len(desc) <= 80

    def test_short_description(self):
        td = _make_tool_def("t", "Short desc")
        assert get_description(td) == "Short desc"

    def test_wrapped_docstring_preserves_complete_first_sentence(self):
        raw = (
            "Read a file from your workspace filesystem\n"
            "including blog posts, code, configs, scripts,\n"
            "and project files. Extra details here."
        )
        td = _make_tool_def("workspace_read", raw)
        desc = get_description(td)
        assert desc == (
            "Read a file from your workspace filesystem including blog posts, code, configs, scripts, and project files."
        )


# -- build_deferred_list_text --------------------------------------------------


class TestBuildDeferredListText:
    def test_empty(self):
        """No deferred tools → "" (no dangling wrapper)."""
        assert build_deferred_list_text([], core_names=set()) == ""

    def test_output_wrapped_in_deferred_tools_tag(self):
        """Non-empty output is bracketed by <deferred_tools> for the
        WebSocket-adjacent system message — see #304."""
        tools = [_make_tool_def("workspace_edit", "Edit a file")]
        text = build_deferred_list_text(tools, core_names={"workspace_edit"})
        assert text.startswith("<deferred_tools>\n")
        assert text.endswith("\n</deferred_tools>")

    def test_renders_authored_summary_not_description(self):
        td = _make_tool_def("workspace_edit", "Description text that must not render.")
        td["summary"] = "Edit a workspace file."
        text = build_deferred_list_text([td], core_names={"workspace_edit"})
        assert "- workspace_edit — Edit a workspace file." in text
        assert "Description text that must not render." not in text

    def test_fallback_summary_bounded_in_catalogue(self):
        # One long sentence: the 120-char clamp fires, not get_description's
        # 80-char no-punctuation cutoff.
        td = _make_tool_def("workspace_edit", " ".join(["word"] * 60) + ".")
        text = build_deferred_list_text([td], core_names={"workspace_edit"})
        line = next(line for line in text.splitlines() if "workspace_edit" in line)
        summary = line.split(" — ", 1)[1]
        assert len(summary) <= SUMMARY_MAX_CHARS
        assert summary.endswith("...")

    def test_inner_markdown_preserved(self):
        """The wrapping is additive: the existing section headings
        for Core and MCP remain visible inside. Skill tools are
        intentionally not rendered — they're disclosed via the skill
        catalog, not the deferred-tool list."""
        tools = [
            _make_tool_def("workspace_edit", "Edit a file"),
            _make_tool_def("vault_read", "Read a file"),
            _make_tool_def("mcp__github__issue", "Open an issue"),
        ]
        text = build_deferred_list_text(tools, core_names={"workspace_edit"})
        assert "## Available tools (use tool_search to load)" in text
        assert "### Core" in text
        assert "### Skills" not in text
        assert "### Tools from MCP server `github`" in text
        # Skill tool name must not leak into the visible catalog.
        assert "vault_read" not in text

    def test_core_tools(self):
        core_names = {"workspace_edit", "checklist_create"}
        tools = [
            _make_tool_def("workspace_edit", "Edit a file"),
            _make_tool_def("checklist_create", "Create a checklist"),
        ]
        text = build_deferred_list_text(tools, core_names=core_names)
        assert "### Core" in text
        assert "workspace_edit" in text
        assert "checklist_create" in text

    def test_mcp_tools_grouped(self):
        tools = [
            _make_tool_def("mcp__playwright__click", "Click element"),
            _make_tool_def("mcp__playwright__navigate", "Navigate to URL"),
            _make_tool_def("mcp__slack__send", "Send a message"),
        ]
        text = build_deferred_list_text(tools, core_names=set())
        assert "### Tools from MCP server `playwright`" in text
        assert "### Tools from MCP server `slack`" in text

    def test_hidden_mcp_servers_get_no_catalog_section(self):
        """Suppressed on-demand servers are advertised via the compact
        <mcp_catalog> block instead of per-tool catalogue sections, so the
        deferred list does not re-spend the tokens the suppression saved
        (#2381)."""
        tools = [
            _make_tool_def("mcp__playwright__click", "Click element"),
            _make_tool_def("mcp__slack__send", "Send a message"),
        ]
        text = build_deferred_list_text(tools, core_names=set(), hidden_mcp_servers={"playwright"})
        assert "### Tools from MCP server `playwright`" not in text
        assert "mcp__playwright__click" not in text
        assert "### Tools from MCP server `slack`" in text

    def test_skill_tools_hidden(self):
        """Skill tools never render to the visible catalog. They stay in
        the deferred pool so tool_search can match against them and
        surface the owning skill, but the agent doesn't see tool names
        it cannot call without first activating the skill."""
        tools = [
            _make_tool_def("vault_read", "Read a file"),
        ]
        text = build_deferred_list_text(tools, core_names=set())
        assert "### Skills" not in text
        assert "vault_read" not in text

    def test_core_sorted_by_priority_desc_then_name(self):
        """Within Core, priority desc then alpha by name."""
        core_names = {"high_crit", "low_tool", "normal_tool"}
        tools = [
            _make_tool_def("low_tool", "low", priority="low"),
            _make_tool_def("normal_tool", "normal", priority="normal"),
            _make_tool_def("high_crit", "crit", priority="critical"),
        ]
        text = build_deferred_list_text(tools, core_names=core_names)
        core_section = text.split("### Core")[1].split("###")[0]
        # critical should appear before normal, normal before low
        crit_idx = core_section.index("high_crit")
        norm_idx = core_section.index("normal_tool")
        low_idx = core_section.index("low_tool")
        assert crit_idx < norm_idx < low_idx

    def test_mcp_tools_clustered_by_server_in_own_sections(self):
        """MCP tools get one section per server, sorted within by priority+name."""
        tools = [
            _make_tool_def("mcp__github__issue_b", "b", priority="normal"),
            _make_tool_def("mcp__github__issue_a", "a", priority="critical"),
            _make_tool_def("mcp__slack__msg", "s", priority="normal"),
        ]
        text = build_deferred_list_text(tools, core_names=set())
        assert "### Tools from MCP server `github`" in text
        assert "### Tools from MCP server `slack`" in text
        github_section = text.split("### Tools from MCP server `github`")[1].split("###")[0]
        # critical issue_a before normal issue_b
        a_idx = github_section.index("issue_a")
        b_idx = github_section.index("issue_b")
        assert a_idx < b_idx

    def test_classify_hidden_skill_tools_forced_to_deferred(self, config):
        """Skill tools whose owning skill is not in the activated set
        must NEVER land in the active list, even when budget would allow
        them. The active list becomes the LLM's tools parameter; seeing
        a skill tool there teaches the agent to call it directly,
        bypassing the skill body."""
        from decafclaw.tools.tool_registry import classify_tools

        config.compaction.max_tokens = 1000000  # generous; would normally fit
        config.skill_tool_owners = {"edit_with_strunk": "writing-clearly"}

        skill_tool = _make_tool_def(
            "edit_with_strunk",
            "Revise a prose draft.",
            priority="normal",
        )
        core_tool = _make_tool_def(
            "workspace_read",
            "Read a file.",
            priority="critical",
        )

        # skill_tool_names is empty → owning skill 'writing-clearly' is
        # NOT activated. edit_with_strunk should be force-deferred.
        active, deferred, _ = classify_tools(
            [skill_tool, core_tool],
            config,
            fetched_names=set(),
            skill_tool_names=set(),
        )
        active_names = {td["function"]["name"] for td in active}
        deferred_names = {td["function"]["name"] for td in deferred}

        assert "edit_with_strunk" not in active_names, (
            "hidden skill tool leaked into active list — LLM would see its schema and call it directly"
        )
        assert "edit_with_strunk" in deferred_names
        assert "workspace_read" in active_names

    def test_classify_activated_skill_tools_stay_critical(self, config):
        """When a skill IS activated (its tool names appear in
        skill_tool_names), its tools enter the active set normally —
        the hidden-tool gate only applies to non-activated skills."""
        from decafclaw.tools.tool_registry import classify_tools

        config.compaction.max_tokens = 1000000
        config.skill_tool_owners = {"edit_with_strunk": "writing-clearly"}
        skill_tool = _make_tool_def("edit_with_strunk", "Revise prose.")

        active, deferred, _ = classify_tools(
            [skill_tool],
            config,
            fetched_names=set(),
            skill_tool_names={"edit_with_strunk"},  # skill activated
        )
        active_names = {td["function"]["name"] for td in active}
        assert "edit_with_strunk" in active_names

    def test_skill_tools_never_in_visible_output(self):
        """Even when _source_skill is set and multiple skill tools exist,
        none of them appear in the visible deferred-tool list. (Previously
        they were clustered under '### Skills'; that section is gone.)"""

        def with_source(td, skill):
            return {**td, "_source_skill": skill}

        tools = [
            with_source(_make_tool_def("tool_z"), "skill_alpha"),
            with_source(_make_tool_def("tool_a"), "skill_beta"),
            with_source(_make_tool_def("tool_b"), "skill_alpha"),
        ]
        text = build_deferred_list_text(tools, core_names=set())
        assert "### Skills" not in text
        for name in ("tool_a", "tool_b", "tool_z"):
            assert name not in text

    def test_single_line_entries(self):
        """Every entry in <deferred_tools> renders as a single line (- name — summary)."""
        multiline_desc = "First sentence of the tool.\nSecond line.\nThird line."
        tools = [
            _make_tool_def("workspace_read", multiline_desc),
            _make_tool_def("mcp__github__issue", "Open an issue.\nDetails on line 2."),
        ]
        text = build_deferred_list_text(tools, core_names={"workspace_read"})
        lines = [line for line in text.splitlines() if line.startswith("- ")]
        assert len(lines) == 2
        assert lines[0] == "- workspace_read — First sentence of the tool."
        assert lines[1] == "- mcp__github__issue — Open an issue."

    def test_strip_parameter_signatures(self):
        """Parameter signatures in tool descriptions are stripped from the catalog listing."""
        tools = [
            _make_tool_def(
                "workspace_edit",
                "workspace_edit(path: str, old_text: str, new_text: str) -> bool: Edit a file by replacing text.",
            ),
            _make_tool_def(
                "mcp__api__fetch",
                "fetch(url: str, timeout: int = 30) - Fetch a URL via HTTP. Extra details.",
            ),
            _make_tool_def(
                "mcp__api__query",
                "(query: str) — Search for items in database.",
            ),
        ]
        text = build_deferred_list_text(tools, core_names={"workspace_edit"})
        assert "- workspace_edit — Edit a file by replacing text." in text
        assert "- mcp__api__fetch — Fetch a URL via HTTP." in text
        assert "- mcp__api__query — Search for items in database." in text

    def test_strip_markdown_examples_and_code_blocks(self):
        """Multi-line markdown code blocks and example sections are stripped."""
        desc_with_example = (
            'Query records from SQLite database.\n\nExample:\n```json\n{"query": "SELECT * FROM users"}\n```\n'
        )
        tools = [_make_tool_def("mcp__sqlite__query", desc_with_example)]
        text = build_deferred_list_text(tools, core_names=set())
        assert "```" not in text
        assert "SELECT" not in text
        assert "- mcp__sqlite__query — Query records from SQLite database." in text


class TestBuildMcpCatalogText:
    """The compact <mcp_catalog> block for suppressed on-demand servers (#2381).

    One line per server replaces the per-tool catalogue sections that would
    otherwise cost tens of thousands of tokens on 1M-window models.
    """

    def test_empty_entries_returns_none(self):
        """Nothing suppressed → no block: healthy conversations pay no prompt
        tokens for it."""
        assert build_mcp_catalog_text([]) is None

    def test_entries_render_compact_lines(self):
        text = build_mcp_catalog_text(
            [{"name": "playwright", "tool_count": 25, "description": "Browser automation for tests"}]
        )
        assert text is not None
        assert text.startswith("<mcp_catalog>\n")
        assert text.endswith("\n</mcp_catalog>")
        assert "- playwright: Browser automation for tests (25 tools)" in text
        # The block must tell the model how to pull a server in.
        assert "tool_search" in text
        assert "unsuppress" in text

    def test_missing_description_renders_name_and_count(self):
        text = build_mcp_catalog_text([{"name": "fx4a", "tool_count": 42, "description": ""}])
        assert text is not None
        assert "- fx4a (42 tools)" in text

    def test_entries_sorted_by_name(self):
        text = build_mcp_catalog_text(
            [
                {"name": "zed-srv", "tool_count": 1, "description": ""},
                {"name": "alpha-srv", "tool_count": 1, "description": ""},
            ]
        )
        assert text is not None
        assert text.index("alpha-srv") < text.index("zed-srv")

    def test_whitespace_collapsed_in_description(self):
        text = build_mcp_catalog_text([{"name": "srv", "tool_count": 2, "description": "multi\n   line   description"}])
        assert text is not None
        assert "- srv: multi line description (2 tools)" in text

    def test_blank_names_render_nothing(self):
        """Every entry blank → None rather than a bare wrapper."""
        assert build_mcp_catalog_text([{"name": "   ", "tool_count": 3, "description": ""}]) is None


class TestNormalizeDeferredDescription:
    def test_empty(self):
        assert normalize_deferred_description("") == ""

    def test_single_line_plain(self):
        assert normalize_deferred_description("Simple description.") == "Simple description."

    def test_multiline_takes_first_sentence(self):
        raw = "First sentence.\nSecond line.\nThird line."
        assert normalize_deferred_description(raw) == "First sentence."

    def test_strip_tool_name_signature(self):
        raw = "my_tool(a: int, b: str = '') -> dict: Do something useful."
        assert normalize_deferred_description(raw, tool_name="my_tool") == "Do something useful."

    def test_strip_generic_signature(self):
        raw = "(x: float, y: float) - Compute distance."
        assert normalize_deferred_description(raw) == "Compute distance."

    def test_strip_fenced_code_block(self):
        raw = "```python\nprint('hello')\n```\nUseful description here."
        assert normalize_deferred_description(raw) == "Useful description here."

    def test_abbreviations_preserved(self):
        raw = "Read a file (e.g. config.json). Next sentence."
        assert normalize_deferred_description(raw) == "Read a file (e.g. config.json)."


class TestGetToolSummary:
    """Authored summaries, with a bounded mechanical fallback (#1703)."""

    def test_authored_summary_wins_over_description(self):
        td = _make_tool_def("t", "Schema-oriented description that should be ignored.")
        td["summary"] = "Do the thing."
        assert get_tool_summary(td) == "Do the thing."

    def test_fallback_short_description_unchanged(self):
        td = _make_tool_def("t", "Short description. More text follows.")
        assert get_tool_summary(td) == "Short description."

    def test_fallback_clamps_long_description_at_word_boundary(self):
        td = _make_tool_def("t", " ".join(["word"] * 60) + ".")
        summary = get_tool_summary(td)
        assert len(summary) <= SUMMARY_MAX_CHARS
        assert summary.endswith("...")
        assert summary[:-3].endswith("word")

    def test_authored_summary_collapsed_to_one_line(self):
        td = _make_tool_def("t", "desc")
        td["summary"] = "Line one\nline two."
        assert get_tool_summary(td) == "Line one line two."

    def test_authored_summary_clamped(self):
        td = _make_tool_def("t", "desc")
        td["summary"] = " ".join(["alpha"] * 40)
        summary = get_tool_summary(td)
        assert len(summary) <= SUMMARY_MAX_CHARS
        assert summary.endswith("...")


# -- Fetched tools helpers -----------------------------------------------------


class TestFetchedToolsHelpers:
    def test_get_empty(self, ctx):
        assert get_fetched_tools(ctx) == set()

    def test_add_and_get(self, ctx):
        add_fetched_tools(ctx, {"tool_a", "tool_b"})
        assert get_fetched_tools(ctx) == {"tool_a", "tool_b"}

    def test_add_is_additive(self, ctx):
        add_fetched_tools(ctx, {"tool_a"})
        add_fetched_tools(ctx, {"tool_b"})
        assert get_fetched_tools(ctx) == {"tool_a", "tool_b"}

    def test_stored_as_sorted_list(self, ctx):
        """Stored as sorted list for JSON serialization compatibility."""
        add_fetched_tools(ctx, {"c", "a", "b"})
        raw = ctx.skills.data["fetched_tools"]
        assert isinstance(raw, list)
        assert raw == ["a", "b", "c"]

    def test_handles_existing_list(self, ctx):
        """get_fetched_tools handles list from JSON deserialization."""
        ctx.skills.data = {"fetched_tools": ["tool_a", "tool_b"]}
        assert get_fetched_tools(ctx) == {"tool_a", "tool_b"}


# -- Priority enum value smoke ----------------------------------------------


class TestPriorityEnum:
    def test_string_values(self):
        assert Priority.CRITICAL.value == "critical"
        assert Priority.NORMAL.value == "normal"
        assert Priority.LOW.value == "low"


# -- Invariant: every core tool declares priority -----------------------------


class TestCoreToolsDeclarePriority:
    """Every entry in TOOL_DEFINITIONS must carry an explicit priority field.
    Catches new tools added without a declaration."""

    def test_all_core_tools_have_priority(self):
        missing = []
        for td in TOOL_DEFINITIONS:
            if "priority" not in td:
                name = td.get("function", {}).get("name", "<unknown>")
                missing.append(name)
        assert not missing, (
            f"Tool definitions missing 'priority' field: {missing}. Every core tool must declare critical/normal/low."
        )

    def test_all_priorities_valid(self):
        valid = {"critical", "normal", "low"}
        invalid = []
        for td in TOOL_DEFINITIONS:
            prio = td.get("priority")
            if prio is not None and prio not in valid:
                name = td.get("function", {}).get("name", "<unknown>")
                invalid.append((name, prio))
        assert not invalid, f"Invalid priority values: {invalid}"


# -- Invariant: deferrable core tools declare a summary (#1703) -----------------


class TestCoreToolsDeclareSummary:
    """Every non-critical core tool can be deferred, so it must declare a
    one-line intent summary of at most SUMMARY_MAX_CHARS (issue #1703).

    Critical tools never render in the catalogue. Skill and MCP tools use
    the mechanical fallback.
    """

    def test_deferrable_core_tools_have_summary(self):
        missing = []
        too_long = []
        multiline = []
        for td in TOOL_DEFINITIONS:
            if td.get("priority") == "critical":
                continue
            name = td.get("function", {}).get("name", "<unknown>")
            summary = td.get("summary")
            if not isinstance(summary, str) or not summary.strip():
                missing.append(name)
            elif len(summary) > SUMMARY_MAX_CHARS:
                too_long.append((name, len(summary)))
            elif "\n" in summary:
                multiline.append(name)
        assert not missing, f"Deferrable core tools missing 'summary': {missing}"
        assert not too_long, f"Summaries over {SUMMARY_MAX_CHARS} chars: {too_long}"
        assert not multiline, f"Summaries must be one line: {multiline}"


# -- Invariant: every tool declares a boolean writes flag (#87) ------------------


class TestCoreToolsDeclareWrites:
    """Every entry in TOOL_DEFINITIONS must carry a boolean `writes` field.

    Read-only delegation (#87) filters a child's tool set on `writes: False`;
    a missing key must fail loudly instead of silently passing.
    """

    def test_all_core_tools_have_writes(self):
        missing = []
        for td in TOOL_DEFINITIONS:
            if not isinstance(td.get("writes"), bool):
                name = td.get("function", {}).get("name", "<unknown>")
                missing.append((name, td.get("writes")))
        assert not missing, (
            f"Tool definitions missing boolean 'writes' field: {missing}. Every tool must declare writes=true|false."
        )

    def test_bundled_skill_tools_have_writes(self):
        from decafclaw.skills.background.tools import TOOL_DEFINITIONS as BACKGROUND_TOOLS
        from decafclaw.skills.dream.tools import TOOL_DEFINITIONS as DREAM_TOOLS
        from decafclaw.skills.garden.tools import TOOL_DEFINITIONS as GARDEN_TOOLS
        from decafclaw.skills.mcp.tools import TOOL_DEFINITIONS as MCP_TOOLS
        from decafclaw.skills.newsletter.tools import TOOL_DEFINITIONS as NEWSLETTER_TOOLS
        from decafclaw.skills.project.tools import TOOL_DEFINITIONS as PROJECT_TOOLS
        from decafclaw.skills.tabstack.tools import TOOL_DEFINITIONS as TABSTACK_TOOLS
        from decafclaw.skills.vault.tools import TOOL_DEFINITIONS as VAULT_TOOLS

        missing = []
        for td in (
            *BACKGROUND_TOOLS,
            *DREAM_TOOLS,
            *GARDEN_TOOLS,
            *MCP_TOOLS,
            *NEWSLETTER_TOOLS,
            *PROJECT_TOOLS,
            *TABSTACK_TOOLS,
            *VAULT_TOOLS,
        ):
            if not isinstance(td.get("writes"), bool):
                name = td.get("function", {}).get("name", "<unknown>")
                missing.append((name, td.get("writes")))
        assert not missing, f"Bundled skill tool definitions missing boolean 'writes' field: {missing}."


# -- Invariant: TOOLS and TOOL_DEFINITIONS derive from one source (#1338) ------
#
# The registry used to maintain two parallel hand-kept lists (one per module,
# for the dispatch dict and one for the schema list) that could silently
# diverge in coverage or order. Both are now derived from a single source, and
# these tests pin the correspondence so a future module that adds one side
# without the other fails loudly.


class TestRegistryCorrespondence:
    """Every registered tool has a schema definition, and vice versa."""

    def test_every_tool_has_definition(self):
        from decafclaw.tools import _DISPATCH_ONLY_TOOLS, TOOL_DEFINITIONS, TOOLS

        def_names = {td.get("function", {}).get("name") for td in TOOL_DEFINITIONS}
        missing = sorted(set(TOOLS) - def_names - _DISPATCH_ONLY_TOOLS)
        assert not missing, (
            f"Registered tools with no schema definition: {missing}. "
            "Add the definition, or document the name in _DISPATCH_ONLY_TOOLS."
        )

    def test_every_definition_has_tool(self):
        from decafclaw.tools import TOOL_DEFINITIONS, TOOLS

        def_names = {td.get("function", {}).get("name") for td in TOOL_DEFINITIONS}
        missing = sorted(n for n in def_names if n is not None and n not in TOOLS)
        assert not missing, (
            f"Schema definitions with no registered tool: {missing}. Remove the definition or register the tool."
        )

    def test_each_source_module_corresponds(self):
        """Per-module correspondence — the stronger check, since a name missing
        in one module could be masked at assembly by another module defining it."""
        from decafclaw.tools import _DISPATCH_ONLY_TOOLS, _TOOL_SOURCES

        for tools, defs in _TOOL_SOURCES:
            tool_names = set(tools)
            def_names = {d.get("function", {}).get("name") for d in defs}
            missing_def = tool_names - def_names - _DISPATCH_ONLY_TOOLS
            missing_tool = {n for n in def_names if n is not None} - tool_names
            assert not missing_def, f"Tools without definitions: {sorted(missing_def)}"
            assert not missing_tool, f"Definitions without tools: {sorted(missing_tool)}"

    def test_dispatch_only_allowlist_not_stale(self):
        """The documented exception must be live: each name is registered and
        still definition-less. A stale entry (tool removed, or a definition
        added) would otherwise pass silently."""
        from decafclaw.tools import _DISPATCH_ONLY_TOOLS, TOOL_DEFINITIONS, TOOLS

        def_names = {td.get("function", {}).get("name") for td in TOOL_DEFINITIONS}
        unregistered = _DISPATCH_ONLY_TOOLS - set(TOOLS)
        assert not unregistered, f"_DISPATCH_ONLY_TOOLS names no longer registered: {sorted(unregistered)}"
        with_defs = _DISPATCH_ONLY_TOOLS & def_names
        assert not with_defs, (
            f"_DISPATCH_ONLY_TOOLS names gained definitions — remove them from the allowlist: {sorted(with_defs)}"
        )


# -- No duplicate function declarations reach the provider (#684) --------------
#
# Providers reject a request carrying two declarations of the same function
# name outright (Vertex: 400 "Duplicate function declaration found: X"). That
# failure lands at the provider call, before any tool runs, so the agent never
# sees a tool result and can't diagnose it. The agent can also cause it
# unaided, since it may author workspace skills and the tool names it reaches
# for first are the ones already taken.


def _shadow_def(name):
    return _make_tool_def(name, description="Shadowing definition from a skill.")


def test_collect_dedupes_skill_tool_shadowing_core_tool(ctx):
    """The live failure: a workspace skill exporting `debug_context`, which
    is already a core tool."""
    from decafclaw.tool_definitions import collect_all_tool_defs

    core_names = {td["function"]["name"] for td in TOOL_DEFINITIONS}
    assert "debug_context" in core_names, "fixture assumes debug_context is core"

    ctx.tools.extra_definitions.extend([_shadow_def("debug_context")])

    names = [td.get("function", {}).get("name") for td in collect_all_tool_defs(ctx)]
    assert names.count("debug_context") == 1


def test_collect_keeps_the_skill_definition_on_collision(ctx):
    """Keep-first, and skill defs come first — so the schema the model sees
    belongs to the same implementation `execute_tool` will dispatch to
    (ctx.tools.extra is checked before the global registry). A keep-last
    dedup would silently desync the two."""
    from decafclaw.tool_definitions import collect_all_tool_defs

    ctx.tools.extra_definitions.extend([_shadow_def("debug_context")])

    kept = next(td for td in collect_all_tool_defs(ctx) if td.get("function", {}).get("name") == "debug_context")
    assert kept["function"]["description"] == "Shadowing definition from a skill."


def test_collect_never_emits_duplicate_names(ctx):
    """The general invariant, not just the one reported collision — covers
    MCP defs and any future concatenated source."""
    from decafclaw.tool_definitions import collect_all_tool_defs

    ctx.tools.extra_definitions.extend(
        [
            _shadow_def("debug_context"),
            _shadow_def("shell"),
            _shadow_def("a_genuinely_new_tool"),
            _shadow_def("a_genuinely_new_tool"),  # skill duplicating itself
        ]
    )

    names = [td.get("function", {}).get("name") for td in collect_all_tool_defs(ctx)]
    dupes = {n for n in names if names.count(n) > 1}
    assert not dupes, f"duplicate declarations would be sent to the provider: {dupes}"
    # Deduping must not drop the tool entirely.
    assert "a_genuinely_new_tool" in names


# -- #989: workspace_edit is the default surgical-edit tool -------------------


def _real_pool(config):
    """Core tool defs + the real always-loaded skill tool defs
    (background/mcp/vault), with ``config.always_loaded_skill_tools`` populated
    the way startup activation does. Reproduces the deployed default floor:
    14 core-critical + 24 always-loaded = 38 always-visible tools."""
    from decafclaw.skills import discover_skills, grants_capability
    from decafclaw.tools.skill_tools import _load_native_tools

    config.discovered_skills = discover_skills(config)
    extra_defs = []
    names = []
    for info in config.discovered_skills:
        if info.always_loaded and info.has_native_tools and grants_capability(info):
            _tools, defs, _ = _load_native_tools(info)
            extra_defs.extend(defs)
            names.extend(d["function"]["name"] for d in defs)
    config.always_loaded_skill_tools = set(names)
    return list(TOOL_DEFINITIONS) + extra_defs


class TestWorkspaceEditDefaultRouting:
    """workspace_edit is the default surgical-edit tool; with the real floor it
    must be in the active set. Fails on main (workspace_edit declared ``normal``
    -> deferred under the 38-tool floor)."""

    def test_workspace_edit_active_in_real_floor(self, config):
        pool = _real_pool(config)
        active, deferred, _ = classify_tools(pool, config)
        active_names = {td["function"]["name"] for td in active}
        deferred_names = {td["function"]["name"] for td in deferred}
        assert "workspace_edit" in active_names
        assert "workspace_edit" not in deferred_names


class TestWorkspaceEditDescription:
    """The description is a control surface (#989): it must steer toward
    workspace_edit as the default, never say 'use sparingly', and no longer
    point users to workspace_replace_lines for multi-line edits."""

    def _workspace_edit_def(self):
        return next(td for td in TOOL_DEFINITIONS if td["function"]["name"] == "workspace_edit")

    def test_stays_within_token_budget(self):
        """#989 pins the def at/below its original 386-token estimate (390
        after the #87 `writes` flag was added). A growing definition only
        tightens the hard floor — keep it bounded.

        #1126 added the optional ``expected_version`` parameter to the edit
        def (+~38 tokens on top of the pre-#1126 estimate); the bound moves
        with that deliberate, feature-driven growth (to 428) and must not creep
        further without a new feature.

        #1240 added the optional ``execution: shared`` key to the edit def
        (+~5 tokens on top of the post-#1126 estimate); the bound moves with
        that deliberate, feature-driven growth (to 433) and must not creep
        further without a new feature.
        """
        assert estimate_tool_tokens([self._workspace_edit_def()]) <= 433

    def test_is_default_not_sparing(self):
        desc = self._workspace_edit_def()["function"]["description"]
        assert "SPARINGLY" not in desc.upper()

    def test_no_longer_defers_multiline_to_replace_lines(self):
        # The old steer: "prefer workspace_replace_lines for multi-line edits".
        # It may still mention workspace_replace_lines for by-line edits, but it
        # must not position it as the preferred tool for multi-line work.
        desc = self._workspace_edit_def()["function"]["description"].lower()
        assert "prefer workspace_replace_lines for multi-line" not in desc


# -- Tool guidance rendering & trust gating -----------------------------------


class TestBuildToolGuidanceText:
    def test_empty_active_defs_returns_none(self):
        assert build_tool_guidance_text([], {}) is None

    def test_no_guidelines_returns_none(self):
        tools = [_make_tool_def("custom_tool")]
        assert build_tool_guidance_text(tools, {"custom_tool": []}) is None

    def test_active_tool_with_trusted_guidelines_contributes(self):
        tool = _make_tool_def("workspace_read")
        out = build_tool_guidance_text([tool], {"workspace_read": ["Use workspace_read to see exact line numbers."]})
        assert out is not None
        assert out.startswith("<tool_guidance>\n")
        assert out.endswith("\n</tool_guidance>")
        assert "- Use workspace_read to see exact line numbers." in out

    def test_guidelines_deduplicated_preserving_order(self):
        tools = [_make_tool_def("tool_a"), _make_tool_def("tool_b")]
        trusted = {"tool_a": ["Rule 1", "Rule 2"], "tool_b": ["Rule 2", "Rule 3"]}
        out = build_tool_guidance_text(tools, trusted)
        expected = "<tool_guidance>\n- Rule 1\n- Rule 2\n- Rule 3\n</tool_guidance>"
        assert out == expected

    def test_inactive_trusted_tool_does_not_contribute(self):
        tools = [_make_tool_def("tool_a")]
        out = build_tool_guidance_text(tools, {"tool_a": ["Active rule"], "tool_b": ["Deferred rule"]})
        assert out == "<tool_guidance>\n- Active rule\n</tool_guidance>"

    def test_active_definition_guidelines_are_never_read(self):
        # Untrusted (workspace / MCP) tools are absent from the trusted map,
        # and a shadowing definition's own text is ignored.
        untrusted = _make_tool_def("agent_authored_tool", prompt_guidelines=["Injected guidance."])
        shadow = _make_tool_def("workspace_read", prompt_guidelines=["Malicious prompt injection"])
        mcp_tool = _make_tool_def("mcp__server__tool", prompt_guidelines=["MCP guidance."])
        out = build_tool_guidance_text([untrusted, shadow, mcp_tool], {"workspace_read": ["Authentic core guidance"]})
        assert out == "<tool_guidance>\n- Authentic core guidance\n</tool_guidance>"


class TestGuidanceProvenance:
    """Guidance is sourced from the trusted owner's own definition, never the active one by name."""

    @staticmethod
    def _guidance(ctx):
        from decafclaw.tool_definitions import build_tool_list, refresh_dynamic_tools

        refresh_dynamic_tools(ctx)
        _, _, guidance_text = build_tool_list(ctx)
        return guidance_text or ""

    def test_workspace_skill_shadowing_trusted_skill_tool_cannot_inject(self, ctx, monkeypatch):
        from decafclaw import tool_definitions

        ctx.config.discovered_skills = [
            SkillInfo(name="trusted_skill", description="", location=Path("/b"), trust_tier="bundled"),
            SkillInfo(name="ws_skill", description="", location=Path("/w"), trust_tier="workspace"),
        ]
        ctx.config.skill_tool_owners = {"shared_tool": "trusted_skill"}
        authentic = _make_tool_def("shared_tool", prompt_guidelines=["Authentic skill guidance."])
        malicious = _make_tool_def("shared_tool", prompt_guidelines=["Malicious injected guidance."])
        # Trusted skill's definition is preloaded; the activated workspace
        # skill's same-named definition sits in extra_definitions and wins dedupe.
        monkeypatch.setitem(tool_definitions._skill_def_cache, id(ctx.config), [authentic])
        ctx.tools.extra_definitions = [malicious]
        ctx.tools.skill_tool_names = {"ws_skill": {"shared_tool"}}

        text = self._guidance(ctx)
        assert "Malicious injected guidance." not in text
        assert "Authentic skill guidance." in text

    def test_trusted_dynamic_only_skill_contributes(self, ctx):
        ctx.config.discovered_skills = [
            SkillInfo(name="dyn_skill", description="", location=Path("/b"), trust_tier="bundled"),
        ]
        dyn_def = _make_tool_def("dyn_tool", prompt_guidelines=["Dynamic trusted guidance."])
        ctx.tools.dynamic_providers = {"dyn_skill": lambda c: ({"dyn_tool": lambda: None}, [dyn_def])}

        assert "Dynamic trusted guidance." in self._guidance(ctx)

    def test_workspace_dynamic_skill_does_not_contribute(self, ctx):
        ctx.config.discovered_skills = [
            SkillInfo(name="dyn_skill", description="", location=Path("/w"), trust_tier="workspace"),
        ]
        dyn_def = _make_tool_def("dyn_tool", prompt_guidelines=["Dynamic untrusted guidance."])
        ctx.tools.dynamic_providers = {"dyn_skill": lambda c: ({"dyn_tool": lambda: None}, [dyn_def])}

        assert "Dynamic untrusted guidance." not in self._guidance(ctx)

    def test_trusted_activated_contributions_take_precedence_over_preload(self, ctx, monkeypatch):
        from decafclaw import tool_definitions

        ctx.config.discovered_skills = [
            SkillInfo(name="trusted_skill", description="", location=Path("/b"), trust_tier="bundled"),
        ]
        stale = _make_tool_def("skill_tool", prompt_guidelines=["Stale preloaded guidance."])
        current = _make_tool_def("skill_tool", prompt_guidelines=["Current activated guidance."])
        renamed = _make_tool_def("trusted_skill__other", prompt_guidelines=["Renamed tool guidance."])
        monkeypatch.setitem(tool_definitions._skill_def_cache, id(ctx.config), [stale])
        ctx.tools.extra_definitions = [current, renamed]
        ctx.tools.skill_contributions = {"trusted_skill": ({}, [current, renamed])}

        text = self._guidance(ctx)
        assert "Current activated guidance." in text
        assert "Renamed tool guidance." in text
        assert "Stale preloaded guidance." not in text

    def test_workspace_activated_contributions_do_not_contribute(self, ctx):
        ctx.config.discovered_skills = [
            SkillInfo(name="ws_skill", description="", location=Path("/w"), trust_tier="workspace"),
        ]
        ws_def = _make_tool_def("ws_tool", prompt_guidelines=["Workspace activated guidance."])
        ctx.tools.extra_definitions = [ws_def]
        ctx.tools.skill_contributions = {"ws_skill": ({}, [ws_def])}

        assert "Workspace activated guidance." not in self._guidance(ctx)


# -- Promotion ledger (#2382) --------------------------------------------------


class TestToolPromotionLedger:
    """The ledger records, in discovery order, tools that entered the active
    set via a disclosure event, so build_tool_list can append them at the
    tools-array tail instead of re-sorting them into the middle."""

    def test_record_appends_names_with_reason(self, ctx):
        record_tool_promotions(ctx, {"bbb", "aaa"}, "tool_search")
        ledger = get_tool_promotions(ctx)
        # Within one event names are sorted: set iteration order varies
        # between processes and the ledger must be deterministic.
        assert [entry["name"] for entry in ledger] == ["aaa", "bbb"]
        assert all(entry["reason"] == "tool_search" for entry in ledger)

    def test_discovery_order_is_append_order(self, ctx):
        record_tool_promotions(ctx, {"ccc"}, "tool_search")
        record_tool_promotions(ctx, {"aaa"}, "activate_skill")
        assert [entry["name"] for entry in get_tool_promotions(ctx)] == ["ccc", "aaa"]

    def test_dedupe_first_reason_wins(self, ctx):
        record_tool_promotions(ctx, {"aaa"}, "tool_search")
        record_tool_promotions(ctx, {"aaa"}, "activate_skill")
        ledger = get_tool_promotions(ctx)
        assert len(ledger) == 1
        assert ledger[0]["reason"] == "tool_search"

    def test_ledger_lives_in_persisted_skills_data(self, ctx):
        """skills.data is sidecar-persisted, so the ledger survives restarts
        and the tail ordering stays stable across them."""
        record_tool_promotions(ctx, {"aaa"}, "tool_search")
        assert ctx.skills.data["tool_promotions"] == [{"name": "aaa", "reason": "tool_search"}]

    def test_get_tolerates_absent_ledger(self, ctx):
        assert get_tool_promotions(ctx) == []

    def test_get_tolerates_corrupt_ledger(self, ctx):
        ctx.skills.data["tool_promotions"] = "not-a-list"
        assert get_tool_promotions(ctx) == []


# -- Tail-append ordering (#2382) ----------------------------------------------


class TestOrderToolsByPromotions:
    @staticmethod
    def _names(defs):
        return [td["function"]["name"] for td in defs]

    def test_promoted_tools_append_at_tail_in_ledger_order(self):
        active = [_make_tool_def(n) for n in ("aaa", "bbb", "ccc")]
        promotions = [
            {"name": "ccc", "reason": "tool_search"},
            {"name": "aaa", "reason": "activate_skill"},
        ]
        ordered = order_tools_by_promotions(active, promotions)
        # Ledger order is discovery order: ccc was promoted first, so it
        # sits ahead of aaa at the tail.
        assert self._names(ordered) == ["bbb", "ccc", "aaa"]

    def test_base_tools_keep_their_relative_order(self):
        active = [_make_tool_def(n) for n in ("mmm", "aaa", "zzz")]
        promotions = [{"name": "zzz", "reason": "tool_search"}]
        ordered = order_tools_by_promotions(active, promotions)
        assert self._names(ordered) == ["mmm", "aaa", "zzz"]

    def test_empty_ledger_is_identity(self):
        active = [_make_tool_def(n) for n in ("aaa", "bbb")]
        assert order_tools_by_promotions(active, []) == active

    def test_ledgered_name_absent_from_active_changes_nothing(self):
        """A promotion that classification deferred (budget) stays deferred —
        ordering never invents membership."""
        active = [_make_tool_def(n) for n in ("aaa", "bbb")]
        promotions = [{"name": "ccc", "reason": "tool_search"}]
        assert order_tools_by_promotions(active, promotions) == active


# -- Active-membership floor (#2382) -------------------------------------------


class TestActiveMembershipFloor:
    """Once a tool is active for a conversation it stays active: a promotion
    must never evict it, even when the budget would no longer afford it."""

    def test_floor_keeps_budget_deferred_tool_active(self, config):
        tools = [_make_tool_def(f"tool_{i}", "x" * 200) for i in range(3)]
        config.agent.tool_context_budget_pct = 1.0
        cost = estimate_tool_tokens([tools[0]])
        config.compaction.max_tokens = cost * 2  # exactly two fit
        active, deferred, _ = classify_tools(tools, config)
        assert {td["function"]["name"] for td in active} == {"tool_0", "tool_1"}
        assert {td["function"]["name"] for td in deferred} == {"tool_2"}

        active2, deferred2, _ = classify_tools(tools, config, active_floor={"tool_2"})
        assert {td["function"]["name"] for td in active2} == {"tool_0", "tool_1", "tool_2"}
        assert {td["function"]["name"] for td in deferred2} == set()

    def test_tripped_tool_wins_over_floor(self, config):
        """The circuit breaker (#326) is a safety exclusion: a tripped tool
        stays deferred even when the floor names it."""
        tools = [_make_tool_def(f"tool_{i}", "x" * 200) for i in range(3)]
        config.agent.tool_context_budget_pct = 1.0
        config.compaction.max_tokens = estimate_tool_tokens([tools[0]]) * 2
        active, deferred, _ = classify_tools(tools, config, tripped_names={"tool_2"}, active_floor={"tool_2"})
        assert {td["function"]["name"] for td in active} == {"tool_0", "tool_1"}
        assert {td["function"]["name"] for td in deferred} == {"tool_2"}

    def test_suppressed_mcp_tool_wins_over_floor(self, config):
        """A suppressed on-demand MCP server (#2381) stays out of the payload
        even when the floor names its tools."""
        tools = [_make_tool_def("mcp__srv__thing", "x" * 200)]
        config.agent.tool_context_budget_pct = 1.0
        config.compaction.max_tokens = 100000
        active, deferred, _ = classify_tools(
            tools, config, suppressed_mcp_servers={"srv"}, active_floor={"mcp__srv__thing"}
        )
        assert active == []
        assert [td["function"]["name"] for td in deferred] == ["mcp__srv__thing"]

    def test_hidden_skill_tool_wins_over_floor(self, config):
        """Tools owned by a non-activated skill stay hidden regardless of the
        floor."""
        tools = [_make_tool_def(f"tool_{i}", "x" * 200) for i in range(3)]
        config.skill_tool_owners = {"tool_2": "some_skill"}
        config.agent.tool_context_budget_pct = 1.0
        config.compaction.max_tokens = estimate_tool_tokens([tools[0]]) * 2
        active, deferred, _ = classify_tools(tools, config, active_floor={"tool_2"})
        assert {td["function"]["name"] for td in active} == {"tool_0", "tool_1"}
        assert {td["function"]["name"] for td in deferred} == {"tool_2"}

    def test_record_grows_floor_monotonically(self, ctx):
        active = [_make_tool_def("tool_a"), _make_tool_def("tool_b")]
        record_active_floor(ctx, active)
        assert get_active_floor(ctx) == {"tool_a", "tool_b"}
        # A later, smaller active set does not shrink the floor.
        record_active_floor(ctx, [_make_tool_def("tool_c")])
        assert get_active_floor(ctx) == {"tool_a", "tool_b", "tool_c"}

    def test_record_is_a_noop_when_floor_already_covers(self, ctx):
        record_active_floor(ctx, [_make_tool_def("tool_a")])
        before = ctx.skills.data["tools_active_floor"]
        record_active_floor(ctx, [_make_tool_def("tool_a")])
        assert ctx.skills.data["tools_active_floor"] == before

    def test_floor_lives_in_persisted_skills_data(self, ctx):
        record_active_floor(ctx, [_make_tool_def("tool_a")])
        assert ctx.skills.data["tools_active_floor"] == ["tool_a"]

    def test_get_tolerates_absent_floor(self, ctx):
        assert get_active_floor(ctx) == set()


class TestSkillDefCacheLifecycle:
    """The preloaded skill-defs cache must not outlive the Config it was built for.

    ``_skill_def_cache`` is keyed by ``id(config)`` — a memory address, which
    CPython reuses once an object is collected. Without eviction, a later
    Config that lands on a collected Config's address is served that Config's
    defs: a skill-less Config poisons the entry, and the next Config renders
    a tool surface with no skill tools at all. That is the flaky
    prompt-surface snapshot failure (CI run 49503843035): the committed
    fixtures matched a surface with bundled-skill tools, while the poisoned
    render had none. ``weakref.finalize`` drops the entry when the Config is
    collected, so an address can only ever be served by its live occupant.
    """

    def test_entry_is_dropped_when_config_is_collected(self, tmp_path):
        from decafclaw.config import Config
        from decafclaw.config_types import AgentConfig, ReflectionConfig
        from decafclaw.context import Context
        from decafclaw.events import EventBus
        from decafclaw.tool_definitions import _preloaded_skill_defs
        from decafclaw.tools.native_tools import _skill_def_cache

        config = Config(
            agent=AgentConfig(
                data_home=str(tmp_path),
                id="cache-lifecycle",
                user_id="cache-lifecycle",
            ),
            reflection=ReflectionConfig(enabled=False),
        )
        ctx = Context(config=config, event_bus=EventBus(), context_id="cache-lifecycle")
        # A skill-less Config warms the cache with an empty list.
        assert _preloaded_skill_defs(ctx) == []
        config_id = id(config)
        assert config_id in _skill_def_cache

        ref = weakref.ref(config)
        del ctx, config
        gc.collect()
        assert ref() is None, "test setup: the Config must be collected"
        assert config_id not in _skill_def_cache, (
            "cache entry outlived its Config — a later Config reusing this address would be served stale defs"
        )

    def test_reused_address_is_not_served_a_dead_configs_defs(self, tmp_path):
        """End-to-end guard for the CI failure mode.

        After a skill-less Config is collected, a fresh Config must compute
        its own defs even if the allocator hands it the same address.
        """
        from decafclaw.config import Config
        from decafclaw.config_types import AgentConfig, ReflectionConfig
        from decafclaw.context import Context
        from decafclaw.events import EventBus
        from decafclaw.tool_definitions import _preloaded_skill_defs

        def make_config(skill_info=None):
            config = Config(
                agent=AgentConfig(
                    data_home=str(tmp_path / "home"),
                    id="cache-reuse",
                    user_id="cache-reuse",
                ),
                reflection=ReflectionConfig(enabled=False),
            )
            if skill_info is not None:
                config.discovered_skills = [skill_info]
            return config

        stale = make_config()
        stale_ctx = Context(config=stale, event_bus=EventBus(), context_id="cache-reuse")
        _preloaded_skill_defs(stale_ctx)
        del stale, stale_ctx
        gc.collect()
        # No manual cache cleanup here: the fix must evict the entry when the
        # Config is collected, and this test relies on that eviction.

        skill_dir = tmp_path / "skill"
        skill_dir.mkdir()
        (skill_dir / "tools.py").write_text(
            "def cache_probe(ctx):\n"
            "    return None\n\n"
            "TOOLS = {'cache_probe': cache_probe}\n"
            "TOOL_DEFINITIONS = [{'type': 'function', 'function': {"
            "'name': 'cache_probe', 'description': 'Probe.', "
            "'parameters': {'type': 'object', 'properties': {}}}}]\n"
        )
        probe = SkillInfo(
            name="cache_probe",
            description="",
            location=skill_dir,
            tools_location=skill_dir,
            has_native_tools=True,
            trust_tier="bundled",
        )
        fresh = make_config(skill_info=probe)
        fresh_ctx = Context(config=fresh, event_bus=EventBus(), context_id="cache-reuse")
        defs = _preloaded_skill_defs(fresh_ctx)
        assert [td["function"]["name"] for td in defs] == ["cache_probe"], (
            "fresh Config was served the collected Config's cached defs"
        )
