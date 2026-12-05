"""Graceful degradation when a tool repeatedly fails (#326).

When a tool's circuit breaker trips (#325 owns the trip machinery), the
prompt side must degrade gracefully (#326 owns this):

- the tripped tool is omitted from the active tool definitions,
- the deferred catalogue labels it with ``[degraded: repeated errors]``,
- a ``<tool_degradation>`` system message tells the model to fall back or
  inform the user,
- healthy tools are unaffected everywhere.
"""

from unittest.mock import AsyncMock, patch

import pytest

from decafclaw.context import ToolState
from decafclaw.context_composer import ContextComposer
from decafclaw.context_types import ComposerMode
from decafclaw.tool_definitions import build_tool_list
from decafclaw.tools.tool_registry import (
    DEGRADED_NOTICE,
    build_deferred_list_text,
    build_degradation_guidance_text,
    classify_tools,
)


def _make_tool_def(name, description="A tool.", priority=None):
    td = {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": {}},
        },
    }
    if priority is not None:
        td["priority"] = priority
    return td


# -- State contract -----------------------------------------------------------


class TestToolStateTrippedTools:
    def test_default_empty(self):
        """A fresh ToolState starts with no tripped tools."""
        assert ToolState().tripped_tools == set()

    def test_fresh_context_resets_degraded_status(self, ctx):
        """Degraded status is per-conversation: a new Context starts clean
        even after another context recorded trips (#326 boundary)."""
        ctx.tools.tripped_tools.add("flaky_tool")
        from decafclaw.context import Context
        from decafclaw.events import EventBus

        fresh = Context(config=ctx.config, event_bus=EventBus())
        assert fresh.tools.tripped_tools == set()


# -- classify_tools omits tripped tools ----------------------------------------


class TestClassifyToolsTripped:
    def test_tripped_tool_omitted_from_active(self, config):
        config.agent.tool_context_budget_pct = 1.0
        config.compaction.max_tokens = 1000000
        tools = [_make_tool_def("healthy"), _make_tool_def("flaky")]
        active, deferred, _ = classify_tools(tools, config, tripped_names={"flaky"})
        active_names = {td["function"]["name"] for td in active}
        deferred_names = {td["function"]["name"] for td in deferred}
        assert "healthy" in active_names
        assert "flaky" not in active_names
        # Tripped tools stay reachable via the deferred pool (tool_search),
        # labelled in the catalogue rather than silently gone.
        assert "flaky" in deferred_names

    def test_tripped_wins_over_critical_floor(self, config):
        """Even a critical tool is omitted once its breaker trips — the
        model must not receive an active schema for a repeatedly failing
        tool (#326 Intended Result)."""
        config.agent.tool_context_budget_pct = 1.0
        config.compaction.max_tokens = 1000000
        tools = [_make_tool_def("always", priority="critical"), _make_tool_def("flaky", priority="critical")]
        active, deferred, _ = classify_tools(tools, config, tripped_names={"flaky"})
        active_names = {td["function"]["name"] for td in active}
        deferred_names = {td["function"]["name"] for td in deferred}
        assert "always" in active_names
        assert "flaky" not in active_names
        assert "flaky" in deferred_names

    def test_tripped_wins_over_fetched_promotion(self, config):
        """An explicitly fetched tool is force-critical; tripping still
        removes its active schema."""
        config.agent.tool_context_budget_pct = 1.0
        config.compaction.max_tokens = 1000000
        tools = [_make_tool_def("fetched")]
        active, deferred, _ = classify_tools(tools, config, fetched_names={"fetched"}, tripped_names={"fetched"})
        active_names = {td["function"]["name"] for td in active}
        assert "fetched" not in active_names
        assert [td["function"]["name"] for td in deferred] == ["fetched"]

    def test_healthy_tools_unaffected(self, config):
        """With no tripped names, classification is unchanged."""
        config.agent.tool_context_budget_pct = 1.0
        config.compaction.max_tokens = 1000000
        tools = [_make_tool_def("a"), _make_tool_def("b")]
        active_with, _, _ = classify_tools(tools, config)
        active_without, _, _ = classify_tools(tools, config, tripped_names=set())
        assert [td["function"]["name"] for td in active_with] == [td["function"]["name"] for td in active_without]

    def test_empty_tripped_names_is_noop(self, config):
        config.agent.tool_context_budget_pct = 1.0
        config.compaction.max_tokens = 1000000
        tools = [_make_tool_def("a"), _make_tool_def("b")]
        active, deferred, _ = classify_tools(tools, config, tripped_names=None)
        assert len(active) == 2
        assert deferred == []


