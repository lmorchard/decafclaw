"""Sub-agent delegation — fork child agents for focused subtasks."""

import asyncio
import json
import logging
import re
import secrets
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ..media import ToolResult, ToolStatus, derive_tool_status
from ._batch_common import run_concurrent
from ._prefix_gate import PrefixCacheGate

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)

DEFAULT_CHILD_SYSTEM_PROMPT = (
    "Complete the following task. Be concise and focused. "
    "Return your result directly.\n\n"
    "IMPORTANT: You have tools available — check your tool list and USE them. "
    "Do NOT say you lack capabilities without first checking your available tools. "
    "When a skill below shows bash/curl commands, run them with the shell tool."
)

# `run_child_turn` surfaces failure via text starting with this prefix. The
# model-visible error convention — keep all error returns in sync with it.
# Batch classification (`_run_one_delegated`) reads the shared structured
# status (``derive_tool_status``, #1332) rather than this prefix, so marker
# case and the colonless ``[error`` form classify like everywhere else.
ERROR_TEXT_PREFIX = "[error:"

# Vault-access policy for child agents (#396). Default is no-access;
# the parent opts the child in via flags on ``delegate_task``. Vault
# WRITE tools are categorically blocked — if a child's work should
# land in the vault, the parent does the write itself after the child
# returns. New vault tools should update these sets when added.
_VAULT_READ_TOOLS = frozenset(
    {
        "vault_read",
        "vault_search",
        "vault_list",
        "vault_backlinks",
    }
)

_VAULT_WRITE_TOOLS = frozenset(
    {
        "vault_write",
        "vault_delete",
        "vault_rename",
        "vault_journal_append",
        # Appends a durable record to agent/retractions.jsonl (#2663).
        "vault_retract",
        "vault_edit",
        "vault_append",
        "vault_replace_lines",
        # #87: tools the writes-flag work added `writes: True` to that the
        # categorical child-blocked set did not yet cover. A writes-flagged
        # tool must be in this set (and vice versa) — see
        # TestReadOnlyDelegation::test_writes_flag_matches_categorical_write_sets.
        "vault_grant_folder",
        "vault_update_frontmatter",
        # Garden-skill vault maintenance writes (#87 added their `writes: True`).
        "vault_reorganize_folders",
        "vault_recompute_importance",
        "vault_delete_plan",
        "vault_apply_link_plan",
        # Stamps `last_validated` frontmatter on sampled pages (#377).
        "vault_drift_check",
    }
)

_ADMIN_WRITE_TOOLS = frozenset(
    {
        "admin_write",
        "admin_append",
        "admin_replace_lines",
        "admin_edit",
        "admin_delete",
        "admin_restart",
    }
)

# Structured-return addendum (#395). Appended to the child system
# prompt when `delegate_task` is called with a `return_schema` hint.
# The schema is rendered as a JSON example; the child is instructed
# to emit prose first, then a fenced JSON block matching the shape.
_STRUCTURED_OUTPUT_INSTRUCTION = """\

You MUST return your output in the following form:

1. Any prose explanation, analysis, or context first.
2. Then a fenced JSON block matching this exact schema:

```json
{schema}
```

Replace placeholder values with actual data; keep the field shape
exactly as shown. Use `null` for missing values rather than
omitting fields."""

_READ_ONLY_INSTRUCTION = """\

You are in READ-ONLY MODE. You must not create, change, move, or delete
anything, and you must not mutate any external system.

Read-only shell commands are available and expected (`git log`, `grep`, `ls`,
`gh issue view`, `gh api` with no request body). A write command is refused
before it runs, so attempting one only wastes an iteration: no redirection into
a file, no `gh issue close`, `gh pr merge`, `sed -i`, or `git commit`.
Command chaining (`;`, `&&`, `||`) and output redirection are refused outright.
Pipes between read-only commands are fine.

Do not call the write-capable tools (workspace_write, admin_write,
vault_write, send_email, and similar). Use read-only tools, and report the
changes you recommend in your answer instead of applying them."""

# Parent-channel addendum (#2492): every delegated child — generic or
# specialist — learns the named return channel, so the orchestrator +
# specialist pattern works without the child knowing or being told any
# conversation id. Without this the `parent` target alias exists but is
# never used by the children the feature targets.
_PARENT_CHANNEL_INSTRUCTION = """\

You are a delegated child conversation. To report progress, ask a question,
or hand work back to the conversation that gave you this task, use
`session_send(target_conv_id="parent", text=...)` — it reaches your parent
without you needing any conversation id. For a question that needs a human,
add `expects_decision=true`: the question goes to the user and their answer
is relayed back to you."""

_FENCED_JSON_RE = re.compile(
    r"```json\s*\n(?P<body>.+?)\n```",
    re.DOTALL,
)


_TYPE_LIST_RE = re.compile(r"^list\[(.+)\]$")


def _token_matches(token: str, value: Any) -> bool:
    """Check whether ``value`` satisfies a shorthand type token.

    Tokens are the flat field-to-token maps used by ``return_schema``
    (#395): primitives ("int", "number", "string", "bool", "null"),
    parameterized lists ("list[string]", "list[int]"), and unions
    ("low|medium|high" -- an allowed-enum set). Empty / unknown tokens are
    permissive so novel schema fields do not hard-block valid payloads.
    """
    token = (token or "").strip().lower()
    if token in ("", "any", "auto", "*"):
        return True
    if token in ("null", "none"):
        return value is None
    if token in ("bool", "boolean"):
        return isinstance(value, bool)
    if token in ("int", "integer"):
        # bool is a subclass of int in Python -- exclude it so JSON `true`
        # does not satisfy an `int` field.
        return isinstance(value, int) and not isinstance(value, bool)
    if token in ("float", "double", "number"):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if token in ("str", "string"):
        return isinstance(value, str)
    list_match = _TYPE_LIST_RE.match(token)
    if list_match:
        item_token = list_match.group(1).strip()
        if not isinstance(value, list):
            return False
        return all(_token_matches(item_token, item) for item in value)
    if "|" in token:
        allowed = {t.strip().lower() for t in token.split("|") if t.strip()}
        return isinstance(value, str) and value.lower() in allowed
    return True


def _validate_return_schema(schema: dict | None, payload: Any) -> list[str]:
    """Return field-specific validation errors for a parsed structured
    return. Empty list means valid; any entry means the payload is invalid.

    ``schema`` is the flat field-to-token map from ``return_schema``; strict
    mode (#1123) enforces it before accepting a child result. Missing fields
    and mistyped fields each produce their own actionable error so the
    correction loop can address them precisely.
    """
    if not isinstance(schema, dict) or not isinstance(payload, dict):
        return [f"structured return must be a JSON object, got {type(payload).__name__}"]
    errors: list[str] = []
    for field, token in schema.items():
        if field not in payload:
            errors.append(f"missing required field '{field}'")
            continue
        if not _token_matches(token, payload[field]):
            errors.append(f"field '{field}': expected type '{token}', got {type(payload[field]).__name__}")
    return errors


def _render_schema_addendum(schema: dict) -> str:
    """Render a JSON-schema-shaped dict into the structured-output
    prompt addendum. Returns "" on JSON-encoding failure (defensive
    — the caller short-circuits if the addendum is empty)."""
    try:
        rendered = json.dumps(schema, indent=2)
    except (TypeError, ValueError) as exc:
        log.warning(
            "delegate_task: failed to render return_schema as JSON; skipping addendum: %s",
            exc,
        )
        return ""
    return _STRUCTURED_OUTPUT_INSTRUCTION.format(schema=rendered)


