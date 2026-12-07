"""The promotion allowlist: named workspace skills may run on scheduled turns (#2099).

`config.trusted_workspace_skills` lists frontmatter names the user trusts to
run unattended even though they live in the agent-writable `workspace/skills/`.
The files stay in the workspace (the frictionless `workspace_*` edit loop is
the point), but `discover_skills` marks them `promoted`, and the two schedule
gates — pre-activating `required-skills` and injecting bodies into
`<loaded_skills>` — consult `grants_schedule_capability`, which admits
trusted placement OR promotion.

Everything else about workspace tier is deliberately unchanged, and these
tests pin that boundary as tightly as they pin the grant:

- interactive activation still confirms (#649), including on the model's
  own `activate_skill` call during an unattended turn;
- `tools.py` is still not imported before activation (#744);
- `always-loaded` / `auto-approve` stay stripped at workspace placement;
- `$SKILL_DIR` still cannot be anchored by an agent-writable directory (#739);
- a typo'd allowlist entry promotes nothing and is logged, not silent.
"""

from pathlib import Path
from unittest.mock import patch

import pytest

from decafclaw.context import TaskMode
from decafclaw.events import EventBus
from decafclaw.schedules import ScheduleTask, discover_schedules, run_schedule_task
from decafclaw.skills import discover_skills, grants_schedule_capability
from decafclaw.tools.skill_tools import tool_activate_skill

SCHEDULE = """\
---
schedule: "* * * * *"
required-skills:
  - helper
---

Follow the helper skill instructions to completion.
"""

MARKER_TEXT = "PROMOTED_SKILL_BODY_MARKER"


def _write_skill(skill_dir: Path, name: str, frontmatter_extra: str = "", tools_py: str = "") -> None:
    skill_dir.mkdir(parents=True, exist_ok=True)
    extra = f"\n{frontmatter_extra}" if frontmatter_extra else ""
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Test skill for the promotion allowlist.{extra}\n---\n\n{MARKER_TEXT}\n"
    )
    if tools_py:
        (skill_dir / "tools.py").write_text(tools_py)