# -- Deferred catalogue labels degraded tools -----------------------------------


class TestDeferredCatalogueDegradedLabel:
    def test_degraded_tool_labelled(self):
        defs = [_make_tool_def("flaky", "Fetches flaky data.")]
        text = build_deferred_list_text(defs, core_names={"flaky"}, degraded_names={"flaky"})
        assert f"- flaky — Fetches flaky data. {DEGRADED_NOTICE}" in text

    def test_notice_text_exact(self):
        """The catalogue label is exactly `[degraded: repeated errors]`."""
        assert DEGRADED_NOTICE == "[degraded: repeated errors]"
        defs = [_make_tool_def("flaky")]
        text = build_deferred_list_text(defs, core_names={"flaky"}, degraded_names={"flaky"})
        assert any(line.rstrip().endswith(DEGRADED_NOTICE) for line in text.splitlines())

    def test_healthy_tools_not_labelled(self):
        defs = [_make_tool_def("healthy"), _make_tool_def("flaky")]
        text = build_deferred_list_text(defs, core_names={"healthy", "flaky"}, degraded_names={"flaky"})
        lines = {line.split(" — ")[0]: line for line in text.splitlines() if line.startswith("- ")}
        assert DEGRADED_NOTICE in lines["- flaky"]
        assert DEGRADED_NOTICE not in lines["- healthy"]

    def test_no_degraded_names_renders_plain(self):
        defs = [_make_tool_def("a")]
        text = build_deferred_list_text(defs, core_names={"a"})
        assert DEGRADED_NOTICE not in text
        assert "- a — A tool." in text

    def test_mcp_tool_labelled(self):
        defs = [_make_tool_def("mcp__srv__flaky")]
        text = build_deferred_list_text(defs, core_names=set(), degraded_names={"mcp__srv__flaky"})
        assert DEGRADED_NOTICE in text


# -- Degradation guidance block -------------------------------------------------


class TestDegradationGuidanceText:
    def test_none_when_empty(self):
        assert build_degradation_guidance_text(None) is None
        assert build_degradation_guidance_text(set()) is None

    def test_names_and_fallback_instruction(self):
        text = build_degradation_guidance_text({"web_search", "flaky"})
        assert text is not None
        assert text.startswith("<tool_degradation>")
        assert text.endswith("</tool_degradation>")
        # Both degraded tools are named...
        assert "web_search" in text
        assert "flaky" in text
        # ...and the model is told to fall back or tell the user.
        assert "alternative" in text
        assert "user" in text

    def test_empty_names_skipped(self):
        """Blank entries never reach the prompt."""
        assert build_degradation_guidance_text({""}) is None


# -- build_tool_list wiring ------------------------------------------------------


class TestBuildToolListDegradation:
    def test_tripped_tool_omitted_and_labelled(self, ctx):
        ctx.config.agent.tool_context_budget_pct = 1.0
        ctx.config.compaction.max_tokens = 1000000
        tools = [
            _make_tool_def("current_time", "Return the current date and time."),
            _make_tool_def("wait", "Pause for a number of seconds."),
        ]
        ctx.tools.tripped_tools = {"wait"}
        active, deferred_text, _ = build_tool_list(ctx, all_defs=tools)
        active_names = {td["function"]["name"] for td in active}
        assert "wait" not in active_names
        assert "current_time" in active_names
        assert deferred_text is not None
        # The tripped tool's catalogue line carries the degradation label...
        wait_line = next(line for line in deferred_text.splitlines() if line.startswith("- wait"))
        assert wait_line.endswith(DEGRADED_NOTICE)
        # ...and no healthy line does.
        assert all(line.startswith("- wait") for line in deferred_text.splitlines() if DEGRADED_NOTICE in line)

    def test_no_trips_unchanged(self, ctx):
        ctx.config.agent.tool_context_budget_pct = 1.0
        ctx.config.compaction.max_tokens = 1000000
        tools = [_make_tool_def("a"), _make_tool_def("b")]
        active, deferred_text, _ = build_tool_list(ctx, all_defs=tools)
        assert len(active) == 2
        assert deferred_text is None