def _parse_structured_output(text: str) -> tuple[Any | None, str]:
    """Extract a fenced ```json block from ``text``.

    Returns ``(parsed, prose)`` where ``parsed`` is the JSON-decoded
    object (any shape — list/dict/scalar — since the caller's schema
    is treated as a hint, not enforced). ``prose`` is ``text`` with
    the JSON block stripped so the tool result's prose half doesn't
    duplicate the auto-rendered ``ToolResult.data`` block.

    Returns ``(None, text)`` when there's no fenced block, the JSON
    is malformed, or the input is empty. Lenient — the caller treats
    None as a silent prose-only fallback.
    """
    if not text:
        return None, text
    match = _FENCED_JSON_RE.search(text)
    if not match:
        return None, text
    body = match.group("body").strip()
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return None, text
    prose = _FENCED_JSON_RE.sub("", text).strip()
    return parsed, prose


def _resolve_child_max_iterations(config, max_iterations: int) -> int:
    """Resolve a child's tool-iteration budget (#1827).

    ``max_iterations <= 0`` keeps the historical default
    (``agent.child_max_tool_iterations``). An explicit budget is clamped
    to the parent's ``agent.max_tool_iterations`` so a caller cannot
    authorize a child more expensive than a parent turn — a batch of N
    children should not be able to exceed one parent-equivalent cost each.
    """
    if max_iterations and max_iterations > 0:
        return min(max_iterations, config.agent.max_tool_iterations)
    return config.agent.child_max_tool_iterations


def _resolve_child_model(config, profile, parent_model: str, explicit: str) -> str:
    """Resolve the child's active model (#2302).

    An explicit ``model=`` on the caller wins. Otherwise the profile's ordered
    ``model`` preferences resolve through :func:`decafclaw.agents.resolve_profile_model`,
    which warns when a declared pin matches no configured model instead of
    inheriting silently (#2489).
    """
    from ..agents import resolve_profile_model  # deferred: circular dep

    return resolve_profile_model(config, profile, parent_model, explicit)


def _mcp_entry_covers(name: str, entry: str) -> bool:
    """True when a profile ``mcp__…`` tool entry admits MCP tool ``name``.

    Supported entry forms: an exact ``mcp__<server>__<tool>`` name, the
    server wildcard ``mcp__<server>__*``, and ``mcp__*`` (every MCP
    tool). The wildcard segment matches the normalized server segment
    from :func:`decafclaw.mcp_client.parse_mcp_tool_name`.
    """
    if not entry.startswith("mcp__"):
        return False
    pattern = entry[len("mcp__") :]
    if pattern == "*":
        return True
    if pattern.endswith("__*"):
        from ..mcp_client import parse_mcp_tool_name  # deferred: matches tools/ convention

        parsed = parse_mcp_tool_name(name)
        return parsed is not None and parsed[0] == pattern[: -len("__*")]
    return entry == name


def _mcp_server_covers(name: str, server: str, registry) -> bool:
    """True when a profile ``mcp-servers`` entry admits MCP tool ``name``.

    Matches the registry's raw owner name or the normalized tool-name
    segment (hyphens → underscores), so either spelling of a server name
    in frontmatter works.
    """
    from ..mcp_client import parse_mcp_tool_name  # deferred: matches tools/ convention

    parsed = parse_mcp_tool_name(name)
    if parsed is None:
        return False
    segment = parsed[0]
    if server == segment or server.replace("-", "_") == segment:
        return True
    return (registry.server_for_tool(name) or "") == server


def _resolve_profile_mcp_names(profile, registry) -> set[str] | None:
    """The MCP tool names a specialist profile may call (#2302).

    ``None`` when the profile declares no MCP access at all (no
    ``mcp-servers`` and no ``mcp__…`` tool entries) — the child then gets
    no MCP tools, matching the historical child behavior. A set
    (possibly empty) when the profile declares access: ``mcp-servers``
    names and ``mcp__<server>__*`` / ``mcp__*`` wildcards each admit
    their server's tools; exact ``mcp__<server>__<tool>`` entries admit
    one tool.
    """
    entries = [t for t in profile.tools if t.startswith("mcp__")]
    servers = [s for s in profile.mcp_servers if s]
    if not entries and not servers:
        return None
    if registry is None:
        return set()
    allowed: set[str] = set()
    for name in registry.get_tools():
        if any(_mcp_entry_covers(name, entry) for entry in entries):
            allowed.add(name)
        elif any(_mcp_server_covers(name, server, registry) for server in servers):
            allowed.add(name)
    return allowed


def _apply_parent_mcp_suppression(config, conv_id: str, mcp_names: set[str], registry) -> set[str]:
    """Drop MCP tool names whose server the parent conversation suppressed (#2263).

    Suppression is a per-conversation user intent; a delegated child
    inherits it so a specialist cannot reach a server the user hid from
    the conversation that spawned it.
    """
    from ..mcp_suppression import load_suppressed_servers

    suppressed = load_suppressed_servers(config, conv_id)
    if not suppressed or registry is None:
        return mcp_names
    return {name for name in mcp_names if (registry.server_for_tool(name) or "") not in suppressed}


def _filter_read_only_tools(child_ctx, defs_ctx) -> None:
    """Read-only delegation (#87): keep only tools whose definition declares ``writes: False``.

    Fail-closed on missing/unknown defs. ``shell`` is the one exception:
    it declares writes=True because a single flag cannot describe a tool
    that both reads and mutates, and stripping it removed ``gh``/``git``
    access from every read-only child. It is kept here and gated per
    command by ``tool_shell`` via ``ctx.tools.read_only``.
    """
    child_ctx.tools.allowed = {
        name for name in (child_ctx.tools.allowed or set()) if _tool_is_read_only(name, defs_ctx) or name == "shell"
    }
    child_ctx.tools.read_only = True


