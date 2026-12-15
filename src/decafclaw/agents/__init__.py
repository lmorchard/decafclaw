"""Agent profiles — discovery and parsing for ``agents/<name>.md`` (#2299).

An agent profile is the specialist-turn analogue of a skill: a Markdown body
plus frontmatter describing which tools/skills/models it may use and which
interactive-only context hooks are opted in. Profiles are discovered from the
same trust tiers as skills, highest precedence first:

1. ``workspace/agents/`` — ``trust_tier="workspace"`` (agent-writable)
2. ``data/{agent_id}/agents/`` — ``trust_tier="admin"``
3. bundled ``src/decafclaw/agents/`` — ``trust_tier="bundled"``
4. ``config.extra_agent_paths`` — ``trust_tier="extra"``

Frontmatter is deliberately strict: unrecognized keys are a discovery
rejection, never silently ignored. A typo like ``tool: shell`` must not fall
back to "no tool restriction" and grant more than the author intended.

Workspace-tier profiles are agent-writable, so they may not grant capability:
pre-approved ``tools``, ``mcp_servers``, and bodies of workspace-tier skills
are stripped/refused through :func:`decafclaw.skills.grants_capability`.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from decafclaw.skills import CheckResult, _split_frontmatter

if TYPE_CHECKING:
    from decafclaw.context import Context
    from decafclaw.skills import SkillInfo

log = logging.getLogger(__name__)

# Bundled profiles live beside this module (``src/decafclaw/agents/*.md``).
_BUNDLED_AGENTS_DIR = Path(__file__).parent

AGENT_TIERS = ("workspace", "admin", "bundled", "extra")

#: Context facilities a specialist profile may opt into. All default to
#: ``False`` so a specialist turn carries the profile body and pinned skills only.
CONTEXT_HOOK_KEYS = (
    "context_status",
    "preempt_hints",
    "reflection",
    "improvement_scout",
    "aside_observer",
    "vault_retrieval",
    "vault_guide",
    "vault_references",
    "mentions",
    "recent_journal",
    "scratchpad_notes",
    "mem0",
)

# Facilities configurable via `context:` in frontmatter (`standing_models` stays
# active by default in specialist mode and may be explicitly opted out).
_ALLOWED_CONTEXT_KEYS = frozenset(CONTEXT_HOOK_KEYS) | {"standing_models"}

_AGENT_MODES = frozenset({"subagent", "session", "all"})

# Local command execution is denied to specialists by default (#2523). The
# family covers direct shell use plus the background-job and guidance helpers.
SHELL_TOOL_FAMILY = frozenset(
    {
        "shell",
        "shell_patterns",
        "shell_guidance",
        "shell_background_start",
        "shell_background_status",
        "shell_background_stop",
        "shell_background_list",
    }
)

_CANONICAL_FIELDS = frozenset(
    {
        "name",
        "description",
        "mode",
        "model",
        "skills",
        "tools",
        "disallowed_tools",
        "allow_shell",
        "mcp_servers",
        "max_turns",
        "background",
        "initial_prompt",
        "standing_models",
        "context",
    }
)

# Accept Claude Code camelCase and SCHEDULE.md kebab-case spellings.
_ALIASES = {
    "allowed-tools": "tools",
    "allowedTools": "tools",
    "disallowedTools": "disallowed_tools",
    "disallowed-tools": "disallowed_tools",
    "allowShell": "allow_shell",
    "allow-shell": "allow_shell",
    "mcpServers": "mcp_servers",
    "mcp-servers": "mcp_servers",
    "maxTurns": "max_turns",
    "max-iterations": "max_turns",
    "max-turns": "max_turns",
    "initialPrompt": "initial_prompt",
    "initial-prompt": "initial_prompt",
    "standing-models": "standing_models",
}


@dataclass
class AgentValidation:
    """Result of validating an agent profile Markdown file.

    ``meta`` holds the normalized (canonical-key) frontmatter so
    :func:`build_agent_profile` does not have to re-parse. ``body`` is the
    Markdown after the frontmatter block.
    """

    path: Path
    checks: list[CheckResult]
    meta: dict | None = None
    body: str = ""

    @property
    def ok(self) -> bool:
        return all(c.passed for c in self.checks)

    @property
    def first_failure(self) -> str | None:
        for check in self.checks:
            if not check.passed:
                return check.message
        return None


@dataclass
class AgentRejection:
    """A profile file found during discovery but rejected, with the reason."""

    path: Path
    reason: str


@dataclass
class AgentProfile:
    """A parsed ``agents/<name>.md`` profile."""

    name: str
    description: str
    location: Path
    body: str = ""
    mode: str = "all"
    model: str | list[str] = ""
    skills: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    disallowed_tools: list[str] = field(default_factory=list)
    # Local command execution is denied to specialists unless this profile
    # opts in. Valid only at trusted tiers; workspace discovery strips it.
    allow_shell: bool = False
    mcp_servers: list[str] = field(default_factory=list)
    max_turns: int | None = None
    background: bool = False
    initial_prompt: str = ""
    standing_models: list[str] = field(default_factory=list)
    context: dict[str, bool] = field(default_factory=dict)
    # Defaults to the UNTRUSTED tier, matching SkillInfo: a profile built off
    # the discovery path has no placement to vouch for it.
    trust_tier: str = "workspace"
    # True when a workspace-tier profile declared capability-granting fields
    # that discovery stripped (tools, mcp servers).
    capability_restricted: bool = False

    def __post_init__(self):
        merged = {key: False for key in CONTEXT_HOOK_KEYS}
        merged.update({key: bool(value) for key, value in (self.context or {}).items()})
        self.context = merged

    def hook_enabled(self, name: str) -> bool:
        """True when this profile opted into context hook ``name``."""
        return bool(self.context.get(name, False))

    def model_preferences(self) -> list[str]:
        """The profile's model preference as an ordered list."""
        if isinstance(self.model, list):
            return [str(m) for m in self.model if str(m).strip()]
        return [self.model] if str(self.model).strip() else []


