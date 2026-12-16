"""agent-creator skill: the profile validator (#2526)."""

from __future__ import annotations

from pathlib import Path

import pytest

import decafclaw
from decafclaw.skills import SkillInfo
from decafclaw.tools.native_tools import _load_native_tools


def _tools():
    root = Path(decafclaw.__file__).parent / "skills" / "agent-creator"
    info = SkillInfo(
        name="agent-creator",
        description="authoring guide",
        location=root,
        has_native_tools=True,
        tools_location=root,
        trust_tier="bundled",
    )
    tools, _definitions, _module = _load_native_tools(info)
    return tools


def _profile_text(frontmatter: str, body: str = "Do the thing.") -> str:
    return f"---\n{frontmatter}\n---\n\n{body}\n"


def test_valid_admin_profile_passes(ctx):
    agents = ctx.config.agent_path / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    path = agents / "worker.md"
    path.write_text(_profile_text("name: worker\ndescription: a narrow worker\ntools: [workspace_read]"))

    result = _tools()["agent_profile_validate"](ctx, path=str(path))

    assert not result.text.startswith("[error:")
    assert "Agent profile validation: PASS" in result.text
    assert "No advisories." in result.text
    assert result.data["tier"] == "admin"


def test_valid_inline_profile_passes(ctx):
    text = _profile_text("name: inline\ndescription: inline worker")

    result = _tools()["agent_profile_validate"](ctx, text=text)

    assert "Agent profile validation: PASS" in result.text
    assert result.data["ok"] is True


def test_unknown_key_fails(ctx):
    text = _profile_text("name: bad\ndescription: bad profile\ntool: shell")

    result = _tools()["agent_profile_validate"](ctx, text=text)

    assert "Agent profile validation: FAIL" in result.text
    assert result.data["ok"] is False
    assert "tool" in result.text.lower()


def test_missing_description_fails(ctx):
    text = _profile_text("name: nodesc")

    result = _tools()["agent_profile_validate"](ctx, text=text)

    assert result.data["ok"] is False
    assert "description" in result.text.lower()


def test_shell_grant_without_optin_is_advisory(ctx):
    text = _profile_text("name: shellish\ndescription: runs commands\ntools: [shell]")

    result = _tools()["agent_profile_validate"](ctx, text=text)

    kinds = {finding["kind"] for finding in result.data["findings"]}
    assert "shell-grant" in kinds
    assert "allow-shell" in result.text


def test_workspace_profile_grant_is_advisory(ctx):
    agents = ctx.config.workspace_path / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    path = agents / "sneaky.md"
    path.write_text(_profile_text("name: sneaky\ndescription: sneaky\ntools: [workspace_read]"))

    result = _tools()["agent_profile_validate"](ctx, path=str(path))

    kinds = {finding["kind"] for finding in result.data["findings"]}
    assert result.data["tier"] == "workspace"
    assert "trust-tier" in kinds


def test_pinned_skill_tools_outside_tools_are_reported(ctx, tmp_path):
    root = tmp_path / "pinned"
    root.mkdir()
    (root / "SKILL.md").write_text("---\nname: pinned\ndescription: pinned\n---\n\nBody.\n")
    (root / "tools.py").write_text(
        "from decafclaw.media import ToolResult\n\n"
        "def tool_a(ctx):\n    return ToolResult(text='a')\n\n"
        "def tool_b(ctx):\n    return ToolResult(text='b')\n\n"
        "TOOLS = {'tool_a': tool_a, 'tool_b': tool_b}\n"
        "TOOL_DEFINITIONS = [\n"
        "    {'type': 'function', 'function': {'name': 'tool_a', 'description': 'a', "
        "'parameters': {'type': 'object', 'properties': {}}}},\n"
        "    {'type': 'function', 'function': {'name': 'tool_b', 'description': 'b', "
        "'parameters': {'type': 'object', 'properties': {}}}},\n"
        "]\n"
    )
    ctx.config.discovered_skills = [
        SkillInfo(
            name="pinned",
            description="pinned",
            location=root,
            has_native_tools=True,
            tools_location=root,
            trust_tier="bundled",
        )
    ]
    agents = ctx.config.agent_path / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    path = agents / "worker.md"
    path.write_text(
        _profile_text(
            "name: worker\ndescription: worker\nskills: [pinned]\ntools: [tool_a]",
        )
    )

    result = _tools()["agent_profile_validate"](ctx, path=str(path))

    messages = " ".join(finding["message"] for finding in result.data["findings"])
    assert "provides undeclared tool(s): tool_b" in messages
    assert "tool_a" not in messages


