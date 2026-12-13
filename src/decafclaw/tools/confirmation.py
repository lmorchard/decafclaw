"""Shared confirmation request helper for tools that need user approval.

When the context has a ``request_confirmation`` callable (set by the
ConversationManager), confirmations route through the manager for
persistence and per-conversation scoping. Otherwise, falls back to the
legacy event-bus pattern.
"""

import asyncio
import logging
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)

# Telemetry keys that ride along on ``extra_event_fields`` and land on the
# ``approval_human`` audit record (#2209). Callers that know the approval
# tier/activity pass them here so every gated tool's human verdict carries
# the same joinable shape shell always had.
_TELEMETRY_KEYS = ("tier", "reason", "purpose", "activity", "activity_established")


def _approval_call_id(ctx: "Context") -> str:
    """The per-invocation tool-call id: the join key for calibration (#2209)."""
    tools = getattr(ctx, "tools", None)
    call_id = getattr(tools, "current_call_id", "") or ""
    return call_id if isinstance(call_id, str) else ""


async def publish_approval_event(ctx: "Context", event_type: str, **fields) -> None:
    """Publish an approval telemetry event; measurement never changes a decision.

    The shared publisher for every gated tool (#2209): shell tier logic records
    machine verdicts through it, and :func:`request_confirmation` records the
    human verdict itself, so email/admin/skill/vault gates emit the same
    joinable records shell always had. The EventBus never propagates subscriber
    exceptions, but a test double or a context without a real bus can still
    raise here, so this is fail-open.
    """
    conv_id = getattr(ctx, "conv_id", "")
    if not isinstance(conv_id, str):
        conv_id = ""
    kwargs = {"conv_id": conv_id, "call_id": _approval_call_id(ctx), **fields}
    try:
        await ctx.publish(event_type, **kwargs)
    except Exception as exc:
        log.debug("approval telemetry publish failed (%s): %s", event_type, exc)


# Maps tool_name to ConfirmationAction for the manager bridge.
# Imported lazily to avoid circular imports at module level.
_TOOL_ACTION_MAP: dict | None = None


def _get_tool_action_map():
    global _TOOL_ACTION_MAP
    if _TOOL_ACTION_MAP is None:
        from ..confirmations import ConfirmationAction

        _TOOL_ACTION_MAP = {
            "shell": ConfirmationAction.RUN_SHELL_COMMAND,
            "shell_background_start": ConfirmationAction.RUN_SHELL_COMMAND,
            "activate_skill": ConfirmationAction.ACTIVATE_SKILL,
            "end_turn_confirm": ConfirmationAction.CONTINUE_TURN,
            "admin_write": ConfirmationAction.ADMIN_MUTATION,
            "admin_replace_lines": ConfirmationAction.ADMIN_MUTATION,
            "admin_edit": ConfirmationAction.ADMIN_MUTATION,
            "admin_delete": ConfirmationAction.ADMIN_MUTATION,
            "admin_restart": ConfirmationAction.ADMIN_MUTATION,
            "update_system_prompt": ConfirmationAction.UPDATE_SYSTEM_PROMPT,
        }
    return _TOOL_ACTION_MAP


async def _request_via_manager(ctx: "Context", tool_name, command, message, timeout, **extra_event_fields) -> dict:
    """Bridge to the ConversationManager's confirmation flow."""
    from ..confirmations import ConfirmationAction, ConfirmationRequest

    action_map = _get_tool_action_map()
    action_type = action_map.get(tool_name, ConfirmationAction.CONTINUE_TURN)

    # Build action_data from the tool-specific parameters
    action_data: dict = {"command": command}
    for key in (
        "suggested_pattern",
        "skill_name",
        "decline_reason",
        "reason",
        "tier",
        "purpose",
        "feedback",
    ):
        if key in extra_event_fields and extra_event_fields[key]:
            action_data[key] = extra_event_fields[key]
    if "action_data" in extra_event_fields and isinstance(extra_event_fields["action_data"], dict):
        action_data.update(extra_event_fields["action_data"])

    request = ConfirmationRequest(
        action_type=action_type,
        action_data=action_data,
        message=message,
        tool_call_id=ctx.tools.current_call_id,
        timeout=timeout,
        approve_label=extra_event_fields.get("approve_label", ""),
        deny_label=extra_event_fields.get("deny_label", ""),
    )

    response = await ctx.request_confirmation(request)

    # Convert ConfirmationResponse to the dict format tools expect
    result: dict = {"approved": response.approved}
    if response.always:
        result["always"] = True
    if response.add_pattern:
        result["add_pattern"] = True
    if response.feedback:
        result["feedback"] = response.feedback
    if response.data:
        result["data"] = response.data
    return result


