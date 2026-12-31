"""Tool registry — priority classification, token estimation, deferred catalog."""

import json
import logging
import re
from enum import Enum
from typing import TYPE_CHECKING

from ..mcp_client import _normalize_server_segment, parse_mcp_tool_name
from ..model_catalog import effective_context_window
from ..util import estimate_tokens
from .native_tools import _load_native_tools

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)


class Priority(str, Enum):
    """Tool priority tiers. Used as str values in tool definition dicts
    via the top-level ``"priority"`` field."""

    CRITICAL = "critical"
    NORMAL = "normal"
    LOW = "low"


# Rank used for sorting. Higher rank = higher priority.
_PRIORITY_RANK = {
    Priority.CRITICAL.value: 2,
    Priority.NORMAL.value: 1,
    Priority.LOW.value: 0,
}


# Top-level keys that never reach the provider as part of the tool schema.
# Runner-only keys: `loop_mutates`/`loop_reads` drive the loop-breaker's
# mutation reset (#2860) and never reach the provider, so they cost no tokens.
_SCHEMA_EXCLUDED_KEYS = ("prompt_guidelines", "summary", "loop_mutates", "loop_reads")

# Catalogue label appended to a degraded tool's deferred entry (#326). The
# circuit breaker (#325) trips on repeated failures; the notice tells the
# model the tool exists but must not be called until it recovers.
DEGRADED_NOTICE = "[degraded: repeated errors]"


def estimate_tool_tokens(tool_defs: list[dict]) -> int:
    """Estimate token cost of tool definitions.

    Top-level ``prompt_guidelines`` and ``summary`` are excluded because
    they are not sent in the schema declarations. Guidelines go into
    <tool_guidance>; summaries are only rendered in the deferred catalogue.
    """
    total = 0
    for td in tool_defs:
        clean = {k: v for k, v in td.items() if k not in _SCHEMA_EXCLUDED_KEYS}
        total += estimate_tokens(json.dumps(clean))
    return total


def get_critical_names(config) -> set[str]:
    """Return the set of tool names forced to `critical` priority.

    Includes:
    - User env override (``config.agent.critical_tools``)
    """
    return set(config.agent.critical_tools)


def get_always_loaded_tool_names(config) -> set[str]:
    """Return the set of tool names belonging to always-loaded skills.

    Always-loaded skill bodies already sit in the system prompt, and the
    skill catalog promises their tools are available now. Their tools are
    therefore force-critical: they must never be deferred out of sight.
    """
    cached = getattr(config, "always_loaded_skill_tools", set()) or set()
    if cached:
        # Coerce: the runtime field is serialized as a list in some paths.
        return set(cached)
    names: set[str] = set()
    for skill in config.discovered_skills:
        if skill.always_loaded and skill.has_native_tools:
            try:
                _, tool_defs, _ = _load_native_tools(skill)
                for td in tool_defs:
                    tname = td.get("function", {}).get("name")
                    if tname:
                        names.add(tname)
            except Exception as exc:
                log.debug("Failed to inspect always-loaded skill %r: %s", getattr(skill, "name", skill), exc)
    if names and hasattr(config, "always_loaded_skill_tools"):
        config.always_loaded_skill_tools = names
    return names


def get_priority(tool_def: dict, config, force_critical: set[str]) -> str:
    """Resolve the priority for a single tool definition.

    Precedence (highest to lowest):
    1. Name is in ``force_critical`` (env override, activated skills,
       fetched, always-loaded skill tools) → ``critical``
    2. Declared ``priority`` field on the tool def → use that
    3. Default → ``normal`` (e.g. MCP tools, which the MCP layer doesn't
       tag with priority; or any tool that forgot to declare — a test
       invariant fails fast for core tools missing this field)
    """
    name = tool_def.get("function", {}).get("name", "")
    if name in force_critical:
        return Priority.CRITICAL.value

    declared = tool_def.get("priority")
    if declared in _PRIORITY_RANK:
        return declared

    return Priority.NORMAL.value


