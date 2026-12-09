"""Tests for Mise en Place wake prompt injection (#2162)."""

from unittest.mock import AsyncMock, patch

import pytest

from decafclaw.context_composer import ContextComposer
from decafclaw.context_types import ComposerMode, TaskMode
from decafclaw.mise import (
    LIGHTWEIGHT_SECTIONS,
    STATUS_FAULT,
    STATUS_IDLE,
    STATUS_OK,
    STATUS_RIPE,
    MiseSection,
    MiseSnapshot,
)
from decafclaw.mise_context import (
    MiseScope,
    compose_mise_context,
    fast_exit_sentinel,
    is_quiet,
    render_prompt_block,
    scope_for_ctx,
    sections_for_scope,
)


def _snapshot(*sections: MiseSection) -> MiseSnapshot:
    return MiseSnapshot(sections=list(sections))


class TestScope:
    @pytest.mark.parametrize(
        ("task_mode", "metadata", "expected"),
        [
            (TaskMode.INTERACTIVE, {}, MiseScope.SKIP),
            (TaskMode.CHILD_AGENT, {}, MiseScope.SKIP),
            (TaskMode.HEARTBEAT, {}, MiseScope.LIGHTWEIGHT),
            (TaskMode.SCHEDULED, {}, MiseScope.LIGHTWEIGHT),
            (TaskMode.BACKGROUND_WAKE, {}, MiseScope.LIGHTWEIGHT),
            (TaskMode.BACKGROUND_WAKE, {"calendar_event_id": "evt_1"}, MiseScope.ALL),
        ],
    )
    def test_scope_for_ctx(self, ctx, task_mode, metadata, expected):
        ctx.task_mode = task_mode
        ctx.turn_metadata = metadata
        assert scope_for_ctx(ctx) is expected

    def test_lightweight_scope_is_core_sections_without_temporal(self):
        assert sections_for_scope(MiseScope.LIGHTWEIGHT) == list(LIGHTWEIGHT_SECTIONS)
        assert "temporal" not in sections_for_scope(MiseScope.LIGHTWEIGHT)
        assert sections_for_scope(MiseScope.ALL) is None
        assert sections_for_scope(MiseScope.SKIP) == []


class TestRender:
    def test_renders_status_summary_and_pointers_without_data(self):
        snapshot = _snapshot(
            MiseSection(
                name="resources",
                status=STATUS_RIPE,
                attention_count=2,
                summary="mem 91% · load 8.0/4",
                pointers=["workspace/notes.md"],
                data={"memory": {"raw": "gauge-bytes-here"}},
            ),
            MiseSection(
                name="schedules",
                status=STATUS_FAULT,
                attention_count=1,
                summary="1 fault run/24h",
                error="boom",
            ),
        )
        text = render_prompt_block(snapshot)
        assert "attention: 3" in text
        assert "- resources: ripe (attention 2) — mem 91% · load 8.0/4" in text
        assert "pointer: workspace/notes.md" in text
        assert "- schedules: fault (attention 1) — 1 fault run/24h" in text
        assert "error: boom" in text
        assert "gauge-bytes-here" not in text

    def test_clean_heartbeat_renders_fast_exit_hint(self, ctx):
        ctx.task_mode = TaskMode.HEARTBEAT
        snapshot = _snapshot(MiseSection(name="resources", status=STATUS_OK, summary="quiet"))
        sentinel = fast_exit_sentinel(ctx, snapshot)
        assert sentinel == "HEARTBEAT_OK"
        assert "HEARTBEAT_OK" in render_prompt_block(snapshot, sentinel=sentinel)

    def test_calendar_wake_clean_state_gets_no_fast_exit(self, ctx):
        ctx.task_mode = TaskMode.BACKGROUND_WAKE
        ctx.turn_metadata = {"calendar_event_id": "evt_1"}
        snapshot = _snapshot(MiseSection(name="resources", status=STATUS_OK, summary="quiet"))
        assert fast_exit_sentinel(ctx, snapshot) is None

    def test_attention_blocks_fast_exit(self, ctx):
        ctx.task_mode = TaskMode.HEARTBEAT
        snapshot = _snapshot(MiseSection(name="schedules", status=STATUS_RIPE, attention_count=1, summary="1 due"))
        assert not is_quiet(snapshot)
        assert fast_exit_sentinel(ctx, snapshot) is None

    def test_waiting_is_not_clean(self, ctx):
        ctx.task_mode = TaskMode.HEARTBEAT
        snapshot = _snapshot(MiseSection(name="schedules", status="waiting", summary="2 enabled · 0 due"))
        assert not is_quiet(snapshot)
        assert fast_exit_sentinel(ctx, snapshot) is None


