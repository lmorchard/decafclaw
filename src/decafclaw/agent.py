"""The agent loop — the core of DecafClaw.

This is where the interesting stuff happens. The loop:
1. Receives a message (from stdin or Mattermost)
2. Builds a prompt with system prompt + history + tools
3. Calls the LLM
4. If the LLM wants to use tools, executes them and loops
5. Returns the final text response
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import re as _re
import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from decafclaw.context import Context

    from .context_types import ComposedContext

from .archive import append_message
from .candidate_response import CandidateResponse, dispatch_candidate_response
from .compaction.cleanup import clear_old_tool_results
from .config_types import LoopBreakerConfig
from .context import TaskMode, TurnLifecycle
from .context_composer import ContextComposer, render_activated_skills
from .context_types import UNWATCHED_TASK_MODES, ComposerMode, composer_mode_for
from .iteration_budget import IterationBudget
from .llm import call_llm
from .llm.history import assistant_message
from .llm.repetition_guard import (
    REPETITION_NOTICE,
    StreamRepetitionAbort,
    StreamRepetitionGuard,
    is_repetition_dominated,
)
from .llm.types import LLMRetryExhaustedError
from .loop_breaker import (
    LoopBreaker,
    LoopVerdict,
    extract_call_signatures,
    summarize_error,
)
from .media import EndTurnConfirm, TerminationReason, ToolResult, WidgetInputPause, extract_workspace_media
from .model_catalog import effective_turn_model
from .persistence import (
    read_agent_profile_binding,
    read_skill_data,
    read_skills_state,
    write_skill_data,
    write_skills_state,
)
from .recovery import RECOVERY_CONTINUE, RECOVERY_STOP, RecoveryState, decide_recovery_retry
from .reminders import reminder_message
from .skills import activate_always_loaded
from .telemetry import get_tracer
from .tool_definitions import build_tool_list, reconcile_mcp_tools, refresh_dynamic_tools
from .tool_execution import execute_tool_calls
from .tools.heartbeat_tools import heartbeat_result_data
from .wake_replay import silent_wake_body

_tracer = get_tracer(__name__)

# Max bounded partial-text continuations allowed in one agent turn before the
# recovery policy settles the turn as failed (#1144). Each continuation persists
# the committed partial transcript and resumes from it; past this budget the
# loop stops instead of issuing unbounded follow-up completions.
MAX_RECOVERY_CONTINUATIONS = 2

log = logging.getLogger(__name__)

# Track background tasks to prevent GC and surface exceptions


CONTEXT_OVERFLOW_PATTERNS = (
    "context_length_exceeded",
    "maximum context length",
    "too many tokens",
    "exceeds the limit",
    "token limit exceeded",
    "string_too_long",
    "request payload size exceeds the limit",
    "exceeds the maximum number of tokens allowed",
    "exceeds the available context size",
    "input token count exceeds the maximum",
    "exceeds the available context",
    "prompt is too long",
)


def _is_context_length_exceeded(exc: Exception) -> bool:
    from .llm.types import ContextLengthExceededError

    if isinstance(exc, ContextLengthExceededError):
        return True

    import httpx

    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        try:
            body = exc.response.text.lower()
        except (AttributeError, RuntimeError, UnicodeDecodeError):
            body = ""
        if status in (400, 413) and any(k in body for k in CONTEXT_OVERFLOW_PATTERNS):
            return True

    err_str = str(exc).lower()
    if ("400" in err_str or "413" in err_str) and any(k in err_str for k in CONTEXT_OVERFLOW_PATTERNS):
        return True

    return False


def _llm_failure_summary(exc: Exception) -> str:
    """Render a concise, one-line cause for a terminal LLM failure (#2336).

    Provider errors can be generic exception text or an
    ``LLMRetryExhaustedError`` whose structured ``status``/``body`` carry the
    useful HTTP detail. Include whichever pieces the message does not already
    name, then flatten and length-cap the result so it is safe to archive and
    show in the transcript.
    """
    detail = summarize_error(str(exc)) or type(exc).__name__
    status = getattr(exc, "status", None)
    if status is not None and f"status {status}" not in detail.lower() and f"http {status}" not in detail.lower():
        detail = f"HTTP {status}: {detail}"
    body = getattr(exc, "body", None)
    if body:
        body_text = summarize_error(str(body))
        if body_text and body_text not in detail:
            detail = f"{detail}: {body_text}"
    return summarize_error(detail)


def _archive(ctx: "Context", msg) -> None:
    """Archive a message, logging errors but never raising."""
    if ctx.skip_archive:
        return
    # #2253 — persist the turn's last-call performance on every archived
    # assistant row so the web client's footer survives a reload. The copy
    # keeps the key out of the in-memory history (provider-safe for this
    # turn); replayed rows drop it again via _strip_archive_metadata.
    if msg.get("role") == "assistant" and ctx.last_llm_call is not None:
        msg = {**msg, "last_call": ctx.last_llm_call}
    wrote = False
    try:
        append_message(ctx.config, ctx.key(), msg)
        wrote = True
    except (OSError, TypeError, ValueError) as e:
        log.error(f"Archive write failed: {e}", exc_info=True)
    # Mark the conversation so a subsequent CancelledError handler
    # doesn't double-archive the partial body (issue #491), and end the
    # live streaming segment so a returning WebSocket replays only text
    # and thinking that is not already in history (#1439). Every archived
    # assistant row ends the segment, including a thinking-only tool-call
    # row; only rows with body content count as "delivered text" for
    # cancel bookkeeping, and a failed write must not make the manager
    # think the partial is durable.
    if wrote and msg.get("role") == "assistant" and ctx.manager is not None:
        try:
            ctx.manager.note_assistant_archived(ctx.key(), has_content=bool(msg.get("content")))
        except Exception as exc:
            log.debug("note_assistant_archived failed: %s", exc)


def _composer_mode_for(ctx: "Context") -> ComposerMode:
    """Delegate to the canonical mode resolver in ``context_types``."""
    return composer_mode_for(ctx)


async def _maybe_compact(ctx: "Context", config, history, prompt_tokens, lowered: int | None = None) -> bool:
    """Run the lightweight tool-result clear pass, then trigger
    full compaction if the token budget is exceeded.

    Interactive turns preserve sent history by default. Opting out via
    cleanup.preserve_prompt_cache restores per-iteration clearing. Full
    compaction remains the normal history-rewrite boundary.

    Returns True if compaction was performed, False otherwise.
    """
    # Lightweight tier first — see #298 and docs/architecture/context-composer.md. The
    # composer mode gates the resolved-error pruning pass (#540); the
    # size/age clear inside is mode-independent.
    try:
        mode = _composer_mode_for(ctx)
        if not config.cleanup.preserve_prompt_cache or mode.is_skip:
            delta = clear_old_tool_results(history, config, mode=mode)
            ctx.composer.cleanup_cleared_count += delta.cleared_count
            ctx.composer.cleanup_cleared_bytes += delta.cleared_bytes
            if delta.cleared_count:
                log.info(
                    "Tool-result clear: %d message(s), %d bytes reclaimed (prompt prefix changed)",
                    delta.cleared_count,
                    delta.cleared_bytes,
                )
    except Exception:
        # Cleanup is fail-open. Use log.exception so the traceback
        # actually surfaces in logs — without it we lose the diagnostic
        # signal we'd need to fix recurring failures.
        log.exception("Tool-result clearing failed")

    # Compaction policy lives in the core extension (#1490); core only
    # decides when to ask. A disabled extension stops proactive compaction.
    from .extensions.compaction import find_compaction_extension

    policy = find_compaction_extension(ctx)
    if policy is None:
        log.debug("Compaction extension disabled; skipping proactive compaction")
        return False
    return await policy.maybe_compact(ctx, history, prompt_tokens, lowered=lowered)


# -- Agent turn helpers --------------------------------------------------------


def _check_cancelled(ctx: "Context", history, response: dict | None = None):
    """Check if the agent turn has been cancelled. Returns ToolResult or None.

    Appends an in-memory marker to history so the iteration loop's
    accumulated-text / reflection logic sees the cancel notice, but does
    NOT write to the archive. The canonical cancel-archive write happens
    in ConversationManager.run() once the loop unwinds. Notifies the
    manager that the agent observed the cancellation so the normal-
    completion path persists the marker even when this helper returns
    cleanly via _Final (issue #491).
    """
    if (ctx.cancelled and ctx.cancelled.is_set()) or (response and response.get("finish_reason") == "cancelled"):
        log.info("Agent turn cancelled by user")
        msg = "[Agent turn cancelled by user]"
        final_msg = {"role": "assistant", "content": msg}
        history.append(final_msg)
        _note_cancel_observed(ctx)
        return ToolResult(text=msg, termination_reason=TerminationReason.CANCELLED)
    return None


def _note_cancel_observed(ctx: "Context") -> None:
    """Tell the manager the agent observed the cancel signal cleanly,
    so the normal-completion path persists the marker. No-op when no
    manager is attached (e.g. unit tests calling the helper directly).
    """
    if ctx.manager is None:
        return
    try:
        ctx.manager.note_cancel_observed_by_agent(ctx.key())
    except Exception as exc:
        log.debug("note_cancel_observed_by_agent failed: %s", exc)


async def _handle_widget_input_pause(ctx: "Context", signal: WidgetInputPause) -> str | None:
    """Pause the agent turn on an input widget and resume with the
    user's answer formatted as a synthetic user-message string.

    Returns the inject-string to append to history. Returns None if
    the pause infra isn't available, OR if the user cancels the turn
    while the widget is pending — both cases route the outer loop to
    end the turn cleanly without injecting a synthetic answer.
    """
    from .confirmations import (
        ConfirmationAction,
        ConfirmationRequest,
    )
    from .widget_input import (
        default_inject_message,
        pending_callbacks,
    )

    if getattr(ctx, "is_unattended", False):
        log.warning(
            "WidgetInputPause received on unattended turn (%s) — cannot pause, dropping callback and ending turn",
            ctx.task_mode.value,
        )
        pending_callbacks.pop(signal.tool_call_id, None)
        return None

    request_confirmation = ctx.request_confirmation
    if request_confirmation is None:
        log.warning(
            "WidgetInputPause received but ctx has no request_confirmation — cannot pause, ending turn gracefully"
        )
        # Drop the registered callback so it can't leak across turns.
        pending_callbacks.pop(signal.tool_call_id, None)
        return None

    request = ConfirmationRequest(
        action_type=ConfirmationAction.WIDGET_RESPONSE,
        action_data=signal.widget_payload,
        tool_call_id=signal.tool_call_id,
        timeout=None,  # widget responses have no deadline
    )

    # Race the confirmation await against ctx.cancelled so a "stop turn"
    # click while the widget is pending unblocks the loop. The
    # confirmation infra's await on confirmation_event doesn't observe
    # cancel_event natively.
    cancel_event = ctx.cancelled
    confirm_task = asyncio.create_task(request_confirmation(request))
    response = None
    cancelled_during_pause = False
    try:
        if cancel_event is not None:
            cancel_task = asyncio.create_task(cancel_event.wait())
            done, _pending = await asyncio.wait(
                [confirm_task, cancel_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
            cancel_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await cancel_task
            if confirm_task in done:
                response = confirm_task.result()
            else:
                # Cancel won. Tear down the pause cleanly: cancel the
                # confirm await and clear the pending confirmation in
                # the manager so the archive doesn't keep showing a
                # stale pending widget after the cancelled turn. We
                # use cancel_pending_confirmation rather than
                # respond_to_confirmation because the latter would
                # dispatch the recovery handler and inject a synthetic
                # "user responded with: ..." message — but the user
                # didn't respond, they cancelled.
                cancelled_during_pause = True
                confirm_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await confirm_task
                manager = ctx.manager
                conv_id = ctx.conv_id
                if manager and conv_id:
                    try:
                        await manager.cancel_pending_confirmation(conv_id)
                    except Exception as exc:
                        log.debug("Failed to clear pending widget confirmation on cancel for %s: %s", conv_id, exc)
        else:
            response = await confirm_task
    finally:
        # Always remove the callback entry so a crashed await doesn't
        # leak it across later turns. pop() with a default is a no-op
        # if the entry was already consumed.
        callback = pending_callbacks.pop(signal.tool_call_id, None)

    if cancelled_during_pause or response is None:
        return None

    if callback is not None:
        try:
            return callback(response.data)
        except Exception as exc:
            log.warning("widget on_response callback raised for %s: %s", signal.tool_call_id, exc)
            return default_inject_message(response.data)
    return default_inject_message(response.data)


async def _handle_end_turn_confirm(ctx: "Context", action: EndTurnConfirm) -> bool:
    """Handle an EndTurnConfirm action via the event bus.

    Publishes a confirmation request and waits for the user to click
    Approve or Deny. Returns True if approved, False if denied.
    Uses the same event pattern as request_confirmation in
    tools/confirmation.py.
    """
    from .tools.confirmation import request_confirmation

    result = await request_confirmation(
        ctx,
        tool_name="end_turn_confirm",
        command=action.message or "Review",
        message=action.message,
        approve_label=action.approve_label,
        deny_label=action.deny_label,
    )
    return result.get("approved", False)


def _completion_tokens_per_second(response: dict, duration_ms: float, ttft_ms: float | None) -> float | None:
    """Decode-phase completion rate for one LLM call (#2189).

    Streaming calls divide completion tokens by the decode window
    (``duration_ms - ttft_ms``) so prefill cost lands in ``ttft_ms`` instead of
    dragging the rate down; non-streaming calls (and streaming calls that
    never showed a content chunk) fall back to the full call duration. Returns
    None when there is no meaningful rate: no usage tokens reported, or no
    positive time window to divide by.
    """
    usage = response.get("usage") or {}
    completion_tokens = usage.get("completion_tokens")
    if not completion_tokens:
        return None
    window_ms = duration_ms
    if ttft_ms is not None:
        decode_ms = duration_ms - ttft_ms
        if decode_ms > 0:
            window_ms = decode_ms
    if window_ms <= 0:
        return None
    return completion_tokens / (window_ms / 1000.0)


async def _call_llm_with_events(
    ctx: "Context", config, messages, tools, model_name=None, llm_url=None, llm_model=None, llm_api_key=None
) -> dict:
    """Call the LLM with event publishing for progress tracking.

    Accepts model_name (new path) or llm_url/llm_model/llm_api_key (legacy).
    """
    from .model_catalog import effective_default_model

    llm_kwargs: dict = {}
    if model_name:
        llm_kwargs["model_name"] = model_name
    if llm_url:
        llm_kwargs["llm_url"] = llm_url
    if llm_model:
        llm_kwargs["llm_model"] = llm_model
    if llm_api_key:
        llm_kwargs["llm_api_key"] = llm_api_key
    if ctx.thinking_level:
        # Per-conversation override restored from PersistedTurnState (#2319);
        # wins over ModelConfig.reasoning_effort inside _resolve.
        llm_kwargs["thinking_level"] = ctx.thinking_level

    conv_id = ctx.conv_id or ctx.channel_id
    iteration = ctx._current_iteration
    await ctx.publish("llm_start", iteration=iteration)
    start_time = time.monotonic()
    from .config import resolve_streaming

    # Time-to-first-token (#2189): bracket the first content chunk of a
    # streaming call. The wrapper is always passed (even when the transport
    # set no chunk callback) so TTFT is recorded for callbacks-less streams
    # too; delivery behavior is unchanged — the base callback, if any, still
    # receives every chunk, awaitable or not.
    first_chunk_at: float | None = None
    # Repetition guard (#2436): local MoE models can enter token-repetition
    # loops. One guard per LLM call feeds every text chunk; a trip aborts
    # the stream mid-flight and the looped text is replaced by an explicit
    # notice below so it never reaches history and re-seeds the loop.
    repetition_guard = StreamRepetitionGuard()
    if resolve_streaming(config, ctx.active_model):
        from .llm import call_llm_streaming

        base_on_chunk = ctx.on_stream_chunk

        def on_chunk(chunk_type, data):
            nonlocal first_chunk_at
            if first_chunk_at is None and chunk_type == "text":
                first_chunk_at = time.monotonic()
            if chunk_type == "text":
                repetition_guard.feed(data)  # raises StreamRepetitionAbort on trip
            if base_on_chunk is not None:
                return base_on_chunk(chunk_type, data)

        cancel_event = ctx.cancelled
        try:
            response = await call_llm_streaming(
                config, messages, tools=tools, on_chunk=on_chunk, cancel_event=cancel_event, **llm_kwargs
            )
        except StreamRepetitionAbort:
            # The guard aborted the stream and the provider kept nothing
            # (its partial-output path re-raises when no output was
            # accumulated): serve the neutral notice instead of
            # propagating — the looped text must never reach history.
            response = {
                "content": REPETITION_NOTICE,
                "thinking": None,
                "tool_calls": None,
                "role": "assistant",
                "usage": {},
                "finish_reason": "interrupted",
            }
    else:
        cancel_event = ctx.cancelled
        if cancel_event:
            llm_task = asyncio.create_task(call_llm(config, messages, tools=tools, **llm_kwargs))
            cancel_task = asyncio.create_task(cancel_event.wait())
            done, _ = await asyncio.wait([llm_task, cancel_task], return_when=asyncio.FIRST_COMPLETED)
            cancel_task.cancel()
            if llm_task not in done:
                llm_task.cancel()
                try:
                    await llm_task
                except asyncio.CancelledError:
                    # Expected: the user stopped the turn while the LLM
                    # call was in flight.
                    pass
                except Exception:
                    # An unexpected failure from the LLM task is not a
                    # cancellation — log it with a full traceback instead
                    # of hiding it (#164).
                    log.error("LLM task failed while being cancelled (conv=%s)", conv_id, exc_info=True)
                response = {
                    "content": "",
                    "tool_calls": None,
                    "role": "assistant",
                    "usage": {},
                    "finish_reason": "cancelled",
                }
            else:
                response = llm_task.result()
        else:
            response = await call_llm(config, messages, tools=tools, **llm_kwargs)

    # #2436 — a response that crossed the runaway repetition threshold
    # (streaming guard tripped, or completed text dominated by repetition)
    # is replaced with an explicit error notice. The looped text is
    # dropped so it is never archived into history and re-seeds the loop
    # on retry.
    if repetition_guard.tripped or is_repetition_dominated(response.get("content") or ""):
        log.warning("LLM response aborted: repetition loop detected (conv=%s)", conv_id)
        response = {**response, "content": REPETITION_NOTICE, "tool_calls": None, "finish_reason": "interrupted"}

    duration_ms = (time.monotonic() - start_time) * 1000
    ttft_ms = (first_chunk_at - start_time) * 1000 if first_chunk_at is not None else None
    completion_tps = _completion_tokens_per_second(response, duration_ms, ttft_ms)
    model = model_name or ctx.active_model or effective_default_model(config)
    # #2253 — remember this call's performance so the turn's final
    # assistant row persists it for the web client's reload path. The
    # last call of the turn wins; the websocket forwarder reads the same
    # shape off the llm_end event for the live footer.
    ctx.last_llm_call = {
        "ttft_ms": ttft_ms,
        "completion_tps": completion_tps,
        "model": model,
    }
    # #2283 — carry the call's usage on the event so metrics consumers can
    # split prompt tokens into cached vs uncached per call. None when the
    # provider reported no usage (canceled call, non-streaming without usage).
    call_usage = response.get("usage") or {}
    await ctx.publish(
        "llm_end",
        iteration=iteration,
        content=response.get("content"),
        has_tool_calls=bool(response.get("tool_calls")),
        duration_ms=duration_ms,
        model=model,
        ttft_ms=ttft_ms,
        completion_tps=completion_tps,
        prompt_tokens=call_usage.get("prompt_tokens"),
        cached_tokens=call_usage.get("cached_tokens"),
    )
    return response


# -- Turn setup helpers ---------------------------------------------------------


async def _apply_agent_profile_binding(ctx: "Context", config, binding) -> None:
    """Restore a conversation's persisted agent-profile binding onto ctx (#2300).

    A delegated child's identity (profile, child flag, tool allowlist, model)
    used to live only in ``delegate.py``'s ephemeral ``setup`` closure, so
    turns that arrive without one — a ``session_send`` WAKE, a resume —
    booted the child with the global prompt and full toolset. This applies
    the persisted sidecar on every turn that targets the conversation:

    - ``is_child`` marks the ctx as a child (composer mode, child-gated
      tools).
    - ``agent_profile`` rebinds the specialist profile, switching the
      composer to ``ComposerMode.SPECIALIST`` (profile body + pinned skill
      bodies only — no ``AGENT.md``/``USER.md``). Skipped on CHILD_AGENT
      turns: those arrive through the delegate setup closure, which already
      swapped in the child config; rebinding there would replace the
      config's prompt (specialist prompt + per-task addenda) with the bare
      specialist prompt and drop the addenda.
    - The profile's pinned skills are pre-activated (mirroring the delegate
      closure) so a woken child keeps its skill tools; ``activated`` is
      cleared afterwards because the bodies ride in the specialist prompt,
      and the pinned names are marked ``body_in_prompt`` so the skills
      sidecar's merge cannot make the composer render their bodies twice
      (standalone workbenches persist their pinned skills there, #2301).
    - ``allowed_tools`` (when recorded) restricts the turn to the
      spawn-time resolved set, intersected with any allowlist already on
      ctx — restrictions only ever narrow.
    - ``disallowed_tools`` (plus the default shell deny for a bound
      profile) is applied on every turn and subtracted from the allowlist.
    - ``model`` fills ``active_model`` when nothing else set it.
    """
    from .agents import (  # deferred: circular dep
        SHELL_TOOL_FAMILY,
        load_agent_profile,
        resolve_profile_skills,
        specialist_denied_tools,
    )
    from .tools.skill_tools import SkillActivationResult, activate_skill_internal  # deferred: circular dep

    conv_id = ctx.conv_id or ctx.channel_id
    if binding.is_child:
        ctx.is_child = True

    profile = None
    if binding.agent_profile and ctx.task_mode is not TaskMode.CHILD_AGENT:
        profile = load_agent_profile(config, binding.agent_profile)
        if profile is None:
            log.warning(
                "Conversation %s is bound to agent profile '%s', which no longer resolves — "
                "running the turn without the specialist prompt (tools stay restricted).",
                (conv_id or "?")[:8],
                binding.agent_profile,
            )
        else:
            ctx.agent_profile = profile

    if binding.allowed_tools is not None:
        restricted = set(binding.allowed_tools)
        current = ctx.tools.allowed
        ctx.tools.allowed = restricted if current is None else (current & restricted)

    if binding.model and not ctx.active_model:
        ctx.active_model = binding.model

    denied = set(binding.disallowed_tools)
    if profile is not None:
        # Old sidecars predate ``disallowed_tools``; recompute the default
        # shell deny so a restored specialist cannot regain shell.
        denied |= specialist_denied_tools(profile)
    elif binding.agent_profile:
        # The bound specialist no longer resolves. Fail closed on the shell
        # family rather than trusting a sidecar written before #2523.
        denied |= SHELL_TOOL_FAMILY
    if denied:
        ctx.tools.disallowed = denied | (ctx.tools.disallowed or set())
        if ctx.tools.allowed is not None:
            ctx.tools.allowed -= denied

    if profile is not None:
        # Pre-activate the profile's pinned skills exactly like the delegate
        # setup closure does, so a woken child keeps its skill tools.
        pinned = resolve_profile_skills(config, profile)
        for skill in pinned:
            result = await activate_skill_internal(ctx, skill)
            if isinstance(result, SkillActivationResult):
                log.warning(
                    "agent-profile binding for %s: pinned skill '%s' failed to load: %s",
                    (conv_id or "?")[:8],
                    skill.name,
                    result.text,
                )
        # Keep `activated` empty so the composer doesn't inject the pinned
        # bodies a second time — they ride in the specialist prompt.
        ctx.skills.activated = dict()
        # ...but the skills sidecar (written at session creation for
        # standalone workbenches, #2301) re-merges pinned skills into
        # `activated` on every turn; marking them as already in the prompt
        # keeps the composer's <activated_skills> block from rendering
        # their bodies twice.
        ctx.skills.body_in_prompt.update(skill.name for skill in pinned)


async def _setup_turn_state(ctx: "Context", config, history) -> dict[str, str]:
    """Restore persisted skill/model state and resolve model overrides.

    Handles:
    - Agent-profile binding restoration from sidecar (specialist profile,
      child flag, tool allowlist, model — #2300)
    - Skill restoration from sidecar (persisted activated skills + skill_data)
    - Auto-activation of always-loaded bundled skills
    - Active model restoration from archive
    - Model resolution to LLM config overrides

    Returns model_override dict (may be empty if no override needed).
    """
    from .tools.skill_tools import restore_skills  # deferred: circular dep

    # Restore the conversation's agent-profile binding first (#2300): its
    # tool allowlist must be in place before skill restoration/activation
    # runs, and a woken child's identity drives everything downstream.
    conv_id = ctx.conv_id or ctx.channel_id
    if conv_id:
        binding = read_agent_profile_binding(config, conv_id)
        if binding is not None:
            await _apply_agent_profile_binding(ctx, config, binding)

        # Restore previously-activated skills from the sidecar (survives restarts).
        # Merge with any skills already on ctx (e.g. set by Mattermost in-session state).
        persisted = read_skills_state(config, conv_id)
        existing = ctx.skills.activated
        merged = {**persisted, **existing}
        if merged != existing:
            ctx.skills.activated = merged
        # Restore skill_data (e.g. vault base path) from sidecar
        persisted_data = read_skill_data(config, conv_id)
        existing_data = ctx.skills.data
        ctx.skills.data = {**persisted_data, **existing_data}
    await restore_skills(ctx)

    # Auto-activate always-loaded skills. Trusted tiers (bundled /
    # admin / extra) are eligible; workspace skills already had the
    # always-loaded flag stripped at discovery, so the helper also
    # defends against a workspace skill that somehow slipped through.
    await activate_always_loaded(ctx)

    # Restore active model from archive (scan reverse for last valid model message).
    if not ctx.active_model and conv_id:
        from .archive import read_archive

        for msg in reversed(read_archive(config, conv_id)):
            if msg.get("role") == "model":
                name = msg.get("content", "")
                if name and name in config.model_configs:
                    ctx.active_model = name
                    break

    return _resolve_model_override(ctx, config)


def _resolve_model_override(ctx: "Context", config) -> dict[str, str]:
    """Turn ``ctx.active_model`` into LLM config overrides.

    The ladder is :func:`model_catalog.effective_turn_model` (#1360): the
    active model when it names a ``model_configs`` key, else the effective
    default; an empty result means the LLM call falls through to
    ``config.llm.model``.

    An ``active_model`` that names no key warns rather than silently
    falling back. Model names reach here from several unvalidated sources —
    a schedule's ``model:`` frontmatter, a forked skill's ``model:``,
    ``delegate_task``'s ``model`` argument — and a stale one is otherwise
    indistinguishable from no selection at all (#729: bundled ``dream``/
    ``garden`` carried ``model: strong``, a leftover from the removed effort
    system, and ran on the default model for months without a single log
    line saying so).
    """
    name = effective_turn_model(config, ctx.active_model)

    if ctx.active_model and ctx.active_model not in config.model_configs:
        known = ", ".join(sorted(config.model_configs)) or "(none configured)"
        log.warning(
            "Unknown model %r requested — falling back to %s. Configured model_configs: %s",
            ctx.active_model,
            name or config.llm.model,
            known,
        )

    if not name:
        log.info("Agent turn: model=%s (legacy config.llm)", config.llm.model)
        return {}

    if ctx.active_model and ctx.active_model in config.model_configs:
        log.info("Agent turn: model=%s", name)
    else:
        log.info("Agent turn: model=%s (default)", name)

    return {"model_name": name}


class IterationOutcome:
    """Tagged-union return type from TurnRunner._run_iteration.

    Two variants: _Continue (loop again) and _Final (return this
    ToolResult from the turn). Cancellation collapses into _Final
    since the outer loop treats it identically.
    """


@dataclass(frozen=True)
class _Continue(IterationOutcome):
    """Loop again — used for tool-call iterations, retries, widget
    injection, EndTurnConfirm-approved continuation."""


@dataclass(frozen=True)
class _Final(IterationOutcome):
    """Turn is done; return this ToolResult."""

    result: "ToolResult"


# -- Main agent turn -----------------------------------------------------------


@dataclass
class TurnRunner:
    """Owns the mutable state of a single agent turn.

    State that was local variables in the original run_agent_turn
    becomes fields here. State written through ctx helpers
    (ctx.tokens, ctx.skills, ctx.history) stays on ctx.

    Single-use: do not call run() twice on the same instance.
    """

    ctx: Any
    config: Any
    history: list
    user_message: str
    archive_text: str
    attachments: list[dict] | None

    messages: list = field(default_factory=list)
    prompt_tokens: int = 0
    empty_retries: int = 0
    # Per-turn scratch for CANDIDATE_RESPONSE hooks (retry budget, judge token
    # totals). Core owns the dict; each hook owns one key inside it.
    candidate_state: dict[str, Any] = field(default_factory=dict)
    turn_start_index: int = 0
    turn_initial_history_len: int = 0
    accumulated_text_parts: list[str] = field(default_factory=list)
    recovery_continuations: int = 0
    model_override: dict[str, str] = field(default_factory=dict)
    retrieved_context_text: str = ""
    composed: "ComposedContext | None" = None
    composer: "ContextComposer | None" = None
    # Skills whose bodies are already in this turn's messages. Seeded after the
    # initial compose; activation during tool iterations adds the rest (#2573).
    injected_skill_bodies: set[str] = field(default_factory=set)
    budget: IterationBudget = field(
        default_factory=lambda: IterationBudget(remaining=0),
    )
    loop_breaker: LoopBreaker = field(
        default_factory=lambda: LoopBreaker(LoopBreakerConfig()),
    )
    # Turn-local reactive compaction lowering applied after a
    # context-length-exceeded error (#1099). Transient per turn — the
    # TurnRunner is single-use per conversation turn, so it resets with
    # the runner. Highest precedence in the threshold resolution; beats
    # user- and config-set thresholds so a just-overflowed turn can
    # compact its way out.
    lowered_compaction_threshold: int | None = None

    async def run(self) -> "ToolResult":
        """Process a single user message through the agent loop."""
        self.ctx.history = self.history
        self.turn_initial_history_len = len(self.history)

        if hasattr(self.ctx, "tokens") and self.ctx.tokens is not None:
            self.ctx.tokens.compaction_count_this_turn = 0
            self.ctx.tokens.post_compaction_estimate = None
            self.ctx.tokens.last_compaction_brought_below_threshold = False

        self.model_override = await _setup_turn_state(self.ctx, self.config, self.history)

        try:
            self.ctx.tools.mcp_frozen = False
            reconcile_mcp_tools(self.ctx)
            self.ctx.tools.mcp_frozen = True
            await self._compose()
            # The composer rendered every skill active at turn start.
            self.injected_skill_bodies = set(self.ctx.skills.activated)
            self.prompt_tokens = 0
            self.empty_retries = 0
            self.candidate_state = {}

            self.accumulated_text_parts = []  # text from iterations that also had tool calls
            self.recovery_continuations = 0
            self.budget = IterationBudget(
                remaining=self.config.agent.max_tool_iterations,
            )
            self.loop_breaker = LoopBreaker(self.config.loop_breaker)

            iteration = 0
            while self.budget.consume():
                outcome = await self._run_iteration(iteration)
                if isinstance(outcome, _Final):
                    self._dispatch_turn_settle()
                    return outcome.result
                iteration += 1

            # Budget exhausted — try one grace turn before giving up.
            if self.budget.grace_turn():
                grace_result = await self._run_grace_turn()
                if grace_result is not None:
                    self._dispatch_turn_settle()
                    return grace_result
            final_res = await self._finalize_max_iterations()
            self._dispatch_turn_settle()
            return final_res

        finally:
            self.ctx.tools.mcp_frozen = False
            await self._write_diagnostics()

    def _dispatch_turn_settle(self) -> None:
        """Dispatch ON_TURN_SETTLE event with the turn's transcript slice to registered async listeners as unawaited background tasks."""
        transcript_slice = list(self.history[self.turn_initial_history_len :])
        hooks = self.ctx.get_interceptors(TurnLifecycle.ON_TURN_SETTLE)
        if not hooks:
            return

        event = {
            "type": "on_turn_settle",
            "lifecycle": TurnLifecycle.ON_TURN_SETTLE,
            "ctx": self.ctx,
            "transcript": transcript_slice,
        }

        async def _run_listener(listener):
            try:
                sig = inspect.signature(listener)
                params = list(sig.parameters.values())
                if len(params) == 1:
                    p_name = params[0].name
                    if p_name in ("transcript", "transcript_slice", "slice", "messages"):
                        res = listener(transcript_slice)
                    elif p_name in ("event", "evt", "data"):
                        res = listener(event)
                    elif p_name in ("ctx", "context"):
                        res = listener(self.ctx)
                    else:
                        try:
                            res = listener(transcript_slice)
                        except TypeError:
                            res = listener(event)
                elif len(params) == 2:
                    if params[0].name in ("transcript", "transcript_slice"):
                        res = listener(transcript_slice, self.ctx)
                    else:
                        res = listener(self.ctx, transcript_slice)
                else:
                    res = listener(self.ctx, transcript_slice, event)
                if inspect.iscoroutine(res):
                    await res
            except Exception as e:
                log.warning("ON_TURN_SETTLE listener %s failed: %s", listener, e)

        for hook in hooks:
            asyncio.create_task(_run_listener(hook))

    async def _compose(self) -> None:
        """Build the composed context, archive composer-added messages,
        initialize message-tracking state on self.

        Note: ``skip_vault_retrieval`` is handled directly by the composer,
        not via mode — UNATTENDED/SCHEDULED skip wiki too, which isn't
        always desired when only memory should be skipped.
        """
        composer_mode = _composer_mode_for(self.ctx)

        self.composer = ContextComposer(state=self.ctx.composer)
        self.composed = await self.composer.compose(
            self.ctx,
            self.user_message,
            self.history,
            mode=composer_mode,
            attachments=self.attachments,
        )
        self.messages = self.composed.messages
        self.ctx.messages = self.messages
        self.retrieved_context_text = self.composed.retrieved_context_text

        if self.composed.provenance:
            await self.ctx.publish("turn_provenance", provenance=dict(self.composed.provenance))

        for msg in self.composed.messages_to_archive:
            if self.ctx.task_mode is TaskMode.BACKGROUND_WAKE and msg.get("role") == "user":
                archive_msg: dict = {
                    "role": "wake_trigger",
                    "content": msg.get("content", ""),
                }
                if msg.get("working_memory"):
                    archive_msg["working_memory"] = msg["working_memory"]
                _archive(self.ctx, archive_msg)
            elif self.archive_text and msg.get("role") == "user":
                archive_msg = {"role": "user", "content": self.archive_text}
                if msg.get("attachments"):
                    archive_msg["attachments"] = msg["attachments"]
                if msg.get("working_memory"):
                    archive_msg["working_memory"] = msg["working_memory"]
                _archive(self.ctx, archive_msg)
            else:
                _archive(self.ctx, msg)

        self.turn_start_index = len(self.history)

    def _recompose_after_compaction(self) -> list[dict]:
        """Re-assemble LLM messages and tool list after mid-turn compaction.

        Does not re-archive the user message or epilogue messages, preventing
        duplicate message delivery and duplicate archive rows (#2206).
        """
        from .compaction import estimate_history_tokens
        from .context_pipeline import assemble_provider_history
        from .tools.tool_registry import estimate_tool_tokens

        if self.composer is not None:
            all_tools = self.composer.update_iteration_tools(self.ctx, self.messages)
        else:
            refresh_dynamic_tools(self.ctx)
            all_tools, _, _ = build_tool_list(self.ctx)

        system_msgs = [m for m in self.messages if m.get("role") == "system"]
        llm_history, _ = assemble_provider_history(self.history, self.config, self.ctx, all_tools)
        self.messages = [*system_msgs, *llm_history]
        self.ctx.messages = self.messages
        # Note: Setting turn_start_index to len(self.history) aligns with the
        # post-compaction history boundary where previous turns and prior iterations
        # of this turn up to the compaction point have been compacted into summary (#2206).
        self.turn_start_index = len(self.history)

        if self.composed is not None:
            self.composed.messages = self.messages
            self.composed.tools = all_tools
            self.composed.total_tokens_estimated = estimate_history_tokens(self.messages) + estimate_tool_tokens(
                all_tools
            )

        return all_tools

    def _dispatch_before_llm_call(self, messages: list[dict], tools: list[dict]) -> None:
        """Run synchronous BEFORE_LLM_CALL interceptors for one outgoing request.

        Every LLM request in a turn goes through here — tool-loop iterations,
        the end-turn summary, and the grace call — so observers see the real
        final payload. Async hooks are not supported in this phase.
        """
        for hook in self.ctx.get_interceptors(TurnLifecycle.BEFORE_LLM_CALL):
            try:
                res = hook(self.ctx, messages, tools)
                if inspect.iscoroutine(res):
                    res.close()
                    log.warning(
                        "BEFORE_LLM_CALL interceptor %s returned a coroutine. Async hooks are not supported.", hook
                    )
            except Exception as exc:
                log.exception("BEFORE_LLM_CALL interceptor failed: %s", exc)

    def _estimate_upcoming_request_tokens(self, all_tools: list[dict]) -> int:
        """Estimate the total token count of the upcoming LLM request."""
        from .compaction import estimate_history_tokens
        from .tools.tool_registry import estimate_tool_tokens

        return estimate_history_tokens(self.messages) + estimate_tool_tokens(all_tools)

    async def _run_iteration(self, iteration: int) -> IterationOutcome:
        with _tracer.start_as_current_span("TurnRunner._run_iteration") as span:
            span.set_attribute("iteration", iteration)
            span.set_attribute("conversation.id", self.ctx.conv_id)
            return await self._run_iteration_impl(iteration)

    async def _run_iteration_impl(self, iteration: int) -> IterationOutcome:
        """Run one LLM iteration: cancel-check, tool refresh, deferred-list
        injection, the LLM call, and dispatch to tool-calls or no-tool-calls
        handler. Returns _Continue or _Final."""
        cancelled = _check_cancelled(self.ctx, self.history)
        if cancelled:
            return _Final(result=cancelled)

        log.debug(f"Agent iteration {iteration + 1}")
        self.ctx._current_iteration = iteration + 1

        if self.composer is not None:
            all_tools = self.composer.update_iteration_tools(self.ctx, self.messages)
        else:
            refresh_dynamic_tools(self.ctx)
            all_tools, _, _ = build_tool_list(self.ctx)

        # Pre-flight compaction check before the LLM call (#2200):
        # Prevent runaway turns spanning large tool results from exceeding
        # the context window before compaction is consulted.
        estimated_tokens = self._estimate_upcoming_request_tokens(all_tools)
        if await _maybe_compact(
            self.ctx,
            self.config,
            self.history,
            estimated_tokens,
            lowered=self.lowered_compaction_threshold,
        ):
            all_tools = self._recompose_after_compaction()

        self._dispatch_before_llm_call(self.messages, all_tools)

        try:
            response = await _call_llm_with_events(
                self.ctx,
                self.config,
                self.messages,
                all_tools,
                **self.model_override,
            )
        except Exception as exc:
            if _is_context_length_exceeded(exc):
                log.warning("Context length exceeded during LLM call, forcing compaction.")
                from .extensions.compaction import find_compaction_extension

                policy = find_compaction_extension(self.ctx)
                if policy is None:
                    log.warning("Context length exceeded and the compaction extension is disabled; not recovering")
                else:
                    # Dynamically lower the compaction threshold for this turn
                    # without mutating shared config.
                    lower_threshold = policy.overflow_threshold(
                        self.prompt_tokens,
                        self.composed.total_tokens_estimated if self.composed else 0,
                    )
                    self.config = replace(
                        self.config,
                        compaction=replace(
                            self.config.compaction,
                            max_tokens=lower_threshold,
                        ),
                    )
                    self.ctx.config = self.config
                    # #1099 — record the turn-local lowering so the threshold
                    # resolution prefers it over a configured global
                    # ``compaction.threshold_ratio`` for the rest of this turn.
                    self.lowered_compaction_threshold = lower_threshold

                    await policy.compact(self.ctx, self.history)
                    self._recompose_after_compaction()
                    return _Continue()
            # Bounded recovery policy (#1144): after a non-context-length LLM
            # failure, choose retry / continue / stop from the turn's recovery
            # state instead of blindly re-issuing a request whose output may
            # already be committed.
            action = decide_recovery_retry(
                RecoveryState(
                    phase="partial_text" if self.accumulated_text_parts else "pre_output",
                    committed_output=bool(self.accumulated_text_parts),
                    retry_exhausted=isinstance(exc, LLMRetryExhaustedError),
                ),
                cancelled=bool(self.ctx.cancelled and self.ctx.cancelled.is_set()),
            )
            # Surface the bounded recovery decision so transports / diagnostics
            # can see what the policy chose (#1144).
            await self.ctx.publish(
                "recovery_decision",
                action=action,
                phase="partial_text" if self.accumulated_text_parts else "pre_output",
                committed_output=bool(self.accumulated_text_parts),
                retry_exhausted=isinstance(exc, LLMRetryExhaustedError),
            )
            if action == RECOVERY_STOP:
                # A cancel that raced the failed call keeps the existing #491
                # cancellation path rather than writing an error transcript
                # row for a turn the user deliberately stopped.
                cancelled = _check_cancelled(self.ctx, self.history)
                if cancelled is not None:
                    return _Final(result=cancelled)
                summary = _llm_failure_summary(exc)
                log.warning("Agent recovery stopping after LLM failure: %s", exc)
                note = f"[error: agent recovery stopped after LLM failure: {summary}]"
                return _Final(
                    result=await self._finalize_with_note(
                        note,
                        termination_reason=TerminationReason.ERROR,
                        is_error=True,
                    )
                )
            if action == RECOVERY_CONTINUE:
                # Partial text committed — persist it once, then resume from it
                # (bounded continuation; never a blind replay of a request whose
                # output may already be committed).
                if self.recovery_continuations >= MAX_RECOVERY_CONTINUATIONS:
                    summary = _llm_failure_summary(exc)
                    log.warning(
                        "Agent recovery continuation budget exhausted (%d) after LLM failure: %s",
                        self.recovery_continuations,
                        exc,
                    )
                    note = f"[error: agent recovery continuation budget exhausted after LLM failure: {summary}]"
                    return _Final(
                        result=await self._finalize_with_note(
                            note,
                            termination_reason=TerminationReason.ERROR,
                            is_error=True,
                        )
                    )
                self.recovery_continuations += 1
                partial_text = "".join(self.accumulated_text_parts)
                if partial_text:
                    partial_assistant = {"role": "assistant", "content": partial_text}
                    self.history.append(partial_assistant)
                    self.messages.append(partial_assistant)
                    _archive(self.ctx, partial_assistant)
                return _Continue()
            # RECOVERY_RETRY (pre-output, nothing committed) preserves the
            # turn's error-settle semantics: provider-side retries already bound
            # the transient attempts, so a residual failure settles the turn as
            # an error rather than looping here.
            raise

        usage = response.get("usage")
        if usage:
            prompt_tokens = usage.get("prompt_tokens", 0)
            completion_tokens = usage.get("completion_tokens", 0)
            cached_tokens = usage.get("cached_tokens", 0)
            self.ctx.tokens.total_prompt += prompt_tokens
            self.ctx.tokens.total_completion += completion_tokens
            self.ctx.tokens.last_prompt = prompt_tokens
            # #1054 — real usage from this call supersedes any
            # post-compaction estimate cached earlier in the turn (e.g. by
            # the reactive-overflow path); clear it so the meter
            # (message_complete context_usage) tracks last_prompt again.
            # A call that records no usage leaves the estimate as fallback.
            self.ctx.tokens.last_compaction_estimate = None
            self.ctx.tokens.total_cached_prompt += cached_tokens
            self.ctx.tokens.last_cached_prompt = cached_tokens
            # #2283 — first-vs-repeat call split: the first usage-carrying
            # call of the turn pays the fixed-prefix rent; repeat calls in a
            # multi-step tool-calling turn mostly ride the provider cache.
            tokens = self.ctx.tokens
            if tokens.llm_calls_recorded == 0:
                tokens.first_call_prompt = prompt_tokens
                tokens.first_call_cached_prompt = cached_tokens
            else:
                tokens.repeat_call_prompt += prompt_tokens
                tokens.repeat_call_cached_prompt += cached_tokens
            tokens.llm_calls_recorded += 1
            self.prompt_tokens = prompt_tokens
            log.debug(
                "Turn token usage: prompt=%s, cached=%s, completion=%s", prompt_tokens, cached_tokens, completion_tokens
            )
            # composer is set by _compose() before the loop; guard is for the type checker
            if self.composer is not None:
                self.composer.record_actuals(prompt_tokens, completion_tokens, cached_tokens)

        cancelled = _check_cancelled(self.ctx, self.history, response)
        if cancelled:
            return _Final(result=cancelled)

        tool_calls = response.get("tool_calls")
        if tool_calls:
            return await self._handle_tool_calls(response, tool_calls)

        return await self._handle_no_tool_calls(response)

    async def _handle_tool_calls(
        self,
        response: dict,
        tool_calls: list,
    ) -> IterationOutcome:
        """Append assistant tool-call message, execute tools, dispatch
        on end-turn signals (widget pause, EndTurnConfirm, end_turn=True).

        Returns _Continue to loop again, or _Final(result) to end the turn.
        """
        iter_content = response.get("content")
        iter_thinking = response.get("thinking")
        assistant_msg = assistant_message(response)
        self.history.append(assistant_msg)
        self.messages.append(assistant_msg)
        _archive(self.ctx, assistant_msg)

        if iter_content or iter_thinking:
            if iter_content:
                self.accumulated_text_parts.append(iter_content)
            await self.ctx.publish("text_before_tools", text=iter_content or "", thinking=iter_thinking)

        finish_reason = response.get("finish_reason")
        if finish_reason == "length" or finish_reason in ("error", "interrupted"):
            log.warning(
                "LLM response finish_reason is %r; rejecting %d tool call(s)",
                finish_reason,
                len(tool_calls),
            )
            if finish_reason == "length":
                error_text = (
                    "[error: tool call was not executed because the model response was "
                    "truncated at the token limit. Please reissue the call.]"
                )
            else:
                error_text = (
                    f"[error: tool call was not executed because the model response was "
                    f"interrupted ({finish_reason}). Please reissue the call.]"
                )

            for tc in tool_calls:
                call_id = tc.get("id", "")
                tool_msg = {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": error_text,
                }
                self.history.append(tool_msg)
                self.messages.append(tool_msg)
                _archive(self.ctx, tool_msg)

            return _Continue()

        cancelled, end_turn_signal = await execute_tool_calls(
            self.ctx,
            tool_calls,
            self.history,
            self.messages,
        )
        if cancelled:
            return _Final(result=cancelled)

        # Scoped reminders (#1127): a `remind` rule matches during dispatch and
        # queues a hit on the ctx. Inject after the batch so the messages land
        # behind their tool results, and append to self.messages only — never
        # archived, so restore_history can never resurrect one.
        self._inject_scoped_reminders()
        self._inject_activated_skill_bodies()

        if self.ctx.steer_event and self.ctx.steer_event.is_set():
            log.info("Agent loop interrupted by steering message")
            return _Final(result=self._steering_interrupt_result())

        if isinstance(end_turn_signal, WidgetInputPause):
            inject_content = await _handle_widget_input_pause(
                self.ctx,
                end_turn_signal,
            )
            if inject_content is None:
                end_turn_signal = True
            else:
                synthetic = {
                    "role": "user",
                    "source": "widget_response",
                    "content": inject_content,
                }
                self.history.append(synthetic)
                self.messages.append(synthetic)
                _archive(self.ctx, synthetic)
                return _Continue()

        confirm_denied = False
        if isinstance(end_turn_signal, EndTurnConfirm):
            log.info("EndTurnConfirm — making presentation LLM call before confirmation")
            self._dispatch_before_llm_call(self.messages, [])
            present_response = await _call_llm_with_events(
                self.ctx,
                self.config,
                self.messages,
                [],
                **self.model_override,
            )
            cancelled = _check_cancelled(self.ctx, self.history, present_response)
            if cancelled:
                return _Final(result=cancelled)
            present_content = present_response.get("content") or ""
            present_msg = assistant_message(present_response, present_content)
            self.history.append(present_msg)
            self.messages.append(present_msg)
            _archive(self.ctx, present_msg)

            log.info("EndTurnConfirm — requesting confirmation")
            approved = await _handle_end_turn_confirm(self.ctx, end_turn_signal)
            if approved:
                log.info("EndTurnConfirm approved — continuing agent loop")
                if end_turn_signal.on_approve:
                    if asyncio.iscoroutinefunction(end_turn_signal.on_approve):
                        await end_turn_signal.on_approve()
                    else:
                        end_turn_signal.on_approve()
                note = f"[User approved: {end_turn_signal.message or 'review'}]"
                self.history.append({"role": "user", "content": note})
                self.messages.append({"role": "user", "content": note})
                return _Continue()
            else:
                log.info("EndTurnConfirm denied — ending turn")
                if end_turn_signal.on_deny:
                    if asyncio.iscoroutinefunction(end_turn_signal.on_deny):
                        await end_turn_signal.on_deny()
                    else:
                        end_turn_signal.on_deny()
                deny_label = end_turn_signal.deny_label or "denied"
                note = f"[User selected '{deny_label}'. Ask what they'd like changed.]"
                self.history.append({"role": "user", "content": note})
                self.messages.append({"role": "user", "content": note})
                end_turn_signal = True
                confirm_denied = True

        if end_turn_signal:
            log.info("Tool signalled end_turn — making final no-tools LLM call")
            final_messages = list(self.messages)
            if not confirm_denied:
                final_messages.append(
                    {
                        "role": "user",
                        "content": "Please provide a concise summary of what was accomplished, any relevant results, and any outstanding input.",
                    }
                )
            self._dispatch_before_llm_call(final_messages, [])
            final_response = await _call_llm_with_events(
                self.ctx,
                self.config,
                final_messages,
                [],
                **self.model_override,
            )
            cancelled = _check_cancelled(self.ctx, self.history, final_response)
            if cancelled:
                return _Final(result=cancelled)
            content = final_response.get("content") or ""
            final_msg = assistant_message(final_response, content)
            self.history.append(final_msg)
            _archive(self.ctx, final_msg)

            return _Final(result=self._extract_workspace_media(content))

        # Loop-breaker: only checked on the normal continue path — a genuine
        # end-turn signal (widget pause / EndTurnConfirm / end_turn=True)
        # already returned above and takes precedence over the breaker.
        # Gated on `enabled` so a disabled breaker is a true no-op — nothing
        # is extracted or recorded, not just the verdict skipped.
        if self.loop_breaker.enabled:
            sigs = extract_call_signatures(tool_calls, self.messages)
            self.loop_breaker.record(sigs)
            verdict = self.loop_breaker.verdict()
            if verdict is LoopVerdict.NUDGE:
                # Role "user", not "system": models weight user-role directives
                # more heavily than system-role for mid-turn corrections, and a
                # weakly-followed "STOP and diagnose" defeats the point of the
                # nudge. Matches _run_grace_turn's deliberate user-role choice.
                #
                # But user-role means the model reads this as the human
                # speaking. In the session behind #675 it opened its next
                # message with "You're right. I was stuck in a loop" —
                # apologizing for a correction the user never made, then
                # carrying that fabricated exchange forward as context. So the
                # text disclaims authorship explicitly rather than relying on
                # the "[loop-breaker]" prefix, which reads as a label on a
                # human's message rather than as the sender (#680).
                #
                # Ephemeral — appended to self.messages only, never archived or
                # added to self.history. Archiving would re-surface it via
                # restore_history on a restart/reload (role "user" is equally an
                # LLM role that gets resurrected), permanently polluting context
                # on all later turns.
                off = self.loop_breaker.offense()
                if off.error_text:
                    diagnosis = (
                        f" The failure each time: {off.error_text}. Work out WHY it "
                        "fails before trying it again: read the actual error text, "
                        "re-check the contract/interface you are calling against, and "
                        "make your next action one that gathers evidence rather than "
                        "one that retries the same edit."
                    )
                elif off.repeated_calls_succeeded:
                    # #2481: the repeated calls succeeded. Failure-shaped
                    # silence reads as lost evidence ("the error wasn't
                    # captured"), and an agent told "no progress" with no
                    # error keeps re-issuing a call that works, because from
                    # its point of view it does. Say outright that they
                    # succeeded and what would actually change the outcome.
                    diagnosis = (
                        " Those calls succeeded — repeating them cannot produce a "
                        "different result, because the call signature is identical. "
                        "If something needed to change between attempts, the "
                        "arguments must change. Make your next action one that "
                        "gathers evidence or changes the arguments, rather than one "
                        "that retries the same call."
                    )
                else:
                    diagnosis = (
                        " Work out why it isn't working before trying it again: "
                        "re-check the contract/interface you are calling against, "
                        "and make your next action one that gathers evidence rather "
                        "than one that retries the same edit."
                    )
                nudge = {
                    "role": "user",
                    "content": (
                        "[loop-breaker] Automated diagnostic from the agent "
                        "runtime — the user did not send this, so do not "
                        "respond to it as if they had. "
                        f"You {off.reason} without progress. "
                        "STOP repeating that move."
                        f"{diagnosis}"
                    ),
                }
                self.messages.append(nudge)
                await self.ctx.publish("loop_breaker", action="nudge", reason=off.reason, signal=off.signal)
            elif verdict is LoopVerdict.REDIRECT:
                # Second trip: the nudge was ignored and the agent re-offended.
                # Same ephemerality and attribution rules as the nudge above —
                # user-role for directive weight, explicit non-authorship so the
                # model does not confabulate agreement (#680), appended to
                # self.messages only so restore_history can never resurrect it.
                #
                # "Do not call X again" is prose, not a mechanical block: the
                # tool stays in the tool list. Enforcement comes from the
                # ladder — re-issuing the forbidden call is exactly the fresh
                # offense that advances this rung to STOP (#707).
                off = self.loop_breaker.offense()
                specifics = ""
                if off.error_text:
                    specifics += f" The error every time: {off.error_text}."
                elif off.repeated_calls_succeeded:
                    # #2481: on a successful repeat the absence of an error
                    # clause reads as lost evidence; say the calls succeeded
                    # instead of leaving failure-shaped silence.
                    specifics += " Those calls succeeded — repeating them cannot change the result."
                if off.args_text:
                    specifics += f" The arguments every time: {off.args_text}."
                if off.tool_name:
                    specifics += f" Do NOT call {off.tool_name} with those arguments again this turn."
                redirect = {
                    "role": "user",
                    "content": (
                        "[loop-breaker] Second automated diagnostic from the "
                        "agent runtime — again, the user did not send this. "
                        "You were already told to stop and you "
                        f"{off.reason} anyway.{specifics} "
                        "Stop acting and diagnose. Reply with, in this order: "
                        "(1) your single best hypothesis for the root cause, "
                        "stated as a claim that could turn out wrong; (2) the "
                        "one observation that would confirm or kill it; "
                        "(3) exactly one read-only action — read a file, "
                        "search, check a log — that fetches that observation. "
                        "Take that one action and nothing else."
                    ),
                }
                self.messages.append(redirect)
                await self.ctx.publish("loop_breaker", action="redirect", reason=off.reason, signal=off.signal)
            elif verdict is LoopVerdict.STOP:
                off = self.loop_breaker.offense()
                await self.ctx.publish("loop_breaker", action="stop", reason=off.reason, signal=off.signal)
                return _Final(result=await self._finalize_loop_break())

        return _Continue()

    async def _handle_no_tool_calls(self, response: dict) -> IterationOutcome:
        """Process a no-tool-calls LLM response. Handles empty-retry, the
        candidate-response hooks (reflection and friends), archival of the
        delivered text, and compaction. Returns _Continue (retry) or
        _Final(result) (deliver response)."""
        content = response.get("content") or ""
        # If cancellation fired mid-stream and the provider returned an
        # empty body, don't archive an empty assistant message — the
        # cancel propagates to the manager which writes the canonical
        # marker (plus any partial accumulated server-side). Issue #491.
        if not content and self.ctx.cancelled and self.ctx.cancelled.is_set():
            _note_cancel_observed(self.ctx)
            return _Final(result=ToolResult(text=""))
        if not content:
            if self.empty_retries < 1:
                self.empty_retries += 1
                # Empty response — refund the iteration so the retry doesn't
                # eat budget (the LLM produced nothing usable).
                self.budget.refund()
                log.warning("LLM returned empty response, retrying")
                return _Continue()
            # A second unusable completion is a terminal LLM failure, not a
            # normal empty answer. Archive an explicit error row (visible on
            # live delivery and reload) and name the provider's finish_reason
            # instead of persisting a blank assistant row (#2336).
            finish_reason = response.get("finish_reason")
            reason = f" (finish_reason: {finish_reason})" if finish_reason else ""
            log.warning("LLM returned empty content with no tool calls (after retry)%s", reason)
            note = f"[error: LLM returned no usable output after retry{reason}. Please retry or switch models.]"
            return _Final(
                result=await self._finalize_with_note(
                    note,
                    termination_reason=TerminationReason.ERROR,
                    is_error=True,
                )
            )

        candidate = CandidateResponse(
            content=content,
            history=self.history,
            turn_start_index=self.turn_start_index,
            accumulated_text_parts=self.accumulated_text_parts,
            user_message=self.user_message,
            attachments=self.attachments or [],
            retrieved_context_text=self.retrieved_context_text,
            state=self.candidate_state,
        )
        verdict = await dispatch_candidate_response(self.ctx, candidate)
        archive_messages: tuple[dict, ...] = ()
        if verdict is not None:
            if verdict.reject:
                # The critic wants another iteration: persist the rejected
                # candidate and the critique so the retry continues from them.
                rejected_msg = assistant_message(response, content)
                self.history.append(rejected_msg)
                self.messages.append(rejected_msg)
                _archive(self.ctx, rejected_msg)
                for msg in verdict.retry_messages:
                    self.history.append(msg)
                    self.messages.append(msg)
                    _archive(self.ctx, msg)
                return _Continue()
            if verdict.text is not None:
                content = verdict.text
            archive_messages = verdict.archive_messages

        result = self._extract_workspace_media(content, thinking=response.get("thinking"))
        final_msg = self._final_assistant_message(response, content, result)
        self._attach_turn_provenance(final_msg)
        self.history.append(final_msg)
        _archive(self.ctx, final_msg)
        for msg in archive_messages:
            _archive(self.ctx, msg)

        await _maybe_compact(
            self.ctx,
            self.config,
            self.history,
            self.prompt_tokens,
            lowered=self.lowered_compaction_threshold,
        )
        return _Final(result=result)

    def _attach_turn_provenance(self, msg: dict) -> dict:
        """Attach this turn's passive context provenance to a delivered assistant row.

        The composer keeps the provenance payload from the latest PRE_COMPOSE
        pass; the archive row carries it so ``conv_history`` can render the
        same capsule row as the live ``turn_provenance`` frame (#1563). The
        legacy atomic fact list stays alongside it for older rows and
        transports (#1514). Turns with no provenance add nothing, so history
        stays uncluttered.
        """
        facts = list(self.composed.recalled_facts) if self.composed is not None else []
        if facts:
            msg["recalled_facts"] = facts
        provenance = dict(self.composed.provenance) if self.composed is not None else {}
        if provenance:
            msg["provenance"] = provenance
        return msg

    async def _run_grace_turn(self) -> "ToolResult | None":
        """One-shot final LLM call after budget exhaustion. Appends a
        directive user-role nudge, calls the LLM with tools=[], archives
        the result. (User-role chosen over system-role because models
        weight user messages more heavily mid-turn — matches the
        reflection-critique pattern.)

        Returns the final ToolResult on success, or None on exception so the
        caller falls back to ``_finalize_max_iterations`` (always-something
        contract — the user never sees a turn that produces no output)."""
        log.info("Iteration budget exhausted — making grace-turn LLM call")
        # Bump _current_iteration so llm_start/llm_end events for the grace
        # call don't reuse the last tool-enabled iteration's number — event
        # consumers (UI iteration counters, diagnostics) key off this.
        self.ctx._current_iteration += 1
        # User-role nudge (models weight user-role > system in mid-turn
        # context, matching the reflection critique pattern). Directive
        # phrasing — without "STOP" / "Do not continue", models keep trying
        # to do the original task and bail mid-stream when they realize they
        # can't call a tool.
        # A child's audience is its parent, not a user. A child that simply
        # ran out of budget should hand off what it established, not
        # apologize (#1828).
        is_child = self.ctx.is_child or self.ctx.task_mode == TaskMode.CHILD_AGENT
        if is_child:
            instruction = (
                "[iteration_limit] You have reached your tool iteration "
                "budget. STOP. No more tool calls are available. Do not "
                "apologize; your parent agent needs the value you gathered. "
                "Reply with a structured handoff: (1) findings — the concrete "
                "results you established, each with its source; (2) unresolved "
                "— what remains open; (3) next_action — the single next step a "
                "successor should take."
            )
        else:
            instruction = (
                "[iteration_limit] You have reached your tool iteration "
                "budget. STOP. Do not continue the task you were given — "
                "no more tool calls are available. Reply with a brief "
                "closing message (1-3 sentences) that summarizes what you "
                "accomplished so far and tells the user you've hit your "
                "iteration limit."
            )
        grace_note = {"role": "user", "content": instruction}
        self.messages.append(grace_note)
        try:
            self._dispatch_before_llm_call(self.messages, [])
            response = await _call_llm_with_events(
                self.ctx,
                self.config,
                self.messages,
                [],
                **self.model_override,
            )
        except Exception as exc:
            log.warning(
                f"Grace-turn LLM call failed: {exc!r} — falling back to notice",
            )
            return None

        cancelled = _check_cancelled(self.ctx, self.history, response)
        if cancelled:
            return cancelled

        content = response.get("content") or ""
        if not content:
            # Grace turn produced no usable output — fall back to the notice
            # path so the user always sees *something* (always-something
            # contract). _finalize_max_iterations will archive the notice.
            log.warning("Grace-turn LLM call returned empty content — falling back to notice")
            return None
        result = self._extract_workspace_media(content)
        final_msg = self._final_assistant_message(response, content, result)
        self._attach_turn_provenance(final_msg)
        self.history.append(final_msg)
        _archive(self.ctx, final_msg)
        await _maybe_compact(
            self.ctx,
            self.config,
            self.history,
            self.prompt_tokens,
            lowered=self.lowered_compaction_threshold,
        )
        return result

    def _steering_interrupt_result(self) -> "ToolResult":
        """End a steering-interrupted turn without repeating the turn.

        Every iteration's preamble was already published as
        `text_before_tools` — rendered live by Mattermost and the web UI — and
        archived by `_handle_tool_calls`. Delivering the accumulated join here
        recapitulated the whole turn as one final assistant bubble (#1798).
        The watched/unwatched predicate matches `_finalize_with_note`: a child
        agent, unattended system, or scheduled turn has no live subscriber, so
        the join is its only channel for the work done before the interrupt.
        """
        if self.ctx.is_child or self.ctx.task_mode in UNWATCHED_TASK_MODES:
            return ToolResult(text="\n\n".join(self.accumulated_text_parts))
        return ToolResult(text="")

    async def _finalize_max_iterations(self) -> "ToolResult":
        """Hit max iterations without a final response. Always archives only
        the notice; delivers the notice alone for turns with a live subscriber
        (the accumulated text was already rendered live by the transport) or
        the accumulated text plus the notice for unwatched turns (child /
        unattended system / scheduled, which have no other way to surface it).
        See _finalize_with_note."""
        limit_note = (
            f"\n\n[Agent reached max tool iterations "
            f"({self.config.agent.max_tool_iterations}) without a final response]"
        )
        return await self._finalize_with_note(limit_note, termination_reason=TerminationReason.MAX_ITERATIONS)

    async def _finalize_loop_break(self) -> "ToolResult":
        """Loop-breaker hard-stop: end the turn with what was tried, what
        failed, and what would unblock it. This is the message the user reads
        when they come back, so it is a handoff rather than a bare notice.

        The headline states the signal that fired, not a fixed noun (#2481):
        a repeat trip whose calls all succeeded must not read "repeated
        failures" — the wording sent the reader hunting a fault that did not
        exist. On that path the load-bearing fact is that the calls succeeded,
        so the message says so outright instead of leaving a clause-shaped
        hole where an error would have been."""
        off = self.loop_breaker.offense()
        if off.repeated_calls_succeeded:
            parts = [
                f"\n\n[loop-breaker] Stopped: repeated identical calls — you "
                f"{off.reason}. Those calls did not fail: repeating them cannot "
                f"produce a different result, because the call signature is "
                f"identical. If something needed to change between attempts, "
                f"the arguments must change."
            ]
            closing = (
                "\n\nI stopped rather than retry again. Every identical call "
                "succeeded, so another repeat cannot move this forward — tell "
                "me what should be different (the arguments, the target, or a "
                "different approach) and I'll pick it up."
            )
        else:
            noun = "errors" if off.signal == "error_surge" else "failures"
            parts = [f"\n\n[loop-breaker] Stopped after repeated {noun}: you {off.reason} without progress."]
            if off.error_text:
                parts.append(f" The error each time: {off.error_text}")
            closing = (
                "\n\nI stopped rather than retry again. To move this forward I "
                "need either a look at the real failure (the logs or config for "
                "that call) or a different approach — tell me which and I'll "
                "pick it up."
            )
        parts.append(closing)
        return await self._finalize_with_note("".join(parts), termination_reason=TerminationReason.LOOP_BREAKER)

    async def _finalize_with_note(
        self,
        note: str,
        termination_reason: TerminationReason | None = None,
        *,
        is_error: bool = False,
    ) -> "ToolResult":
        """End an abnormally-terminated turn (iteration limit / loop-breaker /
        LLM failure) by archiving only `note`, but choosing what to *deliver*
        based on whether anyone is watching this turn live.

        Every iteration's preamble was already published as
        `text_before_tools` — rendered live by Mattermost
        (mattermost_display.on_text_complete) and the web UI
        (websocket.py) —
        and archived as it was emitted (see _handle_tool_calls). For a turn
        someone is watching, re-joining the accumulated preambles into the
        delivered text duplicated the entire turn: invisible on a
        one-preamble turn, a wall of repeated text on a long thrash, which is
        exactly when the transcript most needs to be readable. #675 removed
        the join from the archive and left it in the delivered text; #707
        removes it from delivery too. The normal end-of-turn path delivers
        only its final content, so this now matches it.

        The real predicate is "did anyone see the preambles live", not
        "is this a child". Three shapes of turn have no live subscriber:

        - a child agent (`ctx.is_child`, set by delegate.py and
          compaction/__init__.py's memory sweep) — the parent LLM never subscribes to
          the event bus, so `ToolResult.text` (routed back through
          delegate.py's `run_child_turn` / workflow `subagent`) is its *only*
          channel for the child's work;
        - unattended system and scheduled turns (`ctx.task_mode`, see
          `UNWATCHED_TASK_MODES`) — they run on synthetic conv_ids no
          transport subscribed to, yet their `ToolResult.text` is parsed
          (sentinels.py's `is_heartbeat_ok`) and shown to the user
          afterwards (schedules.py).

        Dropping the join for any of those silently loses everything the turn
        accumulated before hitting the wall. Children also run with
        `skip_reflection=True` (delegate.py), so the "`accumulated_text_parts`
        still feeds the reflection judge" argument for keeping the field
        populated doesn't give the parent a second chance to see it either —
        the join is the only way. Background wakes are NOT in this set: they
        fire on the user's real conversation, which does have a live
        subscriber.

        So: watched turns deliver note-only; unwatched turns deliver the
        note followed by the accumulated join. Archiving is unaffected
        either way — only `note` is ever appended to history/archive.

        Note comes FIRST in the unwatched join, not last. sentinels.py's
        `is_heartbeat_ok` and its background-wake counterpart only look at
        the first 300 characters of `ToolResult.text`, and polling.py tells
        the agent to say "HEARTBEAT_OK" when there's nothing to report — a
        plausible substring of a mid-turn preamble on an unattended/scheduled
        turn. If the accumulated preambles came first, a preamble mentioning
        the sentinel would land inside that 300-char window and the
        abnormal-termination note (which should have been the visible
        signal) gets buried after it, silently suppressing the loop-breaker
        alert. Putting the note first instead means an abnormally-terminated
        turn's own text occupies the front of the window. Don't move this
        back for "readability" — it's the fix for that failure mode.

        Two later changes made this ordering belt-and-braces rather than the
        sole defence: #710 makes `is_heartbeat_ok` return False outright when
        the response carries an abnormal-termination marker anywhere, and #450
        start-anchored the sentinels (`sentinels.response_starts_with_sentinel`)
        so a mid-response mention no longer matches at all. Keep the ordering
        anyway: it costs nothing, and it keeps the abnormal-termination note
        where a reader looks first.
        """
        note = note.strip()
        if self.ctx.is_child or self.ctx.task_mode in UNWATCHED_TASK_MODES:
            accumulated = "\n\n".join(self.accumulated_text_parts)
            delivered = note + "\n\n" + accumulated if accumulated else note
        else:
            delivered = note
        final_msg: dict[str, object] = {"role": "assistant", "content": note}
        if is_error:
            final_msg["is_error"] = True
        self._attach_turn_provenance(final_msg)
        self.history.append(final_msg)
        _archive(self.ctx, final_msg)
        await _maybe_compact(
            self.ctx,
            self.config,
            self.history,
            self.prompt_tokens,
            lowered=self.lowered_compaction_threshold,
        )
        return ToolResult(text=delivered, termination_reason=termination_reason)

    def _final_assistant_message(self, response: dict, content: str, result: "ToolResult") -> dict:
        """Build the archived final assistant row, marking a silent wake once.

        The archive is the transcript of record: replay must not re-derive
        suppression from text (#1852). For a wake turn that the live path will
        suppress, strip the sentinel and persist ``suppress_user_message`` so a
        re-render reads the decision instead of the marker. The returned
        ``ToolResult`` keeps the raw text for the manager's live suppression.

        A turn carrying session-messaging metadata also records who sent the
        message (#2286). Without it a delivered peer message is indistinguish-
        able on the transcript from anonymous housekeeping — the failure that
        made a correctly-handled delivery read as a silent drop.
        """
        silent_body = None
        if self.ctx.task_mode is TaskMode.BACKGROUND_WAKE and result.termination_reason is None:
            silent_body = silent_wake_body(result.text)
        final_msg = assistant_message(response, silent_body if silent_body is not None else content)
        if silent_body is not None:
            final_msg["suppress_user_message"] = True
        citations = response.get("citations")
        if citations:
            final_msg["citations"] = [dict(citation) for citation in citations]
            result.citations = list(final_msg["citations"])
        self._attach_source_attribution(final_msg)
        return final_msg

    def _attach_source_attribution(self, final_msg: dict) -> None:
        """Copy session-messaging sender fields onto an archived row (#2286).

        Mirrors the keys the note-mode message dict already carries
        (``tools/session_tools.py``), so the web client attributes both
        delivery modes through the same ``source`` / ``source_conv_id`` /
        ``source_title`` properties. No-op for turns without the metadata —
        an unattended system or background wake must not gain a fabricated sender.
        """
        meta = getattr(self.ctx, "turn_metadata", None) or {}
        source_conv_id = meta.get("source_conv_id")
        if not source_conv_id:
            return
        final_msg["source"] = "session_wake"
        final_msg["source_conv_id"] = source_conv_id
        final_msg["source_title"] = meta.get("source_title") or ""

    def _extract_workspace_media(self, content: str, thinking: str | None = None) -> "ToolResult":
        """Extract workspace:// refs only for channels that need it.

        Mattermost strips refs and uploads files; web/terminal render them
        in-place. Returns ToolResult with media when extraction applies,
        otherwise just text.
        """
        termination_reason = (
            TerminationReason.SKILL_ACTIVATION_FAILED
            if self.ctx.skills.activation_denials and self.ctx.is_unattended
            else None
        )
        handler = self.ctx.media_handler
        should_extract = handler is None or handler.strips_workspace_refs
        # Carry the turn's structured heartbeat verdict (#553) onto the final
        # result so sentinels.is_heartbeat_ok can read it instead of parsing
        # text. None when heartbeat_status was never called, leaving the
        # legacy text path untouched.
        heartbeat_data = heartbeat_result_data(self.ctx)
        if should_extract:
            cleaned_text, workspace_media = extract_workspace_media(
                content or "",
                self.config.workspace_path,
            )
            if workspace_media:
                return ToolResult(
                    text=cleaned_text,
                    media=workspace_media,
                    termination_reason=termination_reason,
                    thinking=thinking,
                    data=heartbeat_data,
                )
        return ToolResult(
            text=content or "", termination_reason=termination_reason, thinking=thinking, data=heartbeat_data
        )

    def _inject_scoped_reminders(self) -> None:
        """Drain queued reminder hits into the LLM-facing message list only.

        Ephemeral by design (#1127): the same reasoning as the loop-breaker
        nudge — a user-role message in the archive would be re-read by
        restore_history on restart and pollute every later turn. The hits were
        budget-checked in `reminders.check`, so this only formats and appends.
        """
        hits = self.ctx.reminder_hits
        if not hits:
            return
        # Rebind rather than clear: tool-call forks keep a reference to the old
        # list, and they are all done by the time this runs.
        self.ctx.reminder_hits = []
        for hit in hits:
            self.messages.append(reminder_message(hit))

    def _inject_activated_skill_bodies(self) -> None:
        """Add bodies of skills activated during this turn's tool iterations.

        The composer runs once at turn start, so a mid-turn `activate_skill`
        otherwise leaves the model without the body until the next user turn
        (#2573). Append to the LLM-facing list only; the block is re-rendered by
        the composer next turn and is never archived (#1823).
        """
        new = set(self.ctx.skills.activated) - self.injected_skill_bodies
        if not new:
            return
        self.injected_skill_bodies |= new
        rendered = render_activated_skills(self.ctx, only=new)
        if rendered is None:
            return
        self.messages.append(rendered[0])
        log.info("Injected activated skill bodies mid-turn: %s", ", ".join(sorted(new)))

    async def _write_diagnostics(self) -> None:
        """Persist context diagnostics + skill state on any turn-exit path.

        Fail-open: any failure logs at DEBUG and is swallowed so the
        finally block never raises through to callers.
        """
        conv_id = self.ctx.conv_id or self.ctx.channel_id

        if self.composed is not None and self.composer is not None and conv_id:
            try:
                from .context_sidecars import write_context_sidecar

                diagnostics = self.composer.build_diagnostics(self.config, self.composed, ctx=self.ctx)
                tokens = self.ctx.tokens
                # The reload path reads this so the meter shows the same value
                # the live meter showed at the end of the last turn (#1275).
                diagnostics["context_usage"] = (
                    tokens.last_compaction_estimate
                    if tokens.last_compaction_estimate is not None
                    else tokens.last_prompt
                )
                write_context_sidecar(self.config, conv_id, diagnostics)
            except Exception as exc:
                log.debug("context sidecar write failed for %s: %s", conv_id, exc)

        if conv_id:
            try:
                activated = self.ctx.skills.activated
                if activated:
                    write_skills_state(self.config, conv_id, activated)
                skill_data = self.ctx.skills.data
                if skill_data:
                    write_skill_data(self.config, conv_id, skill_data)
            except Exception as exc:
                log.debug("skill state persistence failed for %s: %s", conv_id, exc)


async def run_agent_turn(
    ctx: "Context", user_message: str, history: list, archive_text: str = "", attachments: list[dict] | None = None
) -> "ToolResult":
    """Process a single user message through the agent loop.

    Public entry point. Constructs a TurnRunner and runs it.
    """
    runner = TurnRunner(
        ctx=ctx,
        config=ctx.config,
        history=history,
        user_message=user_message,
        archive_text=archive_text,
        attachments=attachments,
    )
    return await runner.run()
