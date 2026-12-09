"""Specialist composer mode (#2299).

A turn with an active agent profile runs with a minimal base prompt (profile
body + pinned skill bodies) and skips the global prompt, catalog, standing
models, and interactive-only hooks unless the profile opts in.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from decafclaw.agents import AgentProfile
from decafclaw.context_composer import ContextComposer
from decafclaw.context_types import ComposerMode
from decafclaw.skills import SkillInfo


def _profile(**kwargs) -> AgentProfile:
    defaults = dict(
        name="specialist",
        description="A focused specialist",
        location=Path("/tmp/specialist.md"),
        body="SPECIALIST PROFILE BODY",
        skills=["pinned"],
        trust_tier="admin",
    )
    defaults.update(kwargs)
    return AgentProfile(**defaults)


def _pinned_skill(config) -> SkillInfo:
    skill = SkillInfo(
        name="pinned",
        description="Pinned skill",
        location=config.workspace_path / "skills" / "pinned",
        body="PINNED SKILL BODY",
        trust_tier="bundled",
    )
    config.discovered_skills = [*config.discovered_skills, skill]
    return skill


@pytest.mark.asyncio
async def test_profile_turn_switches_mode_to_specialist(ctx):
    ctx.agent_profile = _profile()
    composer = ContextComposer()
    assert composer.state.mode is ComposerMode.INTERACTIVE

    await composer.compose(ctx, "hello", [])

    assert ctx.composer.mode is ComposerMode.SPECIALIST


@pytest.mark.asyncio
async def test_specialist_prompt_has_profile_and_pins_only(ctx, monkeypatch):
    ctx.config.system_prompt = (
        "<agent_role>GLOBAL AGENT ROLE</agent_role>\n\n"
        "<user_context>GLOBAL USER CONTEXT</user_context>\n\n"
        "<custom_context>GLOBAL CUSTOM</custom_context>\n\n"
        "<skill_catalog>GLOBAL SKILL CATALOG</skill_catalog>"
    )
    _pinned_skill(ctx.config)
    ctx.agent_profile = _profile()

    composed = await ContextComposer().compose(ctx, "hello", [])

    system = composed.messages[0]
    assert system["role"] == "system"
    assert "SPECIALIST PROFILE BODY" in system["content"]
    assert "PINNED SKILL BODY" in system["content"]
    for forbidden in ("GLOBAL AGENT ROLE", "GLOBAL USER CONTEXT", "GLOBAL CUSTOM", "GLOBAL SKILL CATALOG"):
        assert forbidden not in system["content"]
    assert any(entry.source == "agent_profile" for entry in composed.sources)


@pytest.mark.asyncio
async def test_specialist_does_not_run_rediscover_skills(ctx, monkeypatch):
    """The specialist prompt must not be clobbered by auto skill refresh."""
    ctx.config.agent.auto_refresh_skills = True
    ctx.config.system_prompt = "PINNED PROFESSIONAL PROMPT"
    ctx.agent_profile = _profile(body="PROFILE BODY")

    called = False

    def _clobber(config):
        nonlocal called
        called = True
        config.system_prompt = "GLOBAL PROMPT"
        return []

    monkeypatch.setattr("decafclaw.tools.skill_tools.rediscover_skills", _clobber)

    composed = await ContextComposer().compose(ctx, "hello", [])

    assert called is False
    assert ctx.config.system_prompt == "PINNED PROFESSIONAL PROMPT"
    assert "GLOBAL PROMPT" not in composed.messages[0]["content"]


@pytest.mark.asyncio
async def test_context_status_off_by_default_for_specialist(ctx):
    ctx.config.llm.context_window_size = 100_000
    ctx.config.agent.show_context_status = True
    ctx.agent_profile = _profile()

    composed = await ContextComposer().compose(ctx, "hello", [])

    assert all("[Context:" not in str(m.get("content", "")) for m in composed.messages)


@pytest.mark.asyncio
async def test_context_status_opt_in_for_specialist(ctx):
    ctx.config.llm.context_window_size = 100_000
    ctx.config.agent.show_context_status = True
    ctx.agent_profile = _profile(context={"context_status": True})

    composed = await ContextComposer().compose(ctx, "hello", [])

    assert any("[Context:" in str(m.get("content", "")) for m in composed.messages)


@pytest.mark.asyncio
async def test_interactive_turn_keeps_global_prompt(ctx):
    ctx.config.system_prompt = "GLOBAL PROMPT"
    composed = await ContextComposer().compose(ctx, "hello", [])

    assert composed.messages[0]["content"] == "GLOBAL PROMPT"
    assert not any(entry.source == "agent_profile" for entry in composed.sources)
