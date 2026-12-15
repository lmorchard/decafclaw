"""Definitive specialist tool resolution (#2522).

A profile's declared ``tools`` list is the allowlist. A pinned skill supplies
implementations for names the profile declared; it cannot add a name. These
tests pin that contract for both the delegated-child and standalone-session
resolvers.
"""

from pathlib import Path

from decafclaw.agents import AgentProfile, resolve_profile_tool_names
from decafclaw.skills import SkillInfo
from decafclaw.tools.session_tools import _resolve_specialist_toolset

_TOOLS_PY = """
from decafclaw.media import ToolResult


def pinned_tool(ctx):
    return ToolResult(text="pinned")


TOOLS = {"pinned_tool": pinned_tool}

TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "pinned_tool",
            "description": "A pinned skill tool.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]
"""


def _pinned_skill(tmp_path: Path) -> SkillInfo:
    root = tmp_path / "pinned"
    root.mkdir()
    (root / "SKILL.md").write_text("---\nname: pinned\ndescription: pinned skill\n---\n\nPinned body.\n")
    (root / "tools.py").write_text(_TOOLS_PY)
    return SkillInfo(
        name="pinned",
        description="pinned skill",
        location=root,
        has_native_tools=True,
        tools_location=root,
        trust_tier="bundled",
    )


def _profile(tmp_path: Path, **kwargs) -> AgentProfile:
    return AgentProfile(
        name="worker",
        description="worker",
        location=tmp_path / "worker.md",
        trust_tier="bundled",
        **kwargs,
    )


def test_declared_core_and_pinned_skill_tools_resolve(config, tmp_path):
    config.discovered_skills = [_pinned_skill(tmp_path)]
    profile = _profile(
        tmp_path,
        skills=["pinned"],
        tools=["workspace_read", "pinned_tool", "typo_tool"],
    )

    assert resolve_profile_tool_names(config, profile) == {"workspace_read", "pinned_tool"}


def test_session_toolset_uses_declared_skill_tools(config, tmp_path):
    config.discovered_skills = [_pinned_skill(tmp_path)]
    profile = _profile(
        tmp_path,
        skills=["pinned"],
        tools=["workspace_read", "pinned_tool"],
    )

    assert _resolve_specialist_toolset(config, profile) == {"workspace_read", "pinned_tool"}


def test_disallowed_tool_wins_in_session_toolset(config, tmp_path):
    config.discovered_skills = [_pinned_skill(tmp_path)]
    profile = _profile(
        tmp_path,
        skills=["pinned"],
        tools=["workspace_read", "pinned_tool"],
        disallowed_tools=["pinned_tool"],
    )

    assert _resolve_specialist_toolset(config, profile) == {"workspace_read"}


def test_profile_without_tool_policy_is_unrestricted(config, tmp_path):
    profile = _profile(tmp_path)

    assert resolve_profile_tool_names(config, profile) is None
    assert _resolve_specialist_toolset(config, profile) is None


def test_mcp_only_declaration_resolves_no_core_tools(config, tmp_path, monkeypatch):
    monkeypatch.setattr("decafclaw.mcp_client.get_registry", lambda: None)
    profile = _profile(tmp_path, tools=["mcp__fleet__search"])

    assert resolve_profile_tool_names(config, profile) == set()
    assert _resolve_specialist_toolset(config, profile) == set()


def test_undeclared_pinned_skill_tool_is_not_resolved(config, tmp_path):
    config.discovered_skills = [_pinned_skill(tmp_path)]
    profile = _profile(tmp_path, skills=["pinned"], tools=["workspace_read"])

    resolved = resolve_profile_tool_names(config, profile)
    assert resolved == {"workspace_read"}
    assert "pinned_tool" not in resolved
