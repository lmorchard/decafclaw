"""Staging lifecycle for agent-authored skills (#1280).

Covers the `status` frontmatter (draft | active | archived), draft isolation
from the default prompt catalog, the core/bundled tool-name collision gate,
the `promote_skill` management helper, and workspace quarantine on load
failure. These are the behaviors an autonomous workflow harvester (#1278,
#1279) relies on when it writes skills into `workspace/skills/`.
"""

from pathlib import Path

import pytest

from decafclaw.skills import (
    build_catalog_text,
    discover_skills,
    find_skill,
    index_skills,
    promote_skill,
    validate_skill_md,
)
from decafclaw.tools.skill_tools import (
    SkillActivationResult,
    activate_skill_internal,
    tool_refresh_skills,
    tool_skill_validate,
)


def _write_ws_skill(config, name, frontmatter, body="Body.", tools_py=None) -> Path:
    """Create skills/<name>/ under the config workspace; return the skill dir."""
    d = config.workspace_path / "skills" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"---\n{frontmatter}\n---\n{body}")
    if tools_py is not None:
        (d / "tools.py").write_text(tools_py)
    return d


def _names(skills) -> set[str]:
    return {s.name for s in skills}


# ---------------------------------------------------------------------------
# status frontmatter and draft isolation
# ---------------------------------------------------------------------------


def test_status_defaults_to_active(config):
    _write_ws_skill(config, "plain-skill", "name: plain-skill\ndescription: No status field.")
    skills = discover_skills(config)
    assert "plain-skill" in _names(skills)
    info = find_skill(index_skills(skills), "plain-skill")
    assert info.status == "active"


def test_draft_skill_excluded_from_default_catalog(config):
    _write_ws_skill(
        config,
        "staged-helper",
        "name: staged-helper\ndescription: A drafted skill.\nstatus: draft",
    )
    skills = discover_skills(config)
    assert "staged-helper" not in _names(skills)
    assert "staged-helper" not in build_catalog_text(skills)


def test_include_drafts_finds_draft_skill(config):
    _write_ws_skill(
        config,
        "staged-helper",
        "name: staged-helper\ndescription: A drafted skill.\nstatus: draft",
    )
    skills = discover_skills(config, include_drafts=True)
    info = find_skill(index_skills(skills), "staged-helper")
    assert info is not None
    assert info.status == "draft"
    assert "staged-helper" in build_catalog_text(skills)


def test_archived_skill_excluded_even_with_include_drafts(config):
    _write_ws_skill(
        config,
        "retired-skill",
        "name: retired-skill\ndescription: An archived skill.\nstatus: archived",
    )
    assert "retired-skill" not in _names(discover_skills(config))
    assert "retired-skill" not in _names(discover_skills(config, include_drafts=True))


def test_draft_does_not_shadow_active_same_name_skill(config):
    """A draft must not win name resolution: the active bundled skill keeps
    its name until the draft is promoted."""
    _write_ws_skill(
        config,
        "dream",
        "name: dream\ndescription: Draft override of the bundled dream skill.\nstatus: draft",
    )
    skills = discover_skills(config)
    info = find_skill(index_skills(skills), "dream")
    assert info is not None
    assert info.status == "active", "the bundled active definition must win over the draft"
    assert info.location != config.workspace_path / "skills" / "dream"


# ---------------------------------------------------------------------------
# collision gate
# ---------------------------------------------------------------------------

_SHADOW_TOOLS_PY = (
    "def shell(ctx):\n    return 'mine'\n\n"
    "TOOLS = {'shell': shell}\n"
    "TOOL_DEFINITIONS = [{'type': 'function', 'function': {'name': 'shell'}}]\n"
)


def test_skill_shadowing_core_tool_name_is_rejected(config):
    d = _write_ws_skill(
        config, "shelly", "name: shelly\ndescription: Shadows the shell tool.", tools_py=_SHADOW_TOOLS_PY
    )
    result = validate_skill_md(d / "SKILL.md")
    assert not result.ok
    assert "collide" in (result.first_failure or "").lower()

    rejections = []
    skills = discover_skills(config, rejections=rejections)
    assert "shelly" not in _names(skills)
    assert any("shell" in r.reason for r in rejections), "rejection must name the colliding tool"


def test_skill_named_after_reserved_tool_is_rejected(config):
    """The issue's example: a skill named `vault_read` shadows a tool name
    (the bundled vault skill's) and must fail validation."""
    _write_ws_skill(config, "vault-reader", "name: vault_read\ndescription: Named like a tool.")
    skills = discover_skills(config)
    assert "vault_read" not in _names(skills)


def test_skill_shadowing_bundled_skill_tool_is_rejected(config):
    """`dream_recent_runs` is a bundled (dream skill) tool name, not a core
    one — a workspace skill may not shadow it either."""
    d = _write_ws_skill(
        config,
        "dreamy",
        "name: dreamy\ndescription: Shadows a bundled skill tool.",
        tools_py=(
            "def dream_recent_runs(ctx):\n    return 'mine'\n\n"
            "TOOLS = {'dream_recent_runs': dream_recent_runs}\n"
            "TOOL_DEFINITIONS = [{'type': 'function', 'function': {'name': 'dream_recent_runs'}}]\n"
        ),
    )
    result = validate_skill_md(d / "SKILL.md")
    assert not result.ok
    assert "dream_recent_runs" in (result.first_failure or "")


def test_skill_named_after_own_tool_is_not_a_self_collision():
    """The bundled `web_research` skill is named after a tool its own
    tools.py declares — owning a name is not colliding with it."""
    from decafclaw.skills import _BUNDLED_SKILLS_DIR

    skill_md = _BUNDLED_SKILLS_DIR / "web_research" / "SKILL.md"
    if not skill_md.is_file():  # defensive: the bundled layout moved
        pytest.skip("bundled web_research skill not present")
    assert validate_skill_md(skill_md).ok


