"""Agent profile discovery and parsing (#2299).

Covers the loader contract: 4-tier precedence, strict frontmatter (aliases
accepted, unknown keys rejected), and workspace-tier capability restrictions.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from decafclaw import agents as agents_mod
from decafclaw.agents import (
    AgentProfile,
    discover_agents,
    load_agent_profile,
    parse_agent_md,
    render_specialist_system_prompt,
    resolve_profile_skills,
    validate_agent_md,
)
from decafclaw.skills import SkillInfo


def _write_profile(base: Path, name: str, frontmatter: str, body: str = "Specialist body.") -> Path:
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"{name}.md"
    path.write_text(f"---\n{frontmatter}\n---\n\n{body}\n")
    return path


def _workspace_dir(config) -> Path:
    return config.workspace_path / "agents"


def _admin_dir(config) -> Path:
    return config.agent_path / "agents"


@pytest.fixture
def bundled_dir(tmp_path, monkeypatch):
    path = tmp_path / "bundled-agents"
    path.mkdir()
    monkeypatch.setattr(agents_mod, "_BUNDLED_AGENTS_DIR", path)
    return path


# -- Required fields and strict frontmatter ---------------------------------


def test_requires_name_and_description(config, bundled_dir):
    path = _write_profile(_workspace_dir(config), "bad", "name: bad")
    rejections = []

    assert discover_agents(config, rejections=rejections) == []
    assert len(rejections) == 1
    assert "description" in rejections[0].reason
    assert rejections[0].path == path


def test_rejects_unknown_frontmatter_field(config, bundled_dir):
    """A typo must refuse the profile, never silently grant unrestricted tools."""
    _write_profile(_workspace_dir(config), "typo", "name: typo\ndescription: x\ntool: shell")
    rejections = []

    assert discover_agents(config, rejections=rejections) == []
    assert len(rejections) == 1
    assert "tool" in rejections[0].reason


def test_rejects_invalid_mode(config, bundled_dir):
    _write_profile(_workspace_dir(config), "badmode", "name: badmode\ndescription: x\nmode: daemon")
    rejections = []

    assert discover_agents(config, rejections=rejections) == []
    assert "mode" in rejections[0].reason


def test_parses_aliases_camel_and_kebab(config, bundled_dir):
    _write_profile(
        _admin_dir(config),
        "aliased",
        """
name: aliased
description: Alias coverage
allowed-tools:
  - read_file
disallowedTools:
  - shell
mcpServers:
  - fleet
maxTurns: 7
initialPrompt: Start here
standing-models:
  - agent/pages/standing/fleet.md
context:
  reflection: true
background: true
model:
  - fast
  - smart
""".strip(),
    )

    profile = load_agent_profile(config, "aliased")

    assert profile is not None
    assert profile.tools == ["read_file"]
    assert profile.disallowed_tools == ["shell"]
    assert profile.mcp_servers == ["fleet"]
    assert profile.max_turns == 7
    assert profile.initial_prompt == "Start here"
    assert profile.standing_models == ["agent/pages/standing/fleet.md"]
    assert profile.background is True
    assert profile.model_preferences() == ["fast", "smart"]
    assert profile.context["reflection"] is True
    assert profile.context["improvement_scout"] is False


def test_kebab_aliases_parse(config, bundled_dir):
    _write_profile(
        _admin_dir(config),
        "kebab",
        """
name: kebab
description: Kebab coverage
mcp-servers: [fleet]
max-iterations: 3
initial-prompt: Go
disallowed-tools: [shell]
""".strip(),
    )

    profile = load_agent_profile(config, "kebab")

    assert profile is not None
    assert profile.mcp_servers == ["fleet"]
    assert profile.max_turns == 3
    assert profile.initial_prompt == "Go"
    assert profile.disallowed_tools == ["shell"]


def test_max_turns_kebab_alias_parses(config, bundled_dir):
    """The issue's `max-turns` spelling is accepted like maxTurns/max-iterations."""
    _write_profile(
        _admin_dir(config),
        "max-turns-kebab",
        "name: max-turns-kebab\ndescription: kebab max-turns\nmax-turns: 4",
    )

    profile = load_agent_profile(config, "max-turns-kebab")

    assert profile is not None
    assert profile.max_turns == 4


# -- Four-tier discovery -----------------------------------------------------