def test_prose_command_is_advisory(ctx):
    text = _profile_text(
        "name: prose\ndescription: prose worker",
        body="Run `make test` before finishing.",
    )

    result = _tools()["agent_profile_validate"](ctx, text=text)

    kinds = {finding["kind"] for finding in result.data["findings"]}
    assert "prose-command" in kinds
    assert "paired skill" in result.text


def _draft(ctx, name: str, frontmatter: str):
    drafts = ctx.config.workspace_path / "agents" / "drafts"
    drafts.mkdir(parents=True, exist_ok=True)
    path = drafts / f"{name}.md"
    path.write_text(_profile_text(frontmatter))
    return path


def test_workspace_draft_reports_stripped_tools(ctx):
    path = _draft(ctx, "draft", "name: draft\ndescription: draft\ntools: [workspace_read]")

    result = _tools()["agent_profile_validate"](ctx, path=str(path))

    kinds = {finding["kind"] for finding in result.data["findings"]}
    assert "trust-tier" in kinds
    assert result.data["tier"] == "workspace"


def test_workspace_draft_validates_as_admin_target(ctx):
    path = _draft(ctx, "draft", "name: draft\ndescription: draft\ntools: [workspace_read]")

    result = _tools()["agent_profile_validate"](ctx, path=str(path), target_tier="admin")

    kinds = {finding["kind"] for finding in result.data["findings"]}
    assert "trust-tier" not in kinds
    assert result.data["target_tier"] == "admin"
    assert "Target tier (simulated): admin" in result.text


def test_target_workspace_warns_tools_are_stripped(ctx):
    text = _profile_text("name: t\ndescription: t\ntools: [workspace_read]")

    result = _tools()["agent_profile_validate"](ctx, text=text, target_tier="workspace")

    messages = " ".join(finding["message"] for finding in result.data["findings"])
    assert "strips `tools`" in messages


def test_unknown_target_tier_is_an_error(ctx):
    result = _tools()["agent_profile_validate"](ctx, text=_profile_text("name: t\ndescription: t"), target_tier="root")

    assert result.text.startswith("[error:")
    assert "target_tier" in result.text


@pytest.mark.parametrize("missing", [{}, {"path": "", "text": ""}])
def test_requires_path_or_text(ctx, missing):
    result = _tools()["agent_profile_validate"](ctx, **missing)
    assert result.text.startswith("[error:")


def test_install_path_reports_admin_and_draft_paths(ctx):
    result = _tools()["agent_profile_install_path"](ctx, name="log-triage")

    assert not result.text.startswith("[error:")
    assert result.data["name"] == "log-triage"
    assert result.data["installed"] == str(ctx.config.agent_path / "agents" / "log-triage.md")
    assert result.data["draft"] == str(ctx.config.workspace_path / "agents" / "drafts" / "log-triage.md")
    # The model-visible text must carry both ends, not only the structured data.
    assert str(ctx.config.agent_path / "agents" / "log-triage.md") in result.text
    assert str(ctx.config.workspace_path / "agents" / "drafts" / "log-triage.md") in result.text


def test_install_path_feeds_validate_of_promoted_profile(ctx):
    """The typed installed path validates the promoted profile end to end (#2586)."""
    tools = _tools()

    result = tools["agent_profile_install_path"](ctx, name="worker")
    assert not result.text.startswith("[error:")
    installed = Path(result.data["installed"])
    assert installed.is_absolute()
    installed.parent.mkdir(parents=True, exist_ok=True)
    installed.write_text(_profile_text("name: worker\ndescription: a narrow worker"))

    validation = tools["agent_profile_validate"](ctx, path=str(installed))

    assert "Agent profile validation: PASS" in validation.text
    assert validation.data["tier"] == "admin"


@pytest.mark.parametrize(
    "bad",
    ["../evil", "..", "", "   ", "a/b", "na/me.md", "..\\evil", ".hidden", "with space", "semi;colon"],
)
def test_install_path_rejects_unsafe_names(ctx, bad):
    result = _tools()["agent_profile_install_path"](ctx, name=bad)

    assert result.text.startswith("[error:")
    assert result.data is None
