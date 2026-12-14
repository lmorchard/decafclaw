"""Core context composer tests: dataclasses, state, and constructor behavior.

Split from the former monolithic ``test_context_composer.py`` by concern (#1420).
See the sibling ``test_context_composer_{modes,retrieval,token_budget,assembly}.py
files for mode-specific, retrieval, token-budget, and assembly coverage."""

import json

from decafclaw.context_composer import ContextComposer
from decafclaw.context_types import ComposedContext, ComposerState, InjectionCursors, SourceEntry

# -- Dataclass construction


class TestSourceEntry:
    def test_construction(self):
        entry = SourceEntry(source="memory", tokens_estimated=100, items_included=3)
        assert entry.source == "memory"
        assert entry.tokens_estimated == 100
        assert entry.items_included == 3
        assert entry.items_truncated == 0
        assert entry.details == {}

    def test_with_details(self):
        entry = SourceEntry(
            source="tools",
            tokens_estimated=500,
            items_included=10,
            items_truncated=5,
            details={"deferred_mode": True},
        )
        assert entry.items_truncated == 5
        assert entry.details["deferred_mode"] is True


class TestComposedContext:
    def test_construction(self):
        ctx = ComposedContext(
            messages=[{"role": "system", "content": "hi"}],
            tools=[{"type": "function", "function": {"name": "test"}}],
            deferred_tools=[],
            total_tokens_estimated=100,
            sources=[],
        )
        assert len(ctx.messages) == 1
        assert len(ctx.tools) == 1
        assert ctx.total_tokens_estimated == 100
        assert ctx.retrieved_context_text == ""

    def test_with_retrieved_context(self):
        ctx = ComposedContext(
            messages=[],
            tools=[],
            deferred_tools=[],
            total_tokens_estimated=0,
            sources=[],
            retrieved_context_text="some memory context",
        )
        assert ctx.retrieved_context_text == "some memory context"


# -- ComposerState


class TestComposerState:
    def test_defaults(self):
        state = ComposerState()
        assert state.last_sources == []
        assert state.last_total_tokens_estimated == 0
        assert state.last_prompt_tokens_actual == 0
        assert state.last_completion_tokens_actual == 0
        assert state.injected_paths == set()
        assert state.injection_cursors == InjectionCursors()


# -- ContextComposer


class TestContextComposer:
    def test_creates_default_state(self):
        composer = ContextComposer()
        assert isinstance(composer.state, ComposerState)

    def test_uses_provided_state(self):
        state = ComposerState(last_total_tokens_estimated=42)
        composer = ContextComposer(state=state)
        assert composer.state.last_total_tokens_estimated == 42

    def test_record_actuals(self):
        composer = ContextComposer()
        composer.record_actuals(prompt_tokens=1500, completion_tokens=300)
        assert composer.state.last_prompt_tokens_actual == 1500
        assert composer.state.last_completion_tokens_actual == 300


class TestContextComposerOnContext:
    def test_ctx_has_composer_state(self, ctx):
        assert isinstance(ctx.composer, ComposerState)

    def test_fork_gets_fresh_composer(self, ctx):
        child = ctx.fork()
        assert child.composer is not ctx.composer

    def test_fork_shares_composer_when_explicit(self, ctx):
        child = ctx.fork(composer=ctx.composer)
        assert child.composer is ctx.composer

    def test_fork_for_tool_call_shares_composer(self, ctx):
        child = ctx.fork_for_tool_call("call-123")
        assert child.composer is ctx.composer


# -- Tools-array prefix stability (#2382) --------------------------------------


def _tool_def(name, description="A tool."):
    return {
        "type": "function",
        "function": {"name": name, "description": description, "parameters": {"type": "object", "properties": {}}},
    }