def classify_tools(
    all_tool_defs: list[dict],
    config,
    fetched_names: set[str] | None = None,
    skill_tool_names: set[str] | None = None,
    *,
    model_name: str = "",
    tripped_names: set[str] | None = None,
    suppressed_mcp_servers: set[str] | None = None,
    active_floor: set[str] | None = None,
) -> tuple[list[dict], list[dict], int]:
    """Split tool definitions into active and deferred sets by priority.

    Algorithm:
    1. Resolve every tool's priority.
    2. All ``critical`` tools enter the active set (hard floor, included
       even if over budget).
    3. ``normal`` tools added one at a time while under the effective budget.
    4. ``low`` tools added only if room remains after ``normal``.
    5. Everything else goes to deferred.

    Tools whose circuit breaker has tripped (``tripped_names``, #326) never
    enter the active set regardless of priority, fetch promotion, or skill
    activation: the model must not receive an active schema for a repeatedly
    failing tool. They land in the deferred pool, where the catalogue renders
    them with the :data:`DEGRADED_NOTICE` label.

    Tools owned by a server in ``suppressed_mcp_servers`` (#2381) likewise
    never enter the active set on their own: an ``on_demand`` MCP server
    stays out of the payload until the conversation asks for it. The
    exception is explicit fetch promotion — ``tool_search`` matches land in
    ``fetched_names`` (force-critical) and load only the matching tools.
    Their definitions stay in the deferred pool so ``tool_search`` can
    match against them; callers rendering the deferred catalogue should
    hide those servers' sections (``hidden_mcp_servers``) and advertise the
    servers compactly via :func:`build_mcp_catalog_text` instead.

    The token budget is the only limit on the active set; there is no
    tool-count cap (#1692). The budget scales with the context window of
    ``model_name`` (the active conversation model, #1718) rather than the
    global ``compaction.max_tokens`` proxy, and is capped by
    ``agent.tool_context_budget_max_tokens`` (#2381) so large windows do
    not defeat incremental disclosure.

    The critical tier is the floor, so the fill allowance is clamped to
    ``max(configured budget, critical tokens)`` (#1741). Without the clamp a
    small-window model spends more than its percentage on the floor and the
    warning fires on every iteration even though the floor is included by
    design.

    ``active_floor`` (#2382) names tools this conversation has already shown
    active. A floor-named tool that the budget fill would defer is restored
    to the active set: active membership is monotonic within a conversation,
    and a promotion must never evict an already-active tool. Safety
    exclusions still win — tripped, hidden-skill, and suppressed-MCP tools
    never reach a bucket, so the floor cannot re-admit them.

    Returns ``(active, deferred, effective_budget)``. Callers that display
    token accounting must use the returned budget instead of recomputing it,
    so the report cannot diverge from the classification.

    Input order within a tier is preserved so callers can influence
    tie-breaks by ordering the input list.

    Keyword discovery does not affect classification (#1257). Explicitly
    fetched tools persist in ``fetched_names`` instead of changing schemas
    for each user message.
    """
    # Coerce: runtime state stores these as lists in some paths (the
    # fetched-tools set is JSON-serialized as a sorted list).
    fetched_names = set(fetched_names or ())
    skill_tool_names = set(skill_tool_names or ())
    tripped_names = set(tripped_names or ())
    active_floor = set(active_floor or ())
    # Registry server names may contain hyphens, but namespaced tool names
    # carry the underscore-normalized segment (_normalize_server_segment).
    # Normalize both sides so the comparison matches either spelling.
    suppressed_mcp_servers = {_normalize_server_segment(name) for name in (suppressed_mcp_servers or ())}
    skill_tool_owners = getattr(config, "skill_tool_owners", {}) or {}

    always_loaded_tools = get_always_loaded_tool_names(config)
    on_demand_skill_tools = skill_tool_names - always_loaded_tools
    # On-demand activated skill tools without explicit declared priority
    # default to critical (backward compatibility: activation is the priority
    # signal). Tools with an explicit priority declaration honor it.
    undeclared_on_demand = set()
    for td in all_tool_defs:
        tname = td.get("function", {}).get("name", "")
        if tname in on_demand_skill_tools and td.get("priority") not in _PRIORITY_RANK:
            undeclared_on_demand.add(tname)

    # Build the "force critical" set. Always-loaded skill tools are included:
    # their skill bodies are already in the prompt, so deferring them would
    # contradict the catalog that advertises them as callable now.
    force_critical = get_critical_names(config)
    force_critical |= always_loaded_tools
    force_critical |= fetched_names
    force_critical |= undeclared_on_demand

    budget = config.tool_context_budget_for(model_name)

    # Bucket by resolved priority, preserving input order. Compute
    # each tool's token cost once up front — classify_tools runs every
    # agent iteration, so avoid re-encoding JSON per tool per fill loop.
    # Skill tools from non-activated skills bypass the priority buckets
    # entirely and go straight to deferred. They stay in the deferred
    # pool so tool_search can match against them, but they MUST NOT
    # appear in the active list (which becomes the LLM's tools parameter)
    # because seeing the schema there teaches the agent to call the tool
    # directly, skipping the skill body that documents how to use it.
    hidden_skill_tools: list[dict] = []
    tripped_tool_defs: list[dict] = []
    suppressed_mcp_tool_defs: list[dict] = []
    critical: list[dict] = []
    normal: list[dict] = []
    low: list[dict] = []
    token_cost: dict[int, int] = {}
    for td in all_tool_defs:
        name = td.get("function", {}).get("name", "")
        token_cost[id(td)] = estimate_tool_tokens([td])
        if name in tripped_names:
            # Tripped circuit breaker (#326): no active schema, regardless
            # of priority, fetch promotion, or skill activation. The
            # deferred catalogue labels these with DEGRADED_NOTICE.
            tripped_tool_defs.append(td)
            continue
        if name in skill_tool_owners and name not in skill_tool_names and name not in always_loaded_tools:
            hidden_skill_tools.append(td)
            continue
        if suppressed_mcp_servers and name not in force_critical:
            parsed = parse_mcp_tool_name(name)
            server = parsed[0] if parsed is not None else None
            if server and server in suppressed_mcp_servers:
                # On-demand server this conversation has not activated
                # (#2381): stays in the deferred pool for tool_search, but
                # never enters the active set on its own. Fetch promotion
                # (fetched_names ⊆ force_critical) is the explicit request
                # that loads a matching tool.
                suppressed_mcp_tool_defs.append(td)
                continue
        prio = get_priority(td, config, force_critical)
        if prio == Priority.CRITICAL.value:
            critical.append(td)
        elif prio == Priority.LOW.value:
            low.append(td)
        else:
            normal.append(td)

    # Start with critical as the hard floor. It is included regardless of
    # budget, so the fill allowance can never be smaller than what the floor
    # already spends (#1741).
    active = list(critical)
    active_tokens = sum(token_cost[id(td)] for td in active)
    effective_budget = max(budget, active_tokens)
    deferred: list[dict] = []

    # Warn only when the floor cannot fit the model's window at any
    # percentage. A floor merely above the configured percentage is the
    # expected small-window tradeoff, not a defect (#1741).
    window = effective_context_window(config, model_name)
    if window > 0 and active_tokens > window:
        log.warning(
            "Critical tools need %d tokens (%.0f%% of the %d-token window); "
            "the %.0f%% tool budget (%d tokens) cannot fit them at any percentage. "
            "On this model, consider reducing the critical tier.",
            active_tokens,
            active_tokens / window * 100,
            window,
            config.agent.tool_context_budget_pct * 100,
            budget,
        )

    def _fill(tier: list[dict]) -> None:
        nonlocal active_tokens
        for td in tier:
            tokens = token_cost[id(td)]
            if active_tokens + tokens <= effective_budget:
                active.append(td)
                active_tokens += tokens
            else:
                deferred.append(td)

    _fill(normal)
    _fill(low)

    # Monotonic membership (#2382): a tool this conversation already showed
    # active stays active — a promotion must never evict it, even when the
    # budget would no longer afford it. Safety exclusions (tripped breakers,
    # hidden skill tools, suppressed MCP servers) never reach a bucket above,
    # so the floor cannot re-admit them: they sit in their own deferred lists.
    if active_floor:
        active_ids = {id(td) for td in active}
        restored: list[dict] = []
        remaining_deferred: list[dict] = []
        for td in deferred:
            name = td.get("function", {}).get("name", "")
            if name in active_floor and id(td) not in active_ids:
                restored.append(td)
                active_ids.add(id(td))
                active_tokens += token_cost[id(td)]
            else:
                remaining_deferred.append(td)
        active.extend(restored)
        deferred[:] = remaining_deferred

    # Hidden skill tools (from non-activated skills) always land in
    # deferred regardless of budget — they're for tool_search lookup,
    # never for direct callability via the active set. Tripped tools
    # (#326) join them in the deferred pool, labelled with
    # DEGRADED_NOTICE when the catalogue renders them. Suppressed
    # on-demand MCP tools (#2381) join too: searchable, never active
    # until fetched.
    deferred.extend(hidden_skill_tools)
    deferred.extend(tripped_tool_defs)
    deferred.extend(suppressed_mcp_tool_defs)

    if deferred:
        log.info(
            "Tool classification: %d active (%d tokens), %d deferred (%d hidden skill tools, %d tripped, %d suppressed MCP)",
            len(active),
            active_tokens,
            len(deferred),
            len(hidden_skill_tools),
            len(tripped_tool_defs),
            len(suppressed_mcp_tool_defs),
        )
    return active, deferred, effective_budget


