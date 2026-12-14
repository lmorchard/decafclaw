"""Tests for structured heartbeat status signaling (#553).

The legacy quiet-cycle signal is the text sentinel ``HEARTBEAT_OK``, parsed
by ``sentinels.is_heartbeat_ok()``. This slice adds a structured channel:
the ``heartbeat_status`` tool records ``{"status": "quiet" | "action_needed"}``
on the turn's context, the agent loop carries it on the final ``ToolResult.data``,
and ``is_heartbeat_ok`` evaluates it first — with the legacy text sentinel kept
as a backwards-compatible fallback.

Verification criteria (issue #553):
- ``heartbeat_status(status="quiet")`` suppresses alert notifications.
- ``heartbeat_status(status="action_needed")`` triggers high-priority alerts.
- Responses starting with ``HEARTBEAT_OK`` continue to pass as quiet via the
  fallback path.
"""

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from decafclaw.context import Context
from decafclaw.events import EventBus
from decafclaw.media import ToolResult
from decafclaw.schedules import ScheduleTask, run_schedule_task
from decafclaw.sentinels import is_heartbeat_ok
from decafclaw.tools.heartbeat_tools import (
    HEARTBEAT_STATUSES,
    heartbeat_result_data,
    heartbeat_status,
)

# -- Tool-level behavior -------------------------------------------------------


class TestHeartbeatStatusTool:
    @pytest.mark.asyncio
    async def test_quiet_status_recorded(self):
        ctx = Context(config=_config(), event_bus=EventBus())
        result = await heartbeat_status(ctx, "quiet", "nothing new since the last check")
        assert ctx.heartbeat_status == {"status": "quiet", "summary": "nothing new since the last check"}
        assert result.text.startswith("[error:") is False
        # The tool's own structured output carries the verdict.
        assert result.data == {"heartbeat_status": "quiet", "summary": "nothing new since the last check"}

    @pytest.mark.asyncio
    async def test_action_needed_status_recorded(self):
        ctx = Context(config=_config(), event_bus=EventBus())
        result = await heartbeat_status(ctx, "action_needed")
        assert ctx.heartbeat_status == {"status": "action_needed", "summary": ""}
        assert result.text.startswith("[error:") is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["ok", "QUIET?", "", "all_good", None])
    async def test_invalid_status_rejected(self, status):
        ctx = Context(config=_config(), event_bus=EventBus())
        result = await heartbeat_status(ctx, status)
        assert result.text.startswith("[error:")
        assert ctx.heartbeat_status == {}

    @pytest.mark.asyncio
    async def test_status_values_restricted(self):
        assert HEARTBEAT_STATUSES == ("quiet", "action_needed")

    @pytest.mark.asyncio
    async def test_record_is_shared_with_tool_call_forks(self):
        """Tool calls run on shallow forks; the record must reach the turn's ctx.

        ``fork_for_tool_call`` copy-shares mutable containers declared on
        Context (the reminder_hits pattern), so the tool's in-place write is
        visible to the parent — that sharing is what lets the loop attach the
        verdict to the final ToolResult.
        """
        ctx = Context(config=_config(), event_bus=EventBus())
        forked = ctx.fork_for_tool_call("call-1")
        await heartbeat_status(forked, "quiet", "shared")
        assert ctx.heartbeat_status == {"status": "quiet", "summary": "shared"}
        assert heartbeat_result_data(ctx) == {"heartbeat_status": "quiet", "summary": "shared"}

    def test_result_data_none_without_record(self):
        ctx = Context(config=_config(), event_bus=EventBus())
        assert heartbeat_result_data(ctx) is None


# -- is_heartbeat_ok evaluation ------------------------------------------------


class TestIsHeartbeatOkStructured:
    def test_structured_quiet_is_ok(self):
        result = ToolResult(text="All quiet.", data={"heartbeat_status": "quiet", "summary": ""})
        assert is_heartbeat_ok(result) is True

    def test_structured_action_needed_is_not_ok(self):
        result = ToolResult(text="Feeds unreachable.", data={"heartbeat_status": "action_needed", "summary": ""})
        assert is_heartbeat_ok(result) is False

    def test_structured_verdict_beats_legacy_sentinel_text(self):
        """The structured status is authoritative: a HEARTBEAT_OK-prefixed text
        paired with action_needed must still alert."""
        result = ToolResult(text="HEARTBEAT_OK — nothing to report.", data={"heartbeat_status": "action_needed"})
        assert is_heartbeat_ok(result) is False

    def test_legacy_heartbeat_ok_text_fallback(self):
        """Backwards compatibility: responses starting with HEARTBEAT_OK still
        pass as quiet when no structured status is present."""
        assert is_heartbeat_ok(ToolResult(text="HEARTBEAT_OK — nothing to report.")) is True
        assert is_heartbeat_ok(ToolResult(text="  \n HEARTBEAT_OK")) is True

    def test_abnormal_termination_overrides_structured_quiet(self):
        result = ToolResult(
            text="All quiet.",
            data={"heartbeat_status": "quiet"},
            termination_reason="max_iterations",
        )
        assert is_heartbeat_ok(result) is False

    def test_none_result(self):
        assert is_heartbeat_ok(None) is False


