"""agent-creator skill — the specialist authoring guide and its validator (#2526).

The guide (SKILL.md) is prompt content; the deterministic half is
``agent_profile_validate``, covered here: frontmatter checks, the shell
opt-in rule, trust-tier conflicts, shell-prose advisories, and
pinned-skill contribution analysis.
"""

from pathlib import Path

import pytest

import decafclaw
from decafclaw.skills import SkillInfo, validate_skill_md
from decafclaw.tools.native_tools import _load_native_tools

SKILL_ROOT = Path(decafclaw.__file__).parent / "skills" / "agent-creator"


@pytest.fixture
def creator_tools():
    """Load the bundled agent-creator skill's tools without activating it."""
    info = SkillInfo(
        name="agent-creator",
        description="specialist authoring guide",
        location=SKILL_ROOT,
        has_native_tools=True,
        tools_location=SKILL_ROOT,
        trust_tier="bundled",
    )
    tools, _definitions, _module = _load_native_tools(info)
    return tools


def _write_profile(base: Path, name: str, frontmatter: str, body: str = "Specialist body.") -> Path:
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"{name}.md"
    path.write_text(f"---\n{frontmatter}\n---\n\n{body}\n")
    return path


# -- The guide itself ---------------------------------------------------------


def test_bundled_skill_md_validates():
    result = validate_skill_md(SKILL_ROOT / "SKILL.md")
    assert result.ok, result.first_failure


def test_bundled_miner_and_reviewer_pin_the_guide(config):
    from decafclaw import agents as agents_mod

    for name, scan_tool in (("agent-miner", "agent_miner_scan"), ("agent-reviewer", "agent_review_scan")):
        profile = agents_mod.load_agent_profile(config, name)
        assert profile is not None
        assert "agent-creator" in profile.skills
        assert "agent_profile_validate" in profile.tools
        assert scan_tool in profile.tools
        # The guide adds no capability: still shell-free.
        assert "shell" not in profile.tools
        assert "shell" in agents_mod.specialist_denied_tools(profile)


# -- Input handling -----------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_path_and_text_errors(creator_tools, ctx):
    result = await creator_tools["agent_profile_validate"](ctx)
    assert result.text.startswith("[error:")


@pytest.mark.asyncio
async def test_valid_inline_text_passes(creator_tools, ctx):
    text = (
        "---\n"
        "name: log-triage\n"
        "description: Reads workspace logs and files findings.\n"
        "mode: subagent\n"
        "tools: [workspace_read, workspace_write]\n"
        "---\n\n"
        "Read the log files in your workspace and file findings."
    )
    result = await creator_tools["agent_profile_validate"](ctx, text=text)
    assert result.data["ok"] is True
    assert result.data["name"] == "log-triage"
    assert "workspace_read" in result.data["tools"]
    assert result.data["shell_denied"] is True


@pytest.mark.asyncio
async def test_invalid_frontmatter_is_rejected(creator_tools, ctx):
    text = "---\nname: typo\ndescription: x\ntool: shell\n---\n\nBody."
    result = await creator_tools["agent_profile_validate"](ctx, text=text)
    assert result.data["ok"] is False
    assert "unrecognized frontmatter field" in result.text


@pytest.mark.asyncio
async def test_missing_file_reports_read_failure(creator_tools, ctx):
    result = await creator_tools["agent_profile_validate"](ctx, path="agents/nope.md")
    assert result.data["ok"] is False
    assert "readable" in result.text


@pytest.mark.asyncio
async def test_path_input_resolves_workspace_relative(creator_tools, ctx):
    path = _write_profile(
        ctx.config.workspace_path / "agents",
        "ws-scan",
        "name: ws-scan\ndescription: x\ntools: [workspace_read]",
    )
    result = await creator_tools["agent_profile_validate"](ctx, path=str(path))
    assert result.data["ok"] is True
    # Relative form resolves under the workspace too.
    relative = await creator_tools["agent_profile_validate"](ctx, path="agents/ws-scan.md")
    assert relative.data["ok"] is True


# -- The shell policy ---------------------------------------------------------


@pytest.mark.asyncio
async def test_trusted_shell_grant_without_optin_is_advised(creator_tools, ctx):
    path = _write_profile(
        ctx.config.agent_path / "agents",
        "shellish",
        "name: shellish\ndescription: x\ntools: [shell, workspace_read]",
    )
    result = await creator_tools["agent_profile_validate"](ctx, path=str(path))
    # Discovery strips the grant, so the effective surface has no shell...
    assert result.data["ok"] is True
    assert "shell" not in result.data["tools"]
    assert result.data["shell_denied"] is True
    # ...but the validator reports the declared grant as an advisory.
    assert any("allow-shell" in note for note in result.data["advisories"])


@pytest.mark.asyncio
async def test_workspace_tier_cannot_grant_shell(creator_tools, ctx):
    _write_profile(
        ctx.config.workspace_path / "agents",
        "sneaky",
        "name: sneaky\ndescription: x\nallow-shell: true\ntools: [shell]",
    )
    result = await creator_tools["agent_profile_validate"](ctx, path="agents/sneaky.md")
    assert result.data["ok"] is True
    assert result.data["allow_shell"] is False
    assert result.data["shell_denied"] is True
    assert any("Workspace-tier" in note for note in result.data["advisories"])


@pytest.mark.asyncio
async def test_shell_prose_in_body_is_advised(creator_tools, ctx):
    text = (
        "---\nname: runner\ndescription: x\ntools: [workspace_read]\n---\n\n"
        "Use `shell` for build123d runs and run `make check` when done."
    )
    result = await creator_tools["agent_profile_validate"](ctx, text=text)
    assert result.data["ok"] is True
    assert any("running commands" in note for note in result.data["advisories"])


@pytest.mark.asyncio
async def test_opted_in_profile_is_not_prose_flagged(creator_tools, ctx):
    text = (
        "---\nname: ops\ndescription: x\nallow-shell: true\ntools: [shell, workspace_read]\n---\n\n"
        "Use `shell` for host diagnostics with no tool equivalent."
    )
    result = await creator_tools["agent_profile_validate"](ctx, text=text)
    assert result.data["ok"] is True
    assert result.data["allow_shell"] is True
    assert not any("running commands" in note for note in result.data["advisories"])
    # The opt-in still carries the stated-reason reminder.
    assert any("states the reason" in note for note in result.data["advisories"])


# -- Pinned-skill contributions ----------------------------------------------


@pytest.mark.asyncio
async def test_pinned_skill_undeclared_tools_are_reported(creator_tools, ctx):
    path = _write_profile(
        ctx.config.agent_path / "agents",
        "scanner",
        "name: scanner\ndescription: x\nskills: [agent-audit]\ntools: [agent_miner_scan, workspace_read]",
    )
    result = await creator_tools["agent_profile_validate"](ctx, path=str(path))
    assert result.data["ok"] is True
    entry = result.data["pinned_skills"]["agent-audit"]
    assert entry["declared"] == ["agent_miner_scan"]
    assert entry["blocked"] == ["agent_review_scan"]
    assert any("blocked at spawn" in note for note in result.data["advisories"])


@pytest.mark.asyncio
async def test_unresolved_pinned_skill_is_reported(creator_tools, ctx):
    path = _write_profile(
        ctx.config.agent_path / "agents",
        "orphan",
        "name: orphan\ndescription: x\nskills: [nonexistent-skill]\ntools: [workspace_read]",
    )
    result = await creator_tools["agent_profile_validate"](ctx, path=str(path))
    assert result.data["ok"] is True
    assert any("nonexistent-skill" in note for note in result.data["advisories"])