def _strip_signature(line: str, tool_name: str = "") -> str:
    """Strip parameter signatures or leading tool name from a description line."""
    line = line.strip()
    if tool_name:
        line = re.sub(
            r"^" + re.escape(tool_name) + r"\s*\([^)]*\)\s*(?:->\s*[^:\s\-\u2014]+\s*)?[:\-\u2014]?\s*",
            "",
            line,
        )
        line = re.sub(
            r"^" + re.escape(tool_name) + r"\s*[:\-\u2014]\s*",
            "",
            line,
        )
    line = re.sub(
        r"^(?:[a-zA-Z_][a-zA-Z0-9_]*\s*)?\((?:[^)]*[:=,][^)]*|\s*)\)\s*(?:->\s*[^:\s\-\u2014]+\s*)?[:\-\u2014]?\s*",
        "",
        line,
    )
    return line.strip()


def _extract_first_sentence(text: str) -> str:
    """Extract the first sentence from text, respecting abbreviations."""
    text = text.strip()
    if not text:
        return ""
    match = re.search(r"^(.*?(?<!\be\.g)(?<!\bi\.e)[.!?])(?:\s+|$)", text)
    if match:
        return match.group(1).strip()
    return text


def get_description(tool_def: dict) -> str:
    """Extract a short description from a tool definition.

    Cleans multi-line docstrings by joining wrapped lines of the first
    paragraph that belong to the same sentence, extracting the complete
    first sentence across wrapped lines.
    """
    raw = tool_def.get("function", {}).get("description", "")
    if not raw:
        return ""
    name = tool_def.get("function", {}).get("name", "")
    cleaned = re.sub(r"```[\s\S]*?(?:```|$)", "", raw).strip()
    paragraphs = [p.strip() for p in cleaned.split("\n\n") if p.strip()]
    if not paragraphs:
        return ""

    content_text = ""
    for para in paragraphs:
        lines = [line_text.strip() for line_text in para.splitlines() if line_text.strip()]
        valid_lines = []
        for line_text in lines:
            if re.match(r"^(?:(?:Here is an? )?examples?|usage|parameters?|arguments?):\s*$", line_text, re.IGNORECASE):
                continue
            stripped = _strip_signature(line_text, name)
            if stripped:
                valid_lines.append(stripped)
        if valid_lines:
            content_text = " ".join(valid_lines)
            break

    if not content_text:
        content_text = " ".join(paragraphs[0].splitlines())

    match = re.search(r"^(.*?(?<!\be\.g)(?<!\bi\.e)[.!?])(?:\s+|$)", content_text)
    if match:
        return match.group(1).strip()
    if len(content_text) > 80:
        return content_text[:77] + "..."
    return content_text


