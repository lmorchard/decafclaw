"""Tool-registry assembly for the agent loop.

Given a ctx, gather all available tool definitions (core + activated
skills + bundled-skill native tools + MCP + extra), classify them into
active vs deferred per the tool-priority budget, and produce the
per-iteration tool list the LLM call sees.

Consumed by `agent.py` (every iteration of the agent loop) and
`context_composer.py` (turn-start budget accounting). Kept separate
from `tool_execution.py` so composer can import definitions without
pulling in execution internals.
"""

from __future__ import annotations

import logging
import weakref
from typing import TYPE_CHECKING

from .skills import grants_capability
from .tools import TOOL_DEFINITIONS
from .tools.native_tools import _load_native_tools, _skill_def_cache
from .tools.search_tools import SEARCH_TOOL_DEFINITIONS
from .tools.tool_registry import (
    build_deferred_list_text,
    build_mcp_catalog_text,
    build_tool_guidance_text,
    classify_tools,
    get_active_floor,
    get_fetched_tools,
    get_tool_promotions,
    order_tools_by_promotions,
    record_active_floor,
)

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)


def _effective_suppressed_servers(ctx: "Context") -> set[str]:
    """Servers this conversation must keep out of the active tool payload.

    Explicit per-conversation suppression (#2263) plus every ``on_demand``
    server the conversation has not activated and no specialist profile
    declares (#2381). Fail-open empty when no registry exists.
    """
    from .mcp_client import get_registry
    from .mcp_suppression import effective_suppressed_servers

    return effective_suppressed_servers(
        ctx.config,
        ctx.key(""),
        registry=get_registry(),
        agent_profile=getattr(ctx, "agent_profile", None),
    )


def _specialist_mcp_grant(ctx: "Context") -> list[str] | None:
    """The MCP servers this turn's specialist profile declares (#2605).

    ``None`` when the turn carries no specialist profile (a general
    conversation): the MCP catalog then follows per-conversation suppression
    as before. A list — possibly empty — when a specialist profile is
    active: the catalog is limited to the declared servers, and an empty
    grant gets no catalog at all.

    Two producers feed the grant: ``ctx.agent_profile`` (standalone
    specialist sessions, #2301) and ``ctx.specialist_mcp_servers``
    (delegated children, #2302 — a CHILD_AGENT turn never carries
    ``agent_profile`` because the child's prompt, including its per-task
    addenda, rides on ``config.system_prompt``).
    """
    if ctx.specialist_mcp_servers is not None:
        return ctx.specialist_mcp_servers
    if ctx.agent_profile is not None:
        return list(ctx.agent_profile.mcp_servers or ())
    return None


def _grant_covers_server(declared: list[str], server: str) -> bool:
    """True when a declared grant entry covers registry server ``server``.

    Matches the raw registry name or the hyphen/underscore-normalized
    spelling — the same leniency delegate.py applies when a profile's
    ``mcp-servers`` entries admit tools (:func:`_mcp_server_covers`).
    """
    if server in declared:
        return True
    normalized = server.replace("-", "_")
    return any(str(entry).replace("-", "_") == normalized for entry in declared)


def collect_mcp_catalog_text(ctx: "Context") -> str | None:
    """Render the <mcp_catalog> block for this conversation's suppressed servers (#2381).

    Advertises each suppressed ``on_demand`` server that has tools — name,
    one-line description, tool count — as one compact line per server, so
    the model knows the capability exists and how to pull it in without
    receiving dozens of tool schemas. None when nothing is suppressed or no
    on-demand server has tools to advertise.

    A specialist turn's catalog follows its MCP grant (#2605): no declared
    servers means no catalog at all (the block is irrelevant context the
    child cannot act on — it has no ``tool_search`` or ``mcp_status`` in its
    allowed set), and declared servers limit the entries to themselves.
    """
    from .mcp_client import get_registry

    registry = get_registry()
    if registry is None:
        return None
    suppressed = _effective_suppressed_servers(ctx)
    grant = _specialist_mcp_grant(ctx)
    if grant is not None and not grant:
        # A specialist with no MCP grant gets no catalog (#2605).
        return None
    entries = []
    for name, state in registry.servers.items():
        if name not in suppressed or state.config.mode != "on_demand":
            continue
        if grant is not None and not _grant_covers_server(grant, name):
            # A specialist sees only its declared servers' entries (#2605).
            continue
        if not state.tools:
            # Nothing to advertise yet (connecting, failed, or disabled).
            continue
        entries.append({"name": name, "tool_count": len(state.tools), "description": state.config.description})
    return build_mcp_catalog_text(entries)