async def run_child_turn(
    parent_ctx: "Context",
    task,
    model: str = "",
    max_iterations: int = 0,
    *,
    agent: str = "",
    allowed_tools: list[str] | None = None,
    allow_vault_retrieval: bool = False,
    allow_vault_read: bool = False,
    allow_vault_write: bool = False,
    return_schema: dict | None = None,
    event_context_id_override: str | None = None,
    child_conv_id_override: str | None = None,
    await_child: bool = True,
    read_only: bool = False,
    strict: bool = False,
) -> tuple[str, dict | None]:
    """Run a child agent turn via ConversationManager, preserving the
    parent's tools, skills, and event routing.

    Args:
        model: Override model for the child. Empty = inherit parent's.
        max_iterations: Override max tool iterations. 0 = use
            child_max_tool_iterations. Positive values are clamped to the
            parent's ``agent.max_tool_iterations`` so a child cannot cost
            more than a parent turn (#1827).
        agent: Name of an ``agents/<name>.md`` specialist profile to run
            the child as (#2302). The child gets ONLY that profile's
            prompt (``render_specialist_system_prompt``), its trusted
            pinned skills (pre-activated on the child context), and the
            profile's declared tool/MCP/model/iteration policy — never
            the parent's activated skills or ``tools.extra``, and nothing
            leaks back into the parent. Profiles with ``mode: session``
            are rejected (delegation cannot run a session turn). The
            profile's ordered ``model`` preferences resolve when the
            caller omits ``model``; ``max-turns`` applies when the caller
            omits ``max_iterations``.
        allowed_tools: Optional explicit allowlist for the child. When
            provided, the child sees ONLY these tools (still minus the
            categorical excludes: ``delegate_task``,
            ``subagent_list``/``subagent_cancel``,
            ``activate_skill``, ``refresh_skills``, ``tool_search``,
            and the vault-write set). Use this from workflows to
            constrain a child agent narrowly. ``None`` (default) means
            the child inherits the parent's full tool set minus the
            standard excludes.
        allow_vault_retrieval: When False (default), the child runs
            with ``skip_vault_retrieval=True`` — no proactive memory
            injection. Set True to opt the child INTO the parent's
            retrieval pipeline. See #396.
        allow_vault_read: When False (default), the child has no
            access to vault read tools. Set True to opt INTO the
            read set (``vault_read``, ``vault_search``,
            ``vault_list``, ``vault_backlinks``). Vault WRITE tools are
            categorically blocked regardless.
        allow_vault_write: When False (default), vault WRITE tools are
            categorically blocked for children (see #396/#955/#1113). Set
            True to opt the child into the scoped authoring writes
            (``vault_write``, ``vault_journal_append``); every other
            safety boundary (admin writes, delegation excludes, read
            gating) stays in place.
        return_schema: Optional JSON-schema-shaped dict (#395). When
            supplied, the child system prompt gets an addendum
            instructing it to emit a fenced JSON block matching the
            shape after any prose. The fenced JSON block is parsed and
            returned alongside the prose-only text.
        event_context_id_override: When non-None, the child's
            ``event_context_id`` is set to this value instead of
            inheriting the parent's subscriber id. Used by
            ``delegate_tasks`` (#397) to suppress per-child progress
            events from the parent UI.
        child_conv_id_override: When non-None, use this child conv id
            instead of generating ``{parent}--child-{hex}`` (#1113, used
            by ``delegate_task(background=true)`` so the parent can learn
            the ``child_conv_id``). When it names an existing child
            conversation with a persisted agent-profile binding, the
            follow-up turn restores that binding (#2300) and loads the
            child's archive history — multi-turn consultation.
        await_child: When True (default), await the spawned child turn and
            return its result. When False, spawn only and return a spawn
            ack while the turn still runs via the manager loop (#1113,
            used by ``delegate_task(background=true)`` fire-and-forget
            spawns).
        read_only: When True, strip write-capable tools from the child's
            allowed set (per-tool ``writes`` flag) and append
            ``_READ_ONLY_INSTRUCTION`` to the child system prompt. For
            analysis / review / search / planning subtasks that must not
            change anything. Default False.
        strict: When True, require the child to emit a parseable fenced
            JSON block matching ``return_schema`` and validate the parsed
            payload's fields / types before accepting the result (#1123).
            Strict requires ``return_schema``; without one it errors. On a
            missing / malformed / mistyped submission the text is an
            ``[error: structured return validation failed: ...]`` string
            and data carries ``{"structured": {"ok": False, "errors":
            [...]}}`` so callers see the field-specific feedback. Strict
            success returns ``(prose, parsed)`` like the permissive path;
            correction attempts stay inside the same child turn (the child
            re-emits its final answer — no restart of completed work).

    Returns ``(text, data)``:
        * On success without ``return_schema``: ``(child_text, None)``.
        * On success WITH ``return_schema`` and a parseable JSON block:
          ``(prose_with_block_stripped, parsed_dict)``.
        * On success WITH ``return_schema`` but no parseable block:
          ``(raw_text, None)`` (silent fallback).
        * On strict validation failure: the text is an
          ``[error: structured return validation failed: ...]`` string and
          data is ``{"structured": {"ok": False, ...}}``.
        * On timeout / missing manager / child exception: the text is
          an ``[error: ...]`` string and data is ``None``. Callers detect
          the error path via the shared structured status classifier
          (``derive_tool_status``, #1332), not an ad-hoc prefix check.
    """
    from ..agents import (  # deferred: circular dep
        load_agent_profile,
        render_specialist_system_prompt,
        resolve_profile_skills,
        resolve_profile_tool_names,
        specialist_denied_tools,
    )
    from ..conversation_manager import TurnKind  # deferred: circular dep
    from ..persistence import AgentProfileBinding, read_agent_profile_binding, write_agent_profile_binding
    from . import TOOLS  # deferred: circular dep

    config = parent_ctx.config

    # Specialist profile resolution (#2302): `agent=` names an
    # `agents/<name>.md` profile. The child runs with only that profile's
    # prompt, trusted pinned skills, and declared policy — session-only
    # profiles cannot be delegated to.
    profile = None
    resolved_skills: list = []
    declared_tools: set[str] = set()
    profile_denied: set[str] = set()
    if agent:
        profile = load_agent_profile(config, agent)
        if profile is None:
            return (
                f"[error: unknown agent profile '{agent}'; no agents/{agent}.md was discovered]",
                None,
            )
    elif child_conv_id_override:
        # Multi-turn consultation (#2300): continuing an existing child
        # conversation without naming a profile restores the child's
        # persisted binding, so the follow-up consults the same specialist.
        binding = read_agent_profile_binding(config, child_conv_id_override)
        if binding is not None and binding.agent_profile:
            profile = load_agent_profile(config, binding.agent_profile)
            if profile is None:
                return (
                    f"[error: child conversation's agent profile '{binding.agent_profile}' is no longer "
                    f"discoverable; restore agents/{binding.agent_profile}.md or spawn a fresh child "
                    f"without conv_id]",
                    None,
                )
    if profile is not None:
        if profile.mode == "session":
            return (
                f"[error: agent profile '{profile.name}' is session-only (mode: session) and cannot be delegated to]",
                None,
            )
        resolved_skills = resolve_profile_skills(config, profile)
        declared_tools = resolve_profile_tool_names(config, profile)

    # Build child system prompt. Generic children get the shared base
    # prompt plus the parent's activated skill bodies; specialist children
    # (#2302) get the stripped profile prompt (profile body + pinned skill
    # bodies only — no AGENT.md/USER.md/skill catalog). Both paths may
    # append the structured-output addendum and read-only instructions.
    prompt_parts: list[str] = []
    if profile is not None:
        specialist_prompt = render_specialist_system_prompt(config, profile)
        if specialist_prompt.strip():
            prompt_parts.append(specialist_prompt)
    else:
        activated = parent_ctx.skills.activated
        skill_map = {s.name: s for s in config.discovered_skills}
        prompt_parts.append(DEFAULT_CHILD_SYSTEM_PROMPT)
        for name in sorted(activated):
            skill = skill_map.get(name)
            if skill and skill.body:
                prompt_parts.append(f"\n\n--- Skill: {name} ---\n{skill.body}")
    # #2492: every delegated child learns the named parent channel, so the
    # `parent` target alias has an audience even for specialist children
    # whose prompt is the profile body only.
    prompt_parts.append(_PARENT_CHANNEL_INSTRUCTION)
    if return_schema is not None:
        addendum = _render_schema_addendum(return_schema)
        if addendum:
            prompt_parts.append(addendum)
    if read_only:
        prompt_parts.append(_READ_ONLY_INSTRUCTION)
    child_system_prompt = "\n".join(prompt_parts)

    # Iteration budget: an explicit caller value wins; otherwise a
    # profile's max-turns applies (#2302). Both clamp to the parent's
    # ceiling (#1827).
    requested_iterations = max_iterations
    if (
        profile is not None
        and not (max_iterations and max_iterations > 0)
        and profile.max_turns
        and profile.max_turns > 0
    ):
        requested_iterations = profile.max_turns

    child_config = replace(
        config,
        agent=replace(
            config.agent,
            max_tool_iterations=_resolve_child_max_iterations(config, requested_iterations),
        ),
        system_prompt=child_system_prompt,
    )
    # Children don't discover skills. Generic children inherit nothing
    # ([]); specialist children carry exactly the profile's trusted pinned
    # skills so the composer's tool budget and activation bookkeeping see
    # only those (#2302). This is a write, not a `discovered_skills` read.
    child_config.discovered_skills = resolved_skills if profile is not None else []

    # MCP access (#2302): None = the profile declared no MCP access (the
    # child gets no MCP tools, as historical children did); a set = the
    # tool names its declared servers/wildcards admit, minus any server
    # the parent conversation suppressed (#2263).
    profile_mcp_names: set[str] | None = None
    if profile is not None:
        from ..mcp_client import get_registry  # deferred: matches tools/ convention

        registry = get_registry()
        profile_mcp_names = _resolve_profile_mcp_names(profile, registry)
        if profile_mcp_names is not None:
            profile_mcp_names = _apply_parent_mcp_suppression(
                config, parent_ctx.conv_id or parent_ctx.channel_id, profile_mcp_names, registry
            )

    parent_conv = parent_ctx.conv_id or parent_ctx.channel_id
    # Per-call unique conv_id; short random suffix to avoid collisions.
    # `delegate_task(background=true)` overrides this with the id it
    # generated so the parent can learn it back for subagent lifecycle
    # tracking (#1113).
    child_conv_id = child_conv_id_override or f"{parent_conv}--child-{secrets.token_hex(4)}"
    parent_event_id = parent_ctx.event_context_id or parent_ctx.context_id

    async def setup(child_ctx: "Context"):
        nonlocal profile_denied
        # Swap in the child-specific config (smaller iteration budget + child
        # system prompt). Context was already built with parent's config by
        # Context.for_task, so we overwrite here.
        child_ctx.config = child_config
        child_ctx.cancelled = parent_ctx.cancelled
        child_ctx.request_confirmation = parent_ctx.request_confirmation
        # Route child events to the parent's UI subscriber so confirmations
        # and tool progress are visible in the parent conversation.
        # `event_context_id_override` lets `delegate_tasks` (#397) point
        # children at a separate id so per-child progress doesn't flood
        # the parent UI when running batches in parallel.
        child_ctx.event_context_id = (
            event_context_id_override if event_context_id_override is not None else parent_event_id
        )

        # Child inherits parent's tools minus delegation/activation.
        # If parent has restricted allowed_tools, respect that restriction.
        # If an explicit `allowed_tools` was passed (workflow callers),
        # that narrows further.
        # #1113: delegate_task/subagent_list/subagent_cancel are excluded
        # alongside the lifecycle guards — a child spawning grandchildren
        # would bypass the delegation recursion boundary, and
        # subagent_cancel must never target a conversation the child
        # doesn't own. Spawn-only mode is `delegate_task(background=true)`;
        # the retired `subagent_spawn` tool is no longer part of the surface.
        excluded = {
            "delegate_task",
            "subagent_list",
            "subagent_cancel",
            "activate_skill",
            "refresh_skills",
            "tool_search",
        }
        # Vault and admin policy (#396, #955): writes are categorically
        # blocked for children; reads require explicit opt-in for vault.
        excluded |= _VAULT_WRITE_TOOLS | _ADMIN_WRITE_TOOLS
        # #1113: the parent can opt the child into scoped vault authoring
        # writes (vault_write / vault_journal_append); every other
        # vault-write / admin tool stays blocked.
        if allow_vault_write:
            excluded -= {"vault_write", "vault_journal_append"}
        if not allow_vault_read:
            excluded |= _VAULT_READ_TOOLS
        parent_allowed = parent_ctx.tools.allowed
        if profile is not None:
            # The child's MCP grant for catalog purposes (#2605): a
            # CHILD_AGENT turn never carries ctx.agent_profile (the child's
            # prompt rides on config.system_prompt with per-task addenda),
            # so the grant rides on its own declared field. An empty list
            # means "specialist, no MCP grant" — no <mcp_catalog> block; a
            # non-empty list limits the catalog to those servers.
            child_ctx.specialist_mcp_servers = list(profile.mcp_servers or ())
            # Specialist scoping (#2302): the child does NOT inherit the
            # parent's activated skill tools. The profile's declared
            # `tools` list is the definitive allowlist: core names plus
            # names a pinned skill supplies. MCP names come solely from
            # the profile's declared servers/wildcards (#2263 gating
            # applied above). A pinned skill supplies implementations for
            # declared names; it cannot add names.
            # A profile with no declared tools gets no core tools: every
            # tool must be explicitly enabled.
            all_tools = set(declared_tools)
            if profile_mcp_names is not None:
                all_tools |= profile_mcp_names
            if allowed_tools is not None:
                all_tools &= set(allowed_tools)
            if parent_allowed is not None:
                # A specialist cannot escalate past its caller's bounds.
                all_tools &= parent_allowed
            # The profile's deny list, plus the local shell family unless
            # the profile opted in, wins over everything it (or a pinned
            # skill) granted.
            profile_denied = specialist_denied_tools(profile)
            child_ctx.tools.disallowed = set(profile_denied)
            child_ctx.tools.allowed = all_tools - excluded - profile_denied
            from .skill_tools import SkillActivationResult, activate_skill_internal  # deferred: circular dep

            # Pre-activate the profile's pinned skills on the child context
            # only — trusted tiers already passed grants_capability in
            # resolve_profile_skills, so workspace-tier bodies are absent.
            for skill in resolved_skills:
                result = await activate_skill_internal(child_ctx, skill)
                if isinstance(result, SkillActivationResult):
                    log.warning(
                        "delegate_task(agent=%s): pinned skill '%s' failed to load: %s",
                        agent,
                        skill.name,
                        result.text,
                    )
                contributions = child_ctx.tools.skill_contributions.get(skill.name)
                if contributions and contributions[0]:
                    # The declared allowlist already names every tool this
                    # specialist may call. A skill supplies implementations
                    # only; log any contribution outside that set instead of
                    # widening the child's surface.
                    blocked = set(contributions[0]) - set(declared_tools or ())
                    if blocked:
                        log.warning(
                            "delegate_task(agent=%s): pinned skill '%s' provides undeclared tool(s): %s",
                            agent,
                            skill.name,
                            ", ".join(sorted(blocked)),
                        )
            # Categorical exclusions and the profile deny list still win
            # over pinned skill tools, and the child's `activated` stays
            # empty so the composer doesn't inject the pinned bodies a
            # second time.
            child_ctx.tools.allowed = (child_ctx.tools.allowed or set()) - excluded - profile_denied
            child_ctx.skills.activated = dict()
            if read_only:
                # Resolve write flags against the child's own definitions
                # so pinned skill tools are judged, not fail-closed.
                _filter_read_only_tools(child_ctx, child_ctx)
        else:
            all_tools = set(TOOLS) | set(parent_ctx.tools.extra)
            if parent_allowed is not None:
                all_tools = all_tools & parent_allowed
            if allowed_tools is not None:
                all_tools = all_tools & set(allowed_tools)
            child_ctx.tools.allowed = all_tools - excluded
            if read_only:
                # Read-only delegation (#87): keep only tools whose
                # definition declares `writes: False`; fail-closed on
                # missing/unknown defs. `shell` is kept and gated per
                # command by `tool_shell` (see _filter_read_only_tools).
                _filter_read_only_tools(child_ctx, parent_ctx)

            # Carry over parent's activated skill tools and data
            child_ctx.tools.extra = parent_ctx.tools.extra
            child_ctx.tools.extra_definitions = parent_ctx.tools.extra_definitions
            # Clear skill state so children can't activate new skills
            child_ctx.skills.activated = dict()

        child_ctx.skills.data = parent_ctx.skills.data
        # Propagate command pre-approved tools and scoped shell patterns to child
        child_ctx.tools.preapproved = parent_ctx.tools.preapproved
        child_ctx.tools.preapproved_shell_patterns = parent_ctx.tools.preapproved_shell_patterns

        # No streaming or reflection for child agents
        child_ctx.on_stream_chunk = None
        child_ctx.is_child = True
        child_ctx.parent_is_unattended = parent_ctx.is_unattended
        child_ctx.skip_reflection = True
        # Default-deny vault retrieval (#396); the parent opts in via
        # `allow_vault_retrieval=True` on `delegate_task`.
        child_ctx.skip_vault_retrieval = not allow_vault_retrieval
        # Record the subagent task description for lifecycle tooling
        # (#1113): subagent_list reports status + task per spawned child.
        manager.set_subagent_task(child_conv_id, task if isinstance(task, str) else str(task))

        # Set active model: explicit override > profile preference > parent's model
        effective_child_model = _resolve_child_model(config, profile, parent_ctx.active_model, model)
        child_ctx.active_model = effective_child_model
        if effective_child_model:
            manager.set_flag(child_conv_id, "active_model", effective_child_model)
            from ..archive import append_message

            append_message(config, child_conv_id, {"role": "model", "content": effective_child_model})

        # Persist the child's identity (#2300): later turns that arrive
        # without this closure — a session_send WAKE, a resume — restore
        # the same specialist prompt, tool restrictions, and model from
        # the sidecar instead of booting the child globally.
        write_agent_profile_binding(
            config,
            child_conv_id,
            AgentProfileBinding(
                agent_profile=profile.name if profile is not None else "",
                is_child=True,
                parent_conv_id=parent_conv,
                allowed_tools=sorted(child_ctx.tools.allowed) if child_ctx.tools.allowed is not None else None,
                disallowed_tools=sorted(profile_denied),
                model=effective_child_model,
            ),
        )

    manager = parent_ctx.manager
    if manager is None:
        return (
            "[error: delegate_task requires a ConversationManager; no manager on parent ctx]",
            None,
        )

    timeout = config.agent.child_timeout_sec

    try:
        future = await manager.enqueue_turn(
            child_conv_id,
            kind=TurnKind.CHILD_AGENT,
            prompt=task,
            # Load the child's existing history (#2300): a fresh child has
            # none ([]), while a follow-up consult on an existing child id
            # continues with its prior turns instead of starting amnesic.
            history=manager.load_history(child_conv_id),
            context_setup=setup,
            user_id=parent_ctx.user_id,
        )
        if not await_child:
            # #1113: spawn-only mode (delegate_task background=true fire-and-forget) —
            # return the spawn ack without awaiting the child turn. The
            # enqueued turn still runs via the manager loop.
            return (f"[subagent spawned: {child_conv_id}]", None)
        result = await asyncio.wait_for(future, timeout=timeout)
    except asyncio.TimeoutError:
        return (f"[error: subtask timed out after {timeout}s]", None)
    except Exception as e:
        return (f"[error: subtask failed: {e}]", None)

    raw_text = result.text if result and hasattr(result, "text") else str(result) if result else ""
    if return_schema is None:
        if strict:
            # Strict mode requires a structured return to validate against;
            # without a schema there is nothing to validate, so fail loudly.
            return ("[error: strict return requires return_schema]", None)
        return (raw_text, None)
    parsed, prose = _parse_structured_output(raw_text)
    if strict:
        # Opt-in strict return mode (#1123): validate before accepting so a
        # missing / malformed / mistyped child submission is an explicit
        # failure instead of the permissive silent fallback. Corrections stay
        # inside this same child turn — the child re-emits its final answer and
        # validation never re-runs side effects, so no restart of completed
        # child work is needed.
        if parsed is None:
            errors = [f"no parseable JSON block in child response: {raw_text.strip()}"]
            return (
                f"[error: structured return validation failed: {errors[0]}]",
                {"structured": {"ok": False, "errors": errors, "raw": raw_text}},
            )
        errors = _validate_return_schema(return_schema, parsed)
        if errors:
            return (
                f"[error: structured return validation failed: {'; '.join(errors)}]",
                {"structured": {"ok": False, "errors": errors, "raw": raw_text}},
            )
        return (prose or raw_text, parsed)
    if parsed is None:
        log.debug(
            "run_child_turn: child response had no parseable JSON block; falling back to prose-only return",
        )
        return (raw_text, None)
    return (prose or raw_text, parsed)