def normalize_deferred_description(desc: str, tool_name: str = "") -> str:
    """Normalize a deferred tool description to a single line.

    Strips markdown code blocks, parameter signatures, and example blocks,
    and extracts the first sentence or first non-empty line.
    """
    if not desc:
        return ""
    cleaned = re.sub(r"```[\s\S]*?(?:```|$)", "", desc)
    paragraphs = [p.strip() for p in cleaned.split("\n\n") if p.strip()]
    if not paragraphs:
        return ""

    for para in paragraphs:
        lines = [line_text.strip() for line_text in para.splitlines() if line_text.strip()]
        valid_lines = []
        for line_text in lines:
            if re.match(r"^(?:(?:Here is an? )?examples?|usage|parameters?|arguments?):\s*$", line_text, re.IGNORECASE):
                continue
            stripped = _strip_signature(line_text, tool_name)
            if stripped:
                valid_lines.append(stripped)
        if valid_lines:
            content_text = " ".join(valid_lines)
            first_sent = _extract_first_sentence(content_text)
            if first_sent:
                return " ".join(first_sent.split())

    fallback = _strip_signature(paragraphs[0].splitlines()[0], tool_name) or paragraphs[0].splitlines()[0]
    return " ".join(_extract_first_sentence(fallback).split())


SUMMARY_MAX_CHARS = 120