def reconcile_mcp_tools(ctx: "Context") -> None:
    """Reconcile MCP tool definitions for the turn at a safe turn boundary.

    If ctx.tools.mcp_frozen is True, the current snapshot is preserved across
    turn iterations so in-flight turns do not observe mid-turn MCP changes.
    """
    if not ctx.tools.mcp_frozen:
        from .mcp_client import get_registry
        from .mcp_suppression import load_suppressed_servers

        mcp_registry = get_registry()
        if mcp_registry is not None:
            # Opportunistically re-probe servers that are stuck in FAILED (#2023).
            # A failed server exposes no tools, so nothing else would ever call
            # into it and notice the upstream came back. Scheduled, not awaited:
            # this runs on the turn path and must not block on a connect attempt.
            mcp_registry.start_reprobe_failed()
        # Per-conversation suppression only filters this ctx's snapshot; the
        # shared registry stays connected for every other conversation (#2263).
        suppressed = load_suppressed_servers(ctx.config, ctx.key(""))
        ctx.tools.mcp_definitions = (
            list(mcp_registry.get_tool_definitions(exclude_servers=suppressed)) if mcp_registry else []
        )


def refresh_dynamic_tools(ctx: "Context") -> None:
    """Call dynamic tool providers to refresh skill tools for this turn.

    Skills that export get_tools(ctx) have their tools and definitions
    replaced each turn based on current state (e.g., project phase).
    Collects all possible tool names from providers, removes stale entries,
    then re-adds the current set.
    """
    reconcile_mcp_tools(ctx)
    providers = ctx.tools.dynamic_providers
    if not providers:
        return
    # Collect names from previous turn + this turn so we can remove stale entries
    names_to_remove: set[str] = set()
    for skill_name in providers:
        names_to_remove.update(ctx.tools.dynamic_provider_names.get(skill_name, set()))

    # Call each provider for this turn's tools
    provider_results: list[tuple[str, dict, list]] = []
    for skill_name, get_tools_fn in providers.items():
        try:
            tools, tool_defs = get_tools_fn(ctx)
            names_to_remove.update(tools.keys())
            ctx.tools.dynamic_provider_names[skill_name] = set(tools.keys())
            ctx.tools.dynamic_provider_definitions[skill_name] = list(tool_defs)
            provider_results.append((skill_name, tools, tool_defs))
        except Exception as e:
            # Fail-open: remove this provider's stale tools. If the model
            # tries to call a removed tool, it gets a "tool not found" error.
            log.warning(f"Dynamic tool provider for '{skill_name}' failed: {e}")
            ctx.tools.dynamic_provider_names[skill_name] = set()
            ctx.tools.dynamic_provider_definitions[skill_name] = []

    # Remove all dynamic-provider tools (old + new names) from extra
    ctx.tools.extra = {name: fn for name, fn in ctx.tools.extra.items() if name not in names_to_remove}
    ctx.tools.extra_definitions = [
        td for td in ctx.tools.extra_definitions if td.get("function", {}).get("name") not in names_to_remove
    ]

    # Re-add the current turn's tools from each provider
    for skill_name, tools, tool_defs in provider_results:
        ctx.tools.extra.update(tools)
        ctx.tools.extra_definitions.extend(tool_defs)


