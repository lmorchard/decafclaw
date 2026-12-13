"""Minimal OK prefix-rent probe (#2284).

A lightweight diagnostic self-test: assemble two ``"Reply with exactly:
OK"`` requests — a bare baseline (no skills, no MCP schemas, no optional
context extensions) and the full configured harness — and measure the
fixed-prefix delta between them, then project the harness rent across
N-call tasks.

Two modes:

- **Offline** (:func:`probe_prefix_rent`): deterministic token estimation
  via the same assembly primitives production composition uses
  (:func:`~decafclaw.context_pipeline.compose_system_prompt`,
  :func:`~decafclaw.tool_definitions.build_tool_list`). No network; safe
  for CI.
- **Live** (:func:`live_probe`): one minimal completion against the
  configured model, surfacing the provider-reported ``prompt_tokens`` /
  ``cached_tokens`` when returned.

The probe never alters production prompt composition or auto-disables
skills/MCP servers: it assembles a dry-run payload on an isolated fork
and reports estimates (plus measured usage in live mode) only.
"""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from .context_pipeline import compose_system_prompt
from .context_types import FIXED_PREFIX_SOURCES
from .mcp_client import parse_mcp_tool_name
from .tool_definitions import build_tool_list
from .tools.tool_registry import estimate_tool_tokens
from .util import estimate_tokens

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)

# The probe message: the cheapest completion that still exercises the
# whole prefix. Everything before it (system prompt, tool schemas, HEAD-slot
# extensions) is the fixed rent the harness pays per call.
PROBE_USER_MESSAGE = "Reply with exactly: OK"

DEFAULT_PROBE_CALLS = 10
MAX_PROBE_CALLS = 1000

# Human-readable labels for the component rows in the rendered report.
_COMPONENT_LABELS = {
    "system_prompt": "System prompt",
    "tool_definitions": "Tool definitions",
    "mcp_tools": "MCP tool definitions",
    "deferred_summary": "Deferred summary",
    "tool_guidance": "Tool guidance",
    "extensions": "Extensions",
}


@dataclass
class ProbeComponent:
    """One attributed piece of the configured harness's fixed prefix."""

    name: str
    tokens_estimated: int
    items: int = 0

    @property
    def label(self) -> str:
        return _COMPONENT_LABELS.get(self.name, self.name)


@dataclass
class ProbePayload:
    """The dry-run configured-harness payload a probe assembles."""

    system_text: str
    active_tools: list[dict]
    deferred_text: str | None
    guidance_text: str | None
    components: list[ProbeComponent] = field(default_factory=list)

    @property
    def configured_tokens(self) -> int:
        return sum(c.tokens_estimated for c in self.components)


@dataclass
class ProbeReport:
    """Result of one prefix-rent probe run."""

    mode: str  # "offline" (estimated) or "live" (provider-reported usage)
    user_message: str
    calls: int
    bare_tokens: int
    configured_tokens: int
    delta: int
    projected_rent: int
    components: list[ProbeComponent] = field(default_factory=list)
    # Live mode only: the provider's own accounting for the single probe
    # completion. Values are None when the provider reported no usage.
    live_usage: dict | None = None


def _isolate(ctx: "Context") -> "Context":
    """Shallow-copy ctx with a fresh ToolState.

    ``build_tool_list`` rebinds ``ctx.tools.deferred_pool`` as a side
    effect; giving the probe its own ToolState keeps that bookkeeping from
    leaking into the live conversation's tool state.
    """
    child = copy.copy(ctx)
    child.tools = replace(ctx.tools)
    return child


def _clamp_calls(calls: int) -> int:
    try:
        return max(1, min(int(calls), MAX_PROBE_CALLS))
    except (TypeError, ValueError):
        return DEFAULT_PROBE_CALLS


def _extension_sources(ctx: "Context") -> list:
    """HEAD-slot composer contributions that are not the system prompt,
    specialist profile, or tool schemas — the extension rent the last
    compose mounted. Empty on a fresh conversation (nothing composed yet).
    """
    return [
        entry
        for entry in (ctx.composer.last_sources or [])
        if entry.slot == "head" and entry.source not in FIXED_PREFIX_SOURCES
    ]