# -- Composer injection ----------------------------------------------------------


class TestComposeDegradationInjection:
    @pytest.mark.asyncio
    async def test_degradation_message_injected(self, ctx, config):
        config.system_prompt = "You are a test agent."
        config.agent.tool_context_budget_pct = 1.0
        config.compaction.max_tokens = 1000000
        tools = [
            _make_tool_def("current_time", "Return the current date and time."),
            _make_tool_def("wait", "Pause for a number of seconds."),
        ]
        ctx.tools.tripped_tools = {"wait"}
        with (
            patch("decafclaw.context_tools.collect_all_tool_defs", return_value=tools),
            patch(
                "decafclaw.extensions.vault_retrieval.retrieve_memory_context", new_callable=AsyncMock, return_value=[]
            ),
        ):
            composer = ContextComposer()
            composed = await composer.compose(ctx, "hello", [], mode=ComposerMode.INTERACTIVE)

        degradation_msgs = [
            m
            for m in composed.messages
            if m.get("role") == "system" and m.get("content", "").startswith("<tool_degradation>")
        ]
        assert len(degradation_msgs) == 1
        content = degradation_msgs[0]["content"]
        assert "wait" in content
        assert "alternative" in content
        # Tripped tool has no active schema; healthy tool does.
        tool_names = {td["function"]["name"] for td in composed.tools}
        assert "wait" not in tool_names
        assert "current_time" in tool_names
        # Deferred catalogue labels the degraded tool — and only that one.
        labelled = [
            line
            for m in composed.messages
            for line in str(m.get("content", "")).splitlines()
            if DEGRADED_NOTICE in line
        ]
        assert labelled and all(line.startswith("- wait") for line in labelled)
        # Diagnostics account for the injected block.
        assert any(s.source == "tool_degradation" and s.tokens_estimated > 0 for s in composed.sources)

    @pytest.mark.asyncio
    async def test_no_degradation_message_when_healthy(self, ctx, config):
        config.system_prompt = "You are a test agent."
        config.agent.tool_context_budget_pct = 1.0
        config.compaction.max_tokens = 1000000
        tools = [_make_tool_def("healthy"), _make_tool_def("other")]
        with (
            patch("decafclaw.context_tools.collect_all_tool_defs", return_value=tools),
            patch(
                "decafclaw.extensions.vault_retrieval.retrieve_memory_context", new_callable=AsyncMock, return_value=[]
            ),
        ):
            composer = ContextComposer()
            composed = await composer.compose(ctx, "hello", [], mode=ComposerMode.INTERACTIVE)

        assert not any(
            m.get("role") == "system" and m.get("content", "").startswith("<tool_degradation>")
            for m in composed.messages
        )
        tool_names = {td["function"]["name"] for td in composed.tools}
        assert tool_names == {"healthy", "other"}

    @pytest.mark.asyncio
    async def test_healthy_tool_prompt_unaffected_by_other_trips(self, ctx, config):
        """A tripped tool elsewhere must not alter how healthy tools are
        presented: they keep their active schema and plain catalogue lines."""
        config.system_prompt = "You are a test agent."
        config.agent.tool_context_budget_pct = 1.0
        config.compaction.max_tokens = 1000000
        tools = [
            _make_tool_def("current_time", "Return the current date and time."),
            _make_tool_def("wait", "Pause for a number of seconds."),
        ]
        ctx.tools.tripped_tools = {"wait"}
        with (
            patch("decafclaw.context_tools.collect_all_tool_defs", return_value=tools),
            patch(
                "decafclaw.extensions.vault_retrieval.retrieve_memory_context", new_callable=AsyncMock, return_value=[]
            ),
        ):
            composer = ContextComposer()
            composed = await composer.compose(ctx, "hello", [], mode=ComposerMode.INTERACTIVE)

        all_text = "\n".join(str(m.get("content", "")) for m in composed.messages)
        labelled = [line for line in all_text.splitlines() if DEGRADED_NOTICE in line]
        assert all(line.startswith("- wait") for line in labelled)
        assert "current_time" in {td["function"]["name"] for td in composed.tools}


