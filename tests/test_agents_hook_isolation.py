"""Specialist hook isolation (#2299).

Interactive-only context hooks are off by default for a specialist turn and
can only be re-enabled through the profile's ``context`` opt-in block.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from decafclaw.agents import AgentProfile
from decafclaw.context_types import ComposerMode
from decafclaw.extensions import preempt_hints
from decafclaw.extensions.aside_observer import AsideObserverExtension
from decafclaw.extensions.improvement_scout import ImprovementScoutExtension
from decafclaw.extensions.reflection import should_reflect


def _profile(context: dict | None = None) -> AgentProfile:
    return AgentProfile(
        name="specialist",
        description="x",
        location=Path("/tmp/specialist.md"),
        context=context or {},
    )


def _specialist_mode(ctx, profile: AgentProfile | None = None) -> None:
    ctx.agent_profile = profile or _profile()
    ctx.composer.mode = ComposerMode.SPECIALIST


def test_preempt_hints_skip_in_specialist_mode(ctx):
    ctx.config.agent.preemptive_search.enabled = True
    _specialist_mode(ctx)

    assert preempt_hints.compose_preempt_matches(ctx, ctx.config, "read the file", ComposerMode.SPECIALIST) is None
    assert preempt_hints.compose_preempt_skill_matches(ctx, ctx.config, "read the file", ComposerMode.SPECIALIST) == (
        None,
        None,
    )


def test_preempt_hints_skip_for_other_skip_modes(ctx):
    ctx.config.agent.preemptive_search.enabled = True
    ctx.composer.mode = ComposerMode.SCHEDULED

    assert preempt_hints.compose_preempt_matches(ctx, ctx.config, "read the file", ComposerMode.SCHEDULED) is None


def test_preempt_hints_opt_in(ctx):
    ctx.config.agent.preemptive_search.enabled = True
    _specialist_mode(ctx, _profile({"preempt_hints": True}))

    entry = preempt_hints.compose_preempt_matches(ctx, ctx.config, "workspace read", ComposerMode.SPECIALIST)

    assert entry is not None


def test_reflection_off_by_default(ctx):
    ctx.config.reflection.enabled = True
    _specialist_mode(ctx)

    assert should_reflect(ctx, ctx.config, "an answer", 0) is False


def test_reflection_opt_in(ctx):
    ctx.config.reflection.enabled = True
    _specialist_mode(ctx, _profile({"reflection": True}))

    assert should_reflect(ctx, ctx.config, "an answer", 0) is True


@pytest.mark.parametrize(
    "extension_cls,patch_target,opt_in",
    [
        (
            ImprovementScoutExtension,
            "decafclaw.extensions.improvement_scout.evaluate_transcript",
            "improvement_scout",
        ),
        (
            AsideObserverExtension,
            "decafclaw.extensions.aside_observer.evaluate_transcript",
            "aside_observer",
        ),
    ],
)
@pytest.mark.asyncio
async def test_settle_observers_off_by_default(ctx, monkeypatch, extension_cls, patch_target, opt_in):
    evaluate = AsyncMock()
    monkeypatch.setattr(patch_target, evaluate)
    _specialist_mode(ctx)
    ext = extension_cls({}, ctx.config)
    transcript = [
        {"role": "user", "content": "that's wrong"},
        {"role": "tool", "content": "[error: boom]"},
    ]

    await ext._handle(ctx, transcript)

    evaluate.assert_not_awaited()


@pytest.mark.asyncio
async def test_settle_observer_opt_in_runs(ctx, monkeypatch):
    from decafclaw.extensions import improvement_scout

    evaluate = AsyncMock(return_value=improvement_scout._EvaluationOutcome.SKIPPED)
    monkeypatch.setattr(improvement_scout, "evaluate_transcript", evaluate)
    _specialist_mode(ctx, _profile({"improvement_scout": True}))
    ext = ImprovementScoutExtension({}, ctx.config)

    await ext._handle(ctx, [{"role": "tool", "content": "[error: boom]"}])

    evaluate.assert_awaited_once()