def resolve_profile_model(
    config,
    profile: AgentProfile | None,
    caller_model: str,
    explicit: str = "",
) -> str:
    """Resolve the active model for a specialist turn (#2302, #2301, #2489).

    An explicit ``model=`` from the caller wins. Otherwise the profile's
    ordered ``model`` preferences resolve to the first entry present in
    ``config.model_configs``; the sentinel ``inherit`` selects the caller's
    model. A list that resolves to nothing falls back to the caller's model:
    a stale preference must not hard-fail a specialist.

    The fallback is deliberately **not** silent. A bundled profile ships to
    every instance and cannot know that instance's model keys, so a pin like
    ``qwen4-35b-a3b-256k`` against a config keyed
    ``portia-llamacpp/qwen/qwen4-35b-a3b-256k`` matches nothing — and the
    specialist then runs on the caller's model with no sign that its declared
    intent was ignored. One warning per resolution names the profile and the
    candidates it tried so the mismatch is visible instead of looking like a
    working pin.
    """
    if explicit:
        return explicit
    if profile is None:
        return caller_model

    preferences = profile.model_preferences()
    for pref in preferences:
        if pref == "inherit":
            return caller_model
        if pref in config.model_configs:
            return pref

    if preferences:
        configured = sorted(config.model_configs)
        log.warning(
            "Agent profile '%s' declares model preference(s) %s but none are configured; "
            "falling back to the caller model '%s'. Configured models: %s",
            profile.name,
            ", ".join(repr(pref) for pref in preferences),
            caller_model,
            ", ".join(configured) if configured else "(none)",
        )
    return caller_model


def _coerce_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if v is not None and str(v).strip()]
    text = str(value).strip()
    if not text:
        return []
    # Claude Code accepts a comma-separated string for tool lists as well as
    # a YAML list; handle both so `allowed-tools: Read, Write` is not one
    # unusable entry.
    if "," in text:
        return [part.strip() for part in text.split(",") if part.strip()]
    return [text]