def _preloaded_skill_defs(ctx: "Context") -> list:
    """Tool definitions from capability-tier skills, pre-loaded for a stable tool list.

    Cached by config id to avoid re-executing tools.py every iteration. The
    id is only unique among live objects, so each cache entry carries a
    weakref to its config and is honored only while it still points at the
    requesting config; an entry left by a freed config whose address was
    reused is dropped and recomputed (#2567).
    """
    config = ctx.config
    config_id = id(config)
    entry = _skill_def_cache.get(config_id)
    if entry is not None:
        config_ref, cached = entry
        if config_ref() is config:
            return cached
        # Stale entry: its config is gone (or the address was reused).
        del _skill_def_cache[config_id]
    _cached: list = []
    for skill_info in config.discovered_skills:
        # Capability tier only: `_load_native_tools` imports tools.py,
        # which execs its module-level code, and `workspace/skills/` is
        # agent-writable. Activation gates that behind a confirmation
        # (#649); pre-loading here would front-run it (#744).
        if skill_info.has_native_tools and grants_capability(skill_info):
            try:
                _, tool_defs, _ = _load_native_tools(skill_info)
                _cached.extend(tool_defs)
            except Exception as e:
                log.warning(f"Failed to pre-load skill '{skill_info.name}' tools: {e}")
    _skill_def_cache[config_id] = (weakref.ref(config), _cached)
    return _cached


def collect_all_tool_defs(ctx: "Context") -> list:
    """Gather all available tool definitions (core + skill + MCP + extra).

    Does NOT apply allowed_tools / disallowed_tools filters — returns the full
    unfiltered set; callers (such as build_tool_list) apply those filters.
    """
    # Skill tools first — activated skill tools get priority positioning
    # so the model sees them before the long tail of core tools
    all_tools = list(ctx.tools.extra_definitions) + list(TOOL_DEFINITIONS)

    preloaded_names = {t.get("function", {}).get("name") for t in all_tools}
    for td in _preloaded_skill_defs(ctx):
        name = td.get("function", {}).get("name")
        if name and name not in preloaded_names:
            all_tools.append(td)
            preloaded_names.add(name)

    if ctx.tools.mcp_definitions is not None:
        all_tools = all_tools + ctx.tools.mcp_definitions
    else:
        from .mcp_client import get_registry
        from .mcp_suppression import load_suppressed_servers

        mcp_registry = get_registry()
        if mcp_registry:
            suppressed = load_suppressed_servers(ctx.config, ctx.key(""))
            all_tools = all_tools + mcp_registry.get_tool_definitions(exclude_servers=suppressed)

    return _dedupe_by_name(all_tools)


def _dedupe_by_name(tool_defs: list) -> list:
    """Drop later declarations of an already-declared function name.

    Providers reject a request carrying the same function name twice outright
    — Vertex answers 400 "Duplicate function declaration found: X" — and that
    lands at the provider call, before any tool runs. The agent never sees a
    tool result, so it cannot diagnose or recover; from inside the
    conversation the model simply appears to break (#684).

    The sources concatenated above are not disjoint. An activated skill can
    export a tool named for a core one (the agent may author workspace skills,
    and the names it reaches for first are the ones already taken), and
    nothing upstream prevents it.

    Keep-FIRST is the required tiebreak, not an arbitrary one. Skill
    definitions are positioned first, and ``execute_tool`` checks
    ``ctx.tools.extra`` before the global registry — so keeping the first
    declaration means the schema the model is shown belongs to the same
    implementation that will run. Keep-last would leave the two silently
    disagreeing, which is worse than the crash it replaces.
    """
    seen: set[str] = set()
    deduped = []
    for td in tool_defs:
        name = td.get("function", {}).get("name")
        if not name:
            # Malformed entries aren't this function's business — pass them
            # through so whatever validates shape still gets to complain.
            deduped.append(td)
            continue
        if name in seen:
            log.warning(
                "Dropping duplicate declaration of tool %r — an earlier "
                "definition of that name wins (skill tools shadow core "
                "tools, matching execute_tool's dispatch order).",
                name,
            )
            continue
        seen.add(name)
        deduped.append(td)
    return deduped