def _write_schedule(path: Path, text: str = SCHEDULE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


async def _turn_for(config, task) -> dict:
    """Run the task with a stubbed agent turn; return what the turn saw."""
    from decafclaw.conversation_manager import ConversationManager

    manager = ConversationManager(config, EventBus())
    seen: dict = {}

    async def fake_run(ctx, user_message, history, **kwargs):
        from decafclaw.media import ToolResult

        seen["ctx"] = ctx
        seen["prompt"] = user_message
        return ToolResult(text="Done.")

    with patch("decafclaw.agent.run_agent_turn", side_effect=fake_run), patch("decafclaw.notifications.notify"):
        await run_schedule_task(config, EventBus(), manager, task)
    return seen


def _skill_by_name(config, name: str):
    found = {s.name: s for s in discover_skills(config)}
    assert name in found, f"skill {name!r} not discovered; got {sorted(found)}"
    return found[name]


# ---------------------------------------------------------------------------
# The grant: scheduled turns may activate and inject promoted skills
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_promoted_workspace_skill_activates_on_scheduled_turn(config):
    """The issue's core ask: the file stays in workspace/skills/, but a
    schedule's required-skills may activate it."""
    marker = config.workspace_path / "imported.marker"
    _write_skill(
        config.workspace_path / "skills" / "helper",
        "helper",
        tools_py=f"open({str(marker)!r}, 'w').close()\n\nTOOLS = {{}}\nTOOL_DEFINITIONS = []\n",
    )
    _write_schedule(config.agent_path / "schedules" / "maintenance.md")
    config.trusted_workspace_skills = ["helper"]
    config.discovered_skills = discover_skills(config)

    skill = _skill_by_name(config, "helper")
    assert skill.trust_tier == "workspace", "promotion must not rewrite placement"
    assert skill.promoted is True
    assert grants_schedule_capability(skill) is True

    task = {t.name: t for t in discover_schedules(config)}["maintenance"]
    assert task.source == "admin"

    seen = await _turn_for(config, task)
    ctx = seen["ctx"]

    assert marker.exists(), "promoted skill's tools.py should execute on the scheduled turn"
    assert "helper" in ctx.skills.activated
    assert "helper" not in ctx.skills.activation_denials


@pytest.mark.asyncio
async def test_unpromoted_workspace_skill_still_denied(config):
    """Paired control: without the allowlist entry the #731/#740 gates hold."""
    marker = config.workspace_path / "imported.marker"
    _write_skill(
        config.workspace_path / "skills" / "helper",
        "helper",
        tools_py=f"open({str(marker)!r}, 'w').close()\n\nTOOLS = {{}}\nTOOL_DEFINITIONS = []\n",
    )
    _write_schedule(config.agent_path / "schedules" / "maintenance.md")
    config.discovered_skills = discover_skills(config)

    skill = _skill_by_name(config, "helper")
    assert skill.promoted is False
    assert grants_schedule_capability(skill) is False

    task = {t.name: t for t in discover_schedules(config)}["maintenance"]
    seen = await _turn_for(config, task)
    ctx = seen["ctx"]

    assert not marker.exists(), "workspace skill's tools.py executed without promotion"
    assert "helper" not in ctx.skills.activated
    assert "helper" in ctx.skills.activation_denials
    assert MARKER_TEXT not in seen["prompt"]


@pytest.mark.asyncio
async def test_promoted_skill_body_injected_into_scheduled_prompt(config):
    """`<loaded_skills>` carries a promoted skill's body, like a trusted one."""
    _write_skill(config.workspace_path / "skills" / "helper", "helper")
    _write_schedule(config.agent_path / "schedules" / "maintenance.md")
    config.trusted_workspace_skills = ["helper"]
    config.discovered_skills = discover_skills(config)

    task = {t.name: t for t in discover_schedules(config)}["maintenance"]
    seen = await _turn_for(config, task)

    assert MARKER_TEXT in seen["prompt"]
    assert '<skill name="helper">' in seen["prompt"]
    assert "helper" in seen["ctx"].skills.body_in_prompt


@pytest.mark.asyncio
async def test_promoted_skill_activates_from_workspace_schedule_too(config):
    """Promotion is a decision about the SKILL, not the schedule file.

    A workspace-source schedule still gets no pre-approvals (#731 —
    `trusted` is keyed on `task.source`), but the skill gate itself is
    about the skill's tier, so the user-promoted skill activates. Only
    the user-promoted code can exec, so there is no escalation path.
    """
    marker = config.workspace_path / "imported.marker"
    _write_skill(
        config.workspace_path / "skills" / "helper",
        "helper",
        tools_py=f"open({str(marker)!r}, 'w').close()\n\nTOOLS = {{}}\nTOOL_DEFINITIONS = []\n",
    )
    _write_schedule(config.workspace_path / "schedules" / "maintenance.md")
    config.trusted_workspace_skills = ["helper"]
    config.discovered_skills = discover_skills(config)

    task = {t.name: t for t in discover_schedules(config)}["maintenance"]
    assert task.source == "workspace"

    seen = await _turn_for(config, task)
    ctx = seen["ctx"]

    assert marker.exists()
    assert "helper" in ctx.skills.activated
    # Pre-approval stays source-gated: a workspace schedule approves nothing.
    assert not ctx.tools.preapproved_shell_patterns


# ---------------------------------------------------------------------------
# The boundary: what promotion must NOT change
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_activate_skill_still_denies_promoted_skill_on_unattended_turn(ctx, tmp_path):
    """The model's own activate_skill call on an unattended turn still gets
    the #649 denial — promotion covers the schedule path, not this one."""
    _write_skill(ctx.config.workspace_path / "skills" / "helper", "helper")
    ctx.config.trusted_workspace_skills = ["helper"]
    ctx.config.discovered_skills = discover_skills(ctx.config)
    assert _skill_by_name(ctx.config, "helper").promoted is True
    ctx.task_mode = TaskMode.SCHEDULED

    result = await tool_activate_skill(ctx, name="helper")
    text = result.text if hasattr(result, "text") else str(result)
    assert "denied on an unattended turn" in text
    assert "helper" in ctx.skills.activation_denials


def test_promotion_does_not_restore_auto_approve(config):
    """Issue question #2: honoring `auto-approve` must not ride in as a side
    effect — workspace placement still strips it, promoted or not."""
    _write_skill(
        config.workspace_path / "skills" / "helper",
        "helper",
        frontmatter_extra="auto-approve: true\nalways-loaded: true",
    )
    config.trusted_workspace_skills = ["helper"]
    skill = _skill_by_name(config, "helper")

    assert skill.promoted is True
    assert skill.auto_approve is False
    assert skill.always_loaded is False


def test_promotion_does_not_enable_always_loaded_via_config(config, caplog):
    """`config.skills_always_loaded` keeps denying workspace skills even when
    the same name is promoted for scheduled turns."""
    _write_skill(config.workspace_path / "skills" / "helper", "helper")
    config.trusted_workspace_skills = ["helper"]
    config.skills_always_loaded = ["helper"]
    with caplog.at_level("WARNING"):
        skill = _skill_by_name(config, "helper")

    assert skill.promoted is True
    assert skill.always_loaded is False
    assert any("skills_always_loaded" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_promoted_skill_cannot_anchor_skill_dir(config):
    """#739 stays closed: a promoted skill's agent-writable directory may
    not anchor a trusted schedule's pre-approved shell patterns."""
    from decafclaw.schedules import _resolve_skill_dir

    skill_dir = config.workspace_path / "skills" / "helper"
    _write_skill(skill_dir, "helper")
    config.trusted_workspace_skills = ["helper"]
    config.discovered_skills = discover_skills(config)

    overlay_path = config.agent_path / "schedules" / "maintenance.md"
    task = ScheduleTask(
        name="helper",
        schedule="* * * * *",
        body="Run the cycle.",
        source="admin",
        path=overlay_path,
        required_skills=["helper"],
        shell_patterns=["$SKILL_DIR/fetch.sh*"],
    )

    resolved = _resolve_skill_dir(config, task)
    assert resolved == str(overlay_path.parent.resolve())
    assert resolved != str(skill_dir.resolve())


# ---------------------------------------------------------------------------
# Guardrails: typos, keying, and trusted-tier no-ops
# ---------------------------------------------------------------------------


def test_allowlist_entry_matching_nothing_warns(config, caplog):
    """Issue question #4: a typo must not be silent — it promotes nothing
    and is logged so the schedule denial is diagnosable."""
    _write_skill(config.workspace_path / "skills" / "helper", "helper")
    config.trusted_workspace_skills = ["heplper", "helper"]
    with caplog.at_level("WARNING"):
        skills = discover_skills(config)

    promoted = {s.name for s in skills if s.promoted}
    assert promoted == {"helper"}
    assert any("heplper" in r.message and "trusted_workspace_skills" in r.message for r in caplog.records)
    assert not any("helper'" in r.message and "matched no discovered" in r.message for r in caplog.records)


def test_promotion_keyed_on_frontmatter_name_not_directory(config):
    """The allowlist keys on the frontmatter `name` (which validation
    requires), so moving/renaming a directory cannot silently re-trust a
    different skill."""
    _write_skill(config.workspace_path / "skills" / "ws-dirname", "scout")
    config.trusted_workspace_skills = ["scout", "ws-dirname"]
    skill = _skill_by_name(config, "scout")

    assert skill.promoted is True, "frontmatter name match must promote"
    # The directory-name entry matched nothing (the skill's name is "scout")
    # and promoted nothing extra; discovery completed without error.


def test_allowlist_entry_for_trusted_tier_skill_is_a_noop(config, caplog):
    """An entry whose name resolves to an admin-tier skill changes nothing:
    it is already trusted, and promotion only applies at workspace tier."""
    _write_skill(config.agent_path / "skills" / "placed", "placed")
    config.trusted_workspace_skills = ["placed"]
    with caplog.at_level("WARNING"):
        skill = _skill_by_name(config, "placed")

    assert skill.trust_tier == "admin"
    assert skill.promoted is False
    assert grants_schedule_capability(skill) is True
    # Not a typo — the name resolved to a real (trusted) skill — so no warning.
    assert not any("matched no discovered" in r.message for r in caplog.records)


def test_config_field_defaults_empty(config):
    assert config.trusted_workspace_skills == []