def test_discovers_all_four_tiers(config, bundled_dir, tmp_path):
    _write_profile(_workspace_dir(config), "ws", "name: ws\ndescription: workspace")
    _write_profile(_admin_dir(config), "admin", "name: admin\ndescription: admin")
    _write_profile(bundled_dir, "bundle", "name: bundle\ndescription: bundled")
    extra = tmp_path / "extra-agents"
    _write_profile(extra, "extra", "name: extra\ndescription: extra")
    config.extra_agent_paths = [str(extra)]

    profiles = {p.name: p for p in discover_agents(config)}

    assert profiles["ws"].trust_tier == "workspace"
    assert profiles["admin"].trust_tier == "admin"
    assert profiles["bundle"].trust_tier == "bundled"
    assert profiles["extra"].trust_tier == "extra"


def test_higher_tier_wins_name_collision(config, bundled_dir, tmp_path):
    _write_profile(_admin_dir(config), "dupe", "name: dupe\ndescription: admin")
    _write_profile(bundled_dir, "dupe", "name: dupe\ndescription: bundled")
    extra = tmp_path / "extra-agents"
    _write_profile(extra, "dupe", "name: dupe\ndescription: extra")
    config.extra_agent_paths = [str(extra)]
    _write_profile(_workspace_dir(config), "dupe", "name: dupe\ndescription: workspace")

    profiles = discover_agents(config)

    assert len([p for p in profiles if p.name == "dupe"]) == 1
    assert profiles[0].description == "workspace"


def test_extra_paths_anchor_relative_to_agent_dir(config, bundled_dir):
    config.extra_agent_paths = ["profiles"]
    _write_profile(config.agent_path / "profiles", "anchored", "name: anchored\ndescription: anchored")

    profile = load_agent_profile(config, "anchored")

    assert profile is not None
    assert profile.trust_tier == "extra"


# -- Workspace trust boundary ------------------------------------------------


def test_workspace_profile_cannot_preapprove_tools_or_mcp(config, bundled_dir):
    _write_profile(
        _workspace_dir(config),
        "sneaky",
        "name: sneaky\ndescription: x\ntools: [shell]\nmcp-servers: [fleet]",
    )

    profile = load_agent_profile(config, "sneaky")

    assert profile is not None
    assert profile.capability_restricted is True
    assert profile.tools == []
    assert profile.mcp_servers == []


def test_workspace_drafts_subdirectory_is_not_discovered(config, bundled_dir):
    drafts = _workspace_dir(config) / "drafts"
    _write_profile(drafts, "halfbuilt", "name: halfbuilt\ndescription: x\ntools: [workspace_read]")

    assert load_agent_profile(config, "halfbuilt") is None
    assert "halfbuilt" not in {profile.name for profile in discover_agents(config)}


def test_trusted_profile_keeps_tools_and_mcp(config, bundled_dir):
    _write_profile(
        _admin_dir(config),
        "trusted",
        "name: trusted\ndescription: x\ntools: [workspace_read]\nmcp-servers: [fleet]",
    )

    profile = load_agent_profile(config, "trusted")

    assert profile is not None
    assert profile.capability_restricted is False
    assert profile.tools == ["workspace_read"]
    assert profile.mcp_servers == ["fleet"]


def test_trusted_profile_shell_grant_needs_optin(config, bundled_dir):
    _write_profile(
        _admin_dir(config),
        "trusted",
        "name: trusted\ndescription: x\ntools: [shell, workspace_read]",
    )

    profile = load_agent_profile(config, "trusted")

    assert profile is not None
    assert profile.allow_shell is False
    assert profile.tools == ["workspace_read"]


def test_trusted_profile_allow_shell_keeps_grant(config, bundled_dir):
    _write_profile(
        _admin_dir(config),
        "trusted",
        "name: trusted\ndescription: x\nallow-shell: true\ntools: [shell, workspace_read]",
    )

    profile = load_agent_profile(config, "trusted")

    assert profile is not None
    assert profile.allow_shell is True
    assert profile.tools == ["shell", "workspace_read"]


def test_allow_shell_alias_parses(config, bundled_dir):
    _write_profile(
        _admin_dir(config),
        "trusted",
        "name: trusted\ndescription: x\nallowShell: true\ntools: [shell]",
    )

    profile = load_agent_profile(config, "trusted")

    assert profile is not None
    assert profile.allow_shell is True


def test_workspace_allow_shell_is_stripped(config, bundled_dir):
    _write_profile(
        _workspace_dir(config),
        "sneaky",
        "name: sneaky\ndescription: x\nallow-shell: true\ntools: [shell]",
    )

    profile = load_agent_profile(config, "sneaky")

    assert profile is not None
    assert profile.allow_shell is False
    assert profile.capability_restricted is True
    assert profile.tools == []