def collect_trusted_tool_guidelines(ctx: "Context") -> dict[str, list[str]]:
    """Map tool name -> ``prompt_guidelines`` from the definitions trusted owners declared.

    Guidance is attributed by provenance, never by reading the active
    definition for a name: an activated workspace skill may declare a tool
    named like a core or trusted-skill tool, and its definition then wins
    ``_dedupe_by_name``. Reading guidance from the owner's own definition
    keeps agent-authored text out of the ``<tool_guidance>`` system block.

    Precedence: core tools, then trusted skills' dynamic providers (this
    turn's ``get_tools`` output), then what trusted skills registered on
    activation (``skill_contributions`` — current after a reload, and carries
    names that activation renamed to dodge a collision), then the pre-loaded
    static definitions for trusted skills that aren't activated.
    """
    guidelines: dict[str, list[str]] = {}

    def _add(defs: list) -> None:
        for td in defs:
            name = td.get("function", {}).get("name")
            if name and name not in guidelines:
                guidelines[name] = td.get("prompt_guidelines") or []

    _add(TOOL_DEFINITIONS)
    skills_by_name = {s.name: s for s in ctx.config.discovered_skills}

    def _trusted(skill_name: str) -> bool:
        info = skills_by_name.get(skill_name)
        return info is not None and grants_capability(info)

    for skill_name in ctx.tools.dynamic_providers:
        if _trusted(skill_name):
            _add(ctx.tools.dynamic_provider_definitions.get(skill_name, []))
    for skill_name, (_, tool_defs) in ctx.tools.skill_contributions.items():
        if _trusted(skill_name):
            _add(tool_defs)
    _add(_preloaded_skill_defs(ctx))
    return guidelines


def _strip_catalogue_metadata(tool_defs: list) -> list:
    """Drop catalogue-only keys before active schemas go to the provider.

    ``summary`` feeds the deferred catalogue; it is not part of the
    function-calling schema. Copies keep the deferred pool's definitions
    (and their summaries) intact.

    ``loop_mutates``/``loop_reads`` are loop-breaker policy read by the runner
    from the definitions (#2860). They are not schema either, and must not ride
    along into the provider payload.
    """
    strip = ("summary", "loop_mutates", "loop_reads")
    return [{k: v for k, v in td.items() if k not in strip} for td in tool_defs]