def _normalize_meta(meta: dict) -> tuple[dict, str | None]:
    """Map aliases to canonical keys; return an error for unknown/duplicate keys."""
    normalized: dict[str, Any] = {}
    seen_raw: dict[str, str] = {}
    for raw_key, value in meta.items():
        key = _ALIASES.get(raw_key, raw_key)
        if key not in _CANONICAL_FIELDS:
            return {}, f"unrecognized frontmatter field '{raw_key}'"
        if key in seen_raw:
            return {}, f"frontmatter fields '{seen_raw[key]}' and '{raw_key}' both set '{key}'"
        seen_raw[key] = raw_key
        normalized[key] = value
    return normalized, None


def _validate_bool_fields(meta: dict) -> str | None:
    """Validate the boolean frontmatter fields; return an error or None."""
    for key in ("background", "allow_shell"):
        value = meta.get(key, False)
        if not isinstance(value, bool):
            return f"field '{key}' must be a boolean"
        meta[key] = value
    return None


def _validate_types(meta: dict) -> str | None:
    """Validate/coerce recognized frontmatter values; return an error or None."""
    name = meta.get("name")
    if not isinstance(name, str) or not name.strip():
        return "field 'name' must be a non-empty string"
    meta["name"] = name.strip()

    description = meta.get("description")
    if not description:
        return "missing required 'description' field in frontmatter"
    meta["description"] = str(description).strip()

    mode = meta.get("mode", "all")
    if not isinstance(mode, str) or mode.strip().lower() not in _AGENT_MODES:
        return "field 'mode' must be one of: subagent, session, all"
    meta["mode"] = mode.strip().lower()

    model = meta.get("model", "")
    if isinstance(model, (list, tuple)):
        meta["model"] = [str(m) for m in model if str(m).strip()]
    elif model is None:
        meta["model"] = ""
    elif isinstance(model, (str, int, float)):
        meta["model"] = str(model)
    else:
        return "field 'model' must be a string or a list of strings"

    for key in ("skills", "tools", "disallowed_tools", "mcp_servers", "standing_models"):
        value = meta.get(key, [])
        if isinstance(value, dict) or (value is not None and not isinstance(value, (list, tuple, str, int))):
            return f"field '{key}' must be a list of strings"
        meta[key] = _coerce_str_list(value)

    max_turns = meta.get("max_turns")
    if max_turns is not None:
        try:
            meta["max_turns"] = int(max_turns)
        except (TypeError, ValueError):
            return "field 'max_turns' must be an integer"
        if meta["max_turns"] <= 0:
            return "field 'max_turns' must be a positive integer"

    error = _validate_bool_fields(meta)
    if error:
        return error

    initial_prompt = meta.get("initial_prompt", "")
    meta["initial_prompt"] = "" if initial_prompt is None else str(initial_prompt)

    context = meta.get("context", {})
    if context is None:
        context = {}
    if not isinstance(context, dict):
        return "field 'context' must be a mapping of hook names to booleans"
    unknown_hooks = sorted(set(context) - _ALLOWED_CONTEXT_KEYS)
    if unknown_hooks:
        return f"unrecognized context hook(s): {', '.join(unknown_hooks)}"
    merged = {key: False for key in CONTEXT_HOOK_KEYS}
    for key, value in context.items():
        if not isinstance(value, bool):
            return f"context hook '{key}' must be a boolean"
        merged[key] = value
    meta["context"] = merged

    return None


