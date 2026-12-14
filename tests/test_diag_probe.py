"""Tests for the minimal OK prefix-rent probe (#2284).

The probe assembles two "Reply with exactly: OK" requests — a bare baseline
(no skills, no MCP schemas, no context extensions) and the full configured
harness — and measures the fixed-prefix delta between them. Offline mode
estimates deterministically via token estimation (no network); live mode
makes a single minimal completion and surfaces provider-reported usage.
"""

import pytest

from decafclaw.context_types import SourceEntry
from decafclaw.diag_probe import PROBE_USER_MESSAGE, live_probe, probe_prefix_rent
from decafclaw.util import estimate_tokens


def _component(report, name):
    return next(c for c in report.components if c.name == name)


def _unlimited_tool_budget(ctx, monkeypatch):
    """Pin the MCP registry off and remove the tool-budget ceiling so the
    active/deferred split in the probe is deterministic."""
    monkeypatch.setattr("decafclaw.mcp_client.get_registry", lambda: None)
    monkeypatch.setattr(ctx.config.agent, "tool_context_budget_pct", 1.0)
    monkeypatch.setattr(ctx.config.agent, "tool_context_budget_max_tokens", 0)


def _mcp_tool_def(name="mcp__demo__one", description="D" * 400):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    }


# -- Offline (dry-run) mode ---------------------------------------------------


def test_offline_probe_makes_no_llm_call(ctx, monkeypatch):
    """Offline mode assembles and estimates without any LLM call."""

    async def boom(*args, **kwargs):
        raise AssertionError("offline probe must not call the LLM")

    monkeypatch.setattr("decafclaw.context.call_llm", boom)
    report = probe_prefix_rent(ctx, calls=5)
    assert report.mode == "offline"
    assert report.user_message == "Reply with exactly: OK"
    assert PROBE_USER_MESSAGE == "Reply with exactly: OK"


def test_offline_probe_reports_distinct_bare_and_configured_totals(ctx, monkeypatch):
    """The probe computes distinct token counts for bare vs configured
    assembly, and the delta/projected rent follow from them."""
    _unlimited_tool_budget(ctx, monkeypatch)
    ctx.config.system_prompt = "S" * 4000  # ~1000 estimated tokens

    report = probe_prefix_rent(ctx, calls=10)

    assert report.bare_tokens == estimate_tokens(PROBE_USER_MESSAGE)
    assert report.configured_tokens > report.bare_tokens
    assert report.delta == report.configured_tokens - report.bare_tokens
    assert report.calls == 10
    assert report.projected_rent == report.delta * 10
    # The configured total is the sum of the attributed components.
    assert report.configured_tokens == sum(c.tokens_estimated for c in report.components)


def test_offline_probe_attributes_components(ctx, monkeypatch):
    """Deltas are attributed across system prompt, tool definitions, MCP
    tools, deferred summary, and context extensions."""
    _unlimited_tool_budget(ctx, monkeypatch)
    ctx.config.system_prompt = "S" * 400  # exactly 100 estimated tokens
    ctx.tools.mcp_definitions = [_mcp_tool_def()]
    # A HEAD-slot extension contributes 77 tokens on top of the last compose.
    ctx.composer.last_sources = [
        SourceEntry(source="system_prompt", tokens_estimated=100, items_included=1, slot="head"),
        SourceEntry(source="tools", tokens_estimated=50, items_included=1),
        SourceEntry(source="vault_guide", tokens_estimated=77, items_included=1, slot="head"),
    ]

    report = probe_prefix_rent(ctx)

    assert _component(report, "system_prompt").tokens_estimated == 100
    assert _component(report, "system_prompt").items == 1
    assert _component(report, "tool_definitions").tokens_estimated > 0
    assert _component(report, "tool_definitions").items > 0
    assert _component(report, "mcp_tools").tokens_estimated > 0
    assert _component(report, "mcp_tools").items == 1
    assert _component(report, "deferred_summary").tokens_estimated == 0
    assert _component(report, "extensions").tokens_estimated == 77
    # Every required component is present in the report.
    names = {c.name for c in report.components}
    assert {"system_prompt", "tool_definitions", "mcp_tools", "deferred_summary", "extensions"} <= names