def _clamp_summary(text: str, limit: int = SUMMARY_MAX_CHARS) -> str:
    """Collapse to one line and bound the length at a word boundary."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 3]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:-") + "..."


def get_tool_summary(tool_def: dict) -> str:
    """Return the one-line catalogue summary for a deferred tool.

    Uses the authored top-level ``summary`` when present. Otherwise falls
    back to the first sentence of the description, clamped to
    ``SUMMARY_MAX_CHARS`` at a word boundary. Always returns one line.
    """
    summary = tool_def.get("summary")
    if isinstance(summary, str) and summary.strip():
        return _clamp_summary(summary)
    name = tool_def.get("function", {}).get("name", "")
    desc = normalize_deferred_description(get_description(tool_def), tool_name=name)
    return _clamp_summary(desc)


def _get_declared_priority(tool_def: dict) -> str:
    """Return the priority declared on a tool def, defaulting to normal."""
    prio = tool_def.get("priority")
    if prio in _PRIORITY_RANK:
        return prio
    return Priority.NORMAL.value


def _deferred_sort_key(tool_def: dict) -> tuple:
    """Sort key for the deferred catalog: (priority desc, source asc, name asc).

    Priority is inverted so higher priorities come first. Source is taken
    from the `_source_skill` tag if present (skill tools), the server
    segment of an ``mcp__server__tool`` name (MCP tools), or empty string
    (core tools — section heading already encodes the source).
    """
    name = tool_def.get("function", {}).get("name", "")
    prio = _get_declared_priority(tool_def)
    priority_rank = _PRIORITY_RANK.get(prio, _PRIORITY_RANK[Priority.NORMAL.value])

    source = tool_def.get("_source_skill", "")
    if not source and name.startswith("mcp__"):
        parsed = parse_mcp_tool_name(name)
        if parsed is not None:
            source = parsed[0]

    return (-priority_rank, source, name)


def build_deferred_list_text(
    deferred_defs: list[dict],
    core_names: set[str],
    *,
    degraded_names: set[str] | None = None,
    hidden_mcp_servers: set[str] | None = None,
) -> str:
    """Build the deferred tool list block for system prompt injection.

    Groups tools by source section (Core / Skills / MCP: server). Within
    each section, sorts by ``(priority desc, source asc, name asc)`` so
    high-priority tools appear first and tools from the same skill or
    MCP server cluster together.

    Tools named in ``degraded_names`` (tripped circuit breakers, #326)
    keep their catalogue line but gain the :data:`DEGRADED_NOTICE`
    suffix, so the model sees the tool exists without receiving an
    active schema for it.

    Servers in ``hidden_mcp_servers`` (#2381) get no per-tool section at
    all: their tools stay in the deferred pool for ``tool_search``, while
    the compact ``<mcp_catalog>`` block (:func:`build_mcp_catalog_text`)
    advertises the servers instead of dozens of catalogue lines.

    ``core_names`` is required: the caller owns the built-in catalogue and
    passes its names. Reading them here used to import the ``tools`` package
    __init__, which made this module part of the registry cycle (#1339).
    """
    if not deferred_defs:
        return ""

    degraded_names = set(degraded_names or ())
    # Same normalization as classify_tools: parsed tool names carry the
    # underscore-normalized server segment.
    hidden_mcp_servers = {_normalize_server_segment(name) for name in (hidden_mcp_servers or ())}
    core_tools: list[dict] = []
    mcp_tools: dict[str, list[dict]] = {}

    for td in deferred_defs:
        name = td.get("function", {}).get("name", "")

        if name.startswith("mcp__"):
            parsed = parse_mcp_tool_name(name)
            server = parsed[0] if parsed is not None else "unknown"
            if server in hidden_mcp_servers:
                continue
            mcp_tools.setdefault(server, []).append(td)
        elif name in core_names:
            core_tools.append(td)
        # Else: skill tools — kept in the deferred pool for tool_search
        # to match against, but not rendered into the visible catalog.

    def _render(defs: list[dict]) -> list[str]:
        defs_sorted = sorted(defs, key=_deferred_sort_key)
        rendered = []
        for td in defs_sorted:
            name = td.get("function", {}).get("name", "")
            line = f"- {name} — {get_tool_summary(td)}"
            if name in degraded_names:
                line += f" {DEGRADED_NOTICE}"
            rendered.append(line)
        return rendered

    lines = ["## Available tools (use tool_search to load)\n"]

    if core_tools:
        lines.append("### Core")
        lines.extend(_render(core_tools))
        lines.append("")

    # Skill tools are intentionally NOT rendered here. Skills are
    # disclosed via the skill catalog (name + description in the
    # system prompt) and their tools become visible only after
    # activate_skill. The agent shouldn't see hidden tool names it
    # cannot call — that produced consistent failed-tool errors with
    # small parent models. Skill-tool defs remain in the deferred
    # pool so tool_search can match against them and surface the
    # owning skill.

    for server in sorted(mcp_tools):
        lines.append(f"### Tools from MCP server `{server}`")
        lines.extend(_render(mcp_tools[server]))
        lines.append("")

    # Wrap the assembled markdown in a <deferred_tools> block so the
    # model can distinguish the deferred catalog system message from
    # the main system prompt. The empty-input early-return above still
    # yields "" (no dangling wrapper). See docs/architecture/context-composer.md.
    return "<deferred_tools>\n" + "\n".join(lines) + "\n</deferred_tools>"


def build_mcp_catalog_text(entries: list[dict]) -> str | None:
    """Build the <mcp_catalog> block advertising suppressed on-demand servers (#2381).

    ``entries`` carries one dict per server with ``name``, ``tool_count``,
    and ``description`` keys. One compact line per server (~150 tokens for
    a whole fleet) replaces the per-tool catalogue sections that would
    otherwise cost tens of thousands of tokens on 1M-window models.

    Returns None when ``entries`` is empty, so healthy conversations pay
    no prompt tokens for the block.
    """
    if not entries:
        return None
    lines = [
        "<mcp_catalog>",
        "These MCP servers are available on demand; their tools are NOT loaded yet.",
        'To use one, call tool_search to load its matching tools, or mcp_status(action="unsuppress", server="<name>") to load all of its tools.',
    ]
    for entry in sorted(entries, key=lambda e: str(e.get("name", ""))):
        name = " ".join(str(entry.get("name", "")).split())
        if not name:
            continue
        description = " ".join(str(entry.get("description", "")).split())
        tool_count = int(entry.get("tool_count", 0))
        suffix = f": {description}" if description else ""
        lines.append(f"- {name}{suffix} ({tool_count} tools)")
    if len(lines) == 3:
        # Every entry was blank — render nothing rather than a bare wrapper.
        return None
    lines.append("</mcp_catalog>")
    return "\n".join(lines)


def build_degradation_guidance_text(degraded_names: set[str] | None) -> str | None:
    """Build the <tool_degradation> system prompt block (#326).

    When a tool's circuit breaker has tripped (#325), the model must not
    keep selecting it and must not silently drop the user's request. This
    block names the degraded tools and instructs the model to use an
    available fallback or tell the user about the temporary
    unavailability.

    Returns ``None`` when no tools are degraded, so callers can skip the
    system message entirely and healthy conversations pay no prompt tokens.
    """
    names = sorted(name for name in (degraded_names or ()) if name)
    if not names:
        return None
    listing = ", ".join(names)
    return (
        "<tool_degradation>\n"
        f"The following tools are temporarily unavailable after repeated errors: {listing}.\n"
        "Do not call them. Use an available alternative tool to complete the task, "
        "or tell the user that these tools are temporarily unavailable and suggest alternatives.\n"
        "</tool_degradation>"
    )


# -- Fetched tools helpers (list↔set for JSON serialization) -----------------


def get_fetched_tools(ctx: "Context") -> set[str]:
    """Read the fetched tools set from ctx.skills.data."""
    skill_data = ctx.skills.data
    raw = skill_data.get("fetched_tools", [])
    if isinstance(raw, set):
        return raw
    return set(raw)


def add_fetched_tools(ctx: "Context", names: set[str], reason: str = "tool_search") -> None:
    """Add tool names to the fetched set in ctx.skills.data.

    Each fetch is also recorded in the conversation's promotion ledger
    (#2382) so the tools array can append the newly promoted tools at the
    tail instead of re-sorting them into the middle.
    """
    existing = get_fetched_tools(ctx)
    ctx.skills.data["fetched_tools"] = sorted(existing | names)
    record_tool_promotions(ctx, names, reason)


# -- Promotion ledger & tail-append ordering (#2382) ---------------------------


def record_tool_promotions(ctx: "Context", names, reason: str) -> None:
    """Append tool names to the conversation's promotion ledger.

    The ledger records, in discovery order, the tools that entered the
    active set through a disclosure event — ``tool_search`` matches, newly
    activated skill tools, unsuppressed MCP tools. :func:`build_tool_list`
    places ledgered tools at the tools-array tail in this order, so
    promotions append without moving any earlier entry: the base prefix
    stays byte-identical for the provider's cache.

    Stored in ``ctx.skills.data`` (sidecar-persisted like ``fetched_tools``)
    so the ordering survives restarts. Names are deduped first-discovery-
    wins; within one event names are sorted because set iteration order
    varies between processes and the ledger must be deterministic.
    """
    if ctx.skills.data is None:  # pragma: no cover - SkillState defaults to {}
        ctx.skills.data = {}
    ledger = ctx.skills.data.get("tool_promotions")
    if not isinstance(ledger, list):
        ledger = []
    known = {entry.get("name") for entry in ledger if isinstance(entry, dict)}
    for name in sorted({n for n in names if n}):
        if name not in known:
            ledger.append({"name": name, "reason": reason})
            known.add(name)
    ctx.skills.data["tool_promotions"] = ledger


def get_tool_promotions(ctx: "Context") -> list[dict]:
    """Return the conversation's promotion ledger, oldest discovery first."""
    data = getattr(ctx.skills, "data", None) or {}
    ledger = data.get("tool_promotions")
    if not isinstance(ledger, list):
        return []
    return [entry for entry in ledger if isinstance(entry, dict) and entry.get("name")]


def order_tools_by_promotions(active: list[dict], promotions: list[dict]) -> list[dict]:
    """Split the active list into base + promoted sets (#2382).

    Base tools keep their classified (canonical) order; ledgered tools move
    to the tail in discovery order. Promotions append at the tail and are
    never re-sorted into the middle, so steady turns keep the tools array
    byte-identical. Membership is untouched: a ledgered tool that
    classification deferred (budget) stays deferred.
    """
    if not promotions or not active:
        return active
    order: dict[str, int] = {}
    for i, entry in enumerate(promotions):
        name = entry.get("name")
        if name:
            order.setdefault(name, i)
    if not order:
        return active
    base: list[dict] = []
    promoted: list[tuple[int, dict]] = []
    for td in active:
        name = td.get("function", {}).get("name", "")
        if name in order:
            promoted.append((order[name], td))
        else:
            base.append(td)
    promoted.sort(key=lambda pair: pair[0])
    return base + [td for _index, td in promoted]


# -- Active-membership floor (#2382) -------------------------------------------


def get_active_floor(ctx: "Context") -> set[str]:
    """Tool names this conversation has already shown active.

    Membership is monotonic: a tool in the floor stays active even when a
    later classification would defer it (a promotion must never evict an
    already-active tool). Persisted in ``ctx.skills.data`` like the fetched
    set, so the guarantee survives restarts.
    """
    data = getattr(ctx.skills, "data", None) or {}
    raw = data.get("tools_active_floor")
    if isinstance(raw, set):
        return set(raw)
    if isinstance(raw, list):
        return {name for name in raw if isinstance(name, str) and name}
    return set()


def record_active_floor(ctx: "Context", active_defs: list[dict]) -> None:
    """Grow the conversation's active-membership floor with the current
    active set. Monotonic: later, smaller sets never shrink it."""
    names = {td.get("function", {}).get("name", "") for td in active_defs}
    names.discard("")
    if not names:
        return
    if ctx.skills.data is None:  # pragma: no cover - SkillState defaults to {}
        ctx.skills.data = {}
    floor = get_active_floor(ctx)
    if names <= floor:
        return
    ctx.skills.data["tools_active_floor"] = sorted(floor | names)


# -- Tool guidance rendering & trust gating -----------------------------------


def build_tool_guidance_text(
    active_defs: list[dict],
    trusted_guidelines: dict[str, list[str]],
) -> str | None:
    """Build the <tool_guidance> system prompt block for the active tools.

    ``trusted_guidelines`` maps tool name -> guidelines taken from the
    definitions that core and trusted-skill owners declared (see
    ``tool_definitions.collect_trusted_tool_guidelines``). The active
    definitions only decide *which* names are in play; their own
    ``prompt_guidelines`` are never read, so a shadowing definition from an
    untrusted source cannot contribute text. MCP and workspace-tier tools are
    simply absent from the map.

    Guideline strings are deduplicated while preserving encounter order
    across active definitions.

    Returns:
        Formatted XML block or None if no active tool contributes guidelines.
    """
    seen_lines: set[str] = set()
    guidelines: list[str] = []

    for td in active_defs:
        name = td.get("function", {}).get("name", "")
        for line in trusted_guidelines.get(name, []):
            line_clean = line.strip()
            if line_clean and line_clean not in seen_lines:
                seen_lines.add(line_clean)
                guidelines.append(line_clean)

    if not guidelines:
        return None

    formatted = "\n".join(f"- {g}" for g in guidelines)
    return f"<tool_guidance>\n{formatted}\n</tool_guidance>"
