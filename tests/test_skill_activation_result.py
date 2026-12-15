"""activate_skill returns an ack, never the SKILL.md body (#1823).

The body is rendered by the context composer as a never-archived
<activated_skills> block, so it must not also land in the archived tool
result.
"""

from pathlib import Path

import pytest

from decafclaw.agent import TurnRunner
from decafclaw.skills import SkillInfo
from decafclaw.tools.skill_tools import activate_skill_internal


@pytest.mark.asyncio
async def test_activation_ack_omits_the_skill_body(ctx):
    info = SkillInfo(
        name="tabstack",
        description="Tabstack web tools",
        location=Path("/fake/skills/tabstack"),
        body="# Tabstack Skill\nSECRET BODY INSTRUCTIONS",
        trust_tier="bundled",
    )
    ctx.config.discovered_skills = [info]

    result = await activate_skill_internal(ctx, info)

    assert isinstance(result, str)
    assert "Activated skill 'tabstack'." in result
    assert "already loaded in the <activated_skills> block" in result
    assert "do not search the filesystem or use tool_search" in result
    assert "available immediately; do not use tool_search" in result
    assert "SECRET BODY INSTRUCTIONS" not in result
    assert "# Tabstack Skill" not in result
    assert "tabstack" in ctx.skills.activated


def test_mid_turn_activation_injects_the_body_once(ctx):
    """The composer runs at turn start only, so activation during tool calls
    must append the body to the LLM-facing messages (#2573)."""
    info = SkillInfo(
        name="tabstack",
        description="Tabstack web tools",
        location=Path("/fake/skills/tabstack"),
        body="# Tabstack Skill\nSECRET BODY INSTRUCTIONS",
        trust_tier="bundled",
    )
    ctx.config.discovered_skills = [info]
    ctx.skills.activated["tabstack"] = "hash"

    runner = TurnRunner(
        ctx=ctx,
        config=ctx.config,
        history=[],
        user_message="",
        archive_text="",
        attachments=None,
    )
    runner.messages = []

    runner._inject_activated_skill_bodies()

    assert len(runner.messages) == 1
    block = runner.messages[0]["content"]
    assert "SECRET BODY INSTRUCTIONS" in block
    assert "Do not search the filesystem" in block
    assert "tabstack" in runner.injected_skill_bodies

    # A second pass must not duplicate an already-injected body.
    runner._inject_activated_skill_bodies()
    assert len(runner.messages) == 1