def assemble_probe_payload(ctx: "Context") -> ProbePayload:
    """Assemble the configured harness's fixed-prefix payload (dry-run).

    Uses the same primitives as production composition on an isolated
    fork, so the probe measures what the harness would actually pay
    without altering it. Attributes the payload across system prompt,
    active tool definitions, MCP tool definitions, deferred summary, tool
    guidance, and context extensions.
    """
    probe_ctx = _isolate(ctx)
    system_text, _system_entry = compose_system_prompt(probe_ctx.config, probe_ctx)
    active_tools, deferred_text, guidance_text = build_tool_list(probe_ctx)

    mcp_defs: list[dict] = []
    builtin_defs: list[dict] = []
    for td in active_tools:
        name = td.get("function", {}).get("name", "")
        if parse_mcp_tool_name(name) is not None:
            mcp_defs.append(td)
        else:
            builtin_defs.append(td)

    extension_entries = _extension_sources(ctx)
    components = [
        ProbeComponent("system_prompt", estimate_tokens(system_text), 1 if system_text else 0),
        ProbeComponent("tool_definitions", estimate_tool_tokens(builtin_defs), len(builtin_defs)),
        ProbeComponent("mcp_tools", estimate_tool_tokens(mcp_defs), len(mcp_defs)),
        ProbeComponent(
            "deferred_summary",
            estimate_tokens(deferred_text) if deferred_text else 0,
            len(probe_ctx.tools.deferred_pool),
        ),
        ProbeComponent(
            "tool_guidance",
            estimate_tokens(guidance_text) if guidance_text else 0,
            1 if guidance_text else 0,
        ),
        ProbeComponent(
            "extensions",
            sum(entry.tokens_estimated for entry in extension_entries),
            len(extension_entries),
        ),
    ]
    return ProbePayload(
        system_text=system_text,
        active_tools=active_tools,
        deferred_text=deferred_text,
        guidance_text=guidance_text,
        components=components,
    )


def probe_prefix_rent(ctx: "Context", *, calls: int = DEFAULT_PROBE_CALLS) -> ProbeReport:
    """Offline (dry-run) probe: deterministic token estimates, no network.

    Measures the bare baseline (the probe user message alone) against the
    configured harness assembly and projects the harness rent across
    ``calls`` LLM calls as an uncached upper bound.
    """
    payload = assemble_probe_payload(ctx)
    bare = estimate_tokens(PROBE_USER_MESSAGE)
    configured = payload.configured_tokens
    n_calls = _clamp_calls(calls)
    return ProbeReport(
        mode="offline",
        user_message=PROBE_USER_MESSAGE,
        calls=n_calls,
        bare_tokens=bare,
        configured_tokens=configured,
        delta=configured - bare,
        projected_rent=(configured - bare) * n_calls,
        components=payload.components,
    )


async def live_probe(ctx: "Context", *, calls: int = DEFAULT_PROBE_CALLS) -> ProbeReport:
    """Live probe: one minimal completion against the configured model.

    Sends the configured harness (system prompt, deferred/guidance blocks,
    active tool schemas) with the probe user message and surfaces the
    provider-reported ``prompt_tokens`` / ``cached_tokens``. The bare
    baseline stays estimated — the measured side is the configured
    harness's real first-call cost. The probe call is measurement only:
    its usage is reported, never folded into the conversation's counters.
    """
    payload = assemble_probe_payload(ctx)
    messages: list[dict] = []
    if payload.system_text:
        messages.append({"role": "system", "content": payload.system_text})
    if payload.deferred_text:
        messages.append({"role": "system", "content": payload.deferred_text})
    if payload.guidance_text:
        messages.append({"role": "system", "content": payload.guidance_text})
    messages.append({"role": "user", "content": PROBE_USER_MESSAGE})

    response = await ctx.llm().complete(messages, tools=payload.active_tools)
    usage = (response or {}).get("usage") or {}

    report = probe_prefix_rent(ctx, calls=calls)
    report.mode = "live"
    report.live_usage = {
        "prompt_tokens": usage.get("prompt_tokens"),
        "cached_tokens": usage.get("cached_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
    }
    return report


def _fmt_measured(value: object) -> str:
    return f"{value:,}" if isinstance(value, int) else "not reported"


def render_probe_report(report: ProbeReport) -> str:
    """Render a probe report as markdown for the tool response."""
    lines = [
        "## Prefix Rent Probe (#2284)",
        "",
        f'**Probe message:** "{report.user_message}" — the cheapest possible completion, measured twice: bare baseline vs configured harness.',
        (
            "**Mode:** live (one minimal completion, provider-reported usage)"
            if report.mode == "live"
            else "**Mode:** offline estimate (no network call)"
        ),
        "",
        "### Configured harness — per call",
        "| Component | ~Tokens | Items |",
        "|-----------|---------|-------|",
    ]
    for component in report.components:
        lines.append(f"| {component.label} | ~{component.tokens_estimated:,} | {component.items} |")
    lines += [
        f"| **Configured total** | **~{report.configured_tokens:,}** | |",
        "",
        "### Bare vs configured",
        f"- **Bare baseline:** ~{report.bare_tokens:,} tokens (user message only — no system prompt, no tools)",
        f"- **Configured harness:** ~{report.configured_tokens:,} tokens per call",
        f"- **Delta (harness rent per call):** ~{report.delta:,} tokens",
        f"- **Projected {report.calls}-call task rent:** ~{report.projected_rent:,} tokens (uncached upper bound)",
    ]
    if report.mode == "live":
        usage = report.live_usage or {}
        lines += [
            "",
            "### Live provider report",
            f"- **Live prompt tokens:** {_fmt_measured(usage.get('prompt_tokens'))}",
            f"- **Live cached prompt tokens:** {_fmt_measured(usage.get('cached_tokens'))}",
            f"- **Live completion tokens:** {_fmt_measured(usage.get('completion_tokens'))}",
        ]
    return "\n".join(lines)