# -- sync_tool_messages in-place updates -----------------------------------------


class TestSyncToolMessagesDegradation:
    def test_inserts_degradation_message(self):
        messages = [
            {"role": "system", "content": "base prompt"},
            {"role": "user", "content": "hello"},
        ]
        ContextComposer.sync_tool_messages(
            messages,
            None,
            None,
            degradation_text="<tool_degradation>\nx\n</tool_degradation>",
        )
        assert messages[1]["content"].startswith("<tool_degradation>")
        assert messages[2]["content"] == "hello"

    def test_updates_in_place(self):
        messages = [
            {"role": "system", "content": "base prompt"},
            {"role": "system", "content": "<tool_degradation>\nold\n</tool_degradation>"},
            {"role": "user", "content": "hello"},
        ]
        ContextComposer.sync_tool_messages(
            messages,
            None,
            None,
            degradation_text="<tool_degradation>\nnew\n</tool_degradation>",
        )
        assert len(messages) == 3
        assert messages[1]["content"] == "<tool_degradation>\nnew\n</tool_degradation>"

    def test_removed_when_breaker_resets(self):
        messages = [
            {"role": "system", "content": "base prompt"},
            {"role": "system", "content": "<tool_degradation>\nx\n</tool_degradation>"},
            {"role": "user", "content": "hello"},
        ]
        ContextComposer.sync_tool_messages(messages, None, None, degradation_text=None)
        assert len(messages) == 2
        assert messages[1]["content"] == "hello"

    def test_ordered_after_deferred_and_guidance(self):
        messages = [
            {"role": "system", "content": "base prompt"},
            {"role": "user", "content": "hello"},
        ]
        ContextComposer.sync_tool_messages(
            messages,
            deferred_text="<deferred_tools>\nd\n</deferred_tools>",
            guidance_text="<tool_guidance>\ng\n</tool_guidance>",
            degradation_text="<tool_degradation>\nx\n</tool_degradation>",
        )
        contents = [m["content"] for m in messages]
        assert contents[1].startswith("<deferred_tools>")
        assert contents[2].startswith("<tool_guidance>")
        assert contents[3].startswith("<tool_degradation>")
        assert contents[4] == "hello"

    def test_preserves_vault_guide_position(self):
        messages = [
            {"role": "system", "content": "system prompt"},
            {"role": "system", "content": "<vault_guide>guide</vault_guide>"},
            {"role": "user", "content": "hi"},
        ]
        ContextComposer.sync_tool_messages(
            messages,
            None,
            None,
            degradation_text="<tool_degradation>\nx\n</tool_degradation>",
        )
        assert messages[1]["content"] == "<vault_guide>guide</vault_guide>"
        assert messages[2]["content"].startswith("<tool_degradation>")
        assert messages[3]["content"] == "hi"

    def test_backwards_compatible_three_arg_call(self):
        """Existing three-argument callers keep working (#326 added the
        degradation parameter with a default)."""
        messages = [
            {"role": "system", "content": "base prompt"},
            {"role": "user", "content": "hello"},
        ]
        ContextComposer.sync_tool_messages(
            messages,
            "<deferred_tools>\nd\n</deferred_tools>",
            "<tool_guidance>\ng\n</tool_guidance>",
        )
        assert len(messages) == 4
