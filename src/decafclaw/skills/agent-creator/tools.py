"""Agent-creator tools: validate a specialist profile from a path or text.

Lives in the guide skill, not the core registry, so a general conversation
gets it by activating the guide and a specialist gets it only when its
``tools`` names ``agent_profile_validate``.

No `from __future__ import annotations`: the skill loader execs this module
outside sys.modules, and postponed annotations can crash loading.
"""

import re
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from decafclaw.agents import (
    AGENT_TIERS,
    SHELL_TOOL_FAMILY,
    agent_scan_entries,
    build_agent_profile,
    resolve_profile_skills,
    validate_agent_md,
)
from decafclaw.media import ToolResult
from decafclaw.tools.native_tools import skill_tool_names

if TYPE_CHECKING:
    from decafclaw.context import Context

_COMMAND_PROSE = re.compile(r"\b(run|execute|invoke)\b[^.\n]*`", re.IGNORECASE)
_SHELL_MENTION = re.compile(r"\bshell\b", re.IGNORECASE)
_NO_SHELL = re.compile(r"\b(no|without|never)\b[^.\n]*\bshell\b", re.IGNORECASE)
# Profile-name rule for typed path resolution (#2586): a plain file stem — no
# path separators, no '..' or hidden-dot names, no punctuation outside the
# allowed set. Anything else is refused instead of being joined into a path.
_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _tier_for_path(config, path: Path) -> str:
    """The discovery tier that would own ``path``; unknown paths are workspace."""
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    for tier, base in agent_scan_entries(config):
        try:
            base_resolved = base.resolve()
        except OSError:
            base_resolved = base
        if base_resolved.is_file():
            if resolved == base_resolved:
                return tier
            continue
        try:
            resolved.relative_to(base_resolved)
        except ValueError:
            continue
        return tier
    return "workspace"


def _promotion_path(profile) -> str:
    """The admin-tier path a draft is promoted to."""
    return f"data/{{agent_id}}/agents/{profile.name}.md"


def _prose_findings(body: str) -> list[dict[str, str]]:
    """Advisory: lines that tell the model to run a command by hand."""
    findings: list[dict[str, str]] = []
    for number, line in enumerate(body.splitlines(), start=1):
        if _NO_SHELL.search(line):
            continue
        if _COMMAND_PROSE.search(line) or _SHELL_MENTION.search(line):
            findings.append(
                {
                    "kind": "prose-command",
                    "message": (
                        f"line {number} reads like a command instruction: {line.strip()!r}. "
                        "Move a predictable step into the paired skill's tools.py and name the "
                        "tool in `tools`."
                    ),
                }
            )
    return findings


def _report(result, profile, tier: str, findings: list[dict[str, str]], target_tier: str | None = None) -> str:
    status = "PASS" if result.ok else "FAIL"
    lines = [f"Agent profile validation: {status}", f"Location: {result.path}", f"Trust tier: {tier}"]
    if target_tier:
        lines.append(f"Target tier (simulated): {target_tier}")
    for check in result.checks:
        mark = "PASS" if check.passed else "FAIL"
        lines.append(f"- {check.name}: {mark} — {check.message}")
    if not result.ok:
        lines.append("")
        lines.append(f"First failure: {result.first_failure}")
        return "\n".join(lines)

    assert profile is not None
    lines.append("")
    lines.append(f"Name: {profile.name}")
    lines.append(f"Description: {profile.description}")
    lines.append(f"Mode: {profile.mode}")
    lines.append(f"Tools ({len(profile.tools)}): {', '.join(profile.tools) or '(none)'}")
    lines.append(f"Pinned skills: {', '.join(profile.skills) or '(none)'}")
    if profile.allow_shell:
        lines.append("Shell: allowed by explicit opt-in")
    if findings:
        lines.append("")
        lines.append("Advisories:")
        for finding in findings:
            lines.append(f"- {finding['message']}")
    else:
        lines.append("")
        lines.append("No advisories.")
    return "\n".join(lines)