def _tool_is_read_only(name: str, ctx: "Context") -> bool:
    """Return True when tool ``name`` is read-only (``writes == False``).

    Fail-closed: a tool whose definition is missing or lacks a boolean
    ``writes`` key counts as a write, so the read-only filter strips it.
    Resolves against the core ``TOOL_DEFINITIONS`` plus the context's
    skill ``extra_definitions``; MCP tools are not in either today and
    therefore drop out of read-only children.
    """
    from . import TOOL_DEFINITIONS  # deferred: circular dep

    sources = list(TOOL_DEFINITIONS) + list(getattr(ctx.tools, "extra_definitions", None) or [])
    for td in sources:
        fn = td.get("function") or {}
        if fn.get("name") == name:
            return td.get("writes") is False
    return False


async def tool_delegate_task(
    ctx: "Context",
    task: str | list[str] | None = None,
    tasks: list[str] | None = None,
    model: str = "",
    max_iterations: int = 0,
    allow_vault_retrieval: bool = False,
    allow_vault_read: bool = False,
    allow_vault_write: bool = False,
    return_schema: dict | None = None,
    background: bool = False,
    read_only: bool = False,
    strict: bool = False,
    agent: str = "",
    conv_id: str = "",
) -> ToolResult:
    """Delegate a subtask (or a list of subtasks in parallel) to child agents.

    If a list of tasks is provided (via `task` as a list, or `tasks`), they
    run concurrently in parallel up to config.agent.max_parallel_delegates,
    returning an aggregate summary with per-task results.

    By default the child has NO vault access — no proactive
    retrieval, no read tools, no write tools. Opt the child into
    retrieval via ``allow_vault_retrieval=True`` and into the
    read-side vault tools via ``allow_vault_read=True``. Write
    tools are categorically blocked for children regardless. See
    #396. The parent can additionally opt the child into the scoped
    authoring writes (``vault_write``, ``vault_journal_append``) via
    ``allow_vault_write=True`` (#1113) — all other safety boundaries
    stay in place.

    When ``return_schema`` is supplied, the child is instructed to
    return prose followed by a fenced JSON block matching the shape;
    the parsed object lands on ``ToolResult.data`` and the prose half
    on ``ToolResult.text``. Parse failures fall through silently with
    a debug log — the parent gets the raw response as text. See #395.

    Use ``background=true`` to run the child asynchronously
    (fire-and-forget): the tool returns a spawn ack carrying a
    ``child_conv_id`` immediately and the child runs in the background —
    poll via ``subagent_list`` and abort via ``subagent_cancel``. Use
    ``background=false`` (the default) to await the child and return its
    answer. ``background=true`` cannot be combined with
    ``return_schema`` (a structured return needs an awaited result).

    Use ``read_only=true`` to run the child in read-only mode: its tool
    set is filtered down to tools that cannot change state (per-tool
    ``writes`` flag) and its system prompt gains read-only instructions.
    Use for analysis, review, search, and planning subtasks that must not
    change anything.

    Use ``strict=true`` together with ``return_schema`` to require the
    child to return a parseable JSON block matching the schema and validate
    the parsed fields / types before accepting the result (#1123). A
    missing field, mistyped field, or unparseable block becomes an explicit
    ``[error: structured return validation failed: ...]`` instead of the
    permissive prose fallback. Corrections stay inside the same child turn.

    Use ``max_iterations`` to size a known-expensive child's tool-iteration
    budget. Omit it for the default ``agent.child_max_tool_iterations``
    (cheap, focused subtasks). Raise it for research children that fetch
    several sources or do multi-step investigation, where the default cap
    truncates work mid-stream. Values above the parent's
    ``agent.max_tool_iterations`` are clamped to that ceiling so a batch
    cannot authorize runaway fan-out (#1827).

    Use ``agent=<profile name>`` to run the child as an
    ``agents/<name>.md`` specialist profile: the child gets ONLY that
    profile's prompt, its trusted pinned skills, and its declared
    tool/MCP/model/iteration policy — not the parent's activated skills or
    extra tools, and nothing leaks back into the parent. Profiles whose
    ``mode`` is ``session`` cannot be delegated to; the
    ``<agent_catalog>`` in the orchestrator's system prompt lists the
    delegation-eligible names.

    Use ``conv_id=<child_conv_id>`` for multi-turn consultation (#2300):
    continue an existing child conversation instead of spawning a fresh
    one. The child keeps its prior turns, its specialist profile, its
    pinned skills, and its tool restrictions. The id must be a child of
    this conversation (``{parent}--child-...``); the child_conv_id from a
    previous ``delegate_task`` result's ``ToolResult.data`` is the value
    to pass back.
    """
    if tasks is not None:
        batch = tasks
    elif isinstance(task, list):
        batch = task
    else:
        batch = None

    # Temporary chats (#2739) cannot spawn persistent children: a child
    # conversation writes its own archive, which ephemeral mode forbids.
    from ..ephemeral import is_ephemeral

    _parent_conv = ctx.conv_id or ctx.channel_id or ""
    if _parent_conv and is_ephemeral(_parent_conv):
        return ToolResult(
            text="[error: temporary chats cannot spawn persistent child agents; this conversation is not persisted]",
            data={"error": "ephemeral_chat_not_permitted"},
        )

    if strict and return_schema is None:
        # Strict mode validates the child's structured return; without a
        # schema there is nothing to validate against (#1123).
        return ToolResult(text="[error: strict=true requires return_schema]")

    if conv_id:
        # Multi-turn consultation (#2300): the target must be a child this
        # conversation spawned — self or an unrelated session is refused.
        from ..session_messaging import is_child_conv_id  # deferred: matches tools/ convention

        parent_conv = ctx.conv_id or ctx.channel_id or ""
        if not is_child_conv_id(conv_id, parent_conv):
            return ToolResult(
                text=(
                    f"[error: conv_id '{conv_id}' is not a child conversation of this session "
                    f"('{parent_conv or '(no conversation id)'}--child-...'); delegate_task(conv_id=...) "
                    "can only continue a child this conversation spawned. Omit conv_id to spawn "
                    "a fresh child.]"
                )
            )

    if batch is not None:
        if conv_id:
            # A batch spawns fresh children; there is no single child to continue.
            return ToolResult(
                text="[error: conv_id continues one existing child conversation; it cannot be combined with a task list]"
            )
        if background:
            # A background spawn has no awaited result to fan out over; the
            # batch primitive always awaits its children.
            return ToolResult(text="[error: background=true cannot be combined with a task list]")
        return await tool_delegate_tasks(
            ctx,
            batch,
            model=model,
            max_iterations=max_iterations,
            allow_vault_retrieval=allow_vault_retrieval,
            allow_vault_read=allow_vault_read,
            allow_vault_write=allow_vault_write,
            return_schema=return_schema,
            read_only=read_only,
            strict=strict,
            agent=agent,
        )

    if not task or not isinstance(task, str) or not task.strip():
        return ToolResult(text="[error: task description is required]")

    if background and return_schema is not None:
        # A structured return needs an awaited result; a fire-and-forget
        # spawn has no answer to parse.
        return ToolResult(
            text="[error: background=true cannot be combined with return_schema; return_schema requires an awaited child result]",
        )

    log.info(
        "[tool:delegate_task] model=%s vault_retrieval=%s vault_read=%s vault_write=%s schema=%s %s...",
        model or "inherit",
        allow_vault_retrieval,
        allow_vault_read,
        allow_vault_write,
        "yes" if return_schema else "no",
        task[:80],
    )

    # Mint the child id here for every spawn (#2300): the awaited result and
    # the background ack both surface it, so the parent can consult the same
    # child again via conv_id. A follow-up passes its existing id instead.
    child_conv_id = conv_id or f"{ctx.conv_id or ctx.channel_id}--child-{secrets.token_hex(4)}"
    text, data = await run_child_turn(
        ctx,
        task,
        model=model,
        max_iterations=max_iterations,
        allow_vault_retrieval=allow_vault_retrieval,
        allow_vault_read=allow_vault_read,
        allow_vault_write=allow_vault_write,
        return_schema=None if background else return_schema,
        child_conv_id_override=child_conv_id,
        await_child=not background,
        read_only=read_only,
        strict=strict,
        agent=agent,
    )
    # `run_child_turn` returns the error string in `text` (prefixed
    # with "[error: ...]") and data=None for failures. Pass it through
    # as a text-only ToolResult so the agent sees the same shape it
    # always did.
    if background:
        # Fire-and-forget spawn: run_child_turn returns the spawn ack text
        # and no parsed data; surface the minted child_conv_id so the
        # parent can poll via subagent_list / abort via subagent_cancel /
        # continue via conv_id.
        return ToolResult(text=text, data={"child_conv_id": child_conv_id})
    if data is None:
        if derive_tool_status(text) is ToolStatus.ERROR:
            return ToolResult(text=text)
        # Awaited success without a structured return (#2300): surface the
        # child_conv_id so the parent can continue this child in a later turn.
        return ToolResult(text=text, data={"child_conv_id": child_conv_id})
    if isinstance(data, dict):
        # Merge alongside the parsed return_schema payload (#2300).
        return ToolResult(text=text, data={**data, "child_conv_id": child_conv_id})
    return ToolResult(text=text, data=data)