def build_tool_list(ctx: "Context", *, all_defs: list | None = None) -> tuple[list, str | None, str | None]:
    """Build the tool list, with optional deferred mode and tool-owned guidance.

    Returns (tool_definitions, deferred_text, guidance_text) where:
    - `deferred_text` is None if all tools fit in budget, or a system prompt block
      listing deferred tools when budget is exceeded.
    - `guidance_text` is None if no active tool defines guidelines, or a
      <tool_guidance> system prompt block.
    """
    if all_defs is None:
        all_defs = collect_all_tool_defs(ctx)

    # Apply allowed_tools / disallowed_tools filters BEFORE classify_tools so
    # un-granted or disallowed tools cannot consume the active-tool token budget
    # and push granted normal/low tools into deferred (#2624).
    allowed = ctx.tools.allowed
    disallowed = ctx.tools.disallowed or set()

    if allowed is not None:
        all_defs = [t for t in all_defs if t.get("function", {}).get("name") in allowed]

    if disallowed:
        all_defs = [t for t in all_defs if t.get("function", {}).get("name") not in disallowed]

    # Restoration walks activated skills from a set. Canonicalize candidates
    # before budget selection so identical capabilities yield identical schemas.
    all_defs = sorted(all_defs, key=lambda td: td.get("function", {}).get("name", ""))
    fetched = get_fetched_tools(ctx)
    # Skill tools (from activated skills) should never be deferred
    skill_tool_names = {td.get("function", {}).get("name", "") for td in ctx.tools.extra_definitions}
    # Effective MCP suppression: explicit per-conversation suppression (#2263)
    # plus every un-activated on_demand server (#2381). Suppressed servers'
    # tools stay in the deferred pool for tool_search, but never enter the
    # active payload on their own.
    suppressed = _effective_suppressed_servers(ctx)

    active, deferred, _ = classify_tools(
        all_defs,
        ctx.config,
        fetched,
        skill_tool_names,
        model_name=ctx.active_model,
        tripped_names=ctx.tools.tripped_tools,
        suppressed_mcp_servers=suppressed,
        active_floor=get_active_floor(ctx),
    )

    # Monotonic membership (#2382): everything shown active in this or any
    # earlier build of this conversation joins the floor, so a later budget
    # or promotion can never evict it. Recorded after the explicit filters —
    # those are deliberate config changes, not churn.
    record_active_floor(ctx, active)

    trusted_guidelines = collect_trusted_tool_guidelines(ctx)

    # `tool_search` is the escape hatch out of a restricted tool list as well as
    # the way to reach deferred tools. Those are different conditions, and the
    # escape hatch used to depend on the wrong one: the append sat inside the
    # deferred branch below, so a *tight* allowlist — which defers nothing —
    # shipped no `tool_search` at all. `schedules._SCHEDULE_ESCAPE_HATCH_TOOLS`
    # and `calendar_policy._ESCAPE_HATCH_TOOLS` both add the name to the
    # allowlist on the stated assumption that the tool is then reachable; it
    # was not (#2051).
    #
    # The append must respect the allowlist, not just notice that one exists.
    # `execute_tool` refuses any name missing from `ctx.tools.allowed`, so
    # advertising the schema to a context that did not grant it would hand the
    # model a tool that errors the moment it is called (eval runner, delegated
    # children).
    search_permitted = (allowed is None or "tool_search" in allowed) and "tool_search" not in disallowed

    ctx.tools.deferred_pool = deferred

    # Deferred tools need the hatch to be reachable at all. A restricted turn
    # needs it even with nothing deferred, because the way out of a tight
    # toolset is the search itself. An unrestricted, undeferred turn gains
    # nothing from the schema and should not pay its tokens every turn.
    if search_permitted and (deferred or allowed is not None):
        active = active + SEARCH_TOOL_DEFINITIONS

    # Tail-append promotions (#2382): tools that entered the active set via
    # a disclosure event (tool_search fetch, skill activation, MCP
    # unsuppress) sit at the array tail in discovery order, appended after
    # everything already in place — including the search hatch. Steady turns
    # keep the tools array byte-identical for the provider's prefix cache.
    active = order_tools_by_promotions(active, get_tool_promotions(ctx))

    if not deferred:
        return _strip_catalogue_metadata(active), None, build_tool_guidance_text(active, trusted_guidelines)

    # Deferred mode: build the catalogue text for the system prompt. When the
    # hatch was not permitted above, the deferred tools are unreachable this
    # turn and the catalogue is suppressed rather than promising tools the
    # context cannot call.
    if search_permitted:
        core_names = {td.get("function", {}).get("name", "") for td in TOOL_DEFINITIONS}
        deferred_text = build_deferred_list_text(
            deferred,
            core_names=core_names,
            degraded_names=ctx.tools.tripped_tools,
            hidden_mcp_servers=suppressed,
        )
    else:
        deferred_text = None
    guidance_text = build_tool_guidance_text(active, trusted_guidelines)

    return _strip_catalogue_metadata(active), deferred_text, guidance_text