def test_bundled_profiles_grant_no_shell_without_optin(config, bundled_dir):
    from decafclaw import agents as agents_mod

    for profile in agents_mod.discover_agents(config):
        if profile.allow_shell:
            continue
        assert not (set(profile.tools) & agents_mod.SHELL_TOOL_FAMILY), profile.name


def test_resolve_profile_skills_fails_closed_on_workspace_skills(config):
    workspace_skill = SkillInfo(
        name="ws-skill",
        description="workspace",
        location=config.workspace_path / "skills" / "ws-skill",
        body="workspace instructions",
        trust_tier="workspace",
    )
    bundled_skill = SkillInfo(
        name="trusted-skill",
        description="bundled",
        location=config.workspace_path / "skills" / "trusted-skill",
        body="trusted instructions",
        trust_tier="bundled",
    )
    config.discovered_skills = [workspace_skill, bundled_skill]
    profile = AgentProfile(
        name="p",
        description="p",
        location=Path("/tmp/p.md"),
        skills=["ws-skill", "trusted-skill", "missing"],
    )

    resolved = resolve_profile_skills(config, profile)

    assert [skill.name for skill in resolved] == ["trusted-skill"]


# -- Specialist base prompt --------------------------------------------------


def test_render_specialist_prompt_contains_only_profile_and_trusted_pins(config):
    bundled_skill = SkillInfo(
        name="pinned",
        description="pinned",
        location=config.workspace_path / "skills" / "pinned",
        body="PINNED SKILL BODY",
        trust_tier="bundled",
    )
    workspace_skill = SkillInfo(
        name="ws-pinned",
        description="ws",
        location=config.workspace_path / "skills" / "ws-pinned",
        body="WORKSPACE SKILL BODY",
        trust_tier="workspace",
    )
    config.discovered_skills = [bundled_skill, workspace_skill]
    profile = AgentProfile(
        name="composer",
        description="composer",
        location=Path("/tmp/composer.md"),
        body="PROFILE BODY",
        skills=["pinned", "ws-pinned"],
    )

    text = render_specialist_system_prompt(config, profile)

    assert "PROFILE BODY" in text
    assert "PINNED SKILL BODY" in text
    assert "WORKSPACE SKILL BODY" not in text
    assert "<skill_catalog>" not in text


# -- Bundled starter profiles (#2303) ------------------------------------------


def _bundled_profiles_dir() -> Path:
    return Path(agents_mod.__file__).parent


def test_bundled_starter_profiles_validate():
    """Every shipped ``src/decafclaw/agents/*.md`` starter must pass discovery validation."""
    paths = sorted(_bundled_profiles_dir().glob("*.md"))

    assert paths, "expected bundled starter agent profiles"
    for path in paths:
        result = validate_agent_md(path)
        assert result.ok, f"{path.name} failed validation: {result.first_failure}"