class TestToolsPrefixStability:
    """The active tools array must be byte-identical across steady turns, and
    disclosures (tool_search fetches) must append at the tail without moving
    or evicting anything already in place."""

    @staticmethod
    def _names(defs):
        return [td["function"]["name"] for td in defs]

    def test_steady_turns_produce_byte_identical_tools(self, ctx):
        from decafclaw.tool_definitions import build_tool_list

        defs = [_tool_def(f"tool_{i}") for i in range(5)]
        first, _, _ = build_tool_list(ctx, all_defs=defs)
        second, _, _ = build_tool_list(ctx, all_defs=defs)
        assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)

    def test_promotion_appends_at_tail_leaving_earlier_entries_in_place(self, ctx):
        from decafclaw.tool_definitions import build_tool_list
        from decafclaw.tools.tool_registry import add_fetched_tools

        # Tight budget: tool_c is deferred at turn 0.
        defs = [_tool_def("tool_a", "x" * 200), _tool_def("tool_b", "x" * 200), _tool_def("tool_c", "x" * 200)]
        ctx.config.agent.tool_context_budget_pct = 1.0
        from decafclaw.tools.tool_registry import estimate_tool_tokens

        ctx.config.compaction.max_tokens = estimate_tool_tokens([defs[2]]) * 2
        first, _, _ = build_tool_list(ctx, all_defs=defs)
        assert self._names(first)[:2] == ["tool_a", "tool_b"]
        assert "tool_c" not in self._names(first)

        # tool_search promotes tool_c: it must land at the tail, with every
        # earlier entry untouched.
        add_fetched_tools(ctx, {"tool_c"})
        second, _, _ = build_tool_list(ctx, all_defs=defs)
        assert self._names(second)[-1] == "tool_c"
        assert self._names(second)[:2] == self._names(first)[:2]

    def test_promotion_does_not_evict_base_tools(self, ctx):
        from decafclaw.tool_definitions import build_tool_list
        from decafclaw.tools.tool_registry import add_fetched_tools

        # Budget affords 3 of 5 tools, so two stay deferred and tool_search
        # remains in the array before and after the promotion.
        defs = [_tool_def(f"tool_{i}", "x" * 200) for i in range(5)]
        ctx.config.agent.tool_context_budget_pct = 1.0
        from decafclaw.tools.tool_registry import estimate_tool_tokens

        ctx.config.compaction.max_tokens = estimate_tool_tokens([defs[0]]) * 3
        first, _, _ = build_tool_list(ctx, all_defs=defs)
        first_names = set(self._names(first))
        assert "tool_search" in first_names
        assert "tool_3" not in first_names

        add_fetched_tools(ctx, {"tool_3"})
        second, _, _ = build_tool_list(ctx, all_defs=defs)
        second_names = set(self._names(second))
        # Every previously active tool is still active — nothing was evicted
        # to make room for the promotion, and tool_search survives.
        assert first_names <= second_names
        assert "tool_search" in second_names
        assert "tool_3" in second_names

    def test_floor_keeps_previously_active_tool_active_across_turns(self, ctx):
        """Monotonic membership: a tool the budget would no longer afford
        stays active because the conversation already showed it."""
        from decafclaw.tool_definitions import build_tool_list

        defs = [_tool_def(f"tool_{i}", "x" * 200) for i in range(3)]
        ctx.config.agent.tool_context_budget_pct = 1.0
        from decafclaw.tools.tool_registry import estimate_tool_tokens

        cost = estimate_tool_tokens([defs[0]])
        ctx.config.compaction.max_tokens = cost * 2
        first, _, _ = build_tool_list(ctx, all_defs=defs)
        assert "tool_2" not in self._names(first)

        # The budget shrinks below what tool_1 needs: the floor (recorded
        # from the first build) keeps it active instead of evicting it.
        ctx.config.compaction.max_tokens = cost
        second, _, _ = build_tool_list(ctx, all_defs=defs)
        assert "tool_1" in self._names(second)
        assert "tool_0" in self._names(second)