def validate_agent_md(path: Path) -> AgentValidation:
    """Run discovery checks on an agent profile Markdown file."""
    checks: list[CheckResult] = []

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        checks.append(CheckResult("readable", False, f"cannot read agent profile: {exc}"))
        return AgentValidation(path=path, checks=checks)
    checks.append(CheckResult("readable", True, "agent profile is readable"))

    meta, body = _split_frontmatter(text)
    if meta is None:
        checks.append(
            CheckResult(
                "frontmatter",
                False,
                "no valid YAML frontmatter — needs a '---' delimited block of parseable YAML at the top",
            )
        )
        return AgentValidation(path=path, checks=checks, body=text)
    checks.append(CheckResult("frontmatter", True, "valid YAML frontmatter"))

    normalized, error = _normalize_meta(meta)
    if error:
        checks.append(CheckResult("fields", False, error))
        return AgentValidation(path=path, checks=checks, meta=meta, body=body)
    checks.append(CheckResult("fields", True, "all frontmatter fields recognized"))

    if not normalized.get("name"):
        checks.append(CheckResult("name", False, "missing required 'name' field in frontmatter"))
        return AgentValidation(path=path, checks=checks, meta=normalized, body=body)
    checks.append(CheckResult("name", True, f"name: {normalized['name']}"))

    if not normalized.get("description"):
        checks.append(CheckResult("description", False, "missing required 'description' field in frontmatter"))
        return AgentValidation(path=path, checks=checks, meta=normalized, body=body)

    error = _validate_types(normalized)
    if error:
        checks.append(CheckResult("values", False, error))
        return AgentValidation(path=path, checks=checks, meta=normalized, body=body)
    checks.append(CheckResult("description", True, "description present"))
    checks.append(CheckResult("values", True, "frontmatter values are valid"))

    return AgentValidation(path=path, checks=checks, meta=normalized, body=body)


def build_agent_profile(result: AgentValidation) -> AgentProfile:
    """Build an :class:`AgentProfile` from a validated (ok) result."""
    meta = result.meta or {}
    return AgentProfile(
        name=meta["name"],
        description=meta["description"],
        location=result.path,
        body=result.body.strip(),
        mode=meta.get("mode", "all"),
        model=meta.get("model", ""),
        skills=list(meta.get("skills", [])),
        tools=list(meta.get("tools", [])),
        disallowed_tools=list(meta.get("disallowed_tools", [])),
        allow_shell=bool(meta.get("allow_shell", False)),
        mcp_servers=list(meta.get("mcp_servers", [])),
        max_turns=meta.get("max_turns"),
        background=bool(meta.get("background", False)),
        initial_prompt=meta.get("initial_prompt", ""),
        standing_models=list(meta.get("standing_models", [])),
        context=dict(meta.get("context", {})),
    )


def parse_agent_md(path: Path) -> AgentProfile | None:
    """Parse an agent profile, or None when it fails validation."""
    result = validate_agent_md(path)
    if not result.ok:
        log.warning("Rejected agent profile %s: %s", path, result.first_failure)
        return None
    return build_agent_profile(result)


def _resolve_extra_agent_paths(config) -> list[Path]:
    """Resolve ``config.extra_agent_paths`` the same way skills resolve extras."""
    from decafclaw.skills import resolve_config_paths

    return resolve_config_paths(config, config.extra_agent_paths)


def _iter_agent_files(base_path: Path) -> Iterator[Path]:
    """Yield ``*.md`` profile candidates for one scan entry."""
    if base_path.suffix == ".md" and base_path.is_file():
        yield base_path
        return
    if not base_path.is_dir():
        return
    for entry in sorted(base_path.glob("*.md")):
        if entry.is_file() and not entry.name.startswith("."):
            yield entry


def agent_scan_entries(config) -> list[tuple[str, Path]]:
    """The (trust tier, base path) profile scan entries, in precedence order."""
    return [
        ("workspace", config.workspace_path / "agents"),
        ("admin", config.agent_path / "agents"),
        ("bundled", _BUNDLED_AGENTS_DIR),
        *(("extra", path) for path in _resolve_extra_agent_paths(config)),
    ]


