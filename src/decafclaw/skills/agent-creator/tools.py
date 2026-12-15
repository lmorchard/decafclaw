"""Agent-profile authoring validator (#2526).

``agent_profile_validate`` checks an ``agents/<name>.md`` profile before it
is installed: frontmatter contract, resolved tool surface, trust-tier
conflicts, the shell opt-in rule, and pinned-skill contributions. It is
advisory — it never installs, edits, or activates a profile.

No `from __future__ import annotations` here: the skill loader execs this
module in a fresh object that can leave sys.modules, and postponed dataclass
annotations then crash loading (see docs/skills/overview.md). Quote them
instead.
"""

import asyncio
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from decafclaw.agents import (
    SHELL_TOOL_FAMILY,
    build_agent_profile,
    discover_agents,
    resolve_profile_skills,
    validate_agent_md,
)
from decafclaw.media import ToolResult

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)

# Advisory patterns for body prose that tells the model to run commands.
# Heuristics only: the validator advises, it never blocks. Negations such as
# "you have no shell" deliberately do not match.
_SHELL_PROSE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\buse\s+(?:the\s+)?shell\s+to\b", re.IGNORECASE),
    re.compile(r"\b(?:via|through|with)\s+(?:the\s+)?`?shell`?\b", re.IGNORECASE),
    re.compile(r"\brun\s+`[^`]+`"),
    re.compile(r"\bexecute\s+`[^`]+`", re.IGNORECASE),
    re.compile(r"\bshell\s+out\b", re.IGNORECASE),
)


def _resolve_path(config, path: str) -> Path:
    """Absolute paths as given; relative paths workspace-relative."""
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = config.workspace_path / candidate
    return candidate