class TestComposeMiseContext:
    @pytest.mark.asyncio
    async def test_disabled_skips_collection(self, ctx):
        ctx.task_mode = TaskMode.HEARTBEAT
        ctx.config.mise.enabled = False
        collect = AsyncMock()
        with patch("decafclaw.mise_context.collect_mise", collect):
            messages, entry = await compose_mise_context(ctx)
        assert messages == []
        assert entry is None
        collect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_interactive_turn_skips_collection(self, ctx):
        ctx.task_mode = TaskMode.INTERACTIVE
        collect = AsyncMock()
        with patch("decafclaw.mise_context.collect_mise", collect):
            messages, entry = await compose_mise_context(ctx)
        assert (messages, entry) == ([], None)
        collect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_heartbeat_collects_lightweight_sections(self, ctx):
        ctx.task_mode = TaskMode.HEARTBEAT
        snapshot = _snapshot(MiseSection(name="resources", status=STATUS_IDLE, summary="quiet"))
        collect = AsyncMock(return_value=snapshot)
        with patch("decafclaw.mise_context.collect_mise", collect):
            messages, entry = await compose_mise_context(ctx)
        collect.assert_awaited_once_with(ctx, sections=list(LIGHTWEIGHT_SECTIONS))
        assert messages[0]["role"] == "mise_en_place"
        assert "resources: idle" in messages[0]["content"]
        assert entry is not None
        assert entry.source == "mise_en_place"
        assert entry.items_included == 1
        assert entry.slot == "working_memory"

    @pytest.mark.asyncio
    async def test_calendar_wake_collects_all_registered_sections(self, ctx):
        ctx.task_mode = TaskMode.BACKGROUND_WAKE
        ctx.turn_metadata = {"calendar_event_id": "evt_1"}
        collect = AsyncMock(return_value=_snapshot(MiseSection(name="temporal", summary="noon")))
        with patch("decafclaw.mise_context.collect_mise", collect):
            await compose_mise_context(ctx)
        collect.assert_awaited_once_with(ctx, sections=None)

    @pytest.mark.asyncio
    async def test_collector_failure_fails_open(self, ctx):
        ctx.task_mode = TaskMode.HEARTBEAT
        with patch("decafclaw.mise_context.collect_mise", AsyncMock(side_effect=RuntimeError("boom"))):
            messages, entry = await compose_mise_context(ctx)
        assert messages == []
        assert entry is None

    @pytest.mark.asyncio
    async def test_empty_snapshot_produces_no_block(self, ctx):
        ctx.task_mode = TaskMode.HEARTBEAT
        with patch("decafclaw.mise_context.collect_mise", AsyncMock(return_value=_snapshot())):
            messages, entry = await compose_mise_context(ctx)
        assert messages == []
        assert entry is None


class TestComposerInjection:
    @pytest.mark.asyncio
    async def test_wake_turn_mounts_transient_mise_block(self, ctx):
        ctx.task_mode = TaskMode.HEARTBEAT
        snapshot = _snapshot(MiseSection(name="resources", status=STATUS_OK, attention_count=0, summary="mem 24%"))
        with patch("decafclaw.mise_context.collect_mise", AsyncMock(return_value=snapshot)):
            result = await ContextComposer().compose(ctx, "heartbeat check", [], mode=ComposerMode.HEARTBEAT)

        working_messages = [m for m in result.messages if "<mise_en_place>" in str(m.get("content", ""))]
        assert len(working_messages) == 1
        assert working_messages[0]["role"] == "user"
        assert "resources: ok" in working_messages[0]["content"]
        assert "HEARTBEAT_OK" in working_messages[0]["content"]

        assert any(source.source == "mise_en_place" for source in result.sources)
        assert not any(msg.get("role") == "mise_en_place" for msg in result.messages_to_archive)

    @pytest.mark.asyncio
    async def test_interactive_turn_has_no_mise_block(self, ctx):
        ctx.task_mode = TaskMode.INTERACTIVE
        collect = AsyncMock()
        with patch("decafclaw.mise_context.collect_mise", collect):
            result = await ContextComposer().compose(ctx, "hello", [], mode=ComposerMode.INTERACTIVE)
        collect.assert_not_awaited()
        assert not any("<mise_en_place>" in str(m.get("content", "")) for m in result.messages)