def discover_agents(config, rejections: list | None = None) -> list[AgentProfile]:
    """Scan profile directories and return discovered agents.

    Precedence is workspace > admin > bundled > extra; the first profile with
    a given ``name`` wins. Files that fail validation are appended to
    ``rejections`` when provided.
    """
    # Local import: skills imports this module only under TYPE_CHECKING, but
    # keeping the runtime dependency one-way avoids an import cycle if that
    # ever changes.
    from decafclaw.skills import grants_capability

    seen: dict[str, AgentProfile] = {}
    profiles: list[AgentProfile] = []
    for tier, base_path in agent_scan_entries(config):
        for profile_path in _iter_agent_files(base_path):
            result = validate_agent_md(profile_path)
            if not result.ok:
                reason = result.first_failure or "unknown validation failure"
                log.warning("Rejected agent profile %s: %s", profile_path, reason)
                if rejections is not None:
                    rejections.append(AgentRejection(path=profile_path, reason=reason))
                continue
            profile = build_agent_profile(result)
            profile.trust_tier = tier

            # Workspace profiles are agent-writable: they may describe
            # themselves but may not pre-approve tools, reach MCP servers, or
            # pin a workspace skill's body as instructions in force.
            if not grants_capability(profile):  # type: ignore[arg-type]
                if profile.tools or profile.mcp_servers or profile.allow_shell:
                    log.warning(
                        "Ignoring capability-granting fields on workspace agent profile "
                        "'%s' at %s — workspace profiles cannot pre-approve tools or MCP servers.",
                        profile.name,
                        profile_path,
                    )
                    profile.capability_restricted = True
                    profile.tools = []
                    profile.mcp_servers = []
                    profile.allow_shell = False
            elif not profile.allow_shell:
                declared_shell = [t for t in profile.tools if t in SHELL_TOOL_FAMILY]
                if declared_shell:
                    log.warning(
                        "Rejecting shell grant on agent profile '%s' at %s: %s (add allow-shell: true to opt in).",
                        profile.name,
                        profile_path,
                        ", ".join(sorted(declared_shell)),
                    )
                    profile.tools = [t for t in profile.tools if t not in SHELL_TOOL_FAMILY]

            if profile.name in seen:
                log.debug(
                    "Agent profile '%s' at %s shadowed by %s",
                    profile.name,
                    profile_path,
                    seen[profile.name].location,
                )
                continue
            seen[profile.name] = profile
            profiles.append(profile)

    log.info("Discovered %d agent profiles: %s", len(profiles), [p.name for p in profiles])
    return profiles


def index_agents(profiles: Iterable[AgentProfile]) -> dict[str, AgentProfile]:
    """Index profiles by name; first occurrence wins."""
    index: dict[str, AgentProfile] = {}
    for profile in profiles:
        index.setdefault(profile.name, profile)
    return index


def find_agent(index: Mapping[str, AgentProfile], name: str) -> AgentProfile | None:
    return index.get(name)


def load_agent_profile(config, name: str, rejections: list | None = None) -> AgentProfile | None:
    """Discover profiles and return the one named ``name`` (or None)."""
    return find_agent(index_agents(discover_agents(config, rejections=rejections)), name)


def render_agent_catalog(config) -> str:
    """One-line catalog of delegation-eligible specialist profiles (#2302).

    Profiles whose ``mode`` is ``subagent`` or ``all`` may be targeted by
    ``delegate_task(agent=...)``; ``session``-only profiles are excluded
    because delegation cannot run them. Only the name and description ride
    in the orchestrator's prompt prefix (``prompts.load_system_prompt``
    wraps this as ``<agent_catalog>``) — the profile body itself loads only
    when a child is spawned, so prefix rent stays bounded. Returns "" when
    no delegation-eligible profiles exist.
    """
    profiles = [p for p in discover_agents(config) if p.mode in ("subagent", "all")]
    if not profiles:
        return ""
    lines = ["Specialist profiles available to delegate_task(agent=...):"]
    lines.extend(f"- {p.name}: {p.description}" for p in sorted(profiles, key=lambda p: p.name))
    return "\n".join(lines)