async def _request_via_event_bus(ctx: "Context", tool_name, command, message, timeout, **extra_event_fields) -> dict:
    """Legacy event-bus confirmation flow."""
    confirm_event = asyncio.Event()
    result = {"approved": False}
    tool_call_id = ctx.tools.current_call_id
    match_context_id = ctx.event_context_id or ctx.context_id

    def on_confirm(event):
        if (
            event.get("type") == "tool_confirm_response"
            and event.get("context_id") == match_context_id
            and event.get("tool") == tool_name
        ):
            resp_id = event.get("tool_call_id", "")
            if tool_call_id and resp_id and resp_id != tool_call_id:
                return
            result.update(event)
            confirm_event.set()

    sub_id = ctx.event_bus.subscribe(on_confirm)
    try:
        await ctx.publish(
            "tool_confirm_request",
            tool=tool_name,
            command=command,
            message=message,
            tool_call_id=tool_call_id,
            **extra_event_fields,
        )
        try:
            if timeout is not None and timeout > 0:
                await asyncio.wait_for(confirm_event.wait(), timeout=timeout)
            else:
                await confirm_event.wait()
        except asyncio.TimeoutError:
            log.info(f"Confirmation timed out for {tool_name}: {command}")
            return {"approved": False}
    finally:
        ctx.event_bus.unsubscribe(sub_id)

    return result


async def _publish_human_verdict(
    ctx: "Context",
    tool_name: str,
    command: str,
    result: dict,
    latency_ms: int,
    extra_event_fields: dict,
) -> None:
    """Record the human's verdict on the shared approval path (#2209).

    Every gated tool routes its human prompt through :func:`request_confirmation`,
    so the verdict lands in the audit log exactly once per prompt, carrying the
    ``call_id`` join key and the tool that asked.
    """
    fields: dict = {
        "tool": tool_name,
        "command": command,
        "approved": bool(result.get("approved")),
        "latency_ms": latency_ms,
    }
    for key in _TELEMETRY_KEYS:
        if key in extra_event_fields:
            fields[key] = extra_event_fields[key]
    await publish_approval_event(ctx, "approval_human", **fields)


async def request_confirmation(
    ctx: "Context",
    tool_name: str,
    command: str,
    message: str,
    timeout: float | None = None,
    force: bool = False,
    **extra_event_fields,
) -> dict:
    """Request user confirmation.

    Routes through the ConversationManager when available (persisted,
    per-conversation scoped). Falls back to the legacy event-bus pattern
    for transports not yet migrated.

    When ``force=True``, bypass through ``ctx.tools.preapproved`` is prohibited;
    the request always prompts the user. Use for trust-boundary mutations
    (e.g. modifying shell auto-approval guidance or allow patterns).

    Returns a dict with at least ``"approved"`` (bool). May also contain
    ``"always"``, ``"add_pattern"``, etc.
    """
    if timeout is None and getattr(ctx, "config", None) and getattr(ctx.config, "agent", None):
        cfg_timeout = ctx.config.agent.confirmation_timeout_sec
        if cfg_timeout is not None and cfg_timeout > 0:
            timeout = float(cfg_timeout)
        else:
            timeout = None
    elif timeout is not None and timeout <= 0:
        timeout = None

    # Check command pre-approval before prompting (unless force=True)
    if not force and tool_name in ctx.tools.preapproved:
        log.info(f"Confirmation pre-approved for {tool_name}")
        return {"approved": True}

    if getattr(ctx, "is_unattended", False):
        log.warning(f"Confirmation requested for {tool_name} on unattended turn ({ctx.task_mode.value}); denying")
        return {
            "approved": False,
            "reason": f"interactive confirmations are not available on unattended turns ({ctx.task_mode.value})",
        }

    event = getattr(ctx, "confirmation_active", None)
    if event is not None:
        event.set()
    started = time.monotonic()
    try:
        # Route through manager
        if ctx.request_confirmation is not None:
            result = await _request_via_manager(ctx, tool_name, command, message, timeout, **extra_event_fields)
        else:
            # Fallback for contexts not managed by ConversationManager
            # (unattended, scheduled tasks). These should auto-approve via
            # preapproved checks above, so hitting this path is unexpected.
            log.warning(
                "No ConversationManager for confirmation request (tool=%s, user=%s) — using legacy event bus",
                tool_name,
                getattr(ctx, "user_id", "?"),
            )
            result = await _request_via_event_bus(ctx, tool_name, command, message, timeout, **extra_event_fields)
    finally:
        if event is not None:
            event.clear()

    # The human actually answered (or the prompt timed out): record the verdict
    # for calibration (#2209). Pre-approval and unattended returns above never
    # reach here, so only real prompts are counted.
    await _publish_human_verdict(
        ctx, tool_name, command, result, int((time.monotonic() - started) * 1000), extra_event_fields
    )
    return result