async def _run_one_delegated(
    parent_ctx: "Context",
    *,
    task: str,
    idx: int,
    model: str,
    max_iterations: int,
    allow_vault_retrieval: bool,
    allow_vault_read: bool,
    allow_vault_write: bool,
    return_schema: dict | None,
    read_only: bool = False,
    strict: bool = False,
    agent: str = "",
    event_id_prefix: str = "delegate-tasks-child",
) -> dict:
    """Run one child of a `delegate_tasks` batch.

    Returns a dict matching the per-task entry shape on
    ``ToolResult.data["results"]``: index + ok + (text/data | error).

    Per-child events are routed to a dedicated id (the child's own
    conv id) so they don't flood the parent UI; the batch engine emits
    one aggregate ``tool_status`` event per completion. ``event_id_prefix``
    namespaces those ids; ``tool_delegate_tasks`` appends a per-batch nonce
    so concurrent batches never collide on the leader's id (#2437).
    """
    try:
        text, data = await run_child_turn(
            parent_ctx,
            task,
            model=model,
            max_iterations=max_iterations,
            allow_vault_retrieval=allow_vault_retrieval,
            allow_vault_read=allow_vault_read,
            allow_vault_write=allow_vault_write,
            return_schema=return_schema,
            event_context_id_override=f"{event_id_prefix}-{idx}",
            read_only=read_only,
            strict=strict,
            agent=agent,
        )
    except Exception as exc:
        log.warning(
            "delegate_tasks: child %d raised unexpectedly: %s",
            idx,
            exc,
            exc_info=True,
        )
        return {
            "index": idx,
            "ok": False,
            "error": f"delegate_tasks internal error: {exc}",
        }

    # `run_child_turn` surfaces failure via an ERROR_TEXT_PREFIX-tagged
    # text + data=None (lenient errors) or via structured-validation
    # failure data (strict mode, #1123); either way it is a failed task.
    # Classification reads the shared structured status (#1332) instead of an
    # ad-hoc prefix check, so marker case and the colonless [error form
    # classify like they do for every other consumer.
    failed = data is None and derive_tool_status(text) is ToolStatus.ERROR
    if isinstance(data, dict) and isinstance(data.get("structured"), dict) and data["structured"].get("ok") is False:
        failed = True
    if failed:
        return {"index": idx, "ok": False, "error": text}
    if data is None:
        return {"index": idx, "ok": True, "text": text}
    return {
        "index": idx,
        "ok": True,
        "text": text,
        "data": data,
    }