def _validate_text_source(text: str) -> tuple[object, Path | None]:
    """Validate inline Markdown via a temporary file; returns (result, tmp path).

    ``validate_agent_md`` only accepts a path, so inline text gets a scratch
    file. The caller removes it once validation finishes.
    """
    fd, tmp = tempfile.mkstemp(suffix=".md", prefix="agent-profile-draft-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        return validate_agent_md(Path(tmp)), Path(tmp)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _advisories(profile, body: str, declared_tools: list[str]) -> list[str]:
    """Policy advisories for a validated profile (shell rule, prose, tier)."""
    notes: list[str] = []
    if profile is None:
        return notes

    declared_shell = sorted(set(declared_tools) & SHELL_TOOL_FAMILY)
    if profile.trust_tier == "workspace" and profile.capability_restricted:
        notes.append(
            "Workspace-tier profiles cannot pre-approve capability: discovery "
            "stripped tools/mcp-servers/allow-shell and marked the profile "
            "capability_restricted. Have an operator promote it, or rework it "
            "as a skill for the general conversation."
        )
    elif declared_shell and not profile.allow_shell:
        notes.append(
            f"Shell grant without opt-in: {', '.join(declared_shell)} — discovery "
            "strips these at spawn. Keep them off unless the job has no tool "
            "equivalent; then set allow-shell: true (trusted tier only) and "
            "state the reason in the body."
        )
    elif profile.allow_shell:
        notes.append(
            "allow-shell is set: confirm the body states the reason — an "
            "operation with no tool equivalent. Predictable steps belong in "
            "the paired skill's tools.py, not in shell prose."
        )

    if not profile.allow_shell:
        prose_hits = [pattern.pattern for pattern in _SHELL_PROSE_PATTERNS if pattern.search(body)]
        backticked = sorted(name for name in SHELL_TOOL_FAMILY if f"`{name}`" in body)
        if prose_hits or backticked:
            hints: list[str] = []
            if backticked:
                hints.append(f"backticked shell tools: {', '.join(backticked)}")
            if prose_hits:
                hints.append(f"{len(prose_hits)} command-run phrasing pattern(s)")
            notes.append(
                "Body prose references running commands (" + "; ".join(hints) + "). "
                "Shell is denied for this profile; a predictable step belongs in "
                "the paired skill as a tool, not in prose."
            )
    return notes


def _pinned_skill_report(config, profile) -> tuple[list[str], dict[str, dict[str, list[str]]]]:
    """Compare each pinned skill's provided tools against the declared set."""
    from decafclaw.tools.native_tools import _load_native_tools  # deferred: import cycle

    notes: list[str] = []
    report: dict[str, dict[str, list[str]]] = {}
    resolved = resolve_profile_skills(config, profile)
    resolved_names = {skill.name for skill in resolved}
    for pinned in profile.skills:
        if pinned not in resolved_names:
            notes.append(
                f"Pinned skill '{pinned}' was not resolved (unknown or workspace tier): "
                "it supplies nothing to this profile."
            )
    declared = set(profile.tools)
    for skill in resolved:
        entry = {"declared": [], "blocked": [], "error": ""}
        if not skill.has_native_tools:
            report[skill.name] = entry
            continue
        try:
            _tools, tool_definitions, _module = _load_native_tools(skill)
        except Exception as exc:  # noqa: BLE001 — report, never fail validation
            entry["error"] = str(exc)
            notes.append(f"Pinned skill '{skill.name}' failed to load its tools.py: {exc}")
            report[skill.name] = entry
            continue
        provided = {
            td.get("function", {}).get("name", "") for td in tool_definitions if td.get("function", {}).get("name")
        }
        entry["declared"] = sorted(provided & declared)
        entry["blocked"] = sorted(provided - declared)
        if entry["blocked"]:
            notes.append(
                f"Pinned skill '{skill.name}' provides {', '.join(entry['blocked'])} "
                "which the profile does not declare — blocked at spawn. A pinned "
                "skill supplies implementations, not new names; declare each tool "
                "in `tools` if the job needs it."
            )
        report[skill.name] = entry
    return notes, report


def _validate_sync(config, path: str, text: str) -> ToolResult:
    tmp_path: Path | None = None
    if text:
        validation, tmp_path = _validate_text_source(text)
        location = "inline text"
    else:
        resolved = _resolve_path(config, path)
        validation = validate_agent_md(resolved)
        location = str(resolved)
    try:
        return _report(config, validation, location, inline=bool(text))
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _discovery_note(profile, discovered: dict, inline: bool) -> str:
    """Explain why a validated profile is absent from the discovery set."""
    shadowed = [
        other.name for other in discovered.values() if other.name == profile.name and other.location != profile.location
    ]
    if shadowed:
        return f"Shadowed by a higher-precedence profile named '{shadowed[0]}'."
    if inline:
        return "Inline text is not discoverable; tier-dependent rules were not applied."
    return "It sits outside every scan path (workspace/agents, agent agents, bundled, extra)."


def _pinned_line(skill_name: str, entry: dict) -> str:
    """One report line for a pinned skill's contribution."""
    if entry["error"]:
        return f"{skill_name}: tools.py failed to load"
    if not entry["declared"] and not entry["blocked"]:
        return f"{skill_name}: prompt-only (no native tools)"
    return f"{skill_name}: declared {entry['declared'] or '()'}, blocked {entry['blocked'] or '()'}"


def _report(config, validation, location: str, *, inline: bool) -> ToolResult:
    lines = [f"## agent_profile_validate: {location}", ""]
    for check in validation.checks:
        mark = "pass" if check.passed else "FAIL"
        lines.append(f"- [{mark}] {check.name}: {check.message}")

    if not validation.ok:
        lines.append("")
        lines.append(f"**Verdict: REJECT** — {validation.first_failure}")
        lines.append("Fix the frontmatter above; discovery rejects this profile.")
        return ToolResult(
            text="\n".join(lines),
            data={"ok": False, "location": location, "advisories": [], "pinned_skills": {}},
        )

    profile = build_agent_profile(validation)
    # Cross-reference discovery so the report carries the trust tier and the
    # stripping discovery would actually apply.
    discovered = {existing.location: existing for existing in discover_agents(config)}
    matched = discovered.get(profile.location)
    if matched is not None:
        profile = matched
    else:
        lines.append(f"- [note] discovery: {_discovery_note(profile, discovered, inline)}")

    lines.append("")
    lines.append(f"- name: {profile.name}")
    lines.append(f"- trust tier: {profile.trust_tier}")
    lines.append(f"- mode: {profile.mode}, model: {profile.model or '(caller default)'}")
    lines.append(f"- declared tools: {', '.join(profile.tools) if profile.tools else '(none)'}")
    lines.append(f"- mcp-servers: {', '.join(profile.mcp_servers) if profile.mcp_servers else '(none)'}")
    denied = sorted(set(profile.disallowed_tools) | (SHELL_TOOL_FAMILY if not profile.allow_shell else set()))
    lines.append(f"- denied at spawn: {', '.join(denied) if denied else '(none)'}")
    lines.append(f"- allow-shell: {profile.allow_shell}")

    notes, pinned_report = _pinned_skill_report(config, profile)
    if pinned_report:
        parts = [_pinned_line(skill_name, entry) for skill_name, entry in sorted(pinned_report.items())]
        lines.append(f"- pinned skill tools: {'; '.join(parts)}")

    declared_tools = [str(t) for t in (validation.meta or {}).get("tools", [])]
    notes.extend(_advisories(profile, validation.body, declared_tools))
    if notes:
        lines.append("")
        lines.append("### Advisories")
        lines.extend(f"- {note}" for note in notes)

    return ToolResult(
        text="\n".join(lines),
        data={
            "ok": True,
            "location": location,
            "name": profile.name,
            "trust_tier": profile.trust_tier,
            "tools": profile.tools,
            "allow_shell": profile.allow_shell,
            "shell_denied": not profile.allow_shell,
            "advisories": notes,
            "pinned_skills": pinned_report,
        },
    )


async def agent_profile_validate(ctx: "Context", path: str = "", text: str = "") -> ToolResult:
    """Validate a specialist profile Markdown file or inline draft."""
    if not path and not text:
        return ToolResult(text="[error: provide either path= or text= to validate.]")
    try:
        return await asyncio.to_thread(_validate_sync, ctx.config, path, text)
    except Exception as exc:  # noqa: BLE001 — surface the failure to the model
        log.error("agent_profile_validate failed: %s", exc)
        return ToolResult(text=f"[error: validation failed: {exc}]")


TOOLS = {
    "agent_profile_validate": agent_profile_validate,
}

TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "agent_profile_validate",
            "description": (
                "Validate a specialist agent profile (agents/<name>.md) before it is "
                "installed. Give path= (absolute or workspace-relative) or text= with "
                "the inline Markdown. Reports frontmatter checks, the resolved tool "
                "surface, trust-tier conflicts, shell opt-in advisories, and which "
                "pinned-skill tools are declared versus blocked at spawn. Advisory "
                "only — it never installs or activates a profile."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Profile Markdown file to validate (absolute, or relative to the workspace).",
                    },
                    "text": {
                        "type": "string",
                        "description": "Inline profile Markdown (frontmatter + body) to validate instead of a file.",
                    },
                },
                "required": [],
            },
        },
    },
]