# -- Notification behavior (issue verification criteria) -----------------------


def _make_task(name: str = "hb-task") -> ScheduleTask:
    return ScheduleTask(
        name=name,
        schedule="* * * * *",
        body="Check.",
        source="admin",
        path=Path("/fake"),
    )


async def _run_scheduled_turn(config, turn_result_factory):
    """Run one scheduled task whose turn result comes from `turn_result_factory(ctx)`.

    Mirrors tests/test_schedules.py: the agent turn itself is stubbed, and the
    stub plays the loop's part — it may call the heartbeat_status tool against
    the turn's ctx and returns the ToolResult the loop would deliver (with the
    structured record attached, exactly like _extract_workspace_media does).
    """
    from decafclaw.conversation_manager import ConversationManager

    manager = ConversationManager(config, EventBus())
    notify = AsyncMock()
    with (
        patch("decafclaw.agent.run_agent_turn", side_effect=turn_result_factory),
        patch("decafclaw.notifications.notify", notify),
    ):
        result = await run_schedule_task(config, EventBus(), manager, _make_task())
    return result, notify


class TestScheduledNotifications:
    @pytest.mark.asyncio
    async def test_quiet_status_suppresses_alert_notification(self, config):
        """heartbeat_status(status="quiet") suppresses the alert: the run is
        OK, so the notification is normal-priority, not a high-priority alert."""

        async def fake_turn(ctx, user_message, history, **kwargs):
            await heartbeat_status(ctx, "quiet", "nothing new since the last check")
            return ToolResult(text="Nothing new since the last check.", data=heartbeat_result_data(ctx))

        result, notify = await _run_scheduled_turn(config, fake_turn)
        assert result["is_ok"] is True
        assert notify.await_count == 1
        kwargs = notify.await_args.kwargs
        assert kwargs["priority"] == "normal"
        assert "alert" not in kwargs["title"].lower()

    @pytest.mark.asyncio
    async def test_action_needed_status_triggers_high_priority_alert(self, config):
        async def fake_turn(ctx, user_message, history, **kwargs):
            await heartbeat_status(ctx, "action_needed", "feed fetch failed twice")
            return ToolResult(text="Feed fetch failed twice.", data=heartbeat_result_data(ctx))

        result, notify = await _run_scheduled_turn(config, fake_turn)
        assert result["is_ok"] is False
        assert notify.await_count == 1
        kwargs = notify.await_args.kwargs
        assert kwargs["priority"] == "high"
        assert "alert" in kwargs["title"].lower()

    @pytest.mark.asyncio
    async def test_legacy_heartbeat_ok_text_still_quiet(self, config):
        """Fallback path: a text-only HEARTBEAT_OK response (no structured
        record) still reads as quiet — no high-priority alert."""

        async def fake_turn(ctx, user_message, history, **kwargs):
            return ToolResult(text="HEARTBEAT_OK — nothing to report.")

        result, notify = await _run_scheduled_turn(config, fake_turn)
        assert result["is_ok"] is True
        kwargs = notify.await_args.kwargs
        assert kwargs["priority"] == "normal"

    @pytest.mark.asyncio
    async def test_quiet_notification_body_omits_sentinel_text(self, config):
        """The sentinel must not leak into the user-visible notification body."""

        async def fake_turn(ctx, user_message, history, **kwargs):
            return ToolResult(text="HEARTBEAT_OK — nothing new since the last check.")

        _result, notify = await _run_scheduled_turn(config, fake_turn)
        body = notify.await_args.kwargs["body"]
        assert "HEARTBEAT_OK" not in body
        assert body  # still a usable body, not empty

    @pytest.mark.asyncio
    async def test_summary_preferred_in_quiet_notification_body(self, config):
        async def fake_turn(ctx, user_message, history, **kwargs):
            await heartbeat_status(ctx, "quiet", "checked the feed, nothing new")
            return ToolResult(text="All quiet.", data=heartbeat_result_data(ctx))

        _result, notify = await _run_scheduled_turn(config, fake_turn)
        assert notify.await_args.kwargs["body"] == "checked the feed, nothing new"


# -- Task preamble references the structured tool -------------------------------


def test_task_preamble_references_structured_status():
    from decafclaw.polling import build_task_preamble

    preamble = build_task_preamble("scheduled task", "my-task")
    assert "heartbeat_status" in preamble
    # Legacy fallback stays documented so cached prompt prefixes and older
    # models keep working (#553 exclusion: fallback support is not removed).
    assert "HEARTBEAT_OK" in preamble


def _config():
    """Minimal Config for tool-level tests that never touch disk."""
    from decafclaw.config import Config

    return Config()