async def tool_delegate_tasks(
    ctx: "Context",
    tasks: list[str],
    model: str = "",
    max_iterations: int = 0,
    allow_vault_retrieval: bool = False,
    allow_vault_read: bool = False,
    allow_vault_write: bool = False,
    return_schema: dict | None = None,
    read_only: bool = False,
    strict: bool = False,
    agent: str = "",
) -> ToolResult:
    """Delegate a batch of subtasks to child agents in parallel (#397).

    Each task in ``tasks`` runs as its own forked child agent with
    the parent's tools and activated skills. Children run
    concurrently, capped by ``config.agent.max_parallel_delegates``.
    The total batch size is capped at
    ``config.agent.max_tasks_per_delegate_call``.

    All non-``tasks`` parameters are shared across the batch — same
    model, same iteration budget, same vault flags, same return schema.
    (For per-task overrides, fall back to multiple ``delegate_task``
    calls.) ``allow_vault_write`` threads the scoped authoring-write
    opt-in through every child in the batch (#1113). ``max_iterations``
    sizes every child's tool-iteration budget (0 = the child default,
    clamped to the parent's ceiling per #1827).

    Per-child progress events are NOT routed to the parent UI; the
    parent emits one aggregate ``tool_status`` event per completion.

    Returns ``ToolResult(text=summary_line, data={"summary": ...,
    "results": [...]})``. Each per-task entry carries ``index``,
    ``ok``, and either ``text``/``data`` (success) or ``error``
    (failure). Results are ordered by input index.
    """
    # Temporary chats (#2739) cannot spawn persistent children: each child
    # writes its own archive, which ephemeral mode forbids.
    from ..ephemeral import is_ephemeral

    _parent_conv = ctx.conv_id or ctx.channel_id or ""
    if _parent_conv and is_ephemeral(_parent_conv):
        return ToolResult(
            text="[error: temporary chats cannot spawn persistent child agents; this conversation is not persisted]",
            data={"error": "ephemeral_chat_not_permitted"},
        )

    config = ctx.config
    cap_count = config.agent.max_tasks_per_delegate_call
    cap_parallel = config.agent.max_parallel_delegates

    if not isinstance(tasks, list) or not tasks:
        return ToolResult(text="[error: tasks must be a non-empty list]")
    for i, t in enumerate(tasks):
        if not isinstance(t, str) or not t.strip():
            return ToolResult(text=(f"[error: tasks[{i}] must be a non-empty string]"))
    if cap_count > 0 and len(tasks) > cap_count:
        return ToolResult(
            text=(
                f"[error: too many tasks ({len(tasks)}); cap is "
                f"{cap_count} per call. Split the batch or raise "
                "config.agent.max_tasks_per_delegate_call.]"
            )
        )

    log.info(
        "[tool:delegate_tasks] count=%d parallel<=%d model=%s vault_retrieval=%s vault_read=%s vault_write=%s schema=%s",
        len(tasks),
        cap_parallel,
        model or "inherit",
        allow_vault_retrieval,
        allow_vault_read,
        allow_vault_write,
        "yes" if return_schema else "no",
    )

    # Prefix-cache stagger (#2437): same-model siblings hold until the
    # leader child (child 0) emits its first LLM signal — the provider
    # prompt prefix cache is then readable — or the leader finishes or the
    # stagger cap elapses. The batch pays one cold prefill per model
    # instead of N. `delegate_prefix_stagger_sec <= 0` disables it; batches
    # of one never stagger. Children on a different model never wait.
    stagger_sec = float(config.agent.delegate_prefix_stagger_sec or 0.0)
    gate: PrefixCacheGate | None = None
    event_id_prefix = "delegate-tasks-child"
    profile = None
    if len(tasks) >= 2 and stagger_sec > 0:
        if agent:
            from ..agents import load_agent_profile  # deferred: circular dep

            profile = load_agent_profile(config, agent)
        # Per-batch nonce keeps concurrent batches' child event ids distinct
        # so the gate only ever sees its own leader's signals.
        batch_nonce = secrets.token_hex(4)
        event_id_prefix = f"delegate-tasks-child-{batch_nonce}"
        gate = PrefixCacheGate(
            max_wait_s=stagger_sec,
            event_bus=ctx.event_bus,
            leader_context_id=f"{event_id_prefix}-0",
            leader_model=_resolve_child_model(config, profile, ctx.active_model, model),
        )
        gate.start()
        log.debug(
            "delegate_tasks: prefix-cache stagger active (cap=%.1fs, leader_model=%s)",
            stagger_sec,
            gate.leader_model or "(inherit)",
        )

    async def _publish(done: int, total: int) -> None:
        await ctx.publish(
            "tool_status",
            tool="delegate_tasks",
            message=f"{done}/{total} subtasks complete",
        )

    async def _worker(idx: int, task: str) -> dict:
        if gate is not None and idx > 0:
            # Hold same-model siblings behind the leader's first signal;
            # children on a different model start immediately.
            model_key = _resolve_child_model(config, profile, ctx.active_model, model)
            reason = await gate.wait(model_key, ctx.cancelled)
            if reason == "cancelled":
                # Parent cancellation must not launch orphaned LLM calls.
                return {
                    "index": idx,
                    "ok": False,
                    "error": "[error: cancelled while waiting for the leader's first response]",
                }
            if reason == "timeout":
                log.info(
                    "delegate_tasks: stagger cap (%.1fs) elapsed; starting child %d",
                    stagger_sec,
                    idx,
                )
        try:
            return await _run_one_delegated(
                ctx,
                task=task,
                idx=idx,
                model=model,
                max_iterations=max_iterations,
                allow_vault_retrieval=allow_vault_retrieval,
                allow_vault_read=allow_vault_read,
                allow_vault_write=allow_vault_write,
                return_schema=return_schema,
                read_only=read_only,
                strict=strict,
                agent=agent,
                event_id_prefix=event_id_prefix,
            )
        finally:
            if gate is not None and idx == 0:
                # The leader is done — no further signal can come from it.
                gate.release("leader-finished")

    try:
        results, summary = await run_concurrent(
            _worker,
            tasks,
            cap_parallel,
            _publish,
            failure_text=lambda idx, exc: f"delegate_tasks internal error: {exc}",
        )
    finally:
        if gate is not None:
            gate.stop()

    summary_line = f"{summary['total']} subtasks: {summary['ok']} succeeded, {summary['failed']} failed"
    return ToolResult(
        text=summary_line,
        data={
            "summary": summary,
            "results": results,
        },
    )


