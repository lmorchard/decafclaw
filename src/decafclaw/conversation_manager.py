"""Conversation manager — central orchestrator for agent loops and state.

The conversation manager owns agent loop lifecycle, conversation history,
confirmation state, and event streams. Transport adapters (WebSocket,
Mattermost) talk to the manager via its public API.
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from dataclasses import fields as dc_fields
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Literal
from uuid import uuid4

from .archive import LLM_ROLES, append_message
from .confirmations import (
    ConfirmationAction,
    ConfirmationRegistry,
    ConfirmationRequest,
    ConfirmationResponse,
)
from .context import Context, TaskMode, TokenUsage
from .context_types import ROLE_REMAP, InjectionCursors
from .conversation_paths import iter_conversation_archives, iter_conversation_dirs
from .ephemeral import ephemeral_conv_ids, is_ephemeral, last_activity, note_activity, unmark_ephemeral
from .llm import call_llm_streaming, ensure_model_context_window
from .llm.history import without_provider_data
from .media import TerminationReason, ToolResult
from .model_catalog import effective_default_model, effective_turn_model
from .sentinels import is_background_wake_ok
from .turn_checkpoint import (
    RESUME_TURN_PROMPT,
    TURN_CHECKPOINT_FILENAME,
    checkpoint_age,
    clear_turn_checkpoint,
    new_checkpoint_record,
    read_turn_checkpoint,
    reconcile_dangling_tool_calls,
    write_turn_checkpoint,
)
from .workflow.journal import load_journal, save_journal
from .workflow.paths import workflow_path

log = logging.getLogger(__name__)

# Startup recovery (#1645). The confirmation scan already ignores requests
# older than 24h, so an archive untouched for longer cannot hold one worth
# recovering. Skipping those tail reads keeps boot cost tied to recent
# activity instead of every conversation ever created; the margin absorbs
# clock skew between the writer and this process.
_CONFIRMATION_MAX_AGE = timedelta(hours=24)
_CONFIRMATION_MTIME_MARGIN = timedelta(hours=2)

# Ephemeral conversation lifecycle (#2798). An ephemeral conversation lives
# only in memory; it is dropped when closed, when the process restarts (the
# registry dies with the process), and when it has seen no activity for
# EPHEMERAL_IDLE_TTL_SEC. The TTL is named here, beside the other
# conversation-lifetime limits, so no use site inlines the number.
EPHEMERAL_IDLE_TTL_SEC = 30 * 60
# Cadence of the background sweep that proactively drops idle ephemeral
# conversations (the runner starts it; lazy access-point checks also enforce
# the TTL for callers that never start the sweep).
EPHEMERAL_SWEEP_INTERVAL_SEC = 60


# Canonical archive text written when a user cancels an in-progress agent
# turn (issue #491). Strong enough wording that the LLM treats the prior
# request as closed instead of re-fulfilling it on the next turn. The
# message is archived under the cancel_marker role and remapped to "user"
# for the LLM via context_types.ROLE_REMAP.
CANCEL_MARKER_TEXT = (
    "[User cancelled this turn. Do not retry the cancelled request unless they explicitly ask for it again.]"
)


# Canonical archive text written when an agent turn aborts via an
# unexpected exception (issue #517, follow-up to #491). Same "turn
# closed" signal shape as CANCEL_MARKER_TEXT but for the exception
# path, so the next user turn doesn't see an open prior request and
# re-fulfill it. Defensive wording — does not echo the raw exception,
# which could leak internal state.
TURN_ABORTED_MARKER_TEXT = (
    "[The previous turn failed unexpectedly. Treat the prior request "
    "as not fulfilled and wait for the user to clarify.]"
)


# Isolated system prompt for side questions (issue #1141).
SIDE_QUESTION_SYSTEM_PROMPT = (
    "You are an assistant providing an explanation of an ongoing conversation and task.\n"
    "The user is asking an out-of-band side question for explanation, clarification, or background "
    "information about the task, code, tools, or reasoning shown in the conversation snapshot.\n"
    "Provide a concise, direct, and helpful explanation.\n"
    "Do NOT propose tool invocations or execute actions; this is an explanation-only response."
)


def _write_cancel_archive(
    config,
    conv_id: str,
    partial: str,
    *,
    partial_already_archived: bool = False,
) -> None:
    """Append optional partial assistant content followed by the
    canonical cancel marker to the conversation archive. Chronological
    order matters: the LLM-side conversation reads
    `user → assistant(partial) → cancel_marker(→user) → user`, so the
    partial must precede the marker. Step-level dedup against retry
    failures is handled in `_write_cancel_marker_once`.
    """
    if partial and not partial_already_archived:
        append_message(
            config,
            conv_id,
            {
                "role": "assistant",
                "content": partial,
            },
        )
    append_message(
        config,
        conv_id,
        {
            "role": "cancel_marker",
            "content": CANCEL_MARKER_TEXT,
        },
    )


def _turn_settle_outcome(is_cancelled: bool, reason: TerminationReason | None) -> str:
    """Settle outcome for the ``turn_complete`` reason (issue #1000).

    The precedence is expressed here once: ``cancelled`` > ``failed`` >
    ``completed``. A cancel may be observed after the turn already
    unwound, so it wins over whatever reason the result carries. Only
    ``ERROR`` settles as "failed"; abnormal-but-concluded reasons
    (max_iterations, loop_breaker, skill_activation_failed) settle as
    "completed" — the turn ran to its own conclusion and emitted
    ``message_complete``. A pause (pending confirmation) is not an
    outcome: the turn is still in flight and ``turn_complete`` has not
    fired yet.
    """
    if is_cancelled:
        return "cancelled"
    if reason is TerminationReason.ERROR:
        return "failed"
    return "completed"


async def _resolve_context_limit(config, active_model: str) -> int:
    """Resolve the context meter's denominator (#1275).

    The meter shows how full the active model's context window is. The
    provider lookup and the ``compaction.max_tokens`` fallback live in
    :func:`ensure_model_context_window`, so live and reload agree and an
    unknown window keeps today's cap.
    """
    try:
        return await ensure_model_context_window(config, effective_turn_model(config, active_model))
    except Exception:
        # The meter must never fail a turn; keep the historical cap as a fallback.
        log.exception("Could not resolve the context window for the meter; using the compaction cap")
        return config.compaction.max_tokens


def _build_message_complete(
    response_text: str,
    media: list[dict],
    *,
    suppress_user_message: bool = False,
    tokens: TokenUsage,
    context_limit: int,
    thinking: str | None = None,
    provenance: dict[str, list[dict]] | None = None,
    citations: list[dict] | None = None,
) -> dict:
    """Assemble the ``message_complete`` payload for a completed agent turn.

    Pure builder (#1346): returns the event dict without emitting it, so
    the payload shape is unit-testable in isolation. ``context_usage``
    prefers a recorded post-compaction estimate over the last prompt size
    (#1005); ``thinking``, ``provenance``, and ``citations`` are included only
    when present so ordinary turns keep the minimal wire shape.
    """
    payload: dict = {
        "type": "message_complete",
        "role": "assistant",
        "text": response_text,
        "media": media,
        "final": True,
        "suppress_user_message": suppress_user_message,
        "usage": {
            "prompt_tokens": tokens.last_prompt,
            "completion_tokens": tokens.total_completion,
            "total_tokens": (tokens.total_prompt + tokens.total_completion),
        },
        "context_usage": (
            tokens.last_compaction_estimate if tokens.last_compaction_estimate is not None else tokens.last_prompt
        ),
        "context_limit": context_limit,
    }
    if thinking:
        payload["thinking"] = thinking
    if provenance:
        payload["provenance"] = provenance
    if citations:
        payload["citations"] = citations
    return payload


def _peer_wake_attribution(kind: "TurnKind", metadata: dict | None) -> dict:
    """Sender fields for a delivered wake's live ``message_complete`` (#2744).

    A suppressed cross-session wake is normally dropped by the transport as a
    silent end, so a handled delivery was indistinguishable, live, from one
    that never arrived — the replay path rebuilt the row (#2286/#2342) but the
    open tab saw nothing. These fields let the transport render the same
    attributed row the reload builds. ``{}`` for any non-peer wake, so a plain
    silent wake gains no fabricated sender.
    """
    meta = metadata or {}
    source_conv_id = meta.get("source_conv_id")
    if kind is not TurnKind.WAKE or not meta.get("session_message") or not source_conv_id:
        return {}
    return {
        "source": "session_wake",
        "source_conv_id": source_conv_id,
        "source_title": meta.get("source_title") or "",
    }


def _flatten_side_question_history(raw_history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten archived conversation rows into provider-safe side-question messages.

    Side questions strip all tools from the model call, so native tool
    structure cannot be sent: assistant ``tool_calls`` merge into the message
    content as readable text, and ``tool`` results become user messages.

    Role classification mirrors the shared provider-history transform
    (``assemble_provider_history``, context_pipeline): ``LLM_ROLES`` pass
    through, internal injection roles remap to "user" via ``ROLE_REMAP``, and
    metadata-only archive rows (compaction, model, mode, decision_slice, ...)
    are skipped. (#1354)

    Tool rows carrying a ``media`` descriptor keep their ``tool`` role and the
    media list through the snapshot: ``resolve_tool_media`` and the
    tool-result image retention (``image_budget.tool_result_max_images``) key
    off ``role == "tool"``, so side questions forward tool-result images the
    same way the main loop does (#2742). ``run_side_question`` converts those
    rows back to user rows after budgeting, before the provider call.
    """
    snapshot_messages: list[dict[str, Any]] = []
    for m in raw_history:
        role = m.get("role")

        if role == "assistant":
            content = m.get("content") or ""
            tool_calls = m.get("tool_calls")
            if tool_calls:
                tc_lines = []
                for tc in tool_calls:
                    fn = tc.get("function", {})
                    name = fn.get("name", "")
                    args = fn.get("arguments", "")
                    tc_lines.append(f"[Tool call: {name}({args})]")
                tc_text = "\n".join(tc_lines)
                merged = f"{content}\n{tc_text}".strip() if content else tc_text
                snapshot_messages.append({"role": "assistant", "content": merged})
            elif content:
                snapshot_messages.append({"role": "assistant", "content": content})
        elif role == "tool":
            tool_id = m.get("tool_call_id", "")
            name = m.get("name", "")
            prefix = (
                f"[Tool result: {name}]" if name else (f"[Tool result ({tool_id})]" if tool_id else "[Tool result]")
            )
            media = m.get("media")
            if media:
                # Keep the tool identity + media for resolve_tool_media and the
                # image budget (#2742); the wire conversion in run_side_question
                # turns the row back into a user message afterward.
                snapshot_messages.append(
                    {"role": "tool", "content": f"{prefix}: {m.get('content') or ''}", "media": media}
                )
            else:
                snapshot_messages.append({"role": "user", "content": f"{prefix}: {m.get('content') or ''}"})
        elif role in LLM_ROLES:
            content = m.get("content") or ""
            msg_entry: dict[str, Any] = {"role": role, "content": content}
            if m.get("attachments"):
                msg_entry["attachments"] = m["attachments"]
            if content or m.get("attachments"):
                snapshot_messages.append(msg_entry)
        elif role in ROLE_REMAP:
            content = m.get("content") or ""
            if content:
                snapshot_messages.append({"role": "user", "content": content})
        # Metadata-only archive rows are skipped.

    return snapshot_messages


def _resolve_side_question_media(config, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``resolve_attachments`` + ``resolve_tool_media`` over a message list.

    Mirrors the main loop's resolution order (``assemble_provider_history``,
    context_pipeline): user attachments inline first, then tool-result ``media``
    descriptors, so side questions forward tool-result images the same way
    (#2742). Runs in a worker thread via ``asyncio.to_thread`` because
    resolving an over-cap image downscales it with Pillow (#1011).
    """
    from .attachments import resolve_attachments_all, resolve_tool_media

    resolved = resolve_attachments_all(config, messages)
    return [resolve_tool_media(config, m) for m in resolved]


def _tool_rows_to_user(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert tool-role rows into user rows for the side-question wire (#2742).

    Tool rows keep their ``tool`` role through the image budget so the
    tool-result retention (``image_budget.tool_result_max_images``) applies;
    this runs afterwards so the provider never sees an orphan tool row or the
    archive-only ``media`` descriptor. Multimodal content built by
    ``resolve_tool_media`` (text + image parts) rides along on the user row.
    """
    out: list[dict[str, Any]] = []
    for m in messages:
        if m.get("role") != "tool":
            out.append(m)
            continue
        out.append({k: v for k, v in m.items() if k not in ("tool_call_id", "name", "media")} | {"role": "user"})
    return out


class TurnKind(Enum):
    """Classification of agent turn origins."""

    USER = "user"
    UNATTENDED = "unattended"
    SCHEDULED_TASK = "scheduled_task"
    CHILD_AGENT = "child_agent"
    WAKE = "wake"
    WORKFLOW = "workflow"

    @classmethod
    def task_mode_for(cls, kind: "TurnKind") -> TaskMode:
        """The single ``TurnKind`` → ``TaskMode`` mapping (#1355).

        Task kinds take their mode from ``KIND_TASK_MODE``; ``USER`` falls
        back to ``TaskMode.INTERACTIVE``. Callers may still pass an explicit
        ``task_mode`` to ``enqueue_turn`` to override the default. The mode's
        skip/unattended/watched classification lives in
        ``context_types.TASK_MODE_TRAITS``.
        """
        return KIND_TASK_MODE.get(kind, TaskMode.INTERACTIVE)


# Kinds that use Context.for_task (sensible skip defaults for background work).
TASK_KINDS = {
    TurnKind.UNATTENDED,
    TurnKind.SCHEDULED_TASK,
    TurnKind.CHILD_AGENT,
    TurnKind.WAKE,
    TurnKind.WORKFLOW,  # #575: the engine needs only ctx.config + ctx.conv_id
}

# Default TaskMode for each task kind (can be overridden by caller).
KIND_TASK_MODE = {
    TurnKind.UNATTENDED: TaskMode.UNATTENDED,
    TurnKind.SCHEDULED_TASK: TaskMode.SCHEDULED,
    TurnKind.CHILD_AGENT: TaskMode.CHILD_AGENT,
    TurnKind.WAKE: TaskMode.BACKGROUND_WAKE,
    TurnKind.WORKFLOW: TaskMode.INTERACTIVE,  # #575: attended/watched; skip flags only
}


class TurnFuture(asyncio.Future):
    """A turn's completion future with the manager's dispatch flags declared.

    ``enqueue_turn`` returns one of these instead of a bare future so the
    dispatch outcome is typed rather than attached via ``setattr`` (#1352):

    - ``rate_limited``: a WAKE turn dropped by the per-conversation wake
      rate limiter; the future resolves immediately with ``None``.
    - ``queued``: the turn was appended to the inbox and waits behind a
      busy conversation (or a pending restart) instead of starting now.
    - ``sibling_dropped``: a child-to-sibling session wake dropped by the
      sibling ping-pong guard before enqueue (#2300); the future resolves
      immediately with ``None``. Set by ``session_messaging`` rather than
      the manager, declared here so the flag stays typed.

    All default to ``False``; the manager (or the session-messaging guard)
    sets them on every dispatch path before returning. Everything else is
    a plain ``asyncio.Future``: callers await it, pass it to ``wait_for``,
    or fan out done callbacks.
    """

    rate_limited: bool = False
    queued: bool = False
    sibling_dropped: bool = False


def parse_task_mode(value: str | None) -> TaskMode | None:
    """Parse a free-form task_mode string from the inbox boundary.

    The inbox JSONL is the only place a raw task_mode string exists;
    everything inside the manager is a ``TaskMode`` member (#1381).
    ``None`` stays ``None`` (the caller falls back to ``KIND_TASK_MODE``);
    unknown values fall back to ``INTERACTIVE``, which every check treats as
    attended — mirroring ``get_kind``'s fallback to USER.
    """
    if value is None:
        return None
    for mode in TaskMode:
        if mode.value == value:
            return mode
    return TaskMode.INTERACTIVE


# Task kinds whose conversations are one-shot — no prior archive history,
# no per-conv state persistence. Distinct from WAKE, which fires on a
# persistent conv and therefore should load history and persist state.
EPHEMERAL_TASK_KINDS = TASK_KINDS - {TurnKind.WAKE}

# Kinds whose conversation state (skills, vault flags) should be persisted.
# Ephemeral task kinds (unattended/scheduled/child) don't need per-conv state.
STATE_PERSIST_KINDS = {TurnKind.USER, TurnKind.WAKE}


@dataclass
class PersistedTurnState:
    """Per-conversation state that persists across agent turns (#378).

    Replaces the parallel save/restore field lists that used to live
    inline on `ConversationState` (`skill_state` dict + ad-hoc
    booleans/strings). Two field categories live here:

    - **Ctx-driven** (listed in ``_CTX_DRIVEN_FIELDS`` below): written
      by ``_save_conversation_state`` from the live ctx at turn end,
      read by ``_restore_per_conv_state`` onto the next turn's ctx.
    - **Externally-driven** (everything else in this dataclass): set
      by ``ConversationManager.set_flag`` from web / transport
      handlers; restore reads them onto ctx but save never touches
      them.

    Adding a field requires a matching entry in ``_PERSISTED_BINDINGS``
    (the unit test ``test_persisted_field_bindings_exhaustive``
    enforces this) and an explicit decision about which category it
    belongs to.
    """

    extra_tools: dict = field(default_factory=dict)
    extra_tool_definitions: list = field(default_factory=list)
    activated_skills: set = field(default_factory=set)
    skip_vault_retrieval: bool = False
    active_model: str = ""
    llm_approved_shell_patterns: list = field(default_factory=list, metadata={"replaceable": True})
    injection_cursors: InjectionCursors = field(default_factory=InjectionCursors, metadata={"replaceable": True})
    prefix_fingerprints: dict[str, str] = field(default_factory=dict, metadata={"replaceable": True})
    # Per-conversation auto-compaction threshold overrides (#1099). Externally
    # driven (ConversationManager.set_flag from the web / transport handlers) —
    # save never writes these (they are not ctx-driven) and restore maps them onto
    # ctx.compaction_threshold_override / ctx.compaction_threshold_ratio_override via
    # the _PERSISTED_BINDINGS entries below. ``compaction_threshold`` is an absolute
    # token budget; ``compaction_threshold_ratio`` is a fraction of the model
    # context window (e.g. 0.4 = compact at 40% capacity).
    compaction_threshold: int | None = None
    compaction_threshold_ratio: float | None = None
    # Per-conversation thinking/reasoning level override (#2319). Externally
    # driven: web/Mattermost handlers set it via ``ConversationManager.
    # set_flag``; the agent loop reads ``ctx.thinking_level`` when calling
    # the LLM (per-call override over ``ModelConfig.reasoning_effort``).
    # Empty/None = "Default" (model config or provider native default).
    thinking_level: str | None = None


# Per-field reader/writer bindings between PersistedTurnState and the
# live Context. Exhaustive over PersistedTurnState fields — readers
# fetch the current ctx value; writers apply a state value back onto
# ctx. Save and restore both walk this table so adding a field can't
# silently drop out of either side. The exhaustiveness check lives in
# ``test_persisted_field_bindings_exhaustive``.
_PERSISTED_BINDINGS: dict[str, tuple[Callable[[Any], Any], Callable[[Any, Any], None]]] = {
    "extra_tools": (
        lambda ctx: ctx.tools.extra,
        lambda ctx, v: setattr(ctx.tools, "extra", v),
    ),
    "extra_tool_definitions": (
        lambda ctx: ctx.tools.extra_definitions,
        lambda ctx, v: setattr(ctx.tools, "extra_definitions", v),
    ),
    "activated_skills": (
        lambda ctx: ctx.skills.activated,
        lambda ctx, v: setattr(ctx.skills, "activated", v if isinstance(v, dict) else {name: "" for name in v}),
    ),
    "skip_vault_retrieval": (
        lambda ctx: ctx.skip_vault_retrieval,
        lambda ctx, v: setattr(ctx, "skip_vault_retrieval", v),
    ),
    "active_model": (
        lambda ctx: ctx.active_model,
        lambda ctx, v: setattr(ctx, "active_model", v),
    ),
    "llm_approved_shell_patterns": (
        lambda ctx: ctx.tools.llm_approved_shell_patterns,
        lambda ctx, v: setattr(ctx.tools, "llm_approved_shell_patterns", list(v)),
    ),
    "injection_cursors": (
        lambda ctx: ctx.composer.injection_cursors,
        lambda ctx, v: setattr(ctx.composer, "injection_cursors", v),
    ),
    "prefix_fingerprints": (
        lambda ctx: ctx.composer.prefix_fingerprints,
        lambda ctx, v: setattr(ctx.composer, "prefix_fingerprints", v),
    ),
    # #1099 — per-conversation auto-compaction threshold overrides. The
    # persisted value lands on the ctx slot the agent loop reads; save
    # never writes these (they are externally driven, not ctx-driven).
    "compaction_threshold": (
        lambda ctx: getattr(ctx, "compaction_threshold_override", None),
        lambda ctx, v: setattr(ctx, "compaction_threshold_override", v),
    ),
    "compaction_threshold_ratio": (
        lambda ctx: getattr(ctx, "compaction_threshold_ratio_override", None),
        lambda ctx, v: setattr(ctx, "compaction_threshold_ratio_override", v),
    ),
    # #2319 — per-conversation thinking level override. Declared on Context,
    # so the binding reads/writes the attribute directly (no getattr fallback).
    "thinking_level": (
        lambda ctx: ctx.thinking_level,
        lambda ctx, v: setattr(ctx, "thinking_level", v),
    ),
}


# Subset of PersistedTurnState fields whose value flows
# ctx → state on save. Other fields are externally-driven (e.g. by
# `set_flag` from a transport handler) and never overwritten by save.
_CTX_DRIVEN_FIELDS: frozenset[str] = frozenset(
    {
        "extra_tools",
        "extra_tool_definitions",
        "activated_skills",
        "skip_vault_retrieval",
        "llm_approved_shell_patterns",
        "injection_cursors",
        "prefix_fingerprints",
    }
)

# Derive fields where replacement semantics apply from field metadata
# (including collections and cursors that can be reset to empty/None).
_REPLACEABLE_FIELDS: frozenset[str] = frozenset(
    f.name for f in dc_fields(PersistedTurnState) if f.metadata.get("replaceable", False)
)
# All declared PersistedTurnState field names — precomputed once at
# module load so hot paths like ``set_flag`` don't reflect on every
# call. Stays in sync with the dataclass automatically.
_PERSISTED_FIELD_NAMES: frozenset[str] = frozenset(f.name for f in dc_fields(PersistedTurnState))


@dataclass
class _QueuedConfirmation:
    """A confirmation request waiting to become active.

    Holds the request, a per-request asyncio.Event the waiter blocks
    on (``promoted_event``), and a slot for the freshly-installed
    active ``confirmation_event`` (``active_event``). The promote
    helper writes ``active_event`` BEFORE signalling ``promoted_event``
    so the waiter never has to re-read ``state.confirmation_event``
    after waking — that re-read had a narrow race window where a
    concurrent caller could null the field out between wake and lock
    re-acquisition (Copilot review on #485 PR). Issue #485.
    """

    request: ConfirmationRequest
    promoted_event: asyncio.Event = field(default_factory=asyncio.Event)
    active_event: asyncio.Event | None = None


# Discriminated results of ``ConversationManager._resolve_slot`` (#1349).
#   promoted  — a request was installed into the empty active slot.
#   claimed   — a response owns the slot (supplied by a responder, or
#               already present when a waiter re-acquires the lock).
#   timed_out — the waiter's timeout synthesized and archived a denial.
#   cancelled — cancellation resolved the slot without a response.
SlotOutcome = Literal["claimed", "timed_out", "cancelled", "promoted"]


@dataclass(frozen=True)
class SlotResolution:
    """Result of one confirmation slot resolution (#1349).

    ``request`` is the request the resolution applies to (the installed,
    claimed, timed-out, or cancelled request). ``response`` is the durable
    answer when one exists. ``waiter_event`` is the event a live waiter
    must be woken through, captured before the slot was cleared.
    ``promoted_request`` is the queued request moved into the active slot
    when no live waiter consumed the resolution.
    """

    outcome: SlotOutcome
    request: ConfirmationRequest | None = None
    response: ConfirmationResponse | None = None
    waiter_event: asyncio.Event | None = None
    promoted_request: ConfirmationRequest | None = None


def _confirmation_request_payload(request: ConfirmationRequest) -> dict:
    """Build the ``confirmation_request`` emit payload for a request.

    Shared by the initial-active emit and every promote-emit in
    request_confirmation / respond_to_confirmation /
    cancel_pending_confirmation (issue #485).
    """
    return {
        "type": "confirmation_request",
        "confirmation_id": request.confirmation_id,
        "action_type": request.action_type.value,
        "action_data": request.action_data,
        "message": request.message,
        "approve_label": request.approve_label,
        "deny_label": request.deny_label,
        "tool_call_id": request.tool_call_id,
        "timeout": request.timeout,
        "timestamp": request.timestamp,
    }


@dataclass
class _TurnContext:
    """Result of ``ConversationManager._build_context`` for one turn (#1347).

    Bundles the wired runtime ``Context`` with the effective transport
    ``user_id`` (WAKE turns may inherit it from the last USER turn) and the
    history the turn will run against.
    """

    ctx: Context
    user_id: str
    history: list


@dataclass
class ConversationState:
    """Per-conversation state managed by the ConversationManager."""

    conv_id: str = ""
    history: list = field(default_factory=list)
    busy: bool = False
    # Kind of the turn currently in flight, or None when idle. Only used to
    # decide whether queued WAKEs may be merged into one turn: merging while a
    # WAKE is already running would discard the content the interrupting path
    # was cancelled for (#1961).
    busy_kind: Any = None
    inmemory_turn_data: dict = field(default_factory=dict)
    agent_task: asyncio.Task | None = None
    cancel_event: asyncio.Event | None = None
    steer_event: asyncio.Event | None = None
    active_context: Any = None
    # Streamed assistant text accumulated for the current turn so the
    # cancel handler can persist whatever was delivered before cancel
    # (issue #491). Reset at turn start; appended to in on_stream_chunk
    # (list of chunks — joined lazily to avoid O(n²) concatenation).
    # `partial_assistant_archived` indicates whether the agent loop
    # already wrote the assistant content to the archive — if so, the
    # cancel handler only appends the marker, avoiding a duplicate body.
    # `cancel_observed_by_agent` is set by the agent when it observes
    # cancellation cleanly (iteration-start check or streaming short-
    # circuit). The manager's normal-completion path uses this rather
    # than raw `cancel_event.is_set()` to avoid persisting a cancel
    # marker when cancel arrives *after* the turn fully completed.
    # `cancel_marker_written` is a write-once latch: both the clean
    # cancel-observed path and the CancelledError handler funnel through
    # the same marker write; the latch prevents a double-write when
    # both fire.
    # `turn_aborted_marker_written` is the parallel latch for the
    # exception-path marker (issue #517).
    partial_assistant_chunks: list[str] = field(default_factory=list)
    partial_assistant_thinking_chunks: list[str] = field(default_factory=list)
    # The current unarchived assistant segment: every text/thinking chunk
    # since the last archived assistant message. A returning WebSocket
    # replays it as `stream_state` so switching conversations mid-turn
    # doesn't lose the prefix (#1439).
    current_iteration_assistant_chunks: list[str] = field(default_factory=list)
    current_iteration_thinking_chunks: list[str] = field(default_factory=list)
    partial_assistant_archived: bool = False
    cancel_observed_by_agent: bool = False
    cancel_marker_written: bool = False
    turn_aborted_marker_written: bool = False
    active_side_questions: set[asyncio.Event] = field(default_factory=set)

    # Per-conversation lock guarding the dispatch decision and the
    # confirmation lifecycle (issue #440). Held during:
    #   - enqueue_turn's busy-check → start-or-queue sequence
    #     (including the user_message emit, the _start_turn dispatch
    #     up to asyncio.create_task(lifecycle.run()), and any awaits
    #     inside _start_turn's pre-task setup such as context_setup and the
    #     turn_start emit)
    #   - the agent task's finally-block busy=False reset
    #   - _drain_pending's pop-and-dispatch (same scope as
    #     enqueue_turn's dispatch path); re-checks state.busy and
    #     defers if a concurrent enqueue won
    #   - request_confirmation's pending/event/response triple setup
    #     and post-wait teardown (released across event.wait() so the
    #     responder can acquire it); the post-wait timeout-archive
    #     write also runs inside the lock for durability
    #   - respond_to_confirmation's pending-check + archive write +
    #     response-slot claim — archive happens UNDER the lock so the
    #     durable record exists before any waiter/claimer can observe
    #     the claim
    #   - cancel_pending_confirmation's archive write + claim + state
    #     clear (all under the lock for the same durability reason)
    #   - cancel_turn's paired read of cancel_event/agent_task
    #   - recover_confirmation's atomic pop of pending_confirmation
    #   - confirmation_queue mutations and
    #     _promote_next_confirmation_unlocked side-effects (issue #485)
    #     — enqueue-on-collision, promote-on-clear, and queued-waiter
    #     cleanup all happen under the lock so the queue ordering and
    #     the active-slot transitions stay consistent for concurrent
    #     request_confirmation / respond_to_confirmation /
    #     cancel_pending_confirmation callers
    # NOT held during:
    #   - the agent task body itself (asyncio.create_task returns
    #     immediately so the caller's lock-acquire is released before
    #     _TurnLifecycle.run executes)
    #   - confirmation handler invocations in _dispatch_recovery /
    #     recover_confirmation (handlers may do arbitrary I/O)
    #   - subscriber emit awaits AFTER the claim/clear in
    #     respond_to_confirmation, request_confirmation's timeout
    #     emit, and cancel_pending_confirmation's emit — the durable
    #     state is already in place by then, so emit failures log
    #     but don't roll back
    #   - request_confirmation's event.wait() — released to let the
    #     responder acquire the lock and claim the slot
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    # Confirmation state
    pending_confirmation: ConfirmationRequest | None = None
    confirmation_event: asyncio.Event | None = None
    confirmation_response: ConfirmationResponse | None = None

    # FIFO queue of confirmations awaiting their turn (issue #485). Each
    # entry is a request that arrived while another was active; the waiter
    # blocks on the entry's ``promoted_event`` until
    # ``_promote_next_confirmation_unlocked`` moves it to the active slot.
    confirmation_queue: list[_QueuedConfirmation] = field(default_factory=list)

    # Per-conversation persistent state (survives across turns).
    # See PersistedTurnState for what lives here and how save/restore
    # interact with it.
    persisted: PersistedTurnState = field(default_factory=PersistedTurnState)

    # Circuit breaker state (rate-limiting turns per conversation)
    turn_times: list = field(default_factory=list)
    paused_until: float = 0

    # Idle auto-compaction (#2736): monotonic timestamp of the last settled
    # turn (any kind that runs through _TurnLifecycle). 0.0 = no turn has
    # settled since process start; such conversations are never
    # idle-compacted until one settles.
    last_settled_at: float = 0.0
    # The ``last_settled_at`` generation already consumed by an idle
    # compaction. A new turn settles and advances ``last_settled_at`` past
    # this, making the conversation eligible again after the next idle
    # timeout; without it, every sweep tick would re-attempt an
    # already-compacted transcript.
    idle_compacted_settled_at: float = -1.0

    # Wake rate limiter state (per-conv, prevents wake-storms)
    wake_times: list = field(default_factory=list)

    # Transport context from the last USER turn, used as fallback for WAKE
    # turns that don't supply their own user_id / context_setup.
    # Note: context_setup is a closure capturing transport state at the time
    # of the USER turn; replaying it on a later WAKE may use stale state
    # (e.g. thread IDs, post IDs). Transports that need finer control should
    # pass an explicit context_setup when enqueuing WAKE turns.
    last_user_id: str = ""
    last_context_setup: Callable | None = None
    last_channel_id: str = ""
    last_thread_id: str = ""
    last_transport: str = ""

    # Event stream subscribers: sub_id -> callback
    subscribers: dict[str, Callable] = field(default_factory=dict)

    # Subagent task description for spawned children (#1113). Set by the
    # manager as a child turn is dispatched (run_child_turn /
    # delegate_task background=true); surfaced by the `subagent_list`
    # tool.
    subagent_task: str = ""


@dataclass
class _TurnLifecycle:
    """The turn lifecycle for one agent turn (#1348).

    Replaces the nested ``run()`` closure that used to live inside
    ``_start_turn``: every local the closure captured is now a named
    field, so the cancel/error/finish sequencing (the #440/#491/#517
    race history) lives in one inspectable unit. ``_start_turn``
    constructs it and schedules :meth:`run` as the turn's agent task.

    ``bus_sub_id`` is the global-bus subscription for this turn's event
    forward callback, and ``forward_tasks`` is the set of in-flight
    forwards that callback spawns; both are installed by ``_start_turn``
    and consumed in :meth:`run`'s finally.
    """

    manager: "ConversationManager"
    state: ConversationState
    ctx: Context
    kind: TurnKind
    text: str
    history: list
    bus_sub_id: str
    user_id: str = ""
    archive_text: str = ""
    attachments: list[dict] | None = None
    metadata: dict | None = None
    future: asyncio.Future | None = None
    forward_tasks: set[asyncio.Task] = field(default_factory=set)

    async def run(self) -> None:
        """Run the turn and settle its lifecycle.

        Executes the agent (or workflow) turn, then settles in a fixed
        order: persist the cancel/abort marker when observed, emit
        ``message_complete`` (or the cancelled/error closure), unsubscribe
        and drain in-flight event forwards, persist per-conversation state
        where the kind owns a user conversation, reset busy/task/cancel
        atomically under the lock (issue #440), emit ``turn_complete``,
        resolve the caller's future, drain queued messages, and publish
        the final status.
        """
        conv_id = self.state.conv_id
        result_holder: list[Any] = []
        # Hoisted out of the try so the settle path can read it: the normal
        # limb sets it, but the CancelledError/Exception limbs never do, and
        # the recency decision in ``finally`` must not NameError there
        # (#2295). A turn that did not complete is never "visible".
        suppress = False
        try:
            if self.kind is TurnKind.WORKFLOW:
                from .workflow.resume import run_workflow_turn

                md = self.metadata or {}
                result = await run_workflow_turn(
                    self.ctx, self.manager, workflow_name=md.get("workflow_name", ""), resume=md.get("resume", False)
                )
            else:
                from .agent import run_agent_turn

                result = await run_agent_turn(
                    self.ctx,
                    self.text,
                    self.history,
                    archive_text=self.archive_text,
                    attachments=self.attachments,
                )

            response_text = result.text if hasattr(result, "text") else str(result)
            if (
                self.ctx.skills.activation_denials
                and hasattr(result, "termination_reason")
                and result.termination_reason is None
            ):
                result.termination_reason = TerminationReason.SKILL_ACTIVATION_FAILED
            result_holder.append(result)
            response_media = result.media if hasattr(result, "media") else []
            # If cancel was observed cleanly inside the agent loop
            # (e.g. the iteration-start check returned _Final, or
            # the streaming provider broke out of its SSE loop
            # without raising), we still need to persist the cancel
            # marker. Gated on the agent's explicit cancel-observed
            # flag — NOT raw cancel_event.is_set() — so a cancel
            # signal arriving after the turn already completed
            # normally doesn't spuriously mark the response as
            # cancelled. The latch in _write_cancel_marker_once
            # makes this safe even if the CancelledError handler
            # also fires below. Issue #491.
            if self.state.cancel_observed_by_agent:
                self.manager._write_cancel_marker_once(conv_id, self.state)
            suppress = (
                self.kind is TurnKind.WAKE
                and (self.metadata or {}).get("suppressible", True)
                and is_background_wake_ok(result)
            )
            response_thinking = getattr(result, "thinking", None) or (
                "".join(self.state.partial_assistant_thinking_chunks)
                if self.state.partial_assistant_thinking_chunks
                else None
            )
            msg_complete_payload = _build_message_complete(
                response_text,
                response_media,
                suppress_user_message=suppress,
                tokens=self.ctx.tokens,
                context_limit=await _resolve_context_limit(self.manager.config, self.ctx.active_model),
                thinking=response_thinking,
                provenance=dict(self.ctx.composer.last_provenance),
                citations=getattr(result, "citations", None),
            )
            # Live peer-wake attribution (#2744) — see _peer_wake_attribution.
            msg_complete_payload.update(_peer_wake_attribution(self.kind, self.metadata))
            await self.manager.emit(conv_id, msg_complete_payload)
            if self.kind is TurnKind.WAKE and not suppress and not self.state.subscribers:
                transport = getattr(self.ctx, "transport", "")
                if transport == "mattermost" or (self.ctx.channel_id and self.ctx.channel_id != conv_id):
                    await self.manager.event_bus.publish(
                        {
                            "type": "wake_delivery",
                            "conv_id": conv_id,
                            "channel_id": self.ctx.channel_id,
                            "thread_id": getattr(self.ctx, "thread_id", ""),
                            "user_id": self.user_id,
                            "transport": transport or "mattermost",
                            "text": response_text,
                            "media": response_media,
                        }
                    )
        except asyncio.CancelledError:
            log.info("Agent turn cancelled for conv %s", conv_id[:8])
            result_holder.append(ToolResult(text="[cancelled]", termination_reason=TerminationReason.CANCELLED))
            # Persist a strong cancel signal so the next turn's LLM
            # doesn't re-fulfill the cancelled request (issue #491).
            self.manager._write_cancel_marker_once(conv_id, self.state)
            await self.manager.emit(
                conv_id,
                {
                    "type": "message_complete",
                    "role": "assistant",
                    "text": "[cancelled]",
                    "final": True,
                    "suppress_user_message": False,
                },
            )
        except Exception as e:
            log.error("Agent turn failed for conv %s: %s", conv_id[:8], e, exc_info=True)
            result_holder.append(ToolResult(text=f"[error: {e}]", termination_reason=TerminationReason.ERROR))
            # Persist a turn-closure marker so the next turn's LLM
            # doesn't see an open prior request and re-fulfill it
            # (issue #517, parallel to #491's cancel marker).
            self.manager._write_turn_aborted_marker_once(conv_id, self.state)
            # Persist a human-facing turn-error record alongside the
            # model-facing marker (#2188): the transcript needs the
            # failure message so it survives reload, while the model
            # keeps seeing only TURN_ABORTED_MARKER_TEXT.
            self.manager._write_turn_error_record(conv_id, f"Agent turn failed: {e}")
            await self.manager.emit(
                conv_id,
                {
                    "type": "error",
                    "kind": "turn_error",
                    "message": f"Agent turn failed: {e}",
                },
            )
        finally:
            self.manager.event_bus.unsubscribe(self.bus_sub_id)
            # Wait for any in-flight event forwards
            if self.forward_tasks:
                await asyncio.gather(*self.forward_tasks, return_exceptions=True)
            # Persist per-conversation state for kinds that own user convs.
            if self.kind in STATE_PERSIST_KINDS:
                self.manager._save_conversation_state(self.state, self.ctx)
            # Reset busy/task/cancel atomically under the lock so
            # the busy=False write and the cancel_event/agent_task
            # null-outs become visible to other lock holders as a
            # single transition. After the lock releases, a
            # concurrent enqueue_turn CAN acquire the lock and
            # observe busy=False before _drain_pending has run —
            # see the "Drain queued messages" comment below for
            # how the drain handles that case (issue #440).
            is_cancelled = (
                self.state.cancel_event is not None and self.state.cancel_event.is_set()
            ) or self.state.cancel_observed_by_agent
            # turn_complete outcome (#1000): the precedence lives in
            # _turn_settle_outcome — "cancelled" wins (a cancel may be
            # observed after the turn already unwound), then "failed",
            # else "completed". A pause (pending confirmation) is not an
            # outcome — the turn is still in flight and turn_complete
            # has not fired yet.
            turn_reason = _turn_settle_outcome(
                is_cancelled, result_holder[0].termination_reason if result_holder else None
            )
            # Recency (#2295): a turn that left the user something to read
            # promotes the conversation in the web sidebar; a silent wake, a
            # cancel, or a failure does not. Until this existed, updated_at
            # moved only for human websocket sends, so a visible wake reply
            # never rose in the list — and a delivery being probed for by its
            # timestamp read as a drop (#2286).
            if turn_reason == "completed" and not suppress:
                self.manager._record_turn_recency(conv_id)
            async with self.state.lock:
                # Idle auto-compaction clock (#2736): every settled turn
                # (completed, cancelled, or failed) restarts the idle timer,
                # so a conversation only becomes idle-compaction eligible
                # once it has genuinely been quiet for the full timeout.
                self.state.last_settled_at = time.monotonic()
                # Circuit breaker tracking is USER-only (task turns are
                # externally rate-limited by the scheduler).
                if self.kind is TurnKind.USER:
                    self.manager._circuit_breaker_record(self.state)
                self.state.busy = False
                self.state.busy_kind = None
                self.state.agent_task = None
                self.state.active_context = None
                self.state.cancel_event = None
                self.state.steer_event = None
                self.state.partial_assistant_chunks = []
                self.state.partial_assistant_thinking_chunks = []
                self.state.current_iteration_assistant_chunks = []
                self.state.current_iteration_thinking_chunks = []
            # Clear the active-turn marker (#2664). Settle, cancellation,
            # and handled errors all funnel through this finally block, so a
            # marker surviving to the next startup means the process died
            # mid-turn — exactly the case startup_scan resumes from.
            clear_turn_checkpoint(self.manager.config, conv_id)
            await self.manager.emit(conv_id, {"type": "turn_complete", "reason": turn_reason})

            # Resolve the caller's future (if any) before draining pending
            if self.future is not None and not self.future.done():
                result_to_set = result_holder[0] if result_holder else None
                self.future.set_result(result_to_set)

            # Drain queued messages. _drain_pending re-acquires the
            # lock around its pop-and-dispatch sequence, so a
            # concurrent enqueue_turn that landed between the
            # finally-block lock release and here will compete on
            # equal footing: whoever grabs the lock first dispatches.
            await self.manager._drain_pending(self.state)

            if not self.state.busy:
                if is_cancelled:
                    await self.manager._publish_status(conv_id, "idle")
                else:
                    await self.manager._publish_status(conv_id, "finished")


class ConversationManager:
    """Central orchestrator for agent loops and conversation state.

    Owns agent loop lifecycle, conversation history, confirmation state,
    and per-conversation event streams. Transports interact via the
    public API methods.
    """

    def __init__(
        self,
        config,
        event_bus,
        confirmation_registry: ConfirmationRegistry | None = None,
        terminal_registry: Any | None = None,
        extension_manager: Any | None = None,
        restart_coordinator: Any | None = None,
    ):
        self.config = config
        self.event_bus = event_bus
        self.confirmation_registry = confirmation_registry or ConfirmationRegistry()
        self.terminal_registry = terminal_registry
        # Runtime extension manager from runner startup (#1490); attached to
        # every turn context so core extensions can expose direct services.
        self.extension_manager = extension_manager
        self.restart_coordinator = restart_coordinator
        self.mm_client: Any | None = None

        # Workflow user-input resumes via the confirmation recovery path.
        from .workflow.resume import WorkflowUserInputHandler

        self.confirmation_registry.register(ConfirmationAction.WORKFLOW_USER_INPUT, WorkflowUserInputHandler(self))

        from .tools.admin_tools import AdminMutationHandler
        from .tools.prompt_tools import UpdateSystemPromptHandler

        self.confirmation_registry.register(ConfirmationAction.ADMIN_MUTATION, AdminMutationHandler())
        self.confirmation_registry.register(ConfirmationAction.UPDATE_SYSTEM_PROMPT, UpdateSystemPromptHandler())

        self._conversations: dict[str, ConversationState] = {}

        # Startup recovery gate (#1645). The runner starts the conversation
        # scan in the background so the HTTP listener is available first.
        # The gate starts open (no recovery scheduled); the runner closes it
        # with begin_startup_recovery() before starting the scan. Turns and
        # confirmation responses wait here so they never race recovery's
        # archive reads.
        self._recovery_complete = asyncio.Event()
        self._recovery_complete.set()

        # Ephemeral conversation idle-TTL sweep (#2798). The runner starts
        # the loop with start_ephemeral_sweep(); shutdown() stops it. Lazy
        # access-point checks (_check_ephemeral_expiry) enforce the same TTL
        # even when no loop is running (tests, one-off managers).
        self._ephemeral_sweep_task: asyncio.Task | None = None
        self._ephemeral_sweep_stopping = asyncio.Event()
        self._ephemeral_sweep_interval = float(EPHEMERAL_SWEEP_INTERVAL_SEC)

        # Circuit breaker config (from Mattermost config for now —
        # these should move to a transport-agnostic config section)
        self._cb_max_turns = getattr(config.mattermost, "circuit_breaker_max", 10)
        self._cb_window_sec = getattr(config.mattermost, "circuit_breaker_window_sec", 60)
        self._cb_pause_sec = getattr(config.mattermost, "circuit_breaker_pause_sec", 120)

        # Wake rate limiter config
        bg = getattr(config, "background", None)
        self._wake_max_per_window = bg.wake_max_per_window if bg else 20
        self._wake_window_sec = bg.wake_window_sec if bg else 60

        from .scheduled_wakes import ScheduledWakeManager

        self.scheduled_wakes = ScheduledWakeManager(self.config, self)

        from .file_watches import FileWatchManager

        self.file_watches = FileWatchManager(self.config, self)

        from .calendar_manager import CalendarManager

        self.calendar = CalendarManager(self.config, self)

        from .idle_compaction import IdleCompactionSweeper

        # Idle auto-compaction sweep (#2736): opt-in via
        # ``compaction.idle_timeout_sec > 0``. The runner calls ``start()``;
        # ``shutdown()`` stops it so the task cannot outlive the server.
        self.idle_compaction = IdleCompactionSweeper(config, self)

    def get_busy_conversations(self) -> list[str]:
        """Return IDs of all conversations with an active turn."""
        busy = []
        for cid, state in self._conversations.items():
            is_busy = getattr(state, "busy", False)
            agent_task = getattr(state, "agent_task", None)
            has_task = agent_task is not None and not agent_task.done()
            if is_busy or has_task:
                busy.append(cid)
        return busy

    def conversation_counts(self) -> dict[str, int]:
        return {"tracked": len(self._conversations), "busy": len(self.get_busy_conversations())}

    def _get_or_create(self, conv_id: str) -> ConversationState:
        """Get existing conversation state or create a new one."""
        self._check_ephemeral_expiry(conv_id)
        if conv_id not in self._conversations:
            state = ConversationState(conv_id=conv_id)
            self._conversations[conv_id] = state
        return self._conversations[conv_id]

    def ensure_state(self, conv_id: str) -> ConversationState:
        """Get conversation state, creating it if needed."""
        return self._get_or_create(conv_id)

    # -- Ephemeral conversation lifecycle (#2798) ------------------------------

    def is_ephemeral(self, conv_id: str) -> bool:
        """True when ``conv_id`` is an ephemeral conversation of this process."""
        return is_ephemeral(conv_id)

    def _check_ephemeral_expiry(self, conv_id: str) -> None:
        """Drop an ephemeral conversation whose idle TTL has elapsed.

        Lazy enforcement at access points: every manager entry point that
        resolves conversation state passes through here, so an idle-expired
        ephemeral conversation reports "unknown" instead of resurrecting.
        Busy conversations are never dropped (activity is happening); the
        background sweep (:meth:`sweep_ephemeral`) applies the same rule.
        """
        if not is_ephemeral(conv_id):
            return
        last = last_activity(conv_id)
        if last is None or time.monotonic() - last < EPHEMERAL_IDLE_TTL_SEC:
            return
        state = self._conversations.get(conv_id)
        if state is not None and state.busy:
            return
        log.info("Ephemeral conversation %s idle past TTL (%ss); dropping", conv_id[:8], EPHEMERAL_IDLE_TTL_SEC)
        self.discard_conversation(conv_id)

    def discard_conversation(self, conv_id: str) -> bool:
        """Drop an ephemeral conversation's in-memory state (close or TTL).

        Removes the registry entry, the conversation state, and any
        in-memory queued turns. Returns False for non-ephemeral
        conversations — those persist through the normal archive/index
        delete path and must not be dropped here.
        """
        if not is_ephemeral(conv_id):
            return False
        self._conversations.pop(conv_id, None)
        unmark_ephemeral(conv_id)
        from .inbox import purge_inbox_memory

        purge_inbox_memory(conv_id)
        log.info("Discarded ephemeral conversation %s", conv_id[:8])
        return True

    def sweep_ephemeral(self) -> list[str]:
        """Drop every ephemeral conversation idle past the TTL. One pass.

        Returns the dropped conv_ids. Busy conversations are skipped (their
        activity clock refreshes when the turn settles).
        """
        dropped: list[str] = []
        now = time.monotonic()
        for conv_id in ephemeral_conv_ids():
            last = last_activity(conv_id)
            if last is not None and now - last < EPHEMERAL_IDLE_TTL_SEC:
                continue
            state = self._conversations.get(conv_id)
            if state is not None and state.busy:
                continue
            self.discard_conversation(conv_id)
            dropped.append(conv_id)
        return dropped

    def start_ephemeral_sweep(self, interval_sec: float = EPHEMERAL_SWEEP_INTERVAL_SEC) -> None:
        """Start the background idle-TTL sweep for ephemeral conversations.

        Called by the runner beside ``idle_compaction.start()``; stopped by
        :meth:`shutdown`. A no-op when a sweep is already running or no
        event loop is available (test contexts that never start one).
        """
        if self._ephemeral_sweep_task is not None and not self._ephemeral_sweep_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            log.debug("No running loop; ephemeral sweep not started (lazy TTL checks still apply)")
            return
        self._ephemeral_sweep_stopping.clear()
        self._ephemeral_sweep_interval = max(1.0, float(interval_sec))
        self._ephemeral_sweep_task = loop.create_task(self._ephemeral_sweep_loop(), name="ephemeral-ttl-sweep")

    async def stop_ephemeral_sweep(self) -> None:
        """Cancel the background sweep and wait for it to finish."""
        self._ephemeral_sweep_stopping.set()
        task = self._ephemeral_sweep_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._ephemeral_sweep_task = None

    async def _ephemeral_sweep_loop(self) -> None:
        while not self._ephemeral_sweep_stopping.is_set():
            try:
                self.sweep_ephemeral()
            except asyncio.CancelledError:
                raise
            except Exception:
                # Fail-open: one bad sweep must not kill the loop.
                log.exception("Ephemeral TTL sweep tick failed")
            try:
                await asyncio.wait_for(self._ephemeral_sweep_stopping.wait(), timeout=self._ephemeral_sweep_interval)
                return  # stop() was requested while waiting
            except asyncio.TimeoutError:
                continue

    # -- Startup recovery gate (#1645) -----------------------------------------

    def begin_startup_recovery(self) -> None:
        """Close the gate before the background startup scan starts.

        Called by the runner before the scan task is created. The gate starts
        open, so callers that never run a startup scan (tests, one-off
        managers) are unaffected.
        """
        self._recovery_complete.clear()

    def finish_startup_recovery(self) -> None:
        """Open the gate after recovery's reads finish (or recovery fails)."""
        self._recovery_complete.set()

    async def wait_for_startup_recovery(self) -> None:
        """Wait until startup recovery finishes, if it is running."""
        if not self._recovery_complete.is_set():
            log.debug("Waiting for startup recovery before dispatching work")
            await self._recovery_complete.wait()

    def _circuit_breaker_tripped(self, state: ConversationState) -> bool:
        """Check if the circuit breaker has tripped for a conversation.

        Caller must hold ``state.lock`` — read-then-write of
        ``state.paused_until`` and ``state.turn_times`` must be
        atomic with the surrounding dispatch decision (issue #440).
        """

        now = time.monotonic()
        if now < state.paused_until:
            return True
        cutoff = now - self._cb_window_sec
        state.turn_times = [t for t in state.turn_times if t > cutoff]
        if len(state.turn_times) >= self._cb_max_turns:
            state.paused_until = now + self._cb_pause_sec
            log.warning(
                "Circuit breaker tripped for %s: %d turns in %ds, pausing %ds",
                state.conv_id[:8],
                len(state.turn_times),
                self._cb_window_sec,
                self._cb_pause_sec,
            )
            return True
        return False

    def _circuit_breaker_record(self, state: ConversationState) -> None:
        """Record an agent turn completion for circuit breaker tracking.

        Caller must hold ``state.lock``.
        """

        state.turn_times.append(time.monotonic())

    # -- Public API ------------------------------------------------------------

    async def enqueue_turn(
        self,
        conv_id: str,
        *,
        kind: TurnKind,
        prompt: str,
        history: list | None = None,
        task_mode: TaskMode | None = None,
        context_setup: Callable | None = None,
        user_id: str = "",
        archive_text: str = "",
        attachments: list[dict] | None = None,
        command_ctx: Any = None,
        wiki_page: str | None = None,
        metadata: dict | None = None,
        bypass_wake_rate_limit: bool = False,
    ) -> TurnFuture:
        """Submit a turn of any kind. Returns the turn's ``TurnFuture``,
        which resolves when the turn completes; its ``rate_limited`` and
        ``queued`` flags describe how the dispatch decision went."""
        # Startup recovery reads archives and inboxes directly; a turn that
        # starts mid-scan could race those reads (#1645). Transports are
        # already listening, so requests wait here instead of blocking boot.
        await self.wait_for_startup_recovery()
        # Ephemeral TTL (#2798): check expiry before refreshing the activity
        # clock, so an idle-expired conversation is dropped instead of
        # resurrected by this turn. note_activity is a no-op for ids that
        # are not ephemeral.
        self._check_ephemeral_expiry(conv_id)
        note_activity(conv_id)
        state = self._get_or_create(conv_id)
        future = TurnFuture()

        # Dispatch decision runs under state.lock so the busy-check /
        # circuit-breaker / wake-limiter reads are atomic with the
        # decision to queue vs. start a turn. The lock is held across
        # the user_message emit and the synchronous body of
        # _start_turn (which sets busy=True before scheduling the
        # agent task), but the agent task itself runs without the
        # lock. See issue #440.
        async with state.lock:
            # WAKE-kind: rate limiter — drop excess wakes within the window.
            # Calendar events pass bypass_wake_rate_limit=True because a
            # reminder must not be dropped.
            if kind is TurnKind.WAKE:
                if bypass_wake_rate_limit:
                    future.rate_limited = False
                else:
                    now = time.monotonic()
                    cutoff = now - self._wake_window_sec
                    state.wake_times = [t for t in state.wake_times if t > cutoff]
                    if len(state.wake_times) >= self._wake_max_per_window:
                        log.warning(
                            "Wake rate limit exceeded for conv %s (%d wakes in last %ds) — dropping wake",
                            conv_id[:8],
                            len(state.wake_times),
                            self._wake_window_sec,
                        )
                        future.rate_limited = True
                        future.set_result(None)
                        return future
                    state.wake_times.append(now)
                    future.rate_limited = False

            # USER-kind only: circuit breaker check + user_message event emission.
            if kind is TurnKind.USER:
                if self._circuit_breaker_tripped(state):
                    log.warning("Dropping message for paused conversation %s", conv_id[:8])
                    future.set_result(None)
                    return future
                await self.emit(
                    conv_id,
                    {
                        "type": "user_message",
                        "text": archive_text or prompt,
                        "user_id": user_id,
                        # Mirror the upload metadata the originating tab
                        # already has. Other tabs (and a client rebuilding
                        # from the live echo) render attachments from this
                        # frame, not the archive (#2149).
                        "attachments": attachments or None,
                    },
                )

            import uuid
            from datetime import datetime, timezone

            now_iso = datetime.now(timezone.utc).isoformat()
            turn_id = uuid.uuid4().hex
            state.inmemory_turn_data[turn_id] = {
                "context_setup": context_setup,
                "command_ctx": command_ctx,
                "attachments": attachments,
                "history": history,
                "future": future,
            }

            restart_pending = bool(self.restart_coordinator and self.restart_coordinator.is_restart_pending())
            if state.busy or restart_pending:
                if restart_pending and not state.busy:
                    log.info("Restart pending; queued turn %s for conv %s", kind.value, conv_id[:8])
                else:
                    # Cancel-on-new-message: cancel the current turn if configured
                    # (USER kind only, same as previous send_message behavior)
                    if (
                        kind is TurnKind.USER
                        and self.config.agent.turn_on_new_message == "cancel"
                        and state.cancel_event
                        and not state.cancel_event.is_set()
                    ):
                        log.info("Conv %s busy, cancelling for new message", conv_id[:8])
                        state.cancel_event.set()
                        if state.agent_task and not state.agent_task.done():
                            state.agent_task.cancel()

                    # Steering message: flag the current agent loop to exit after the current tool call
                    if (
                        kind is TurnKind.USER
                        and metadata
                        and metadata.get("steering")
                        and state.steer_event
                        and not state.steer_event.is_set()
                    ):
                        log.info("Conv %s busy, setting steering event", conv_id[:8])
                        state.steer_event.set()

                    log.info("Conv %s busy, queued message", conv_id[:8])

                future.queued = True

                # Persist the queued turn for crash recovery: a queued turn
                # must survive restarts, so it lands in the inbox JSONL.
                # _drain_pending pops it when the conversation frees up (live)
                # or startup_scan resumes it after a restart. Immediate turns
                # skip the inbox entirely — they are not crash-recoverable
                # either way, so the old append-then-pop was pure O(n) I/O
                # waste (#1353).
                from .inbox import _append_inbox

                try:
                    _append_inbox(
                        self.config,
                        conv_id,
                        {
                            "turn_id": turn_id,
                            "kind": kind.value if hasattr(kind, "value") else kind,
                            "text": prompt,
                            "user_id": user_id,
                            "archive_text": archive_text,
                            "wiki_page": wiki_page,
                            # Wire boundary: the inbox JSONL stores the raw string;
                            # parse_task_mode turns it back into a member on drain.
                            "task_mode": task_mode.value if task_mode is not None else None,
                            "metadata": metadata,
                            "attachments": attachments,
                            "timestamp": now_iso,
                        },
                    )
                except Exception as e:
                    # Don't leak the in-memory slot if persistence fails;
                    # propagate so the caller sees the error as before.
                    state.inmemory_turn_data.pop(turn_id, None)
                    log.error("Failed to persist queued turn %s for conv %s: %s", turn_id, conv_id[:8], e)
                    raise
                return future

            future.queued = False

            # Not busy: start the turn immediately. No inbox round-trip —
            # a turn that starts now is not crash-recoverable either way,
            # so the old append-then-pop was pure O(n) I/O waste (#1353).
            state.inmemory_turn_data.pop(turn_id, {})
            await self._start_turn(
                state,
                prompt,
                kind=kind,
                user_id=user_id,
                context_setup=context_setup,
                archive_text=archive_text,
                attachments=attachments,
                command_ctx=command_ctx,
                wiki_page=wiki_page,
                task_mode=task_mode,
                history=history,
                metadata=metadata,
                future=future,
            )
        return future

    async def send_message(
        self,
        conv_id: str,
        text: str,
        *,
        user_id: str = "",
        context_setup: Callable | None = None,
        archive_text: str = "",
        attachments: list[dict] | None = None,
        command_ctx: Any = None,
        wiki_page: str | None = None,
        steering: bool = False,
    ) -> None:
        """Submit user input (thin wrapper over enqueue_turn for the USER kind)."""
        await self.enqueue_turn(
            conv_id,
            kind=TurnKind.USER,
            prompt=text,
            user_id=user_id,
            context_setup=context_setup,
            archive_text=archive_text,
            attachments=attachments,
            command_ctx=command_ctx,
            wiki_page=wiki_page,
            metadata={"steering": steering},
        )

    async def respond_to_confirmation(
        self,
        conv_id: str,
        confirmation_id: str,
        approved: bool,
        *,
        always: bool = False,
        feedback: str = "",
        data: dict | None = None,
    ) -> None:
        """Resolve a pending confirmation request.

        Persists the response to the archive and wakes the suspended
        agent loop (if still running) or dispatches recovery (if the
        loop died).

        ``feedback`` carries a human or reviewer's denial feedback (#1559);
        the tool surfaces it to the agent in the denial result.

        ``data`` carries free-form response payload (widget selections,
        etc.).

        Concurrency: the pending-confirmation match, archive write,
        response-slot claim, pending-state clear, and waiter capture
        all happen under ``state.lock`` so the durable record exists
        before any waiter or concurrent claimer can observe the
        claim (issue #440 + Copilot review on #484); the archive/claim
        ordering itself is delegated to ``_resolve_slot`` (#1349). Emit and the
        downstream wake / recovery dispatch run OUTSIDE the lock:
        emit awaits subscribers (arbitrary I/O) and the recovery
        handler may also do arbitrary I/O.
        """
        # A click can arrive from a restored UI before recovery has
        # repopulated pending confirmations (#1645).
        await self.wait_for_startup_recovery()
        state = self._conversations.get(conv_id)
        if not state:
            log.warning("No pending confirmation for conv %s", conv_id)
            return

        async with state.lock:
            if not state.pending_confirmation:
                log.warning("No pending confirmation for conv %s", conv_id)
                return
            if state.pending_confirmation.confirmation_id != confirmation_id:
                log.warning(
                    "Confirmation ID mismatch for conv %s: expected %s, got %s",
                    conv_id,
                    state.pending_confirmation.confirmation_id,
                    confirmation_id,
                )
                return
            # A previously-responded confirmation that hasn't been cleared
            # yet (e.g. running-loop case where request_confirmation hasn't
            # observed the event) — skip rather than double-dispatch.
            if state.confirmation_response is not None:
                log.warning(
                    "Confirmation %s already has a response, ignoring duplicate respond_to_confirmation for conv %s",
                    confirmation_id,
                    conv_id,
                )
                return

            response = ConfirmationResponse(
                confirmation_id=confirmation_id,
                approved=approved,
                always=always,
                feedback=feedback,
                data=data or {},
            )
            # Archive-before-claim ordering is owned by the shared slot
            # helper (#1349): it appends the response to the archive
            # BEFORE mutating the pending/event/response triple, so a
            # concurrent waiter or claimer can never observe a resolution
            # that isn't durable yet, and a failed archive write leaves the
            # triple untouched for retry (Copilot review on #484).
            try:
                resolution = self._resolve_slot(state, conv_id, response=response)
            except Exception:
                log.exception(
                    "respond_to_confirmation archive write failed for "
                    "conv %s; pending state untouched, caller may retry",
                    conv_id[:8],
                )
                raise
            # The helper captured the pending request AND atomically cleared
            # all pending state under the lock. Clearing there (rather than
            # after the I/O) means a concurrent `request_confirmation` for a
            # NEW request can land in the gap and write its own pending state
            # without overwriting ours; our recovery dispatch uses
            # `claimed_request` (a local variable), not state. The
            # waiter_event is captured for the running-loop wake path before
            # it's cleared. (Copilot review on #484.)
            # The pre-checks above guarantee a pending request under this same
            # lock, so the helper's captured request is non-None here.
            assert resolution.request is not None
            claimed_request = resolution.request
            waiter_event = resolution.waiter_event
            # Queue-promotion ownership splits on waiter presence:
            #   * Live waiter: it clears ``confirmation_response``
            #     itself and calls
            #     ``_clear_active_and_promote_unlocked`` from its
            #     post-wait block.
            #   * No waiter (recovery path below): we clear
            #     ``confirmation_response`` and explicitly call
            #     ``_promote_next_confirmation_unlocked`` after the
            #     recovery handler dispatches, so queued entries
            #     don't get orphaned.
            # We do NOT promote here under the same lock as the claim,
            # because that would clobber a live waiter's view of
            # ``confirmation_response``. (Issue #485.)

        # The operator answered (possibly in the transcript, before the
        # phone escalation fired): drop any armed deferred confirmation push
        # (#1664). Fail-open — the archive write already succeeded.
        from .notification_escalation import cancel_escalations

        cancel_escalations(confirmation_id)

        # Emit to subscribers outside the lock (subscriber awaits may
        # do arbitrary I/O). If emit fails, the response is already
        # durable in the archive and the waiter has observed our
        # claim — subscribers may be out of sync but no persistent
        # inconsistency results, so we log and continue.
        try:
            emit_payload: dict[str, Any] = {
                "type": "confirmation_response",
                "confirmation_id": confirmation_id,
                "approved": approved,
            }
            if response.feedback:
                emit_payload["feedback"] = response.feedback
            if response.data:
                emit_payload["data"] = response.data
            await self.emit(conv_id, emit_payload)
        except Exception:
            log.exception(
                "respond_to_confirmation emit failed for conv %s (archive write already succeeded); continuing",
                conv_id[:8],
            )

        if waiter_event is not None:
            # Running loop: wake it. request_confirmation will read
            # state.confirmation_response under the lock (we already
            # cleared pending_confirmation / confirmation_event
            # above; request_confirmation's success path tolerates
            # those being None) and then clear confirmation_response
            # and promote the next queued confirmation (issue #485).
            waiter_event.set()
        else:
            # No running loop — dispatch recovery using the request
            # captured under the lock above. The slot is already
            # cleared (pending_confirmation = None, confirmation_event
            # = None); confirmation_response is still set to mark the
            # claim. On handler failure, restore pending state so the
            # next retry / startup recovery can proceed.
            async with state.lock:
                state.confirmation_response = None
            log.info("No running loop for conv %s, dispatching recovery", conv_id)
            try:
                result = await self._dispatch_recovery(conv_id, claimed_request, response)
                log.info("Recovery result for conv %s: %s", conv_id[:8], result)
            except Exception:
                log.exception(
                    "Recovery dispatch failed for conv %s; restoring pending state so retry can proceed", conv_id[:8]
                )
                async with state.lock:
                    # Restore only if nothing else has taken the slot.
                    if state.pending_confirmation is None:
                        state.pending_confirmation = claimed_request
                raise
            # Recovery dispatched successfully. There's no running
            # waiter to promote the queue, so do it ourselves: if any
            # request_confirmation calls landed while the recovered
            # confirmation was active, they're queued and need
            # promotion. ``_promote_next_confirmation_unlocked`` is a
            # no-op if a parallel request_confirmation already won the
            # active slot. The promoted request's own queued waiter
            # will emit its ``confirmation_request`` payload when it
            # wakes; we don't emit here. (Issue #485.)
            async with state.lock:
                self._promote_next_confirmation_unlocked(state, conv_id)
            await self._publish_status(conv_id, self.get_activity_status(conv_id))

    async def cancel_pending_confirmation(self, conv_id: str) -> bool:
        """Drop a pending confirmation without triggering recovery.

        Used when the caller is itself unwinding (e.g., the agent loop
        racing the confirmation await against a cancel and the cancel
        won). Persists a denial response to the archive so reload sees
        the request as resolved, and clears the manager state so a
        future submission attempt is a no-op rather than reviving the
        cancelled turn. Returns True if a pending confirmation was
        cleared, False otherwise.

        State mutations run under ``state.lock`` so a concurrent
        ``respond_to_confirmation`` can't see the request as still
        pending after we've started clearing it (issue #440); the
        archive/claim ordering itself is delegated to ``_resolve_slot``
        (#1349). If a responder has already claimed the slot
        (``state.confirmation_response is not None``), cancellation is
        a no-op: the responder's answer wins and we must NOT persist a
        denial that contradicts an already-emitted approval
        (Copilot review on #484).
        """
        await self.wait_for_startup_recovery()
        state = self._conversations.get(conv_id)
        if not state:
            return False
        async with state.lock:
            if not state.pending_confirmation:
                return False
            if state.confirmation_response is not None:
                # A responder already claimed the slot — let their
                # response stand. Cancellation arrived too late.
                log.info(
                    "cancel_pending_confirmation arrived after "
                    "responder claimed slot for conv %s; "
                    "deferring to responder",
                    conv_id[:8],
                )
                return False
            # Archive-before-claim ordering and the live-waiter / no-waiter
            # split are owned by the shared slot helper (#1349): it persists
            # the denial BEFORE mutating the pending/event/response triple, so
            # a concurrent waiter or claimer can never observe a resolution
            # that isn't durable yet, and a failed archive write leaves the
            # triple untouched for retry (Copilot review on #484). With a live
            # waiter the denial is stored for it to consume; without one the
            # slot clears and the next queued entry promotes directly.
            try:
                resolution = self._resolve_slot(state, conv_id, cancelled=True)
            except Exception:
                log.exception(
                    "cancel_pending_confirmation archive write failed for conv %s; pending state untouched", conv_id[:8]
                )
                raise
            # The pending check above guarantees a request under this same
            # lock, so the helper's captured request is non-None here.
            assert resolution.request is not None
            request = resolution.request
            waiter_event = resolution.waiter_event
        # The request is cancelled: a deferred confirmation push must not
        # fire for it (#1664). Fail-open.
        from .notification_escalation import cancel_escalations

        cancel_escalations(request.confirmation_id)

        # Signal the live waiter outside the lock so its post-wait
        # block can acquire the lock and consume our denial.
        # request_confirmation will null out confirmation_response
        # itself under the lock and promote the next queued entry.
        if waiter_event is not None:
            waiter_event.set()
        else:
            await self._publish_status(conv_id, self.get_activity_status(conv_id))
        return True

    def note_assistant_archived(self, conv_id: str, *, has_content: bool) -> None:
        """Record that the agent loop archived an assistant message.

        Every archived message ends the live segment, including a
        thinking-only tool-call row whose text streamed earlier — replaying
        it as `stream_state` would duplicate the archived thinking (#1439).
        The cancel handler's `partial_assistant_archived` flag still tracks
        only messages with text content, avoiding a double-write of the
        partial body (issue #491).
        """
        state = self._conversations.get(conv_id)
        if state is not None:
            state.current_iteration_assistant_chunks = []
            state.current_iteration_thinking_chunks = []
            if has_content:
                state.partial_assistant_archived = True

    def note_cancel_observed_by_agent(self, conv_id: str) -> None:
        """Mark that the agent loop observed the cancel signal cleanly
        (iteration-start check or streaming short-circuit). The manager's
        normal-completion path uses this flag rather than raw
        `cancel_event.is_set()` so a cancel arriving *after* the turn
        already completed normally doesn't spuriously persist a cancel
        marker (issue #491).
        """
        state = self._conversations.get(conv_id)
        if state is not None:
            state.cancel_observed_by_agent = True

    def _write_cancel_marker_once(
        self,
        conv_id: str,
        state: ConversationState,
    ) -> None:
        """Persist the canonical cancel marker (and any streamed partial)
        for this turn, exactly once across both the iteration-start
        cancel path and the CancelledError handler (issue #491).

        Each archive append updates `state` immediately on success so
        that if marker-write fails mid-flight, a later retry doesn't
        double-write the partial body.
        """
        if state.cancel_marker_written:
            return
        partial = "".join(state.partial_assistant_chunks)
        # Step 1: persist any streamed partial that the agent loop
        # didn't already archive itself.
        if partial and not state.partial_assistant_archived:
            try:
                append_message(
                    self.config,
                    conv_id,
                    {
                        "role": "assistant",
                        "content": partial,
                    },
                )
                state.partial_assistant_archived = True
            except Exception as exc:
                log.warning(
                    "Failed to archive cancel partial for %s: %s",
                    conv_id,
                    exc,
                )
        # Step 2: persist the canonical marker. This is the load-bearing
        # signal; if it fails we leave the latch unset so a later cancel
        # call can retry the marker (the partial-archived flag protects
        # against duplicating the partial).
        try:
            append_message(
                self.config,
                conv_id,
                {
                    "role": "cancel_marker",
                    "content": CANCEL_MARKER_TEXT,
                },
            )
            state.cancel_marker_written = True
        except Exception as exc:
            log.warning(
                "Failed to write cancel marker for %s: %s",
                conv_id,
                exc,
            )

    def _write_turn_aborted_marker_once(
        self,
        conv_id: str,
        state: ConversationState,
    ) -> None:
        """Persist the canonical turn-aborted marker (and any streamed
        partial) for this turn, exactly once (issue #517).

        Parallel to `_write_cancel_marker_once`: same partial-then-marker
        order, same fail-open posture on archive-write failures, same
        latch-only-on-marker-success behavior so a future retry can
        still land the marker without duplicating the partial.

        Called from the generic `except Exception` handler in the agent
        run task. `CancelledError` is a `BaseException` (not `Exception`)
        so it never reaches this helper — the cancel and turn-aborted
        latches stay independent in practice.
        """
        if state.turn_aborted_marker_written:
            return
        partial = "".join(state.partial_assistant_chunks)
        # Step 1: persist any streamed partial that the agent loop
        # didn't already archive itself.
        if partial and not state.partial_assistant_archived:
            try:
                append_message(
                    self.config,
                    conv_id,
                    {
                        "role": "assistant",
                        "content": partial,
                    },
                )
                state.partial_assistant_archived = True
            except Exception as exc:
                log.warning(
                    "Failed to archive turn-aborted partial for %s: %s",
                    conv_id,
                    exc,
                )
        # Step 2: persist the canonical marker. If it fails we leave the
        # latch unset so a later call can retry the marker (the
        # partial-archived flag protects against duplicating the body).
        try:
            append_message(
                self.config,
                conv_id,
                {
                    "role": "turn_aborted",
                    "content": TURN_ABORTED_MARKER_TEXT,
                },
            )
            state.turn_aborted_marker_written = True
        except Exception as exc:
            log.warning(
                "Failed to write turn-aborted marker for %s: %s",
                conv_id,
                exc,
            )

    def _write_turn_error_record(self, conv_id: str, message: str) -> None:
        """Append a human-facing turn-error record to the archive (#2188).

        Parallel to the turn-aborted marker but for the transcript, not
        the model: the record carries the failure message so the web UI
        can render a persistent inline error that survives reload, while
        the model context keeps seeing only the canonical
        ``TURN_ABORTED_MARKER_TEXT``. The ``turn_error`` role is absent
        from ``context_types.ROLE_REMAP`` and ``LLM_ROLES``, so provider
        history never sees it. Fail-open on archive-write failures, same
        posture as the marker helpers.
        """
        try:
            append_message(
                self.config,
                conv_id,
                {
                    "role": "turn_error",
                    "content": message,
                },
            )
        except Exception as exc:
            log.warning(
                "Failed to write turn-error record for %s: %s",
                conv_id,
                exc,
            )

    async def cancel_turn(self, conv_id: str) -> None:
        """Cancel an in-progress agent turn.

        Reads ``state.cancel_event`` / ``state.agent_task`` under
        ``state.lock`` so the finally-block's null-out of those fields
        (which also runs under the lock) can't race the cancellation
        request (issue #440).
        """
        state = self._conversations.get(conv_id)
        if not state:
            return
        async with state.lock:
            cancel_event = state.cancel_event
            agent_task = state.agent_task
        if cancel_event:
            cancel_event.set()
        if agent_task and not agent_task.done():
            agent_task.cancel()
            log.info("Cancelled agent turn for conv %s", conv_id[:8])

    def cancel_side_question(self, conv_id: str) -> None:
        """Cancel any in-flight side questions for a conversation."""
        state = self._conversations.get(conv_id)
        if state:
            for ev in list(state.active_side_questions):
                ev.set()

    async def run_side_question(
        self,
        conv_id: str,
        question: str,
        *,
        side_history: list[dict[str, Any]] | None = None,
        cancel_event: asyncio.Event | None = None,
        on_chunk: Callable | None = None,
        model_name: str | None = None,
    ) -> dict[str, Any]:
        """Run an ephemeral explanation-only side question against the current conversation snapshot.

        Snapshots current conversation messages up to the current turn (including
        partial assistant text if streaming), strips all tools from the model call,
        uses an isolated Context and system prompt, and executes independently of
        the main task's busy flag and turn queue (issue #1141).
        """
        if cancel_event is None:
            cancel_event = asyncio.Event()
        state = self._get_or_create(conv_id)
        state.active_side_questions.add(cancel_event)

        # Snapshot current conversation messages up to current turn
        if state.history:
            raw_history = list(state.history)
        else:
            raw_history = list(self.load_history(conv_id))

        # Include partial assistant text if streaming currently and turn is busy (Finding 1)
        if state.busy and state.current_iteration_assistant_chunks:
            partial = "".join(state.current_iteration_assistant_chunks).strip()
            if partial and (not raw_history or raw_history[-1].get("content") != partial):
                raw_history.append({"role": "assistant", "content": partial})

        snapshot_messages = _flatten_side_question_history(raw_history)

        # Keep the pre-resolve list so the image budget can attribute filenames
        # to omission notices; to_thread keeps the Pillow downscale (#1011) off
        # the loop. Resolution mirrors the main loop's order: user attachments
        # first, then tool-result media, so side questions forward tool-result
        # images the same way (#2742).
        snapshot_originals = snapshot_messages
        snapshot_messages = await asyncio.to_thread(_resolve_side_question_media, self.config, snapshot_messages)

        # Image / payload budget (#1143): clamp the history's images to the
        # active provider's count/byte limits. Tool-result images still carry
        # their tool role here, so the rolling retention
        # (``image_budget.tool_result_max_images``) applies to side questions
        # just as it does to the main loop. Side questions strip all tools, so
        # none are counted toward the byte budget. Fails open on resolution.
        from .image_budget import apply_image_budget

        effective_model = (
            model_name or (state.persisted.active_model if state else "") or effective_default_model(self.config)
        )
        snapshot_messages, _image_report = apply_image_budget(
            self.config, effective_model, snapshot_messages, originals=snapshot_originals
        )

        # Side questions strip all tools: after budgeting, convert the tool
        # rows into plain user rows so no orphan tool row or archive-only key
        # (``media``, ``tool_call_id``, ``name``) reaches the provider (#2742).
        snapshot_messages = _tool_rows_to_user(snapshot_messages)

        messages: list[dict[str, Any]] = [{"role": "system", "content": SIDE_QUESTION_SYSTEM_PROMPT}]
        messages.extend(without_provider_data(snapshot_messages))

        if side_history:
            for sm in side_history:
                sm_role = sm.get("role", "user")
                sm_content = sm.get("content", "")
                if sm_role in ("user", "assistant") and sm_content:
                    messages.append({"role": sm_role, "content": sm_content})

        messages.append({"role": "user", "content": question})

        from .context import Context

        ctx = Context(config=self.config, event_bus=self.event_bus)
        ctx.extension_manager = self.extension_manager
        ctx.restart_coordinator = self.restart_coordinator
        ctx.conv_id = conv_id
        ctx.user_id = state.last_user_id if state else ""
        ctx.cancelled = cancel_event
        ctx.skip_reflection = True
        ctx.skip_vault_retrieval = True
        ctx.skip_archive = True
        ctx.tools.allowed = set()
        ctx.tools.extra = {}
        ctx.tools.extra_definitions = []

        # effective_model was resolved above (for the image budget); reuse it.
        ctx.active_model = effective_model

        chunks_received: list[str] = []

        async def handle_chunk(chunk_type: str, data: Any):
            if chunk_type == "text":
                if isinstance(data, str):
                    chunks_received.append(data)
                if on_chunk:
                    if asyncio.iscoroutinefunction(on_chunk):
                        await on_chunk(chunk_type, data)
                    else:
                        res = on_chunk(chunk_type, data)
                        if asyncio.iscoroutine(res):
                            await res

        try:
            response = await call_llm_streaming(
                self.config,
                messages,
                tools=None,
                on_chunk=handle_chunk,
                cancel_event=cancel_event,
                model_name=effective_model,
            )
            if on_chunk and not chunks_received and response and response.get("content"):
                await handle_chunk("text", response["content"])
            return response or {"role": "assistant", "content": "".join(chunks_received)}
        finally:
            state.active_side_questions.discard(cancel_event)

    async def shutdown(self, timeout: float = 15) -> None:
        """Wait for all in-flight agent turns to complete, then clean up.

        Called during graceful shutdown so running turns can finish
        rather than being abandoned.
        """
        # Stop timers first so idle conversations cannot spawn new turns during shutdown (#1119 review)
        await self.scheduled_wakes.shutdown()
        await self.file_watches.shutdown()
        await self.calendar.shutdown()
        # Stop the idle compaction sweep so it cannot start a background
        # summarization mid-shutdown (#2736).
        await self.idle_compaction.stop()
        # Stop the ephemeral idle-TTL sweep (#2798) so its task cannot
        # outlive the server.
        await self.stop_ephemeral_sweep()

        tasks = [s.agent_task for s in self._conversations.values() if s.agent_task and not s.agent_task.done()]
        if tasks:
            log.info("Waiting for %d in-flight agent turn(s)...", len(tasks))
            done, pending = await asyncio.wait(tasks, timeout=timeout)
            if pending:
                log.warning("Shutdown timeout: cancelling %d agent turn(s)", len(pending))
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)

    def get_state(self, conv_id: str) -> ConversationState | None:
        """Get current conversation state, or None if not tracked."""
        self._check_ephemeral_expiry(conv_id)
        return self._conversations.get(conv_id)

    def set_subagent_task(self, conv_id: str, task: str) -> None:
        """Record the task description for a spawned subagent conversation (#1113).

        Called from the child-turn setup closure so `subagent_list` can
        report status + task per spawned subagent. No-op for conversations
        that aren't tracked (e.g. state not yet created).
        """
        state = self._conversations.get(conv_id)
        if state is not None:
            state.subagent_task = task

    def get_activity_status(self, conv_id: str) -> str:
        """Get current activity status of a conversation ('idle', 'busy', or 'waiting')."""
        self._check_ephemeral_expiry(conv_id)
        state = self._conversations.get(conv_id)
        if not state:
            return "idle"
        if state.pending_confirmation is not None:
            return "waiting"
        if state.busy:
            return "busy"
        return "idle"

    async def _publish_status(self, conv_id: str, status: str) -> None:
        """Publish a conversation_status event to the event bus."""
        if self.event_bus:
            await self.event_bus.publish(
                {
                    "type": "conversation_status",
                    "conv_id": conv_id,
                    "status": status,
                }
            )

    def set_initial_history(self, conv_id: str, history: list) -> None:
        """Pre-populate conversation history (e.g., for Mattermost thread-fork).

        Only sets the history if the conversation doesn't already have one.
        """
        state = self._get_or_create(conv_id)
        if not state.history:
            state.history = history

    async def append_note_to_history(self, conv_id: str, message: dict) -> None:
        """Append an out-of-band note to a conversation's live in-memory history.

        ``load_history`` serves the cached in-memory history for any
        conversation this process has already seen, so an archive-only
        append (``session_send(mode="note")``, #2177) would be invisible
        to the target's next turn. This appends the message in place,
        under the conversation's lock, so the next ``load_history``
        includes it. Conversations this process has not seen have no
        cache and pick the note up from the archive on first load.
        """
        state = self._conversations.get(conv_id)
        if state is None or not state.history:
            return
        note_activity(conv_id)
        async with state.lock:
            state.history.append(message)

    def set_flag(self, conv_id: str, key: str, value) -> None:
        """Set a per-conversation flag (e.g., skip_vault_retrieval, active_model).

        Persisted-state fields (those declared on ``PersistedTurnState``)
        are written through to ``state.persisted.<key>``; other keys
        fall through to direct ``ConversationState`` attributes.
        """
        state = self._get_or_create(conv_id)
        if key in _PERSISTED_FIELD_NAMES:
            setattr(state.persisted, key, value)
            return
        if hasattr(state, key):
            setattr(state, key, value)
            return
        log.warning("Unknown conversation flag: %s", key)

    def subscribe(self, conv_id: str, callback: Callable) -> str:
        """Subscribe to a conversation's event stream. Returns subscription ID."""
        state = self._get_or_create(conv_id)
        sub_id = uuid4().hex[:12]
        state.subscribers[sub_id] = callback
        return sub_id

    def unsubscribe(self, conv_id: str, subscription_id: str) -> None:
        """Remove a subscriber from a conversation's event stream."""
        state = self._conversations.get(conv_id)
        if state:
            state.subscribers.pop(subscription_id, None)

    def has_subscribers(self, conv_id: str) -> bool:
        """True when at least one live transport/client subscription exists.

        Lets producers tell "someone is watching this conversation" from
        "nobody is" — e.g. the decision-request notification (#2341) fires
        only when the target has no live subscriber.
        """
        self._check_ephemeral_expiry(conv_id)
        state = self._conversations.get(conv_id)
        return bool(state and state.subscribers)

    async def emit(self, conv_id: str, event: dict) -> None:
        """Publish an event to all subscribers of a conversation.

        Awaits each subscriber sequentially. When called from the
        global event bus forwarder, the forwarder uses create_task
        to avoid blocking the bus.
        """
        state = self._conversations.get(conv_id)
        if not state or not state.subscribers:
            return
        event = {**event, "conv_id": conv_id}

        async def _call(sub_id, callback):
            try:
                if asyncio.iscoroutinefunction(callback):
                    await callback(event)
                else:
                    callback(event)
            except Exception:
                log.exception("Subscriber %s raised for conv %s", sub_id, conv_id)

        await asyncio.gather(
            *(_call(sid, cb) for sid, cb in list(state.subscribers.items())),
            return_exceptions=True,
        )

    def load_history(self, conv_id: str) -> list:
        """Load conversation history from archive.

        Returns in-memory history if available, otherwise loads from disk.
        For ephemeral conversations (#2798) there is no disk archive: the
        in-memory ``state.history`` is the only source, and an idle-expired
        conversation reports empty (its state was dropped).
        """
        self._check_ephemeral_expiry(conv_id)
        state = self._conversations.get(conv_id)
        if state and state.history:
            return state.history

        from .archive import restore_history

        history = restore_history(self.config, conv_id) or []

        # Cache in state
        state = self._get_or_create(conv_id)
        state.history = history
        return history

    def _promote_next_confirmation_unlocked(
        self,
        state: "ConversationState",
        conv_id: str,
    ) -> ConfirmationRequest | None:
        """Move the next queued confirmation (if any) into the active slot.

        Caller must hold ``state.lock``. Returns the promoted request so
        the caller can emit the ``confirmation_request`` event outside
        the lock, or None when there is nothing to promote (issue #485).

        Defensive precondition: if ``state.pending_confirmation`` is
        already non-None, the active slot is still claimed (e.g. the
        recovery branch's failed-dispatch restored the prior request,
        or a parallel ``request_confirmation`` already won the empty
        slot). In that case promote is a no-op so we don't clobber the
        active claim; the next clear-and-promote pass will pick the
        queue back up.

        Side effects under the caller's lock when a queued entry is
        promoted:
          - ``state.pending_confirmation = queued.request``
          - ``state.confirmation_event = asyncio.Event()``  (fresh)
          - ``state.confirmation_response = None``
          - ``queued.active_event = state.confirmation_event`` (so the
            waker doesn't need to re-read ``state.confirmation_event``
            after wake, avoiding a race window where a concurrent caller
            could null the field; Copilot review on #485 PR)
          - ``queued.promoted_event.set()``  (wakes the queued waiter)
        """
        if state.pending_confirmation is not None:
            return None
        if not state.confirmation_queue:
            return None
        queued = state.confirmation_queue.pop(0)
        state.pending_confirmation = queued.request
        state.confirmation_event = asyncio.Event()
        state.confirmation_response = None
        # Hand the freshly-installed event to the queued waiter
        # directly. Setting active_event BEFORE promoted_event.set()
        # ensures the wake-and-read sequence is race-free even though
        # the lock is released across the waiter's await.
        queued.active_event = state.confirmation_event
        queued.promoted_event.set()
        log.info("Promoted queued confirmation for conv %s: %s", conv_id[:8], queued.request.action_type.value)
        return queued.request

    def _clear_active_and_promote_unlocked(
        self,
        state: "ConversationState",
        conv_id: str,
    ) -> None:
        """Null out the active-confirmation triple and promote the next
        queued entry (if any).

        Caller must hold ``state.lock``. This is the post-resolution
        cleanup pattern shared by the three branches of
        ``request_confirmation``'s post-wait claim block and the
        already-promoted limb of the queued-waiter cancellation cleanup
        (issue #485). Extracting it ensures every clear-active path
        drives queue promotion the same way.
        """
        state.pending_confirmation = None
        state.confirmation_event = None
        state.confirmation_response = None
        self._promote_next_confirmation_unlocked(state, conv_id)

    def _resolve_slot(
        self,
        state: "ConversationState",
        conv_id: str,
        *,
        install: ConfirmationRequest | None = None,
        response: ConfirmationResponse | None = None,
        timed_out: bool = False,
        cancelled: bool = False,
        wait: bool = True,
    ) -> SlotResolution:
        """Resolve the active confirmation slot under ``state.lock``.

        Caller must hold ``state.lock``. One of ``install``, ``response``,
        ``timed_out``, or ``cancelled`` selects the operation; with none of
        them the caller is a waiter observing how its slot was resolved.

        Owns the archive-before-claim ordering shared by the four
        confirmation paths (``respond_to_confirmation``,
        ``cancel_pending_confirmation``, ``request_confirmation``, and
        ``post_confirmation``). Every operation that writes a durable row
        appends it BEFORE mutating the pending/event/response triple, so a
        concurrent waiter or claimer can never observe a resolution that is
        not yet in the archive. ``append_message`` is sync filesystem I/O,
        so this stays inside the caller's per-conversation lock.

        Outcomes:
          - ``promoted``: ``install`` moved a request into the empty active
            slot (a fresh event, or ``None`` when ``wait=False``).
          - ``claimed``: a response owns the slot. With a live waiter the
            caller wakes ``waiter_event`` and the waiter consumes the claim;
            without one the caller drives recovery then clears the claim.
          - ``timed_out``: no responder and the wait expired; the denial is
            already archived in ``response``.
          - ``cancelled``: cancellation supplied the denial, or the waiter
            observed a slot already cleared by cancellation (no archive
            write, because cancellation persisted its own denial).
        """
        if install is not None:
            if response is not None or timed_out or cancelled:
                raise ValueError("install cannot be combined with other slot operations")
            if state.pending_confirmation is not None:
                raise RuntimeError(f"_resolve_slot: conversation {conv_id[:8]} already has a pending confirmation")
            append_message(self.config, conv_id, install.to_archive_message())
            state.pending_confirmation = install
            state.confirmation_event = asyncio.Event() if wait else None
            state.confirmation_response = None
            return SlotResolution(
                outcome="promoted",
                request=install,
                waiter_event=state.confirmation_event,
            )

        if response is not None and (timed_out or cancelled):
            raise ValueError("response cannot be combined with timed_out/cancelled")
        if timed_out and cancelled:
            raise ValueError("timed_out and cancelled are mutually exclusive")

        pending = state.pending_confirmation

        if cancelled:
            if pending is None:
                raise RuntimeError(f"_resolve_slot: conversation {conv_id[:8]} has no pending confirmation to cancel")
            denial = ConfirmationResponse(
                confirmation_id=pending.confirmation_id,
                approved=False,
            )
            append_message(self.config, conv_id, denial.to_archive_message())
            waiter_event = state.confirmation_event
            state.pending_confirmation = None
            state.confirmation_event = None
            promoted = None
            if waiter_event is not None:
                # The live waiter consumes the denial and promotes later.
                state.confirmation_response = denial
            else:
                state.confirmation_response = None
                promoted = self._promote_next_confirmation_unlocked(state, conv_id)
            return SlotResolution(
                outcome="cancelled",
                request=pending,
                response=denial,
                waiter_event=waiter_event,
                promoted_request=promoted,
            )

        if response is not None:
            if pending is None:
                raise RuntimeError(
                    f"_resolve_slot: conversation {conv_id[:8]} has no pending confirmation to respond to"
                )
            append_message(self.config, conv_id, response.to_archive_message())
            waiter_event = state.confirmation_event
            state.confirmation_response = response
            state.pending_confirmation = None
            state.confirmation_event = None
            return SlotResolution(
                outcome="claimed",
                request=pending,
                response=response,
                waiter_event=waiter_event,
            )

        # Waiter post-wait observation: did a responder claim the slot, did
        # we time out, or did cancellation clear it out from under us?
        outcome: SlotOutcome
        claimed = state.confirmation_response
        if claimed is not None:
            outcome = "claimed"
            resolved = claimed
        elif timed_out and pending is not None:
            outcome = "timed_out"
            resolved = ConfirmationResponse(
                confirmation_id=pending.confirmation_id,
                approved=False,
            )
            append_message(self.config, conv_id, resolved.to_archive_message())
        else:
            outcome = "cancelled"
            resolved = None
        state.pending_confirmation = None
        state.confirmation_event = None
        state.confirmation_response = None
        promoted = self._promote_next_confirmation_unlocked(state, conv_id)
        return SlotResolution(
            outcome=outcome,
            request=pending,
            response=resolved,
            promoted_request=promoted,
        )

    async def _emit_confirmation_request(
        self,
        state: "ConversationState",
        conv_id: str,
        request: ConfirmationRequest,
    ) -> None:
        payload = _confirmation_request_payload(request)
        await self.emit(conv_id, payload)
        # Also publish on the global bus so out-of-band channels (e.g. the
        # ntfy push adapter, #1494) can reach the user even when a
        # per-conversation subscriber (web UI) is attached. Mattermost's
        # wake-delivery subscriber only acts on ``transport ==
        # "mattermost"``, so the extras below stay limited to the no-
        # subscriber fallback it already handled.
        bus_payload: dict[str, Any] = {**payload, "conv_id": conv_id}
        if not state.subscribers and getattr(state, "last_transport", "") == "mattermost":
            bus_payload.update(
                {
                    "channel_id": getattr(state, "last_channel_id", ""),
                    "thread_id": getattr(state, "last_thread_id", ""),
                    "transport": "mattermost",
                }
            )
        await self.event_bus.publish(bus_payload)

    async def request_confirmation(
        self,
        conv_id: str,
        request: ConfirmationRequest,
    ) -> ConfirmationResponse:
        """Request a confirmation from the user. Suspends the agent loop.

        Persists the request to the archive, emits to subscribers, and
        waits for a response (or timeout).

        Concurrency: the waiting-state setup and the post-response /
        post-timeout cleanup run under ``state.lock`` so the
        pending_confirmation / confirmation_event / confirmation_response
        triple is mutated atomically and racing
        ``respond_to_confirmation`` / ``cancel_pending_confirmation``
        callers observe a consistent view (issue #440). The lock is
        released across the ``confirmation_event.wait()`` await so the
        responder can acquire it to set the event.

        Queueing (issue #485): if another confirmation is already active
        on this conv, the new request is appended to
        ``state.confirmation_queue`` and the caller blocks on its own
        ``promoted_event`` (no timeout — ``request.timeout`` only starts
        once the request becomes active). When the active confirmation
        resolves (respond / cancel / timeout) the
        ``_promote_next_confirmation_unlocked`` helper moves the next
        queued request into the active slot and signals its waiter.
        """
        state = self._get_or_create(conv_id)

        # Imported at call time (rather than relying on the module-level
        # binding) so this method's own archive writes — the queue-branch and
        # post-wait timeout paths below — resolve through ``decafclaw.archive``.
        # The install path archives via the shared slot helper instead (#1349).
        from .archive import append_message

        # Install as the active confirmation, or queue behind it.
        async with state.lock:
            if state.pending_confirmation is None:
                # Archive-before-claim ordering is owned by the shared slot
                # helper (#1349): it appends the request to the archive
                # BEFORE installing it into the pending/event/response triple,
                # so a concurrent waiter or claimer can never observe an
                # install that isn't durable yet.
                resolution = self._resolve_slot(state, conv_id, install=request)
                event = resolution.waiter_event
                queued: _QueuedConfirmation | None = None
            else:
                # Archive at enqueue time so crash recovery sees every requested
                # confirmation, not only the currently-active one. A queued
                # request never becomes active on its own (it waits for the
                # active slot to free), so it must be persisted here rather than
                # at promotion — the helper only archives when it installs.
                append_message(self.config, conv_id, request.to_archive_message())
                queued = _QueuedConfirmation(request=request)
                state.confirmation_queue.append(queued)
                event = None  # filled in after promotion
                log.info(
                    "Conv %s has active confirmation; queued new request (%d in queue)",
                    conv_id[:8],
                    len(state.confirmation_queue),
                )

        if queued is None:
            # Active path: emit the confirmation_request event for the
            # transports to render UI (outside the lock — emit awaits
            # subscribers).
            request.timestamp = datetime.now(timezone.utc).isoformat()
            await self._emit_confirmation_request(state, conv_id, request)
        else:
            # Queued path: wait (no timeout) for promotion. The promote
            # helper will assign state.confirmation_event for our turn
            # before signalling, so we re-read it under the lock.
            #
            # Cancellation handling has two shapes (issue #485):
            #   1. Still queued: just drop our entry so no later
            #      promotion picks the dead waiter.
            #   2. Already promoted but cancel landed before we
            #      consumed the active slot: clear the slot and
            #      promote the next queued entry so the queue doesn't
            #      stall on our corpse. (state.pending_confirmation is
            #      ``request`` only in the just-promoted case — if a
            #      racing path already replaced it, leave the slot
            #      alone.)
            try:
                await queued.promoted_event.wait()
            except asyncio.CancelledError:
                async with state.lock:
                    if queued in state.confirmation_queue:
                        state.confirmation_queue.remove(queued)
                    elif state.pending_confirmation is request:
                        self._clear_active_and_promote_unlocked(state, conv_id)
                raise
            # The promote helper assigned our active event to
            # ``queued.active_event`` BEFORE signalling
            # ``promoted_event``, so we can capture it directly
            # without re-reading ``state.confirmation_event``. That
            # re-read had a narrow race window where a concurrent
            # caller could null the field (Copilot review on this PR).
            event = queued.active_event
            request.timestamp = datetime.now(timezone.utc).isoformat()
            await self._emit_confirmation_request(state, conv_id, request)

        await self._publish_status(conv_id, "waiting")
        # By either path (active or queued-then-promoted) ``event`` is
        # bound to the live ``state.confirmation_event`` for this
        # request.
        assert event is not None
        # Wait for response or timeout (lock not held — responder
        # needs to acquire it to claim the slot and set the event).
        try:
            if request.timeout is not None and request.timeout > 0:
                await asyncio.wait_for(event.wait(), timeout=request.timeout)
            else:
                await event.wait()
            timed_out = False
        except asyncio.TimeoutError:
            timed_out = True

        # Claim the response slot under the lock atomically with the
        # state read, so a late responder racing the timeout decision
        # can't slip in between the read and the archive write / emit
        # / null-out. Three possible states inside the lock:
        # 1. responder already claimed `confirmation_response` — honor
        #    it (cooperative path on signaled event, or responder won
        #    a tight race against the timeout)
        # 2. timed out with no responder — synthesize a timeout denial
        #    and persist it
        # 3. signaled but no response — cancel_pending_confirmation
        #    raced and cleared the slot; treat as denial without
        #    archiving (cancel already wrote its own denial)
        # (Copilot review on #484.)
        # Each branch ends by promoting the next queued confirmation
        # (if any) under the same lock so the queue can't stall (issue
        # #485). The promote helper signals the queued waiter; the
        # caller (us) emits the new confirmation_request after lock
        # release.
        needs_timeout_emit = False
        async with state.lock:
            claimed = state.confirmation_response
            if claimed is not None:
                response = claimed
            elif timed_out:
                log.info("Confirmation timed out for conv %s: %s", conv_id[:8], request.message)
                response = ConfirmationResponse(
                    confirmation_id=request.confirmation_id,
                    approved=False,
                )
                try:
                    append_message(
                        self.config,
                        conv_id,
                        response.to_archive_message(),
                    )
                except Exception:
                    log.exception(
                        "Timeout archive write failed for conv %s; leaving pending state intact for retry", conv_id[:8]
                    )
                    raise
                needs_timeout_emit = True
            else:
                # Signaled but no response — `cancel_pending_confirmation`
                # cleared the slot. Return a denial; cancel has already
                # written its own denial to the archive.
                response = ConfirmationResponse(
                    confirmation_id=request.confirmation_id,
                    approved=False,
                )
                log.info(
                    "Confirmation for conv %s was cancelled out from under the waiter; returning denial", conv_id[:8]
                )
            # All three branches converge on the same post-resolution
            # cleanup: null out the active-confirmation triple and
            # promote the next queued entry. The shared helper keeps
            # the three branches from drifting (issue #485).
            self._clear_active_and_promote_unlocked(state, conv_id)

        # Any resolution (response, timeout, or cancel) means the deferred
        # confirmation push must not fire later (#1664).
        from .notification_escalation import cancel_escalations

        cancel_escalations(request.confirmation_id)

        if needs_timeout_emit:
            await self.emit(
                conv_id,
                {
                    "type": "confirmation_response",
                    "confirmation_id": request.confirmation_id,
                    "approved": False,
                    "timed_out": True,
                },
            )
        # Note: when ``_promote_next_confirmation_unlocked`` promoted
        # an entry, the promoted request's own queued waiter (in
        # another ``request_confirmation`` call) is now awake and will
        # emit its own ``confirmation_request`` payload — we
        # deliberately don't emit here to avoid duplicate emits per
        # promotion (issue #485).
        if state.pending_confirmation is None and state.busy:
            await self._publish_status(conv_id, "busy")

        return response

    async def post_confirmation(
        self,
        conv_id: str,
        request: ConfirmationRequest,
    ) -> None:
        """Post a pending confirmation WITHOUT awaiting it.

        Used by workflow suspends: the workflow turn ENDS at a user_input,
        so there is no live waiter. We persist + install the request as the
        active confirmation but deliberately leave ``confirmation_event``
        None, so ``respond_to_confirmation`` routes resolution through the
        recovery dispatch path (registered handler), not a waiter wake. The
        archive-before-claim ordering and the no-waiter install are delegated
        to ``_resolve_slot`` (#1349) with ``wait=False``.
        """
        state = self._get_or_create(conv_id)
        async with state.lock:
            if state.pending_confirmation is not None:
                # Unreachable by design: a workflow suspend ENDS the turn and
                # the per-conversation busy flag serializes turns, so the slot
                # is always free when a workflow posts. If we somehow get here,
                # fail loudly — queuing a no-waiter confirmation would let
                # promotion install a live event and route resolution to the
                # waiter-wake branch (nobody listening), silently stalling the
                # workflow. A loud error is diagnosable; a silent stall is not.
                # Raising BEFORE the archive write below means the rejected
                # request leaves no orphan confirmation_request row for
                # startup_scan to recover as a ghost pending confirmation with
                # no backing workflow (Copilot review on PR #573).
                raise RuntimeError(
                    f"post_confirmation: conversation {conv_id[:8]} already has "
                    f"a pending confirmation; workflow-turn serialization "
                    f"invariant violated"
                )
            # Archive-before-claim ordering is owned by the shared slot helper
            # (#1349): it appends the request to the archive BEFORE installing
            # it into the pending/event/response triple, so the durable record
            # and in-memory state are never one without the other. With
            # ``wait=False`` it leaves ``confirmation_event`` None, routing
            # resolution through the recovery dispatch path (no live waiter).
            self._resolve_slot(state, conv_id, install=request, wait=False)
        await self.emit(conv_id, _confirmation_request_payload(request))
        await self._publish_status(conv_id, "waiting")

    # -- Internal methods ------------------------------------------------------

    async def _start_turn(
        self,
        state: ConversationState,
        text: str,
        *,
        kind: TurnKind = TurnKind.USER,
        user_id: str = "",
        context_setup: Callable | None = None,
        archive_text: str = "",
        attachments: list[dict] | None = None,
        command_ctx: Any = None,
        wiki_page: str | None = None,
        task_mode: TaskMode | None = None,
        history: list | None = None,
        metadata: dict | None = None,
        future: asyncio.Future | None = None,
    ) -> None:
        """Start an agent turn as an asyncio task.

        Context construction and wiring live in ``_build_context`` (#1347);
        this method handles the busy-state transition, wires the global-bus
        event forward callback, and dispatches the turn's
        :class:`_TurnLifecycle` as an asyncio task (#1348).

        Caller must hold ``state.lock``. The lock is held across this
        method's synchronous setup (so ``state.busy = True`` is set
        before concurrent enqueues observe it) but is released before
        the agent task itself runs — ``asyncio.create_task(lifecycle.run())``
        schedules the lifecycle and returns immediately. The finally
        block inside ``_TurnLifecycle.run`` re-acquires the lock to reset
        ``busy`` / ``agent_task`` / ``cancel_event`` (issue #440).
        """
        conv_id = state.conv_id
        state.busy = True
        state.busy_kind = kind
        state.cancel_event = asyncio.Event()
        state.steer_event = asyncio.Event()
        try:
            await self._publish_status(conv_id, "busy")
        except BaseException:
            state.busy = False
            state.busy_kind = None
            state.agent_task = None
            raise

        # Active-turn marker (#2664): written once the busy transition is
        # committed, so a crash mid-turn leaves startup_scan a record of the
        # in-flight turn. Fail-open: a marker write error must not stop the
        # turn.
        self._write_turn_checkpoint(state, kind)

        built = await self._build_context(
            state,
            kind=kind,
            user_id=user_id,
            context_setup=context_setup,
            command_ctx=command_ctx,
            wiki_page=wiki_page,
            task_mode=task_mode,
            history=history,
            metadata=metadata,
        )
        ctx = built.ctx
        user_id = built.user_id
        history = built.history

        # Emit turn_start
        await self.emit(conv_id, {"type": "turn_start"})

        # Forward global event bus events for this context to subscribers.
        # Uses a sync callback with create_task to avoid blocking the
        # event bus publish loop.
        forward_tasks: set[asyncio.Task] = set()

        def on_global_event(event):
            if event.get("context_id") != ctx.context_id:
                return

            async def _forward():
                await self.emit(conv_id, event)
                if not state.subscribers and getattr(state, "last_transport", "") == "mattermost":
                    if event.get("type") == "tool_media_uploaded":
                        await self.event_bus.publish(
                            {
                                "type": "tool_media_uploaded_fallback",
                                "conv_id": conv_id,
                                "file_ids": event.get("file_ids", []),
                                "channel_id": getattr(state, "last_channel_id", ""),
                                "thread_id": getattr(state, "last_thread_id", ""),
                                "transport": "mattermost",
                            }
                        )

            task = asyncio.create_task(_forward())
            forward_tasks.add(task)
            task.add_done_callback(forward_tasks.discard)

        bus_sub_id = self.event_bus.subscribe(on_global_event)

        # Create the turn task. The lifecycle object carries every value
        # the nested closure used to capture (#1348); run() settles the
        # turn and re-acquires state.lock in its finally block.
        lifecycle = _TurnLifecycle(
            manager=self,
            state=state,
            ctx=ctx,
            kind=kind,
            text=text,
            history=history,
            bus_sub_id=bus_sub_id,
            user_id=user_id,
            archive_text=archive_text,
            attachments=attachments,
            metadata=metadata,
            future=future,
            forward_tasks=forward_tasks,
        )

        state.agent_task = asyncio.create_task(lifecycle.run())

    async def _build_context(
        self,
        state: ConversationState,
        *,
        kind: TurnKind = TurnKind.USER,
        user_id: str = "",
        context_setup: Callable | None = None,
        command_ctx: Any = None,
        wiki_page: str | None = None,
        task_mode: TaskMode | None = None,
        history: list | None = None,
        metadata: dict | None = None,
    ) -> _TurnContext:
        """Construct and wire the runtime context for one turn (#1347).

        Extracted from ``_start_turn`` so context construction is separate
        from streaming/confirmation wiring and turn execution. Caller must
        hold ``state.lock`` and have set ``state.cancel_event`` /
        ``state.steer_event`` (``_start_turn`` does both before calling).

        Returns the assembled :class:`_TurnContext`. Also records
        ``state.active_context`` and ``state.history`` so the rest of the
        turn lifecycle observes them.
        """
        conv_id = state.conv_id
        # -- Persist / inherit transport context --------------------------------
        # USER turns save their user_id and context_setup so that subsequent
        # WAKE turns (which have no transport of their own) can inherit them.
        if kind is TurnKind.USER:
            state.last_user_id = user_id
            state.last_context_setup = context_setup

        # WAKE turns with no explicit user_id / context_setup fall back to the
        # last USER turn's values so transport fields (channel_id, thread_id,
        # media_handler, etc.) propagate into the wake context.
        if kind is TurnKind.WAKE:
            if not user_id and state.last_user_id:
                user_id = state.last_user_id
            if context_setup is None and state.last_context_setup is not None:
                context_setup = state.last_context_setup

        # -- Build context based on turn kind -----------------------------------
        if kind in TASK_KINDS:
            # Background/task turns: use Context.for_task for sensible defaults
            # (skip_reflection=True, skip_vault_retrieval=True by default).
            effective_task_mode = task_mode if task_mode is not None else KIND_TASK_MODE[kind]
            ctx = Context.for_task(
                self.config,
                self.event_bus,
                user_id=user_id,
                conv_id=conv_id,
                channel_id=conv_id,
                task_mode=effective_task_mode,
            )
            ctx.extension_manager = self.extension_manager
            ctx.cancelled = state.cancel_event
            ctx.steer_event = state.steer_event
            ctx.wiki_page = wiki_page

            # WAKE turns fire on user conversations — restore per-conv state
            # so activated skills and preferences carry forward.
            if kind is TurnKind.WAKE:
                self._restore_per_conv_state(state, ctx)
        else:
            # USER turns — full interactive Context with per-conv state
            # restored. Decision (#575): WORKFLOW deliberately does NOT take
            # this path; it joined TASK_KINDS for Context.for_task semantics
            # (the engine only needs ctx.config + ctx.conv_id).
            ctx = Context(config=self.config, event_bus=self.event_bus)
            ctx.extension_manager = self.extension_manager
            ctx.restart_coordinator = self.restart_coordinator
            ctx.user_id = user_id
            ctx.channel_id = conv_id
            ctx.conv_id = conv_id
            ctx.cancelled = state.cancel_event
            ctx.steer_event = state.steer_event
            ctx.wiki_page = wiki_page

            # Restore per-conversation state from previous turns
            self._restore_per_conv_state(state, ctx)

        state.active_context = ctx
        # Per-turn routing metadata (#2286). Set on BOTH branches above so a
        # turn kind that gains an archiving consumer does not silently lose it;
        # ``turn_metadata`` defaults to {} and metadata may be None.
        ctx.turn_metadata = dict(metadata or {})
        # Apply command context if provided
        if command_ctx:
            from .commands import apply_command_ctx

            apply_command_ctx(ctx, command_ctx)
            ctx.tools.extra_definitions = command_ctx.tools.extra_definitions

        # Let the transport set transport-specific fields
        if context_setup:
            if asyncio.iscoroutinefunction(context_setup):
                await context_setup(ctx)
            else:
                context_setup(ctx)

        if kind is TurnKind.USER or kind is TurnKind.WAKE:
            state.last_channel_id = getattr(ctx, "channel_id", "")
            state.last_thread_id = getattr(ctx, "thread_id", "")
            state.last_transport = getattr(ctx, "transport", "")

        # Reset cancel/partial accounting so this turn starts clean and
        # a subsequent cancel only persists what we actually streamed.
        state.partial_assistant_chunks = []
        state.partial_assistant_thinking_chunks = []
        state.partial_assistant_archived = False
        state.cancel_observed_by_agent = False
        state.cancel_marker_written = False
        state.turn_aborted_marker_written = False
        state.current_iteration_assistant_chunks = []
        state.current_iteration_thinking_chunks = []

        # Set up streaming callback that emits to subscribers.
        # WAKE turns don't stream: the agent may emit BACKGROUND_WAKE_OK to
        # suppress the final message, and streaming would have already
        # delivered the prefix before the suppression gate fires.
        from .config import resolve_streaming

        if kind is not TurnKind.WAKE and resolve_streaming(self.config, ctx.active_model):

            async def on_stream_chunk(chunk_type, data):
                if chunk_type == "text":
                    if isinstance(data, str):
                        state.partial_assistant_chunks.append(data)
                        state.current_iteration_assistant_chunks.append(data)
                    await self.emit(
                        conv_id,
                        {
                            "type": "chunk",
                            "text": data,
                        },
                    )
                elif chunk_type == "thinking":
                    if isinstance(data, str):
                        state.partial_assistant_thinking_chunks.append(data)
                        state.current_iteration_thinking_chunks.append(data)
                    await self.emit(
                        conv_id,
                        {
                            "type": "chunk",
                            "thinking": data,
                        },
                    )
                elif chunk_type == "done":
                    await self.emit(conv_id, {"type": "stream_done"})
                elif chunk_type == "tool_call_start":
                    name = data.get("name", "") if isinstance(data, dict) else ""
                    await self.emit(
                        conv_id,
                        {
                            "type": "tool_call_start",
                            "name": name,
                        },
                    )

            ctx.on_stream_chunk = on_stream_chunk

        async def ctx_request_confirmation(request: ConfirmationRequest) -> ConfirmationResponse:
            if getattr(ctx, "is_unattended", False):
                action_name = (
                    request.action_type.value if hasattr(request.action_type, "value") else str(request.action_type)
                )
                log.warning(
                    "Confirmation requested on unattended turn (%s, action: %s); denying immediately",
                    ctx.task_mode.value,
                    action_name,
                )
                return ConfirmationResponse(
                    confirmation_id=request.confirmation_id,
                    approved=False,
                    data={"reason": f"Interactive confirmation unavailable on unattended turn ({ctx.task_mode.value})"},
                )
            return await self.request_confirmation(conv_id, request)

        # Manager-bound confirmation default; an existing binding wins —
        # delegate children inherit the parent's channel there (#2492).
        ctx.request_confirmation = ctx.request_confirmation or ctx_request_confirmation
        ctx.manager = self

        # Create the agent-facing terminal handle
        if self.terminal_registry:
            from decafclaw.terminals import AgentTerminalHandle

            ctx.terminal_registry = AgentTerminalHandle(self.terminal_registry)
        else:
            ctx.terminal_registry = None

        # Ephemeral conversation wiring (#2798): record the flag on the turn
        # so the tool layer refuses persistent side effects (scheduling,
        # calendar events, background subagents) and the composer mirrors it
        # onto ComposerState. Vault retrieval and scratchpad notes are not
        # injected into ephemeral conversations — the default for this mode.
        if is_ephemeral(conv_id):
            ctx.ephemeral = True
            ctx.skip_vault_retrieval = True

        # Load history — use caller-supplied history if provided, otherwise
        # load from archive for USER/WAKE, default to [] for other task kinds.
        if history is None:
            if kind in EPHEMERAL_TASK_KINDS:
                history = []
            else:
                history = self.load_history(conv_id)
        state.history = history

        return _TurnContext(ctx=ctx, user_id=user_id, history=history)

    def _restore_per_conv_state(self, state: ConversationState, ctx) -> None:
        """Restore persisted per-conversation state onto ctx.

        Walks every ``PersistedTurnState`` field through
        ``_PERSISTED_BINDINGS`` so adding a new persisted field can't
        silently drop out of restore. Falsy persisted values are
        skipped — preserves the sticky-once-set semantics that ctx
        defaults rely on (e.g. a fresh ctx born with
        ``skip_vault_retrieval=False`` shouldn't be clobbered by a
        default-False persisted value).

        Called for USER and WAKE turns — the kinds that share a live
        conversation across turns.
        """
        persisted = state.persisted
        for f in dc_fields(PersistedTurnState):
            _, writer = _PERSISTED_BINDINGS[f.name]
            value = getattr(persisted, f.name)
            if f.name in _REPLACEABLE_FIELDS:
                if isinstance(value, list):
                    writer(ctx, list(value) if value is not None else [])
                else:
                    writer(ctx, value)
            elif not value:
                continue
            else:
                writer(ctx, value)

    def _record_turn_recency(self, conv_id: str) -> None:
        """Mark ``conv_id`` as freshly updated in the web conversation index (#2295).

        The sidebar sorts by ``updated_at``, and before this the field moved
        only on a human websocket send (``web/websocket.py``) or a note-mode
        ``session_send``. Every other turn — a visible wake reply, a
        substantive background completion — left it frozen, so conversations
        with new content never rose and a delivery being probed for by its
        timestamp looked like a drop (#2286).

        Runs on the event loop on purpose: ``ConversationIndex._load``/`_save``
        is a synchronous read-modify-write that is only safe when no await
        sits between the read and the write (see the same note at
        ``tools/session_tools.py``). Do not move this to ``to_thread``.

        Best-effort: recency is presentation metadata, so an index write that
        fails (missing file, disk error) must not fail a turn that already
        settled successfully. ``touch`` is a no-op for conversations with no
        index entry, which is what keeps schedule/system
        conversations out of the sidebar.
        """
        from .web.conversations import ConversationIndex

        try:
            ConversationIndex(self.config).touch(conv_id)
        except Exception as exc:
            log.warning("Could not record recency for conv %s: %s", conv_id[:8], exc)

    def _save_conversation_state(self, state: ConversationState, ctx) -> None:
        """Persist ctx-driven state into ``state.persisted``.

        Only fields listed in ``_CTX_DRIVEN_FIELDS`` flow this way —
        externally-driven fields (e.g. ``active_model``, set via
        ``set_flag`` from the web UI) are owned by their setters and
        save never overwrites them.

        Truthy-only writes preserve the sticky semantics that the
        previous inline save logic had: once a ctx-driven flag becomes
        True for a conversation, save never flips it back to False.
        Replaceable fields (marked with metadata replaceable=True, such as
        collections and compaction-resettable cursors) use exact value
        replacement including empty lists and None.
        """
        persisted = state.persisted
        for f in dc_fields(PersistedTurnState):
            if f.name not in _CTX_DRIVEN_FIELDS:
                continue
            reader, _ = _PERSISTED_BINDINGS[f.name]
            value = reader(ctx)
            if f.name in _REPLACEABLE_FIELDS:
                if isinstance(value, list):
                    setattr(persisted, f.name, list(value) if value is not None else [])
                else:
                    setattr(persisted, f.name, value)
            elif value:
                setattr(persisted, f.name, value)

    async def _drain_pending(self, state: ConversationState) -> None:
        """Process queued entries one batch at a time.

        Contiguous USER entries at the head of the queue are combined into a
        single turn. Contiguous WAKE entries are likewise combined (#1961);
        any other kind pops a single entry and fires it on its own. The
        recursive _start_turn→_drain_pending path handles the rest of the
        queue once each batch completes.

        WAKE coalescing is suppressed while a WAKE turn is already running.
        The cascade this guards against is many completed jobs each queueing
        their own wake; the interrupting-message path deliberately cancels the
        running turn when a newer wake arrives, so merging into it would discard
        that newer wake's context. In that case one interrupt turn plus the
        remainder is the correct shape, not a single merged turn.

        Acquires ``state.lock`` around the pop-and-dispatch sequence so
        a concurrent ``enqueue_turn`` can't observe ``busy=False`` while
        we are mid-dispatch and start a competing turn (issue #440).
        Whoever grabs the lock first wins; the loser sees ``busy=True``
        set by the winner's ``_start_turn`` and queues.

        Re-checks ``state.busy`` under the lock and defers if another
        turn already won the dispatch race after the finally-block's
        ``busy=False`` reset (Copilot review on #484). The deferred
        turn will be picked up by the new in-flight turn's own
        finally-block drain.
        """
        from .inbox import _read_inbox, _write_inbox

        async with state.lock:
            if state.busy:
                log.debug("_drain_pending: conv %s already busy with a concurrent turn, deferring", state.conv_id[:8])
                return

            if self.restart_coordinator and self.restart_coordinator.is_restart_pending():
                log.debug("_drain_pending: restart pending, deferring turn for conv %s", state.conv_id[:8])
                return

            messages = _read_inbox(self.config, state.conv_id)
            if not messages:
                return

            def get_kind(k_str):
                for tk in TurnKind:
                    if tk.value == k_str:
                        return tk
                return TurnKind.USER

            first = messages[0]

            if get_kind(first["kind"]) is TurnKind.USER:
                run = []
                while messages and get_kind(messages[0]["kind"]) is TurnKind.USER:
                    run.append(messages.pop(0))

                _write_inbox(self.config, state.conv_id, messages)

                texts = [q["text"] for q in run]
                combined = "\n".join(texts)
                last = run[-1]

                all_attachments = []
                tail_futs = []
                head_fut = None

                for i, q in enumerate(run):
                    tid = q.get("turn_id")
                    inmem = state.inmemory_turn_data.pop(tid, {})
                    att = inmem.get("attachments") or q.get("attachments")
                    if att:
                        all_attachments.extend(att)
                    fut = inmem.get("future")
                    if i == len(run) - 1:
                        head_fut = fut
                    else:
                        if fut is not None:
                            tail_futs.append(fut)

                log.info("Draining %d queued USER message(s) for conv %s", len(run), state.conv_id[:8])

                if head_fut is not None and tail_futs:

                    def _fanout(fut: asyncio.Future, _tails: list = tail_futs) -> None:
                        result = None
                        if fut.done() and not fut.cancelled():
                            exc = fut.exception()
                            if exc is None:
                                result = fut.result()
                        for f in _tails:
                            if not f.done():
                                f.set_result(result)

                    head_fut.add_done_callback(_fanout)
                elif tail_futs:
                    for f in tail_futs:
                        if not f.done():
                            f.set_result(None)

                last_inmem = state.inmemory_turn_data.get(last.get("turn_id"), {})

                await self._start_turn(
                    state,
                    combined,
                    kind=TurnKind.USER,
                    user_id=last.get("user_id", ""),
                    context_setup=last_inmem.get("context_setup"),
                    archive_text=last.get("archive_text", ""),
                    attachments=all_attachments or None,
                    command_ctx=last_inmem.get("command_ctx"),
                    wiki_page=last.get("wiki_page"),
                    future=head_fut,
                )
            else:
                # Coalesce consecutive WAKE turns into one (#1961). Background
                # jobs that finish while this conversation is busy each queue
                # their own wake, and the old single-pop dispatch turned that
                # into a serial cascade: turn ends -> drain -> pop one -> turn
                # ends -> drain. K jobs cost K full model round-trips, each
                # discovering nothing new.
                #
                # Bounded to WAKE on purpose. WORKFLOW turns carry their own
                # continuation semantics and file-watch wakes are one-shot
                # facts; merging either would change behaviour this fix is not
                # about.
                #
                # Also skipped while a WAKE turn is already in flight: the
                # interrupting path cancels that turn when a newer wake lands,
                # so merging would throw away the newer wake's context.
                run = [messages.pop(0)]
                coalescing = get_kind(run[0]["kind"]) is TurnKind.WAKE and state.busy_kind is not TurnKind.WAKE
                if coalescing:
                    while messages and get_kind(messages[0]["kind"]) is TurnKind.WAKE:
                        run.append(messages.pop(0))

                _write_inbox(self.config, state.conv_id, messages)

                q = run[0]
                tid = q.get("turn_id")
                inmem = state.inmemory_turn_data.pop(tid, {})
                drain_setup = inmem.get("context_setup")
                meta = q.get("metadata") or {}
                sched_id = meta.get("schedule_id")
                if sched_id:
                    # Consume the queued record upon execution (both live and recovered) (#1119 review)
                    from .scheduled_wakes import load_scheduled_wakes, save_scheduled_wakes

                    schedules = load_scheduled_wakes(self.config, state.conv_id)
                    sched = next((s for s in schedules if s.schedule_id == sched_id), None)
                    if sched:
                        remaining = [s for s in schedules if s.schedule_id != sched.schedule_id]
                        try:
                            save_scheduled_wakes(self.config, state.conv_id, remaining)
                        except OSError:
                            pass

                        if drain_setup is None:
                            ch = sched.channel_id
                            th = sched.thread_id
                            tr = sched.transport

                            def drain_setup(ctx, _ch=ch, _th=th, _tr=tr):
                                if _ch:
                                    ctx.channel_id = _ch
                                if _th:
                                    ctx.thread_id = _th
                                if _tr:
                                    ctx.transport = _tr

                log.info("Draining queued %s turn for conv %s", q["kind"], state.conv_id[:8])

                # Merge a coalesced run into one prompt. The shed turns are not
                # discarded silently: their futures are resolved, their in-memory
                # turn data released, and their text is named in the merged
                # prompt so the agent can still see how many jobs reported and
                # what each said (#1961).
                text = q["text"]
                if len(run) > 1:
                    head_text = run[0].get("text") or ""
                    rest = [m.get("text") or "" for m in run[1:]]
                    text = (
                        f"{len(run)} wake turns were queued while this conversation was busy. "
                        f"They are combined into this one turn.\n\n"
                        f"First: {head_text}\n\n" + "\n\n".join(f"Also: {t}" for t in rest)
                    )
                    log.info(
                        "Coalesced %d queued WAKE turn(s) into one for conv %s",
                        len(run),
                        state.conv_id[:8],
                    )
                    for shed in run[1:]:
                        shed_tid = shed.get("turn_id")
                        # Each queued turn keeps its future in inmemory_turn_data
                        # under its own turn_id; pop before reading so nothing
                        # leaks when a coalesced turn never runs on its own.
                        shed_inmem = state.inmemory_turn_data.pop(shed_tid, {})
                        shed_fut = shed_inmem.get("future")
                        # Resolve it so no caller parks forever on a turn that
                        # will never start independently.
                        if shed_fut is not None and not shed_fut.done():
                            shed_fut.set_result(None)

                await self._start_turn(
                    state,
                    text,
                    kind=get_kind(q["kind"]),
                    user_id=q.get("user_id", ""),
                    context_setup=drain_setup,
                    archive_text=q.get("archive_text", ""),
                    attachments=inmem.get("attachments"),
                    command_ctx=inmem.get("command_ctx"),
                    wiki_page=q.get("wiki_page"),
                    task_mode=parse_task_mode(q.get("task_mode")),
                    history=inmem.get("history"),
                    metadata=q.get("metadata"),
                    future=inmem.get("future"),
                )

    # -- Startup recovery ------------------------------------------------------

    async def startup_scan(self, *, recover_workflows: bool = False) -> int:
        """Recover interrupted work in one pass over conversation directories.

        Called on server startup. The runner starts it as a background task
        so the HTTP listener is available first; turns and confirmation
        responses wait on the recovery gate until the scan's reads finish
        (#1645).

        One enumeration covers pending confirmations (archive tail),
        pending inbox turns, running workflow journals (when
        ``recover_workflows``), and un-cleared ``turn_checkpoint.json``
        markers left by turns interrupted mid-loop (when
        ``resume.enabled``, #2664). Archive tail reads are limited to
        archives modified inside the confirmation staleness window, so
        cost tracks recent activity rather than every conversation ever
        created.

        Returns the number of recovered confirmations.
        """
        started = time.monotonic()
        # Aware UTC cutoff (#2026). Archive timestamps carry an offset; a naive
        # local cutoff compared against them is wrong by the host's UTC offset.
        stale_cutoff = datetime.now(timezone.utc) - _CONFIRMATION_MAX_AGE
        mtime_cutoff = (datetime.now() - _CONFIRMATION_MAX_AGE - _CONFIRMATION_MTIME_MARGIN).timestamp()
        recovered = 0
        inbox_resumed = 0
        scanned = 0
        workflow_candidates: list[str] = []
        resume_candidates: list[tuple[str, dict]] = []

        from .inbox import _read_inbox

        try:
            for conv_id, conv_dir in iter_conversation_dirs(self.config):
                scanned += 1
                archive_file = conv_dir / "archive.jsonl"
                try:
                    archive_stat = archive_file.stat()
                except OSError:
                    # A crash between the inbox append and the first archive
                    # write leaves a conversation with queued work but no
                    # archive; keep checking its sidecars below.
                    archive_stat = None

                if archive_stat is not None and archive_stat.st_size and archive_stat.st_mtime >= mtime_cutoff:
                    try:
                        pending = self._scan_archive_for_pending(archive_file, stale_cutoff, conv_id)
                        if pending:
                            state = self._get_or_create(conv_id)
                            state.pending_confirmation = pending
                            log.info(
                                "Recovered pending confirmation for conv %s: %s",
                                conv_id[:8],
                                pending.action_type.value,
                            )
                            recovered += 1
                    except Exception as e:
                        log.warning("Error scanning archive %s: %s", conv_id, e)

                if (conv_dir / "inbox.jsonl").exists():
                    msgs = _read_inbox(self.config, conv_id)
                    if msgs:
                        state = self._get_or_create(conv_id)
                        log.info("Startup scan: resuming %d pending turns for conv %s", len(msgs), conv_id[:8])
                        await self._drain_pending(state)
                        inbox_resumed += 1

                if recover_workflows and (conv_dir / "workflow.json").exists():
                    workflow_candidates.append(conv_id)

                # Interrupted-turn resume (#2664): opt-in. The decision runs
                # under the recovery gate (direct reads/writes only); the
                # enqueue happens after the gate opens, below.
                if self.config.resume.enabled and (conv_dir / TURN_CHECKPOINT_FILENAME).exists():
                    try:
                        record = self._scan_turn_checkpoint(conv_id, conv_dir)
                    except Exception as e:
                        log.warning("Error scanning turn checkpoint for conv %s: %s", conv_id, e)
                        record = None
                    if record is not None:
                        resume_candidates.append((conv_id, record))
        finally:
            # Recovery's direct reads are done. Turns and confirmation
            # responses can proceed even if a later step fails.
            self.finish_startup_recovery()

        # Workflow resumes enqueue turns, so they run after the gate opens.
        resumed_workflows = 0
        for conv_id in workflow_candidates:
            resumed_workflows += await self._recover_workflow(conv_id)

        # Interrupted-turn resumes enqueue turns too (#2664), after the gate.
        resumed_turns = 0
        for conv_id, record in resume_candidates:
            resumed_turns += await self._resume_interrupted_turn(conv_id, record)

        # Resume pending scheduled wakes (#1103), file watches (#1560), and
        # calendar events (#1896)
        await self.startup_scan_scheduled_wakes()
        await self.startup_scan_file_watches()
        await self.startup_scan_calendar()

        log.info(
            "Startup recovery: scanned %d conversation(s) in %.2fs (confirmations=%d, inbox=%d, workflows=%d, turns=%d)",
            scanned,
            time.monotonic() - started,
            recovered,
            inbox_resumed,
            resumed_workflows,
            resumed_turns,
        )
        return recovered

    async def startup_scan_scheduled_wakes(self) -> int:
        """Scan and resume pending scheduled wakes after transports are ready."""
        return await self.scheduled_wakes.startup_scan()

    async def startup_scan_file_watches(self) -> int:
        """Scan and resume pending file watches after transports are ready (#1560)."""
        return await self.file_watches.startup_scan()

    async def startup_scan_calendar(self) -> int:
        """Scan and resume pending calendar events after transports are ready (#1896)."""
        return await self.calendar.startup_scan()

    async def startup_scan_restart_wakes(self) -> int:
        """Wake conversations that requested a post-restart notification (#1554).

        Each record is consumed (read and unlinked) before the turn is
        enqueued, so a failed wake cannot replay on a later restart.
        Per-conversation enqueue errors log and continue: startup must not be
        stalled by one bad record. Returns the number of wake turns enqueued.
        """
        from .restart_wake import build_restart_wake_prompt, consume_restart_wakes

        records = consume_restart_wakes(self.config)
        if not records:
            return 0

        resumed = 0
        for record in records:
            try:
                await self.enqueue_turn(
                    conv_id=record.conv_id,
                    kind=TurnKind.WAKE,
                    prompt=build_restart_wake_prompt(record),
                    metadata={"restart_wake": True},
                    user_id=record.user_id,
                    context_setup=self._restart_wake_context_setup(record),
                )
            except Exception as exc:
                log.warning(
                    "Failed to enqueue post-restart wake for conv %s: %s",
                    record.conv_id[:8],
                    exc,
                )
                continue
            log.info("Post-restart wake enqueued for conv %s", record.conv_id[:8])
            resumed += 1
        return resumed

    def _restart_wake_context_setup(self, record: Any) -> Callable[[Any], None]:
        """Restore the calling conversation's transport fields on the wake ctx."""
        state = self.get_state(record.conv_id)
        base_setup = state.last_context_setup if state else None

        def setup(ctx) -> None:
            if base_setup:
                base_setup(ctx)
            if record.channel_id:
                ctx.channel_id = record.channel_id
            if record.thread_id:
                ctx.thread_id = record.thread_id
            if record.transport:
                ctx.transport = record.transport
            if record.transport == "mattermost" and getattr(ctx, "media_handler", None) is None and record.channel_id:
                mm_client = getattr(self, "mm_client", None)
                if mm_client and getattr(mm_client, "_http", None):
                    from .media import MattermostMediaHandler

                    ctx.media_handler = MattermostMediaHandler(mm_client._http, channel_id=record.channel_id)

        return setup

    async def startup_scan_workflows(self) -> int:
        """Recover workflows in status='running' by re-enqueueing them (#581).

        Standalone walk used by tests and one-off callers; the runner's
        startup path folds this into ``startup_scan(recover_workflows=True)``
        so the tree is enumerated once (#1645).

        For every ``workflow.json`` still marked ``running``, bumps the
        persistent ``attempts`` counter and re-enqueues a
        ``TurnKind.WORKFLOW`` turn so the durable replay engine can pick up
        where it left off. If a run exceeds
        ``config.workflow.max_resume_attempts`` the journal is flipped to
        ``status='error'`` and left alone — the cap bounds a crash loop from
        replaying forever.

        Returns the number of workflows re-enqueued (not counting those that
        hit the cap).
        """
        resumed = 0
        for conv_id, _archive in iter_conversation_archives(self.config):
            resumed += await self._recover_workflow(conv_id)

        if resumed:
            log.info("Startup scan: resumed %d workflow(s)", resumed)
        return resumed

    async def _recover_workflow(self, conv_id: str) -> int:
        """Re-enqueue one running workflow journal. Returns 1 when resumed.

        Per-conversation errors (unreadable / corrupt journal) log a warning
        and return 0; fail-open keeps one bad row from stalling startup. The
        persisted ``attempts`` increment happens before ``enqueue_turn`` so a
        crash inside the turn still consumes an attempt.
        """
        path = workflow_path(self.config, conv_id)
        if not path.exists():
            return 0
        try:
            journal = load_journal(self.config, conv_id)
        except Exception as exc:
            log.warning("Failed to load workflow journal for %s: %s", conv_id, exc)
            return 0
        if journal is None or journal.status != "running":
            return 0

        cap = self.config.workflow.max_resume_attempts
        if journal.attempts >= cap:
            log.warning(
                "Workflow %r in %s exceeded resume attempts (%d), marked as error.",
                journal.workflow_name,
                conv_id,
                cap,
            )
            journal.status = "error"
            save_journal(self.config, conv_id, journal)
            return 0

        journal.attempts += 1
        save_journal(self.config, conv_id, journal)

        log.info("Resuming workflow %r in %s (attempt %d/%d)", journal.workflow_name, conv_id, journal.attempts, cap)

        try:
            await self.enqueue_turn(
                conv_id,
                kind=TurnKind.WORKFLOW,
                prompt="",
                metadata={
                    "workflow_name": journal.workflow_name,
                    "resume": True,
                },
            )
        except Exception as exc:
            # Fail-open per conversation: attempts already incremented on
            # disk, so the crash-safety guarantee still holds.
            log.warning("Failed to enqueue workflow resume for %s: %s", conv_id, exc)
            return 0
        return 1

    def _write_turn_checkpoint(self, state: ConversationState, kind: TurnKind) -> None:
        """Best-effort write of the active-turn marker (#2664).

        Child and workflow turns own other durability mechanisms (child
        turns are ephemeral by design; workflow runs replay from their
        journal) and are excluded. The resume-attempt counter is carried
        forward from any existing marker so a resumed turn that is
        interrupted again cannot reset the scan's cap counter.
        """
        if kind in (TurnKind.CHILD_AGENT, TurnKind.WORKFLOW):
            return
        conv_id = state.conv_id
        if is_ephemeral(conv_id):
            # Ephemeral conversations have no crash-recovery contract (#2798):
            # a restart drops them by design, so an active-turn marker would
            # only promise durability that never comes.
            return
        try:
            existing = read_turn_checkpoint(self.config, conv_id) or {}
            record = new_checkpoint_record(kind.value if hasattr(kind, "value") else str(kind))
            try:
                record["resume_attempts"] = int(existing.get("resume_attempts") or 0)
            except (TypeError, ValueError):
                log.warning("Ignoring non-numeric resume_attempts in checkpoint for conv %s", conv_id[:8])
            write_turn_checkpoint(self.config, conv_id, record)
        except Exception as exc:
            log.warning("Failed to write turn checkpoint for conv %s: %s", conv_id[:8], exc)

    def _workflow_journal_running(self, conv_id: str) -> bool:
        """True when a workflow journal exists and is still running (#2664).

        A corrupt or unreadable journal counts as not running: workflow
        recovery fails open on its own, and a broken journal must not
        permanently block interrupted-turn resume.
        """
        try:
            journal = load_journal(self.config, conv_id)
        except Exception as exc:
            log.warning("Failed to load workflow journal for conv %s: %s", conv_id[:8], exc)
            return False
        return journal is not None and journal.status == "running"

    def _scan_turn_checkpoint(self, conv_id: str, conv_dir: Path) -> dict | None:
        """Decide whether an interrupted turn should resume (#2664).

        Runs inside the startup-recovery gate: direct reads/writes only, no
        turn dispatch (``enqueue_turn`` waits on the gate itself). Returns
        the marker record to enqueue when the conversation qualifies;
        otherwise returns None after clearing the marker (corrupt, stale,
        or at the attempt cap) or deferring (busy, pending confirmation,
        active workflow).
        """
        record = read_turn_checkpoint(self.config, conv_id)
        if record is None:
            # Corrupt marker: drop it so it cannot warn on every startup.
            clear_turn_checkpoint(self.config, conv_id)
            return None

        state = self.get_state(conv_id)
        if state is not None and (state.busy or state.pending_confirmation is not None):
            # A live turn owns the marker and clears it on settle; a
            # recovered confirmation resumes through its own handler.
            return None

        if (conv_dir / "workflow.json").exists() and self._workflow_journal_running(conv_id):
            # Workflow-managed conversations resume through the journal.
            return None

        resume_cfg = self.config.resume
        max_age = timedelta(hours=resume_cfg.max_age_hours) if resume_cfg.max_age_hours > 0 else None
        started = checkpoint_age(record)
        if max_age is not None and (started is None or started < datetime.now(timezone.utc) - max_age):
            log.info("Dropping stale interrupted-turn checkpoint for conv %s", conv_id[:8])
            clear_turn_checkpoint(self.config, conv_id)
            return None

        try:
            attempts = int(record.get("resume_attempts") or 0)
        except (TypeError, ValueError):
            log.warning("Ignoring non-numeric resume_attempts in checkpoint for conv %s", conv_id[:8])
            attempts = 0
        cap = resume_cfg.max_resume_attempts
        if attempts >= cap:
            log.warning(
                "Interrupted turn for conv %s reached the resume attempt cap (%d); not resuming",
                conv_id[:8],
                cap,
            )
            clear_turn_checkpoint(self.config, conv_id)
            return None

        # Spend the attempt before enqueueing (crash-safety, same contract
        # as workflow resumes): a crash inside enqueue_turn cannot leak
        # into a retry loop.
        record = {**record, "resume_attempts": attempts + 1}
        try:
            write_turn_checkpoint(self.config, conv_id, record)
        except Exception as exc:
            log.warning("Failed to persist resume attempt for conv %s: %s", conv_id[:8], exc)

        try:
            reconcile_dangling_tool_calls(self.config, conv_id)
        except Exception as exc:
            log.warning("Failed to reconcile dangling tool calls for conv %s: %s", conv_id[:8], exc)
        return record

    async def _resume_interrupted_turn(self, conv_id: str, record: dict) -> int:
        """Enqueue the resume turn for an interrupted turn (#2664).

        Rides the WAKE kind — it fires on the user's real conversation,
        loads archived history, and restores per-conv state — with an
        explicit INTERACTIVE task mode so confirmations still reach a
        human, and bypasses the wake rate limiter (a resume is not a
        background nudge). Returns 1 when enqueued, 0 on a per-conversation
        failure (the attempt is already spent on disk).
        """
        try:
            await self.enqueue_turn(
                conv_id,
                kind=TurnKind.WAKE,
                prompt=RESUME_TURN_PROMPT,
                task_mode=TaskMode.INTERACTIVE,
                bypass_wake_rate_limit=True,
                metadata={"resumed_interrupted_turn": True, "resume_attempt": record.get("resume_attempts")},
            )
        except Exception as exc:
            log.warning("Failed to enqueue interrupted-turn resume for conv %s: %s", conv_id[:8], exc)
            return 0
        log.info(
            "Resumed interrupted turn for conv %s (attempt %s)",
            conv_id[:8],
            record.get("resume_attempts"),
        )
        return 1

    def _scan_archive_for_pending(
        self, archive_path, stale_cutoff: datetime | None, conv_id: str
    ) -> ConfirmationRequest | None:
        """Read the tail of an archive file looking for an unresolved confirmation."""
        import json

        # Read last N lines from the tail of the file to avoid loading
        # the entire archive into memory on startup.
        max_tail_bytes = 64 * 1024  # 64KB — plenty for recent messages
        lines = []
        try:
            with open(archive_path, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                start = max(0, size - max_tail_bytes)
                f.seek(start)
                tail = f.read().decode("utf-8", errors="replace")
            for raw in tail.splitlines():
                raw = raw.strip()
                if raw:
                    lines.append(raw)
            # If we started mid-file, the first line may be truncated — drop it
            if start > 0 and lines:
                lines = lines[1:]
        except Exception:
            return None

        if not lines:
            return None

        # Scan backward for confirmation messages
        last_request = None
        for line in reversed(lines):
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue

            role = msg.get("role", "")
            if role == "confirmation_response":
                # Found a response — no pending confirmation
                return None
            if role == "confirmation_request":
                last_request = msg
                break
            # Keep scanning past non-confirmation messages (assistant, tool, etc.)
            # but stop if we hit a user message (the confirmation would be
            # between the tool result and the user's response)
            if role == "user":
                break

        if not last_request:
            return None

        # Check staleness. Compare parsed instants, not strings (#2026): the
        # request timestamp is aware UTC while this cutoff used to be naive
        # local, and lexicographic order across those shapes is wrong by the
        # host's UTC offset — a fresh request could read as stale and be
        # dropped, or a stale one read as fresh and be resumed.
        from .archive import parse_timestamp

        ts = last_request.get("timestamp", "")
        ts_parsed = parse_timestamp(ts) if ts else None
        if ts_parsed is not None and stale_cutoff is not None and ts_parsed < stale_cutoff:
            log.debug("Skipping stale confirmation in %s (from %s)", conv_id, ts)
            return None

        return ConfirmationRequest.from_archive_message(last_request)

    async def recover_confirmation(self, conv_id: str, response: ConfirmationResponse) -> dict:
        """Handle a confirmation response for a conversation with no running loop.

        Atomically pops ``state.pending_confirmation`` under
        ``state.lock`` so a concurrent caller can't double-dispatch
        the same recovery (issue #440), then delegates to
        ``_dispatch_recovery``. If dispatch raises, restore the
        pending state so a future retry / startup-recovery can pick
        up where we left off (Copilot review on #484). Public entry
        point retained for external callers;
        ``respond_to_confirmation`` bypasses this wrapper because it
        has already claimed the slot.
        """
        state = self._conversations.get(conv_id)
        if not state:
            return {"error": "No pending confirmation"}
        async with state.lock:
            request = state.pending_confirmation
            if not request:
                return {"error": "No pending confirmation"}
            state.pending_confirmation = None
            state.confirmation_response = None
        try:
            return await self._dispatch_recovery(conv_id, request, response)
        except Exception:
            log.exception(
                "recover_confirmation dispatch failed for conv %s; restoring pending state so retry can proceed",
                conv_id[:8],
            )
            async with state.lock:
                if state.pending_confirmation is None:
                    state.pending_confirmation = request
            raise

    async def _dispatch_recovery(
        self,
        conv_id: str,
        request: ConfirmationRequest,
        response: ConfirmationResponse,
    ) -> dict:
        """Run a confirmation handler for a recovered (no-running-loop) conv.

        Caller is responsible for clearing ``state.pending_confirmation``
        under ``state.lock`` before invoking — both call sites
        (``respond_to_confirmation`` and ``recover_confirmation``) do
        this so a concurrent responder can't re-enter the same slot.
        """
        if not self.confirmation_registry._handlers:
            log.warning(
                "No confirmation handlers registered — cannot recover confirmation for conv %s (action: %s)",
                conv_id[:8],
                request.action_type.value,
            )
            return {"error": "No confirmation handlers registered"}

        # The handler needs config + conv_id to write back to the archive
        # (no running loop means no real ctx). Provide a minimal recovery
        # context that handlers can duck-type against.
        recovery_ctx = _RecoveryContext(config=self.config, conv_id=conv_id)
        return await self.confirmation_registry.dispatch(
            recovery_ctx,
            request,
            response,
        )


@dataclass
class _RecoveryContext:
    """Minimal ctx-shaped object passed to confirmation handlers during
    recovery, when there's no live agent loop to provide a real ctx."""

    config: Any
    conv_id: str