def resolve_profile_skills(config, profile: AgentProfile) -> list["SkillInfo"]:
    """Resolve a profile's pinned skills, failing closed on trust.

    Workspace-tier profiles may only pin skills whose placement grants
    capability (admin/bundled/extra). The same filter applies to a trusted
    profile pinning a workspace-tier skill: workspace skills are
    agent-authored, so their body is never injected as instructions in force
    without passing :func:`decafclaw.skills.grants_capability`.
    """
    from decafclaw.skills import find_skill, grants_capability, index_skills

    index = index_skills(config.discovered_skills)
    resolved: list[SkillInfo] = []
    for name in profile.skills:
        skill = find_skill(index, name)
        if skill is None:
            log.warning("Agent profile '%s' pins unknown skill '%s'", profile.name, name)
            continue
        if not grants_capability(skill):
            log.warning(
                "Ignoring workspace-tier skill '%s' pinned by agent profile '%s' — workspace skills cannot be pinned as instructions.",
                name,
                profile.name,
            )
            continue
        resolved.append(skill)
    return resolved


def specialist_denied_tools(profile: AgentProfile) -> set[str]:
    """The tools a specialist turn must deny.

    The profile's own ``disallowed-tools`` always apply. The local shell
    family joins them unless the profile opted in with ``allow-shell: true``.
    Used by both delegation and standalone-session setup and persisted into
    the binding so later turns and restarts keep the deny.
    """
    denied = set(profile.disallowed_tools)
    if not profile.allow_shell:
        denied |= SHELL_TOOL_FAMILY
    return denied


def resolve_profile_tool_names(config, profile: AgentProfile) -> set[str]:
    """Resolve a profile's declared non-MCP tools against core and pinned skills.

    A specialist's declared ``tools`` list is the definitive allowlist. A
    pinned skill supplies implementations for names the profile declared; it
    cannot add a tool the profile did not name.

    A profile that declares neither ``tools`` nor ``mcp_servers`` gets an
    empty set: a specialist must explicitly enable every tool. Declared names
    that resolve to no core tool and no pinned-skill tool are logged and
    dropped. MCP names are resolved separately by the callers from the
    profile's MCP declarations.
    """
    if not profile.tools and not profile.mcp_servers:
        return set()
    declared = {str(t) for t in profile.tools if not str(t).startswith("mcp__")}
    if not declared:
        return set()

    from decafclaw.tools import TOOLS  # deferred: tools imports agents
    from decafclaw.tools.native_tools import skill_tool_names  # deferred

    resolved = declared & set(TOOLS)
    for skill in resolve_profile_skills(config, profile):
        if not skill.has_native_tools:
            continue
        try:
            resolved |= declared & skill_tool_names(skill)
        except Exception as exc:  # noqa: BLE001 — one broken skill must not hide the rest
            log.warning(
                "Agent profile '%s': cannot load pinned skill '%s' tools: %s",
                profile.name,
                skill.name,
                exc,
            )
    unknown = declared - resolved
    if unknown:
        log.warning(
            "Agent profile '%s' declares unknown tool(s): %s",
            profile.name,
            ", ".join(sorted(unknown)),
        )
    return resolved


def render_specialist_system_prompt(config, profile: AgentProfile) -> str:
    """Base system prompt for a specialist turn.

    Profile Markdown body plus pinned skill bodies only. Deliberately omits
    ``AGENT.md``, ``USER.md``, ``CUSTOM.md``, ``<skill_catalog>``, and
    always-loaded bundled skills.
    """
    from decafclaw.prompts import wrap_xml

    sections: list[str] = []
    body = (profile.body or "").strip()
    if body:
        sections.append(wrap_xml("agent_profile", body))

    skill_blocks: list[str] = []
    for skill in resolve_profile_skills(config, profile):
        skill_body = (skill.body or "").strip()
        if not skill_body:
            continue
        safe_name = str(skill.name).replace('"', "&quot;")
        skill_blocks.append(f'<skill name="{safe_name}">\n{skill_body}\n</skill>')
    if skill_blocks:
        sections.append("<loaded_skills>\n" + "\n".join(skill_blocks) + "\n</loaded_skills>")

    return "\n\n".join(sections)