def _skill_findings(ctx: "Context", profile, declared: set[str]) -> list[dict[str, str]]:
    """Pinned-skill tools outside the declared set, plus load failures."""
    findings: list[dict[str, str]] = []
    try:
        pinned = resolve_profile_skills(ctx.config, profile)
    except Exception as exc:  # noqa: BLE001 — validation must not fail on one skill
        return [{"kind": "pinned-skills", "message": f"could not resolve pinned skills: {exc}"}]
    for skill in pinned:
        if not getattr(skill, "has_native_tools", False):
            continue
        try:
            provided = skill_tool_names(skill)
        except Exception as exc:  # noqa: BLE001
            findings.append(
                {"kind": "pinned-skills", "message": f"skill '{skill.name}' tools could not be loaded: {exc}"}
            )
            continue
        outside = sorted(provided - declared)
        if outside:
            findings.append(
                {
                    "kind": "skill-tools-outside",
                    "message": (
                        f"pinned skill '{skill.name}' provides undeclared tool(s): "
                        f"{', '.join(outside)}. They do not join the specialist's set; "
                        "declare the ones it needs in `tools`."
                    ),
                }
            )
    return findings


def _profile_findings(ctx: "Context", profile, tier: str, installed_tier: str | None = None) -> list[dict[str, str]]:
    """All advisories for a validated profile.

    ``tier`` is the placement that owns the file; ``installed_tier`` is the
    tier being simulated for a draft, so promotion advice can be checked
    before a human moves the file.
    """
    findings: list[dict[str, str]] = []
    declared = set(profile.tools)
    shell_tools = sorted(declared & SHELL_TOOL_FAMILY)
    if shell_tools and not profile.allow_shell:
        findings.append(
            {
                "kind": "shell-grant",
                "message": (
                    f"grants shell tools without allow-shell: {', '.join(shell_tools)}. "
                    "Discovery strips them. Add `allow-shell: true` with a stated reason, "
                    "or move the command into a paired-skill tool."
                ),
            }
        )
    if installed_tier is None and tier == "workspace" and (profile.tools or profile.mcp_servers or profile.allow_shell):
        findings.append(
            {
                "kind": "trust-tier",
                "message": (
                    "workspace-tier profiles cannot pre-approve tools, MCP servers, or shell; "
                    f"discovery strips these fields. Validate with target_tier=admin to check the "
                    f"promoted form, and promote the draft to {_promotion_path(profile)}."
                ),
            }
        )
    elif installed_tier is not None and installed_tier == "workspace" and profile.tools:
        findings.append(
            {
                "kind": "trust-tier",
                "message": (
                    "target_tier=workspace strips `tools`; install this profile at admin or bundled, "
                    "or it runs with no tools."
                ),
            }
        )
    findings.extend(_skill_findings(ctx, profile, declared))
    findings.extend(_prose_findings(profile.body))
    return findings


def _validation_target(ctx: "Context", path: str, text: str) -> tuple[Path | None, str, Path | None]:
    """Resolve a path or write inline text to a temp file.

    Returns ``(target, tier, temp_path)``. ``target`` is None when the path
    does not exist; the caller reports the error.
    """
    if path:
        target = Path(path)
        if not target.is_absolute():
            target = Path(ctx.config.workspace_path) / target
        return (target if target.is_file() else None), _tier_for_path(ctx.config, target), None
    handle = tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8")
    handle.write(text)
    handle.close()
    return Path(handle.name), "workspace", Path(handle.name)