DELEGATE_TOOLS = {
    "delegate_task": tool_delegate_task,
    "delegate_tasks": tool_delegate_tasks,
}

DELEGATE_TOOL_DEFINITIONS = [
    {
        "type": "function",
        "priority": "critical",
        # Owns its own child-agent timeout via asyncio.wait_for(child_timeout_sec).
        "timeout": None,
        "writes": True,
        "function": {
            "name": "delegate_task",
            "description": (
                "Delegate a subtask (or a list of subtasks in parallel) to child "
                "agents (forks) that run as independent agent turns with access "
                "to the same tools and skills. Use this whenever the user asks "
                "you to spin up, fork off, or hand off a task to a sub-agent / "
                "child agent and you need the child's result back in this turn, "
                "or when a task has independent parts that benefit from running "
                "in isolated contexts. For a background subagent run set "
                "background=true; for an awaited run keep background unset "
                "(the default) and pass return_schema for structured output.\n\n"
                "Result shapes on ToolResult.data:\n"
                "- Single task: child's parsed return_schema object arrives on ToolResult.data, "
                "plus `child_conv_id` — the child conversation id. Pass it back as conv_id on a "
                "later delegate_task call to consult the same child again across turns "
                "(multi-turn consultation: prior turns, profile, and tool restrictions are kept).\n"
                "- Task list: structured summary arrives on ToolResult.data with shape "
                "{'summary': {'total': N, 'ok': M, 'failed': K}, 'results': [{'index': 0, 'ok': True, 'text': ..., 'data': ...}, ...}].\n\n"
                "For analysis, review, search, or planning subtasks that must not "
                "change anything, pass read_only=true to strip write-capable tools "
                "and add read-only instructions to the child. To run the child as a "
                "minimal-context specialist, pass agent=<profile name> from your "
                "system prompt's <agent_catalog> — the child then gets only that "
                "profile's prompt, pinned skills, and declared tools/model instead of "
                "yours."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "task": {
                        "anyOf": [
                            {
                                "type": "string",
                                "description": "Single task description string with context for the child agent.",
                            },
                            {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "List of task descriptions to execute concurrently in parallel.",
                            },
                        ],
                        "description": (
                            "Task description string with enough context for the child "
                            "agent to work independently, or a list of task descriptions "
                            "to execute in parallel."
                        ),
                    },
                    "tasks": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Optional alias for passing a list of task descriptions to execute in parallel."
                        ),
                    },
                    "background": {
                        "type": "boolean",
                        "description": (
                            "When true, run the subagent asynchronously (fire-and-forget): "
                            "return a spawn ack immediately with a child_conv_id you can "
                            "poll via subagent_list and abort via subagent_cancel; the child "
                            "runs in the background and its result is not returned to this "
                            "turn. Default false. Cannot be combined with return_schema."
                        ),
                    },
                    "model": {
                        "type": "string",
                        "description": ("Named model config for the subtask. Omit to inherit parent's model."),
                    },
                    "max_iterations": {
                        "type": "integer",
                        "description": (
                            "Tool-iteration budget for each child. Omit (or 0) for the "
                            "default child_max_tool_iterations (10), which suits focused "
                            "subtasks that read a few files and report. Raise it for "
                            "research-heavy children that fetch multiple sources or run "
                            "multi-step investigation, where the default cap truncates work "
                            "mid-stream. Clamped to the parent's agent.max_tool_iterations."
                        ),
                    },
                    "allow_vault_retrieval": {
                        "type": "boolean",
                        "description": (
                            "When true, the child runs the proactive memory retrieval at turn start. Default false."
                        ),
                    },
                    "allow_vault_read": {
                        "type": "boolean",
                        "description": (
                            "When true, the child can call read-side vault "
                            "tools (vault_read, vault_search, vault_list, "
                            "vault_backlinks). Default "
                            "false. Vault write tools are categorically blocked."
                        ),
                    },
                    "return_schema": {
                        "type": "object",
                        "description": (
                            "Optional JSON-schema-shaped object describing "
                            "the structured return shape from the child. For a single task, "
                            "the parsed object arrives directly on ToolResult.data. "
                            "For a batch of tasks, each child's parsed object arrives under "
                            "ToolResult.data['results'][i]['data']. Treat as a hint."
                        ),
                    },
                    "strict": {
                        "type": "boolean",
                        "description": (
                            "When true, require the child to return a parseable JSON block matching "
                            "return_schema and validate the parsed fields and types before accepting "
                            "the result; validation failures return an explicit error instead of a "
                            "silent fallback. Requires return_schema. Default false."
                        ),
                    },
                    "read_only": {
                        "type": "boolean",
                        "description": (
                            "When true, run the child in read-only mode: its tool set is "
                            "filtered to tools that cannot change state and its system "
                            "prompt gains read-only instructions. Use for analysis, "
                            "review, search, and planning subtasks that must not change "
                            "anything. Default false."
                        ),
                    },
                    "agent": {
                        "type": "string",
                        "description": (
                            "Name of a specialist profile (agents/<name>.md, listed in "
                            "the <agent_catalog> of your system prompt) to run the child "
                            "as. The child then gets ONLY that profile's prompt, its "
                            "trusted pinned skills, and its declared tool/MCP/model/iteration "
                            "policy — not the parent's activated skills or extra tools. Use "
                            "this to spawn a minimal-context specialist instead of a "
                            "general child. Omit for a general child with the parent's "
                            "tools and skills."
                        ),
                    },
                    "conv_id": {
                        "type": "string",
                        "description": (
                            "Continue an existing child conversation instead of spawning a "
                            "fresh one: pass the `child_conv_id` returned on ToolResult.data "
                            "by an earlier delegate_task call. The child keeps its prior "
                            "turns, its specialist profile and pinned skills, and its tool "
                            "restrictions — use for multi-turn consultation of the same "
                            "child. Must be a child of this conversation "
                            "(`{this_conv}--child-...`); unrelated ids are refused. "
                            "Omit to spawn a fresh child."
                        ),
                    },
                },
                "required": ["task"],
            },
        },
    },
]
