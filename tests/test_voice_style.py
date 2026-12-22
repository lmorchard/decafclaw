"""VoiceStyleExtension: per-conversation spoken reply profile (#1284).

Covers the PRE_COMPOSE injection contract: a HEAD system message carrying
the guidance text when ``ctx.reply_style == "voice"``, provenance source
``voice_style``, no contribution for default/empty styles or
non-interactive turn modes, and fail-open isolation when the hook raises.
Harness mirrors ``tests/test_preempt_hints_extension.py``.
"""

from unittest.mock import AsyncMock, patch

import pytest

from decafclaw.context_composer import ContextComposer
from decafclaw.context_types import ComposerMode
from decafclaw.extensions.voice_style import GUIDANCE, VoiceStyleExtension


def _compose(ctx, user_message, mode=ComposerMode.INTERACTIVE):
    composer = ContextComposer(state=ctx.composer)
    return composer.compose(
        ctx=ctx,
        user_message=user_message,
        history=[],
        mode=mode,
    )


async def _hook(ctx, ext: VoiceStyleExtension | None = None):
    return await (ext or VoiceStyleExtension({}, ctx.config)).pre_compose_hook(ctx, "hello", [])


def _voice_messages(messages):
    return [m for m in messages if "<voice_style>" in str(m.get("content", ""))]


class TestContribution:
    @pytest.mark.asyncio
    async def test_default_reply_style_returns_none(self, ctx):
        assert ctx.reply_style == ""
        assert await _hook(ctx) is None

    @pytest.mark.asyncio
    async def test_voice_reply_style_contributes_head_guidance(self, ctx):
        ctx.reply_style = "voice"
        contribution = await _hook(ctx)
        assert contribution is not None
        assert contribution.slot.value == "head"
        assert len(contribution.messages) == 1
        assert contribution.messages[0]["role"] == "system"
        assert GUIDANCE in contribution.messages[0]["content"]
        assert contribution.source_entry is not None
        assert contribution.source_entry.source == "voice_style"

    @pytest.mark.asyncio
    async def test_empty_reply_style_returns_none(self, ctx):
        ctx.reply_style = ""
        assert await _hook(ctx) is None

    @pytest.mark.asyncio
    async def test_non_voice_reply_style_returns_none(self, ctx):
        # Only the exact "voice" value injects; anything else stays silent.
        ctx.reply_style = "concise"
        assert await _hook(ctx) is None


class TestGates:
    @pytest.mark.parametrize(
        "mode",
        [ComposerMode.UNATTENDED, ComposerMode.SCHEDULED, ComposerMode.CHILD_AGENT],
    )
    @pytest.mark.asyncio
    async def test_non_interactive_modes_skip(self, ctx, mode):
        ctx.reply_style = "voice"
        ctx.composer.mode = mode
        assert await _hook(ctx) is None

    @pytest.mark.asyncio
    async def test_raising_hook_fails_open(self, ctx, monkeypatch):
        ctx.reply_style = "voice"

        def _boom(self, ctx):
            raise RuntimeError("guidance exploded")

        monkeypatch.setattr(VoiceStyleExtension, "_contribute", _boom)
        assert await _hook(ctx) is None


class TestComposeIntegration:
    """End-to-end: the mounted extension (seeded like production) lands the
    guidance in the assembled turn with provenance."""

    @pytest.mark.asyncio
    async def test_voice_turn_mounts_single_head_system_message(self, ctx, config):
        config.system_prompt = "You are a test agent."
        ctx.reply_style = "voice"
        with patch(
            "decafclaw.extensions.vault_retrieval.retrieve_memory_context",
            new_callable=AsyncMock,
            return_value=[],
        ):
            result = await _compose(ctx, "hello")
        voices = _voice_messages(result.messages)
        assert len(voices) == 1
        assert voices[0]["role"] == "system"
        assert GUIDANCE in voices[0]["content"]
        assert "voice_style" in {s.source for s in result.sources}

    @pytest.mark.asyncio
    async def test_default_turn_has_no_voice_style_source(self, ctx, config):
        config.system_prompt = "You are a test agent."
        with patch(
            "decafclaw.extensions.vault_retrieval.retrieve_memory_context",
            new_callable=AsyncMock,
            return_value=[],
        ):
            result = await _compose(ctx, "hello")
        assert _voice_messages(result.messages) == []
        assert "voice_style" not in {s.source for s in result.sources}

    @pytest.mark.asyncio
    async def test_voice_style_not_archived(self, ctx, config):
        # HEAD contributions replay from the prefix every turn; they must not
        # be archived (#1117, same contract as vault_guide).
        config.system_prompt = "You are a test agent."
        ctx.reply_style = "voice"
        with patch(
            "decafclaw.extensions.vault_retrieval.retrieve_memory_context",
            new_callable=AsyncMock,
            return_value=[],
        ):
            result = await _compose(ctx, "hello")
        archived = [m for m in result.messages_to_archive if "<voice_style>" in str(m.get("content", ""))]
        assert archived == []