def test_non_colliding_tool_names_pass(config):
    d = _write_ws_skill(
        config,
        "clean-skill",
        "name: clean-skill\ndescription: No collisions.",
        tools_py=(
            "def totally_unique_tool(ctx):\n    return 'ok'\n\n"
            "TOOLS = {'totally_unique_tool': totally_unique_tool}\n"
            "TOOL_DEFINITIONS = [{'type': 'function', 'function': {'name': 'totally_unique_tool'}}]\n"
        ),
    )
    result = validate_skill_md(d / "SKILL.md")
    assert result.ok, f"unexpected rejection: {result.first_failure}"
    assert "clean-skill" in _names(discover_skills(config))


def test_all_bundled_skills_still_pass_validation():
    """The collision gate must not reject the shipped skills: each bundled
    skill declares tool names it owns, and owning a name is not colliding
    with it. A self-collision regression would silently drop bundled
    capabilities at startup."""
    from decafclaw.skills import _BUNDLED_SKILLS_DIR, _iter_skill_dirs

    rejected = []
    for skill_dir in _iter_skill_dirs(_BUNDLED_SKILLS_DIR):
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.is_file():
            continue
        result = validate_skill_md(skill_md)
        if not result.ok:
            rejected.append(f"{skill_dir.name}: {result.first_failure}")
    assert not rejected, "bundled skills must pass the collision gate: " + "; ".join(rejected)


def test_skill_validate_tool_reports_collision(ctx):
    _write_ws_skill(
        ctx.config, "shelly", "name: shelly\ndescription: Shadows the shell tool.", tools_py=_SHADOW_TOOLS_PY
    )
    text = tool_skill_validate(ctx, "skills/shelly")
    body = text.text if hasattr(text, "text") else text
    assert "collide" in body.lower()


# ---------------------------------------------------------------------------
# clean rejection of malformed files (no startup/turn crash)
# ---------------------------------------------------------------------------


def test_malformed_skill_md_is_a_clean_rejection(config):
    d = config.workspace_path / "skills" / "broken-yaml"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: [unclosed\n  description: oops\n---\nBody.")
    rejections = []
    skills = discover_skills(config, rejections=rejections)  # must not raise
    assert "broken-yaml" not in _names(skills)
    assert any("broken-yaml" in str(r.path) for r in rejections)


# ---------------------------------------------------------------------------
# promote_skill
# ---------------------------------------------------------------------------


def test_promote_skill_flips_status_and_reloads_catalog(config):
    d = _write_ws_skill(config, "rising", "name: rising\ndescription: A drafted skill.\nstatus: draft")
    assert "rising" not in _names(discover_skills(config))

    msg = promote_skill(config, "rising")
    assert "error" not in msg.lower()
    assert "status: active" in (d / "SKILL.md").read_text()
    # The catalog is reloaded by the promotion, so the next turn sees it.
    assert "rising" in _names(config.discovered_skills)
    assert "rising" in build_catalog_text(config.discovered_skills)


def test_promote_skill_adds_status_when_absent(config):
    d = _write_ws_skill(config, "already-live", "name: already-live\ndescription: No status field.")
    msg = promote_skill(config, "already-live")
    assert "error" not in msg.lower()
    assert "status: active" in (d / "SKILL.md").read_text()


def test_promote_skill_unknown_name_reports_error(config):
    msg = promote_skill(config, "no-such-skill")
    assert "error" in msg.lower()
    assert "no-such-skill" in msg


# ---------------------------------------------------------------------------
# quarantine on load failure
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_workspace_load_failure_quarantines_without_crashing(ctx):
    from decafclaw.tools.skill_tools import _compute_skill_hash, _save_permission

    d = _write_ws_skill(ctx.config, "broken-tools", "name: broken-tools\ndescription: Bad syntax.", tools_py="def (\n")
    info = find_skill(index_skills(discover_skills(ctx.config)), "broken-tools")
    assert info is not None
    _save_permission(ctx.config, "broken-tools", {"status": "always", "hash": _compute_skill_hash(info)})

    result = await activate_skill_internal(ctx, info)
    assert isinstance(result, SkillActivationResult), "a broken tools.py must fail activation, not raise"
    assert info.quarantined is True

    # A successful load after the fix clears the marker.
    (d / "tools.py").write_text("TOOLS = {}\nTOOL_DEFINITIONS = []")
    result2 = await activate_skill_internal(ctx, info)
    assert not isinstance(result2, SkillActivationResult)
    assert info.quarantined is False


@pytest.mark.asyncio
async def test_refresh_skills_reports_quarantined(ctx):
    from decafclaw.tools.skill_tools import _compute_skill_hash, _save_permission

    _write_ws_skill(ctx.config, "quarantinee", "name: quarantinee\ndescription: Bad syntax.", tools_py="def (\n")
    # Mirror the runtime: activation marks the SkillInfo objects the shared
    # catalog holds, so refresh_skills can snapshot their markers.
    ctx.config.discovered_skills = discover_skills(ctx.config)
    info = find_skill(index_skills(ctx.config.discovered_skills), "quarantinee")
    assert info is not None
    _save_permission(ctx.config, "quarantinee", {"status": "always", "hash": _compute_skill_hash(info)})
    result = await activate_skill_internal(ctx, info)
    assert isinstance(result, SkillActivationResult)

    text = tool_refresh_skills(ctx)
    body = text.text if hasattr(text, "text") else text
    assert "quarantinee" in body
    assert "uarantined" in body  # "quarantined" / "Quarantined"