def test_offline_probe_counts_deferred_summary(ctx, monkeypatch):
    """When the tool budget forces deferral, the deferred catalogue text is
    attributed to the deferred_summary component, not the active tools."""
    monkeypatch.setattr("decafclaw.mcp_client.get_registry", lambda: None)
    # A tiny budget defers everything that is not in the critical floor.
    monkeypatch.setattr(ctx.config.agent, "tool_context_budget_pct", 0.0001)
    monkeypatch.setattr(ctx.config.agent, "tool_context_budget_max_tokens", 0)
    ctx.config.system_prompt = ""

    report = probe_prefix_rent(ctx)

    deferred = _component(report, "deferred_summary")
    assert deferred.tokens_estimated > 0
    assert deferred.items > 0


def test_probe_does_not_mutate_conversation_state(ctx, monkeypatch):
    """The probe runs on an isolated fork: the conversation's own ToolState
    (deferred_pool bookkeeping) and composer sources are untouched."""
    _unlimited_tool_budget(ctx, monkeypatch)
    tools_before = ctx.tools
    sources_before = ctx.composer.last_sources

    probe_prefix_rent(ctx)

    assert ctx.tools is tools_before
    assert ctx.tools.deferred_pool == []
    assert ctx.composer.last_sources is sources_before


# -- Live (provider) mode -----------------------------------------------------


@pytest.mark.asyncio
async def test_live_probe_uses_single_minimal_completion(ctx, monkeypatch):
    """Live mode makes exactly one LLM call carrying the probe user message
    and surfaces provider-reported prompt_tokens / cached_tokens."""
    monkeypatch.setattr("decafclaw.mcp_client.get_registry", lambda: None)
    ctx.config.system_prompt = "You are a helpful agent."
    calls = []

    async def fake_call(config, messages, tools=None, **kwargs):
        calls.append({"messages": messages, "tools": tools})
        return {
            "content": "OK",
            "role": "assistant",
            "tool_calls": None,
            "usage": {"prompt_tokens": 1234, "cached_tokens": 500, "completion_tokens": 1},
        }

    monkeypatch.setattr("decafclaw.context.call_llm", fake_call)

    report = await live_probe(ctx, calls=3)

    assert report.mode == "live"
    assert report.live_usage["prompt_tokens"] == 1234
    assert report.live_usage["cached_tokens"] == 500
    assert report.live_usage["completion_tokens"] == 1
    assert report.calls == 3
    # Exactly one minimal completion, ending in the probe message.
    assert len(calls) == 1
    messages = calls[0]["messages"]
    assert messages[-1] == {"role": "user", "content": "Reply with exactly: OK"}
    assert messages[0]["role"] == "system"
    # The configured harness ships its active tool schemas on the call.
    assert calls[0]["tools"]


@pytest.mark.asyncio
async def test_live_probe_without_provider_usage(ctx, monkeypatch):
    """A provider that reports no usage still yields a report with the
    measured fields unset (None), not an exception."""
    monkeypatch.setattr("decafclaw.mcp_client.get_registry", lambda: None)

    async def fake_call(config, messages, tools=None, **kwargs):
        return {"content": "OK", "role": "assistant", "tool_calls": None, "usage": {}}

    monkeypatch.setattr("decafclaw.context.call_llm", fake_call)

    report = await live_probe(ctx)

    assert report.mode == "live"
    assert report.live_usage["prompt_tokens"] is None
    assert report.live_usage["cached_tokens"] is None
    # Estimates still stand on their own.
    assert report.configured_tokens > 0
    assert report.delta == report.configured_tokens - report.bare_tokens