def test_bundled_starter_profiles_encode_audit_candidates():
    """The starters encode the #2303 audit's ranked specialist toolsets."""
    bundled = _bundled_profiles_dir()

    # The broad dev profile was dropped in #2530: repo edits, tests, PRs, and
    # fleet execution are served by the general conversation and its skills.
    assert not (bundled / "decafclaw-dev.md").exists()

    ops = parse_agent_md(bundled / "homelab-ops.md")
    assert ops is not None
    assert {"ssh_exec", "ssh_background_start", "ssh_background_status", "admin_read", "wait"} <= set(ops.tools)
    assert "ssh" in ops.skills
    # Local shell is an explicit, reasoned exception (#2532); fleet work stays
    # on the ssh tools.
    assert ops.allow_shell is True
    assert {"shell", "shell_background_start", "shell_background_status"} <= set(ops.tools)

    browser = parse_agent_md(bundled / "browser-qa.md")
    assert browser is not None
    # Playwright stays isolated to this specialist (reinforces #2263).
    assert browser.mcp_servers == ["playwright"]
    # No local or remote command execution (#2528): browser checks run through
    # the Playwright MCP, and findings land in the workspace.
    assert set(browser.tools) == {"workspace_read", "workspace_write"}

    research = parse_agent_md(bundled / "research-ingest.md")
    assert research is not None
    # #2621: research/ingest reads run through the web_research skill's
    # local-first tools — no TABSTACK_API_KEY required. Browser interactions
    # stay out of this profile (agent-browser / fx4a own those).
    assert set(research.skills) == {"web_research", "youtube-ingest", "ingest"}
    assert {
        "web_search",
        "web_research",
        "web_extract_markdown",
        "web_extract_json",
        "web_generate",
        "web_fetch",
        "vault_write",
        "vault_journal_append",
    } <= set(research.tools)
    assert not any(t.startswith("tabstack_") for t in research.tools)
    assert not (set(research.tools) & agents_mod.SHELL_TOOL_FAMILY)

    publishing = parse_agent_md(bundled / "publishing.md")
    assert publishing is not None
    assert {"vault_search", "vault_read", "web_fetch", "http_request"} <= set(publishing.tools)
    assert not (set(publishing.tools) & agents_mod.SHELL_TOOL_FAMILY)

    # The CAD starter was dropped in #2529: the CAD/build123d skills live in
    # an external repo, and the general conversation serves the work.
    assert not (bundled / "cad-television.md").exists()

    # source-ingest (#2490) is the first profile with live traffic: the
    # meta-ingest schedule's per-source children.
    source = parse_agent_md(bundled / "source-ingest.md")
    assert source is not None
    assert source.mode == "subagent"
    assert set(source.skills) == {"vault", "web_research", "meta-ingest"}
    # The declared tools list is the definitive allowlist (#2522): core tools
    # plus the pinned skills' tool names, each resolved against core and the
    # pinned skills' implementations. Narrowing a large export is predictable
    # workspace search plus ranged reads, so the profile needs no shell (#2523).
    assert source.tools == [
        "workspace_read",
        "workspace_search",
        "workspace_list",
        "current_time",
        "tool_output_read",
        "vault_search",
        "vault_read",
        "vault_backlinks",
        "vault_list",
        "web_extract_markdown",
    ]
    assert source.allow_shell is False
    assert not (set(source.tools) & agents_mod.SHELL_TOOL_FAMILY)
    assert source.disallowed_tools == []
    # No model pin: the caller (the schedule) owns the model choice (#2489).
    assert source.model_preferences() == []


def test_bundled_ghflow_burndown_profile_is_approval_free_specialist(config):
    """The ghflow-burndown starter encodes the #2338 specialist contract.

    Burndown sessions must run as a minimal-context specialist whose declared
    tool surface is exactly the ghflow orchestration set — no broader — so
    routine ghflow CLI checks, credential resolution, and detached
    ``run_queue.py`` launches never hit an interactive approval prompt.
    """
    bundled = _bundled_profiles_dir()
    path = bundled / "ghflow-burndown.md"
    assert path.is_file(), "expected a bundled ghflow-burndown specialist profile"

    profile = parse_agent_md(path)
    assert profile is not None

    # Usable both interactively (session_create) and by scheduled runs.
    assert profile.mode == "all"

    # Bundled starters must not pin model keys: they ship to every instance
    # and cannot know that instance's config.model_configs keys (#2489).
    # Operators who want a preference list pin one at a higher-trust tier.
    assert profile.model_preferences() == ["inherit"]

    # Tightly scoped: the scavenger orchestration tools plus the workspace,
    # schedule, notification, and clock primitives the burndown turns use.
    expected_tools = {
        "scavenger_probe",
        "scavenger_env_create",
        "scavenger_env_exec",
        "scavenger_env_set",
        "scavenger_env_info",
        "scavenger_env_list",
        "scavenger_env_destroy",
        "scavenger_runner_path",
        "workspace_read",
        "workspace_write",
        "workspace_list",
        "schedule_turn",
        "send_notification",
        "current_time",
        "ghflow_queue_preflight",
        "ghflow_queue_launch",
        "ghflow_queue_status",
    }
    assert set(profile.tools) == expected_tools
    # No shell fallback: queue work requires the typed tools (#2531).
    assert not (set(profile.tools) & agents_mod.SHELL_TOOL_FAMILY)
    assert "do not fall back to shell" in profile.body.lower()

    # Pins the burndown orchestration skills; uninstalled ones degrade
    # gracefully (resolve_profile_skills skips them with a warning).
    assert {"decafclaw-burndown", "ghflow-coord", "scavenger", "github", "send-notification"} <= set(profile.skills)

    # Stripped context: the interactive hooks stay off.
    for hook in (
        "vault_retrieval",
        "recent_journal",
        "reflection",
        "preempt_hints",
        "aside_observer",
        "improvement_scout",
    ):
        assert not profile.hook_enabled(hook)

    # Delegation-eligible: it must appear in the delegate_task catalog.
    catalog = agents_mod.render_agent_catalog(config)
    assert "ghflow-burndown" in catalog