def agent_profile_validate(ctx: "Context", path: str = "", text: str = "", target_tier: str = "") -> ToolResult:
    """Validate a specialist profile from a path or inline Markdown."""
    if not path and not text:
        return ToolResult(text="[error: provide either path or text]")
    target_tier = target_tier.strip().lower()
    if target_tier and target_tier not in AGENT_TIERS:
        return ToolResult(text=f"[error: target_tier must be one of {', '.join(AGENT_TIERS)}]")

    temp_path: Path | None = None
    try:
        target, tier, temp_path = _validation_target(ctx, path, text)
        if target is None:
            return ToolResult(text=f"[error: profile path not found: {path}]")

        result = validate_agent_md(target)
        profile = build_agent_profile(result) if result.ok else None
        findings = _profile_findings(ctx, profile, tier, target_tier or None) if profile is not None else []

        report = _report(result, profile, tier, findings, target_tier or None)
        return ToolResult(
            text=report,
            data={
                "ok": result.ok,
                "path": str(result.path),
                "tier": tier,
                "target_tier": target_tier or None,
                "checks": [
                    {"name": check.name, "passed": check.passed, "message": check.message} for check in result.checks
                ],
                "profile": (
                    {
                        "name": profile.name,
                        "description": profile.description,
                        "mode": profile.mode,
                        "tools": list(profile.tools),
                        "skills": list(profile.skills),
                        "allow_shell": profile.allow_shell,
                    }
                    if profile is not None
                    else None
                ),
                "findings": findings,
            },
        )
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except OSError:
                pass


def agent_profile_install_path(ctx: "Context", name: str = "") -> ToolResult:
    """Report the typed admin install path (and draft path) for a profile name (#2586).

    Authoring needs the absolute admin-tier path in two places — the
    ``admin_write`` destination and the ``agent_profile_validate`` argument.
    This read-only tool hands back both ends from ``ctx.config`` so the model
    never reconstructs the path with shell or string inference.
    """
    cleaned = name.strip()
    if not cleaned or not _PROFILE_NAME_RE.match(cleaned):
        return ToolResult(
            text=(
                "[error: invalid profile name — provide a plain name like 'log-triage' "
                "(letters, digits, '.', '_', '-'; no path separators, '..', or spaces)]"
            )
        )
    installed = ctx.config.agent_path / "agents" / f"{cleaned}.md"
    draft = ctx.config.workspace_path / "agents" / "drafts" / f"{cleaned}.md"
    text = (
        f"Install path (admin_write destination, agent_profile_validate path):\n{installed}\n\n"
        f"Draft path (workspace_write destination):\n{draft}"
    )
    return ToolResult(
        text=text,
        data={"name": cleaned, "installed": str(installed), "draft": str(draft)},
    )


TOOLS = {"agent_profile_validate": agent_profile_validate, "agent_profile_install_path": agent_profile_install_path}

TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "agent_profile_validate",
            "description": (
                "Validate a decafclaw specialist profile (agents/<name>.md) from a workspace path "
                "or inline Markdown. Reports frontmatter checks, trust-tier conflicts, shell "
                "grants, pinned-skill tools outside the declared set, and prose that tells the "
                "model to run a command. Use target_tier=admin on a workspace draft to check the "
                "form it will have after promotion."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Profile path, relative to the workspace or absolute.",
                    },
                    "text": {
                        "type": "string",
                        "description": "Inline profile Markdown (frontmatter + body) instead of a path.",
                    },
                    "target_tier": {
                        "type": "string",
                        "enum": ["workspace", "admin", "bundled", "extra"],
                        "description": (
                            "Simulate discovery at this tier. Use admin on a workspace draft to "
                            "check that its tools and shell grant survive promotion."
                        ),
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "agent_profile_install_path",
            "description": (
                "Report the typed absolute paths for a specialist profile name: the admin-tier "
                "install path (data/{agent_id}/agents/<name>.md) and the workspace draft path "
                "(workspace/agents/drafts/<name>.md). Use the install path as admin_write's "
                "destination and as agent_profile_validate's path argument; never reconstruct "
                "it with shell or string inference. Read-only; refuses names with path "
                "separators, '..', or spaces."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Profile name (the 'name' frontmatter field / file stem), e.g. 'log-triage'.",
                    },
                },
                "required": ["name"],
            },
        },
    },
]
