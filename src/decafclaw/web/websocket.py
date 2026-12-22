"""WebSocket handler for web gateway chat.

This is a transport adapter — it handles WebSocket connections, input
parsing, and output formatting. Agent loop lifecycle and conversation
state are owned by the ConversationManager.
"""

import asyncio
import json
import logging
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, cast

from starlette.websockets import WebSocket, WebSocketDisconnect

from decafclaw.commands import list_invokable_commands
from decafclaw.config_types import REASONING_EFFORT_LEVELS
from decafclaw.confirmations import ConfirmationRequest
from decafclaw.conversation_manager import TurnKind
from decafclaw.llm import ensure_model_context_window
from decafclaw.llm.history import without_provider_data
from decafclaw.model_catalog import (
    MODELS_CHANGED_EVENT_TYPE,
    effective_default_model,
    effective_turn_model,
    picker_model_capabilities,
    picker_model_groups,
    picker_models,
)
from decafclaw.model_resolution import resolve_model
from decafclaw.skills.vault._events import VAULT_CHANGED_EVENT_TYPE
from decafclaw.terminals import VISOR_TAB_ID, default_terminal_target
from decafclaw.web.auto_titling import maybe_auto_title
from decafclaw.web.message_types import (
    ServerMessage,
    SrvCanvasUpdate,
    SrvChunk,
    SrvCompactionDone,
    SrvConfirmationResponse,
    SrvConfirmRequest,
    SrvConversationTruncated,
    SrvConvHistory,
    SrvConvSelected,
    SrvError,
    SrvMessageComplete,
    SrvSessionNote,
    SrvStickyClear,
    SrvStickySet,
    SrvStreamState,
    SrvSwitchConversation,
    SrvToolEnd,
    SrvTurnComplete,
    SrvTurnProvenance,
    SrvUserMessage,
    WSMessageType,
    WSSendCallable,
)

if TYPE_CHECKING:
    from decafclaw.config import Config
    from decafclaw.context import Context

log = logging.getLogger(__name__)

# conv_id must be safe for use as a filename — alphanumeric, hyphens, dots, underscores only
_SAFE_CONV_ID = re.compile(r"^[a-zA-Z0-9._-]+$")

# Initial title for a new conversation: the first _TITLE_PREVIEW_LEN characters
# of the opening message. When truncated, break at the last space only if it
# falls past _TITLE_MIN_BREAK_POS — a boundary earlier than that would leave an
# unhelpfully short title, so the full preview is kept instead.
_TITLE_PREVIEW_LEN = 100
_TITLE_MIN_BREAK_POS = 50


def _is_safe_conv_id(conv_id: str) -> bool:
    """Reject conv_ids that could escape the conversations directory."""
    return bool(conv_id and _SAFE_CONV_ID.match(conv_id))


def _legacy_tool_name(action_type: str) -> str:
    """Map ConfirmationAction values to the legacy tool names the web UI expects."""
    return {"run_shell_command": "shell"}.get(action_type, action_type)


def _project_tool_end(event: dict, conv_id: str) -> SrvToolEnd:
    """Project a bus tool_end event into the WebSocket payload shape.

    Fields are included selectively: display_short_text, widget, and the
    outcome tags (is_error/timed_out/timeout_sec) only appear when the
    upstream event set them, to keep the socket messages compact.
    """
    payload: SrvToolEnd = {
        "type": WSMessageType.TOOL_END,
        "conv_id": conv_id,
        "tool": event.get("tool", ""),
        "result_text": event.get("result_text", ""),
        "tool_call_id": event.get("tool_call_id", ""),
    }
    short = event.get("display_short_text")
    if short:
        payload["display_short_text"] = short
    details = event.get("details")
    if details:
        payload["details"] = details
    links = event.get("links")
    if links:
        payload["links"] = links
    # In-place render descriptors for saved media (#2044): raw bytes never
    # travel on the socket.
    media = event.get("media")
    if media:
        payload["media"] = media
    widget = event.get("widget")
    if widget:
        payload["widget"] = widget
    if event.get("is_error"):
        payload["is_error"] = True
    if event.get("timed_out"):
        payload["timed_out"] = True
        timeout_sec = event.get("timeout_sec")
        if timeout_sec is not None:
            payload["timeout_sec"] = timeout_sec
    return payload


def _project_canvas_update(event: dict, conv_id: str) -> SrvCanvasUpdate:
    """Project a bus canvas_update event into the /ws/chat payload.

    Both production (inline branch) and tests (forwarder) use this so optional
    fields cannot drift out of one projection.
    """
    out: SrvCanvasUpdate = {
        "type": WSMessageType.CANVAS_UPDATE,
        "conv_id": conv_id,
        "kind": event.get("kind", "update"),
        "active_tab": event.get("active_tab"),
        "tab": event.get("tab"),
    }
    # Phase 4 field for kind=close_tab
    if "closed_tab_id" in event:
        out["closed_tab_id"] = event["closed_tab_id"]
    # #1024: background creation keeps the reader's view client-side
    if "background" in event:
        out["background"] = event["background"]
    return out


def _confirmation_to_dict(req) -> dict[str, object]:
    """Convert a ConfirmationRequest to the dict shape the client expects."""
    action_data = req.action_data or {}
    action_type = req.action_type.value
    res = {
        "confirmation_id": req.confirmation_id,
        "action_type": action_type,
        "tool": action_data.get("tool_name", _legacy_tool_name(action_type)),
        "command": action_data.get("command", req.message),
        "suggested_pattern": action_data.get("suggested_pattern", ""),
        "message": req.message,
        "approve_label": req.approve_label,
        "deny_label": req.deny_label,
        "tool_call_id": req.tool_call_id,
        "action_data": action_data,
        "timestamp": getattr(req, "timestamp", ""),
    }
    if action_data.get("decline_reason"):
        res["decline_reason"] = action_data["decline_reason"]
    if getattr(req, "timeout", None) is not None:
        res["timeout"] = req.timeout
    return res


# -- WebSocket message handlers ------------------------------------------------


async def _conv_sidebar_home(index, config, username: str, conv_id: str) -> dict[str, str] | None:
    """Resolve the sidebar section and folder a conversation belongs to (#2358).

    Returns ``{"folder": ..., "section": ...}`` for the `conv_selected` reply so
    the client can navigate the sidebar to the selected chat's parent folder.
    ``section`` is '' (active), '_archived', or '_system'; ``folder`` is the
    assigned folder path ('' = top level) or, for system chats, the system type
    folder ('schedule', 'delegated').

    A delegated child ({root}--child-{hex}) has no index entry or assignment of
    its own: it resolves through its root, mirroring how the sidebar hides a
    session together with its root. Returns None when the conversation cannot
    be placed (an archive with no recognized shape), so the reply omits both
    fields and the client keeps its current sidebar position instead of
    guessing.
    """
    from .conversation_folders import ConversationFolderIndex
    from .conversations import _classify_conv_id, parent_conv_id_of

    folder_index = ConversationFolderIndex(config, username)

    conv = index.get(conv_id)
    if conv is not None and conv.user_id == username:
        # Owned conversation: the index records whether it is archived; the
        # folder index holds the assignment ('' = top level).
        folder = await folder_index.get_folder(conv_id)
        if not folder:
            parent = parent_conv_id_of(conv_id)
            if parent:
                folder = await folder_index.get_folder(parent)
        return {
            "folder": folder,
            "section": "_archived" if conv.archived else "",
        }

    # Read-only branch: the conversation is archive-only (system chats,
    # delegated children, legacy layouts). A child of an owned root follows
    # the root's section and folder; anything else is classified by id shape.
    parent = parent_conv_id_of(conv_id)
    if parent:
        parent_conv = index.get(parent)
        if parent_conv is not None and parent_conv.user_id == username:
            folder = await folder_index.get_folder(parent)
            if not folder:
                folder = await folder_index.get_folder(conv_id)
            return {
                "folder": folder,
                "section": "_archived" if parent_conv.archived else "",
            }
    conv_type, _ = _classify_conv_id(conv_id)
    if conv_type in ("schedule", "delegated"):
        return {"folder": conv_type, "section": "_system"}
    return None


async def _handle_select_conv(ws_send: WSSendCallable, index, username, msg, state) -> None:
    conv_id = msg.get("conv_id", "")
    if not _is_safe_conv_id(conv_id):
        await ws_send({"type": WSMessageType.ERROR, "message": "Invalid conversation ID"})
        return
    conv = index.get(conv_id)
    if conv and conv.user_id == username:
        response: SrvConvSelected = {"type": WSMessageType.CONV_SELECTED, "conv_id": conv_id}
        # The tab title (#1503) needs the conversation's name even when the
        # client's folder-scoped listings do not contain it — a deep link, or
        # the sidebar moved to another folder while this conversation stays open.
        if conv.title:
            response["title"] = conv.title
        # #2358 — name the conversation's sidebar home so selecting it from
        # anywhere (search, notification, deep link, another folder) navigates
        # the sidebar to the parent folder and keeps the chat visible.
        home = await _conv_sidebar_home(index, state["config"], username, conv_id)
        if home:
            # TypedDict.update rejects a plain dict; assign the two keys.
            response["folder"] = home["folder"]
            response["section"] = home["section"]
        # Check for pending confirmation via the manager
        manager = state.get("manager")
        if manager:
            conv_state = manager.get_state(conv_id)
            if conv_state and conv_state.pending_confirmation:
                response["pending_confirmation"] = _confirmation_to_dict(conv_state.pending_confirmation)
        await ws_send(response)
        _subscribe_to_conv(state, conv_id)
    else:
        # Check if it's a system conversation (archive exists on disk)
        # Reject other users' web conversations
        if conv_id.startswith("web-") and "--child-" not in conv_id:
            await ws_send({"type": WSMessageType.ERROR, "message": f"Conversation not found: {conv_id}"})
            return
        from ..archive import archive_path

        if archive_path(state["config"], conv_id).exists():
            response: SrvConvSelected = {"type": WSMessageType.CONV_SELECTED, "conv_id": conv_id, "read_only": True}
            # #2358 — same sidebar-home navigation for read-only conversations
            # (system chats, delegated children); omitted when unplaceable.
            home = await _conv_sidebar_home(index, state["config"], username, conv_id)
            if home:
                # TypedDict.update rejects a plain dict; assign the two keys.
                response["folder"] = home["folder"]
                response["section"] = home["section"]
            await ws_send(response)
            _subscribe_to_conv(state, conv_id)
        else:
            await ws_send({"type": WSMessageType.ERROR, "message": f"Conversation not found: {conv_id}"})


def _annotate_widget_responses(messages: list[dict], hidden_roles: set[str]) -> list[dict]:
    """Pair resolved widget confirmations with their tool records.

    Walks the messages looking for a confirmation_request whose
    action_type is "widget_response" (carries tool_call_id →
    confirmation_id mapping) and a following confirmation_response
    (carries selection in `data`). Attaches `submitted=True` +
    `response=data` to the matching tool record. Hidden roles are
    stripped from the returned list.
    """
    widget_responses_by_tool: dict[str, dict] = {}
    pending_widget_ids: dict[str, str] = {}  # confirmation_id -> tool_call_id
    for m in messages:
        role = m.get("role", "")
        if role == "confirmation_request" and m.get("action_type") == "widget_response":
            cid = m.get("confirmation_id", "")
            tcid = m.get("tool_call_id", "")
            if cid and tcid:
                pending_widget_ids[cid] = tcid
        elif role == "confirmation_response":
            cid = m.get("confirmation_id", "")
            tcid = pending_widget_ids.pop(cid, "")
            if tcid:
                # The presence of a confirmation_response is the real
                # "submitted" signal — data may legitimately be empty
                # for widgets where the submit itself is the answer.
                raw = m.get("data")
                widget_responses_by_tool[tcid] = raw if isinstance(raw, dict) else {}

    visible: list[dict] = []
    for m in messages:
        if m.get("role") in hidden_roles:
            continue
        if m.get("role") == "tool":
            tcid = m.get("tool_call_id", "")
            resp = widget_responses_by_tool.get(tcid)
            if resp is not None:
                m = dict(m)
                m["submitted"] = True
                m["response"] = resp
        visible.append(m)
    return without_provider_data(visible)


def _attach_wake_trigger_reason(messages: list[dict]) -> list[dict]:
    """Join each wake turn's trigger text onto its silent wake row (#2342).

    The ``wake_trigger`` row records *why* a background wake fired, but it is
    hidden metadata: it must never render as a transcript row of its own. The
    ``wake · silent`` chip renders from the adjacent assistant row, whose
    ``<details>`` expansion was empty — an accordion that never had contents.
    This walk attaches the trigger content (``wake_trigger_text``) and the
    turn's tool-call count (``wake_tool_call_count``) to that assistant row,
    so the disclosure has something honest to show. Wake turns are tracked
    with the same structural rule as ``wake_replay.normalize_suppressed_wakes``:
    a window opened by a ``wake_trigger`` row and closed by a ``user`` row.
    Rows without a trigger (legacy archives, empty trigger text) stay
    un-annotated so the chip falls back to its current quiet behavior.
    """
    out: list[dict] = []
    wake_text: str | None = None
    wake_tool_calls = 0
    in_wake_turn = False
    for m in messages:
        role = m.get("role", "")
        if role == "wake_trigger":
            in_wake_turn = True
            wake_text = str(m.get("content") or "").strip() or None
            wake_tool_calls = 0
        elif role == "user":
            in_wake_turn = False
            wake_text = None
            wake_tool_calls = 0
        elif role == "tool" and in_wake_turn:
            wake_tool_calls += 1
        elif (
            role == "assistant"
            and m.get("suppress_user_message")
            and in_wake_turn
            and wake_text
            and not m.get("wake_trigger_text")
        ):
            m = dict(m)
            m["wake_trigger_text"] = wake_text
            if wake_tool_calls:
                m["wake_tool_call_count"] = wake_tool_calls
        out.append(m)
    return out


def _drop_paired_turn_aborted(messages: list[dict]) -> list[dict]:
    """Hide a turn_aborted row when a turn_error row directly follows it.

    Issue #2188: failed turns archive both rows; the error widget carries
    the failure message, so the generic aborted banner would render twice.
    """
    out: list[dict] = []
    for i, m in enumerate(messages):
        if m.get("role") == "turn_aborted" and i + 1 < len(messages) and messages[i + 1].get("role") == "turn_error":
            continue
        out.append(m)
    return out


async def _handle_load_history(ws_send: WSSendCallable, index, username, msg, state) -> None:
    config = state["config"]
    conv_id = msg.get("conv_id", "")
    if not _is_safe_conv_id(conv_id):
        await ws_send({"type": WSMessageType.ERROR, "message": "Invalid conversation ID"})
        return
    from .conversations import can_read_conversation

    conv = index.get(conv_id)
    is_owner = bool(conv and conv.user_id == username)
    if not can_read_conversation(config, index, conv_id, username):
        await ws_send({"type": WSMessageType.ERROR, "message": "Conversation not found"})
        return
    try:
        limit = min(max(1, int(msg.get("limit", 50))), 500)
    except (TypeError, ValueError):
        limit = 50
    before = msg.get("before", "")
    # Metadata roles that should not be rendered as chat messages
    _HIDDEN_ROLES = {
        "effort",
        "model",
        "mode",
        "confirmation_request",
        "confirmation_response",
        "wake_trigger",
        "skill_hint",
        "context_status",
        # The legacy PRE_COMPOSE envelope is prompt plumbing; the assistant
        # row's provenance capsules render the user-facing disclosure (#1514,
        # #1563).
        "recalled_facts",
        # Passive PRE_COMPOSE hydration is prompt plumbing too: the assistant
        # row's provenance capsule row carries its summary and items (#1563).
        "recent_journal",
        "conversation_notes",
        "vault_retrieval",
        "vault_references",
    }
    # Rendered rows that are *history*, not *conversation*. Shell approvals
    # are transient bookkeeping for a decision already reflected in the tool
    # row below it; background events are job-completion cards. Both crowd
    # out real turns from a 50-row page — an overnight run can push every
    # user and assistant message off the first page (#1829). They still
    # render when they legitimately fall inside the window; they just no
    # longer consume the budget that decides how far back the window goes.
    _BUDGET_EXEMPT_ROLES = {"shell_approval", "background_event"}

    # Read archive once and reuse for history, token estimation, and model scan
    from ..archive import latest_background_event_indices as _latest_bg
    from ..archive import parse_timestamp as _parse_ts
    from ..archive import read_archive as _read_archive
    from ..archive import read_compacted_history

    # Off the loop (#2326): the archive read and the compaction sidecar read
    # both touch disk. Inline they stalled the whole server (the /ping
    # canary went deaf) while a long conversation loaded.
    all_msgs = await asyncio.to_thread(_read_archive, config, conv_id)

    # Serve the compacted working history, not the raw append-only archive
    # (#1823). Summarized content must not reappear as ghosts when the user
    # pages back. Newer archive rows appended after the last compaction are
    # still included; the summary row itself is prompt plumbing (the
    # compaction notice is shown separately).
    compacted = await asyncio.to_thread(read_compacted_history, config, conv_id)
    working = all_msgs
    display_msgs = all_msgs
    if compacted:
        from ..compaction import SUMMARY_PREFIX

        # The sidecar stamps its summary at write time; the max timestamp is
        # the compaction boundary, so newer archive rows are the turns after
        # it. Only the first row is the summary — a real user message that
        # happens to start with the prefix must stay visible.
        #
        # Compare parsed instants, never raw strings (#1829). Archives mix
        # naive-local stamps (pre-#1829 writes) with UTC-offset stamps
        # (background events, confirmation requests), and lexicographic
        # order across those shapes is wrong by the host's UTC offset — so
        # every turn typed after a late-evening compaction compared as
        # "older than the boundary" and vanished from the transcript.
        boundary = max(
            (ts for ts in (_parse_ts(m.get("timestamp")) for m in compacted) if ts is not None),
            default=None,
        )
        newer = []
        for m in all_msgs:
            ts = _parse_ts(m.get("timestamp"))
            if ts is not None and boundary is not None and ts > boundary:
                newer.append(m)
        working = [*compacted, *newer]
        summary = compacted[0]
        is_summary = summary.get("role") == "user" and str(summary.get("content") or "").startswith(SUMMARY_PREFIX)
        display_msgs = [m for m in working if not (is_summary and m is summary)]

    # A failed turn writes two archive rows (#2188): the model-facing
    # turn_aborted marker and the human-facing turn_error record. Show
    # only the error widget — the generic aborted banner next to it is
    # duplicate noise in the transcript.
    display_msgs = _drop_paired_turn_aborted(display_msgs)

    # A normally completed job has two archive rows (#2212): the pre-dispatch
    # intent and the terminal record. Rendering both shows two job cards for
    # one job; keep only the latest record per job_id. An unresolved intent
    # (daemon died mid-job) is the latest record and still renders — as
    # "unknown" rather than vanishing.
    _latest_bg_idx = _latest_bg(display_msgs)
    display_msgs = [
        m
        for i, m in enumerate(display_msgs)
        if not (m.get("role") == "background_event" and m.get("job_id") and i not in _latest_bg_idx)
    ]

    # Paginate: filter by timestamp, take last N. The cursor is an opaque
    # string handed back by the client from a row it already rendered, so a
    # raw string compare is correct for *equality of shape* only when both
    # sides came from the same writer. Parse both sides instead.
    filtered = display_msgs
    if before:
        cursor = _parse_ts(before)
        if cursor is not None:
            filtered = [m for m in display_msgs if (_parse_ts(m.get("timestamp")) or cursor) < cursor]

    # Count only conversation rows toward `limit`; budget-exempt rows ride
    # along once the window start is chosen. Walking backwards means the
    # page always ends at the newest row and extends far enough back to
    # include `limit` real messages, however many job cards sit in between.
    start = len(filtered)
    budget = 0
    while start > 0 and budget < limit:
        start -= 1
        if filtered[start].get("role") not in _BUDGET_EXEMPT_ROLES:
            budget += 1
    has_more = start > 0
    messages = filtered[start:]

    # Join the wake trigger reason onto the silent wake row so the
    # `wake · silent` disclosure explains why the turn ran (#2342). The
    # wake_trigger rows themselves stay hidden.
    messages = _attach_wake_trigger_reason(messages)

    # Pair resolved widget confirmations with their tool records so the
    # frontend can show submitted input widgets on reload.
    messages = _annotate_widget_responses(messages, _HIDDEN_ROLES)

    if not before:
        from ..inbox import _read_inbox

        # Off the loop (#2326): the inbox JSONL read is disk I/O.
        inbox_msgs = await asyncio.to_thread(_read_inbox, config, conv_id)
        manager = state.get("manager")
        for im in inbox_msgs:
            kind_val = im.get("kind", "")
            if kind_val in ("user", "workflow"):
                turn_id = im.get("turn_id", "")
                attachments = None
                if manager:
                    conv_state = manager.get_state(conv_id)
                    if conv_state:
                        inmem = conv_state.inmemory_turn_data.get(turn_id, {})
                        attachments = inmem.get("attachments")
                if not attachments:
                    attachments = im.get("attachments")
                msg_entry = {
                    "role": "user",
                    "content": im.get("archive_text") or im.get("text", ""),
                }
                if im.get("timestamp"):
                    msg_entry["timestamp"] = im["timestamp"]
                if attachments:
                    msg_entry["attachments"] = attachments
                messages.append(msg_entry)

    estimated_tokens = None
    current_model = None
    if not before:
        from ..compaction import estimate_history_tokens

        if working:
            estimated_tokens = estimate_history_tokens(working)

        # Extract current model (scan reverse for last valid model message).
        for m in reversed(all_msgs):
            if m.get("role") == "model":
                name = m.get("content", "")
                if name:
                    current_model = name
                    break

        if current_model is None:
            manager = state.get("manager")
            if manager:
                conv_state = manager.get_state(conv_id)
                if conv_state and conv_state.persisted.active_model:
                    current_model = conv_state.persisted.active_model

    # The meter measures the active model's context window (#1275), and on
    # reload it shows the last turn's recorded usage when one exists, so live
    # and reload agree. The history estimate remains the fallback for old
    # conversations with no sidecar.
    from ..context_sidecars import read_context_sidecar

    window_model = effective_turn_model(config, current_model or "")
    context_limit = await ensure_model_context_window(config, window_model)
    context_usage = None
    if not before:
        # Off the loop (#2326): the context sidecar is a JSON file read.
        sidecar = (await asyncio.to_thread(read_context_sidecar, config, conv_id)) or {}
        raw_usage = sidecar.get("context_usage")
        if isinstance(raw_usage, int) and raw_usage > 0:
            context_usage = raw_usage

    response: SrvConvHistory = {
        "type": WSMessageType.CONV_HISTORY,
        "conv_id": conv_id,
        "messages": messages,
        "has_more": has_more,
        "context_limit": context_limit,
    }
    if not is_owner:
        response["read_only"] = True
    if estimated_tokens is not None:
        response["estimated_tokens"] = estimated_tokens
    if context_usage is not None:
        response["context_usage"] = context_usage
    if current_model is not None:
        response["active_model"] = current_model
    # Capability map so the UI's thinking picker knows what each model
    # accepts (#2319).
    caps = picker_model_capabilities(config)
    if caps:
        response["model_capabilities"] = caps
    # Send available model configs so the UI can offer a picker
    # (hand-authored + enabled discovered models, #1211)
    picker = picker_models(config)
    if picker:
        response["available_models"] = picker
        response["default_model"] = effective_default_model(config)
        response["model_groups"] = picker_model_groups(config)

    # Check if a turn is active for this conversation via the manager
    manager = state.get("manager")
    if manager:
        from ..inbox import _read_inbox

        conv_state = manager.get_state(conv_id)
        # Thinking-level override persists across turns (#2319); echo it so
        # a reload/reselect restores the picker state.
        if conv_state is not None and conv_state.persisted.thinking_level:
            response["thinking_level"] = conv_state.persisted.thinking_level
        # Off the loop (#2326): the pending-inbox check re-reads the JSONL.
        has_pending_inbox = bool(await asyncio.to_thread(_read_inbox, config, conv_id))
        if conv_state and (conv_state.busy or has_pending_inbox):
            response["turn_active"] = True
        elif has_pending_inbox:
            response["turn_active"] = True
        # Include pending confirmation if any
        if conv_state and conv_state.pending_confirmation:
            response["pending_confirmation"] = _confirmation_to_dict(conv_state.pending_confirmation)

    # Subscribe this WebSocket as a viewer for live events
    _subscribe_to_conv(state, conv_id)

    await ws_send(response)

    # A client that switched away mid-turn discarded its streaming buffer.
    # The subscription above was established before this snapshot, so a
    # chunk emitted before the read is included here and one emitted after
    # it appends to the client's restored buffer (#1439). Only a full load
    # needs the segment; pagination leaves streaming state alone.
    if not before and manager:
        conv_state = manager.get_state(conv_id)
        if conv_state and conv_state.busy:
            text = "".join(conv_state.current_iteration_assistant_chunks)
            thinking = "".join(conv_state.current_iteration_thinking_chunks)
            if text or thinking:
                stream_state: SrvStreamState = {
                    "type": WSMessageType.STREAM_STATE,
                    "conv_id": conv_id,
                    "text": text,
                    "thinking": thinking,
                }
                await ws_send(stream_state)


async def _handle_send(ws_send: WSSendCallable, index, username, msg, state) -> None:
    conv_id = msg.get("conv_id", "")
    text = msg.get("text", "").strip()
    attachments = msg.get("attachments") or None
    wiki_page = msg.get("wiki_page") or None
    steering = msg.get("steering", False)
    if not conv_id or (not text and not attachments):
        await ws_send({"type": WSMessageType.ERROR, "message": "conv_id and text (or attachments) required"})
        return
    conv = index.get(conv_id)
    if not conv or conv.user_id != username:
        await ws_send({"type": WSMessageType.ERROR, "message": "Conversation not found"})
        return

    manager = state.get("manager")
    if not manager:
        await ws_send({"type": WSMessageType.ERROR, "message": "Chat service unavailable"})
        return

    # -- Workflow-command interception (#255): workflows are first-class, not
    # skills, so intercept /<name> before skill command dispatch.
    from decafclaw.workflow.registry import workflow_commands

    wf_trigger = None
    if text.startswith("/"):
        name = text[1:].split()[0] if len(text) > 1 else ""
        if name in workflow_commands():
            wf_trigger = name
    if wf_trigger:

        def context_setup(ctx: "Context"):
            from ..media import LocalFileMediaHandler

            ctx.media_handler = LocalFileMediaHandler(state["config"])
            ctx.channel_name = "web"
            ctx.thread_id = ""
            ctx.transport = "web"

        _subscribe_to_conv(state, conv_id)
        # Persist the user's invocation so a conversation reload renders
        # the typed command (the WORKFLOW turn path bypasses the agent
        # loop's normal user-message archive write).
        from ..archive import append_message

        append_message(state["config"], conv_id, {"role": "user", "content": text})
        await ws_send(
            {
                "type": WSMessageType.COMMAND_ACK,
                "conv_id": conv_id,
                "command": f"/{wf_trigger}",
                "skill": wf_trigger,
            }
        )
        await manager.enqueue_turn(
            conv_id,
            kind=TurnKind.WORKFLOW,
            prompt="",
            user_id=username,
            context_setup=context_setup,
            metadata={"workflow_name": wf_trigger, "resume": False},
        )
        return

    # -- /terminal side-effect command (#442): spawn a PTY + canvas tab with
    # NO agent turn and NO archive write. Human-only; the agent has no path here.
    if text.startswith("/terminal") and (text == "/terminal" or text[9:10].isspace()):
        await _handle_terminal_command(ws_send, conv_id, text, username, state)
        return

    # -- /retitle side-effect command (#1156): regenerate conversation title
    # via LLM summary with NO agent turn and NO archive write.
    if (text.startswith("/retitle") and (text == "/retitle" or text[8:9].isspace())) or (
        text.startswith("!retitle") and (text == "!retitle" or text[8:9].isspace())
    ):
        await _handle_retitle_command(ws_send, index, conv_id, username, state)
        return

    # -- /update side-effect command (#981): self-update with NO agent turn
    # and NO archive write. Human-only; the agent has no path here.
    if (text.startswith("/update") and (text == "/update" or text[7:8].isspace())) or (
        text.startswith("!update") and (text == "!update" or text[7:8].isspace())
    ):
        await _handle_update_command(ws_send, conv_id, text, username, state, index=index)
        return

    # -- /restart side-effect command (#1533): human-only, no agent turn
    if (text.startswith("/restart") and (text == "/restart" or text[8:9].isspace())) or (
        text.startswith("!restart") and (text == "!restart" or text[8:9].isspace())
    ):
        await _handle_restart_command(ws_send, conv_id, text, username, state)
        return

    # -- Command dispatch (centralized in commands.py) --
    from ..commands import dispatch_command
    from ..context import Context

    cmd_ctx = Context(config=state["config"], event_bus=state["event_bus"])
    cmd_ctx.user_id = username
    cmd_ctx.conv_id = conv_id
    cmd_ctx.manager = manager
    cmd_result = await dispatch_command(cmd_ctx, text)

    if cmd_result.mode in ("help", "unknown", "error"):
        await ws_send(
            {
                "type": WSMessageType.MESSAGE_COMPLETE,
                "conv_id": conv_id,
                "role": "assistant",
                "text": cmd_result.text,
                "final": True,
            }
        )
        return

    if cmd_result.mode == "fork":
        await ws_send(
            {
                "type": WSMessageType.MESSAGE_COMPLETE,
                "conv_id": conv_id,
                "role": "assistant",
                "text": cmd_result.text,
                "final": True,
            }
        )
        return

    command_ctx = None
    archive_text = ""

    if cmd_result.mode == "inline":
        text = cmd_result.text
        command_ctx = cmd_ctx
        archive_text = cmd_result.display_text
        # Persist command flags for subsequent turns in this conversation
        if cmd_ctx.skip_vault_retrieval:
            manager.set_flag(conv_id, "skip_vault_retrieval", True)
        # Acknowledge the command so the user sees it was recognized
        skill_name = cmd_result.skill.name if cmd_result.skill else "unknown"
        await ws_send(
            {
                "type": WSMessageType.COMMAND_ACK,
                "conv_id": conv_id,
                "command": cmd_result.display_text,
                "skill": skill_name,
            }
        )

    # Ensure we're subscribed to this conversation's events
    _subscribe_to_conv(state, conv_id)

    # Transport-specific context setup
    def context_setup(ctx: "Context"):
        from ..media import LocalFileMediaHandler

        ctx.media_handler = LocalFileMediaHandler(state["config"])
        ctx.channel_name = "web"
        ctx.thread_id = ""
        ctx.transport = "web"

    # Send message through the manager — it handles queueing and turn lifecycle
    await manager.send_message(
        conv_id,
        text,
        user_id=username,
        context_setup=context_setup,
        archive_text=archive_text,
        attachments=attachments,
        command_ctx=command_ctx,
        wiki_page=wiki_page,
        steering=steering,
    )

    # Auto-title: use first user message if title is still default
    conv = index.get(conv_id)
    if conv and conv.title == "New conversation":
        title = text[:_TITLE_PREVIEW_LEN]
        if len(text) > _TITLE_PREVIEW_LEN:
            last_space = title.rfind(" ")
            if last_space > _TITLE_MIN_BREAK_POS:
                title = title[:last_space]
            title += "..."
        index.rename(conv_id, title)

    # Touch conversation metadata
    index.touch(conv_id)


async def _handle_edit_message(ws_send: WSSendCallable, index, username, msg, state) -> None:
    """In-place edit-and-resend of a user message (#2735).

    ``conversation_edit.edit_and_resend`` owns every guard (ownership, idle
    turn, user-row anchor, compaction boundary) and the truncate → broadcast
    → enqueue sequence; a refusal surfaces as an ``error`` frame tagged
    ``kind: "edit_rejected"`` so clients can toast it, and the archive is
    left byte-identical.
    """
    conv_id = msg.get("conv_id", "")
    message_timestamp = msg.get("message_timestamp", "")
    text = msg.get("text", "")
    if not isinstance(message_timestamp, str) or not isinstance(text, str):
        await ws_send(
            {
                "type": WSMessageType.ERROR,
                "message": "message_timestamp and text must be strings",
                "conv_id": conv_id,
                "kind": "edit_rejected",
            }
        )
        return
    from . import conversation_edit

    try:
        await conversation_edit.edit_and_resend(
            state["config"],
            index,
            state.get("manager"),
            username,
            conv_id,
            message_timestamp,
            text,
        )
    except conversation_edit.EditError as exc:
        await ws_send(
            {
                "type": WSMessageType.ERROR,
                "message": str(exc),
                "conv_id": conv_id,
                "kind": "edit_rejected",
            }
        )


def _is_within(child: Path, parent: Path) -> bool:
    """True if `child` is `parent` or a descendant of it."""
    return parent == child or parent in child.parents


async def _handle_terminal_command(ws_send: WSSendCallable, conv_id, text, username, state) -> None:
    """`/terminal [cwd]`: spawn a PTY + open a canvas tab. No agent turn,
    no archive write — this is a human-only side-effect command (#442)."""
    from .. import canvas

    config = state["config"]
    tcfg = config.terminal

    async def _msg(body: str) -> None:
        await ws_send(
            {
                "type": WSMessageType.MESSAGE_COMPLETE,
                "conv_id": conv_id,
                "role": "assistant",
                "text": body,
                "final": True,
            }
        )

    if not tcfg.enabled:
        await _msg("Terminals are disabled on this server.")
        return

    arg = text[len("/terminal") :].strip()
    default_cwd, shell = default_terminal_target(config)
    cwd = str(Path(arg).expanduser()) if arg else default_cwd

    roots = tcfg.allowed_cwd_roots or [str(config.workspace_path), str(Path.home())]
    resolved = Path(cwd).resolve()
    if not any(_is_within(resolved, Path(r).expanduser().resolve()) for r in roots):
        await _msg(f"cwd not allowed: {cwd}")
        return

    registry = state["terminal_registry"]
    if registry.count_for_conv(conv_id) >= tcfg.max_sessions_per_conv:
        await _msg("Max sessions reached for this conversation.")
        return

    session_id = uuid.uuid4().hex
    manager = state.get("manager")
    emit = manager.emit if manager else None
    result = await canvas.new_tab(
        config,
        conv_id,
        "terminal",
        {"session_id": session_id, "cwd": str(resolved), "shell": shell},
        emit=emit,
        enforce_agent_createable=False,
    )
    if not result.ok:
        await _msg(f"Could not open terminal tab: {result.error}")
        return
    tab_id = result.tab_id
    assert tab_id is not None  # new_tab guarantees tab_id when ok=True

    try:
        await registry.spawn(conv_id, tab_id, session_id, str(resolved), shell)
    except (OSError, RuntimeError, ValueError) as exc:
        log.warning("terminal spawn failed conv=%s: %s", conv_id, exc)
        await canvas.close_tab(config, conv_id, tab_id, emit=emit)
        await _msg(f"Could not start terminal: {exc}")
        return

    # Success is chat-silent: the tab opens via the canvas channel (the
    # `emit` above), and we send NO chat message. A COMMAND_ACK here would
    # leave the client's optimistic `busy` flag set forever — the terminal
    # path runs no agent turn, so nothing would ever clear it (perpetual
    # "Running skill: terminal" spinner). See _handle_send / conversation
    # store: the client also skips the busy flag + user echo for /terminal.


async def _handle_retitle_command(ws_send: WSSendCallable, index, conv_id: str, username: str, state: dict) -> None:
    """`/retitle`: regenerate conversation title via LLM summary (#1156).

    No agent turn, no archive write — this is a server-side side-effect command
    like `/terminal`.
    """
    from .auto_titling import retitle_conversation
    from .conversations import can_read_conversation

    config = state["config"]
    event_bus = state["event_bus"]

    if not can_read_conversation(config, index, conv_id, username):
        await ws_send(
            {
                "type": WSMessageType.ERROR,
                "message": "Not authorized to retitle this conversation.",
                "conv_id": conv_id,
            }
        )
        return

    ok, result = await retitle_conversation(config, conv_id, event_bus)
    if not ok:
        await ws_send(
            {
                "type": WSMessageType.ERROR,
                "message": result,
                "conv_id": conv_id,
            }
        )


async def _handle_update_command(
    ws_send: WSSendCallable,
    conv_id: str,
    text: str,
    username: str,
    state: dict,
    index: Any | None = None,
) -> None:
    """`/update`: human-only side-effect command to update DecafClaw (#981).

    Runs with NO agent turn and NO archive write.
    """
    from ..restart_wake import new_restart_wake
    from ..self_update import perform_self_update

    arg = ""
    trimmed = text.strip()
    if trimmed.startswith("/update"):
        arg = trimmed[len("/update") :].strip().lower()
    elif trimmed.startswith("!update"):
        arg = trimmed[len("!update") :].strip().lower()

    confirmed = arg in ("confirm", "yes", "-y", "--yes")
    manager = state.get("manager")
    restart_coordinator = getattr(manager, "restart_coordinator", None) if manager else None

    kwargs: dict[str, Any] = {
        "confirmed": confirmed,
        "manager": manager,
        "index": index,
        "config": state.get("config"),
        "wake": new_restart_wake(
            conv_id=conv_id,
            reason="Deploy requested via /update",
            user_id=username,
            transport="web",
        ),
    }
    if restart_coordinator is not None:
        kwargs["restart_coordinator"] = restart_coordinator

    result = await perform_self_update(**kwargs)

    await ws_send(
        {
            "type": WSMessageType.MESSAGE_COMPLETE,
            "conv_id": conv_id,
            "role": "assistant",
            "text": result.message,
            "final": True,
        }
    )


async def _handle_restart_command(
    ws_send: WSSendCallable,
    conv_id: str,
    text: str,
    username: str,
    state: dict,
) -> None:
    """`/restart`: human-only side-effect command to restart DecafClaw (#1533)."""
    arg = ""
    trimmed = text.strip()
    if trimmed.startswith("/restart"):
        arg = trimmed[len("/restart") :].strip().lower()
    elif trimmed.startswith("!restart"):
        arg = trimmed[len("!restart") :].strip().lower()

    manager = state.get("manager")
    restart_coord = getattr(manager, "restart_coordinator", None) if manager else None

    if not restart_coord:
        await ws_send(
            {
                "type": WSMessageType.MESSAGE_COMPLETE,
                "conv_id": conv_id,
                "role": "assistant",
                "text": "Restart coordinator is not available.",
                "final": True,
            }
        )
        return

    if arg in ("cancel", "abort"):
        cancelled = await restart_coord.cancel_restart()
        msg = "Pending restart cancelled." if cancelled else "No restart was pending."
    else:
        immediate = arg in ("now", "force", "-f", "--force", "--now")
        busy = restart_coord.get_busy_conversations()
        await restart_coord.request_restart(
            reason=f"Requested by user {username} via {trimmed}",
            on_idle=not immediate,
        )
        if not immediate and busy:
            msg = f"Restart scheduled on idle. Waiting for {len(busy)} active conversation(s) to finish ({', '.join(busy)})..."
        else:
            msg = "Restarting DecafClaw service..."

    await ws_send(
        {
            "type": WSMessageType.MESSAGE_COMPLETE,
            "conv_id": conv_id,
            "role": "assistant",
            "text": msg,
            "final": True,
        }
    )


async def _handle_cancel_turn(ws_send: WSSendCallable, index, username, msg, state) -> None:
    conv_id = msg.get("conv_id", "")
    # Delegated children ({parent}--child-{hex}) have no index entry of their
    # own — cancelling one requires owning the parent (#1115 subagent cancel).
    # Non-attributable conv ids (system conversations, which any authenticated
    # user can read) keep the pre-existing unguarded behavior; the broader
    # ownership hole is pre-existing and tracked for follow-up.
    from .conversations import parent_conv_id_of

    parent_id = parent_conv_id_of(conv_id)
    if parent_id:
        parent = index.get(parent_id)
        if parent is None or parent.user_id != username:
            await ws_send({"type": WSMessageType.ERROR, "message": "Conversation not found"})
            return
    manager = state.get("manager")
    if manager:
        await manager.cancel_turn(conv_id)
        log.info(f"Cancelling agent turn for {conv_id}")


async def _handle_set_model(ws_send: WSSendCallable, index, username, msg, state) -> None:
    conv_id = msg.get("conv_id", "")
    model_name = msg.get("model", msg.get("level", ""))
    conv = index.get(conv_id)
    if not conv or conv.user_id != username:
        await ws_send({"type": WSMessageType.ERROR, "message": "Conversation not found"})
        return

    config = state["config"]
    if not model_name:
        await ws_send({"type": WSMessageType.ERROR, "message": "No model specified"})
        return
    if model_name not in config.model_configs and model_name not in picker_models(config):
        await ws_send({"type": WSMessageType.ERROR, "message": f"Unknown model: {model_name}"})
        return

    # Record model change in archive
    from ..archive import append_message

    append_message(config, conv_id, {"role": "model", "content": model_name})

    # Update manager's conversation state
    manager = state.get("manager")
    if manager:
        manager.set_flag(conv_id, "active_model", model_name)

    # A thinking-level override that the new model cannot honor is cleared
    # (#2319) — the echo carries the surviving value so every client's
    # picker agrees with the server state.
    thinking_level = ""
    if manager:
        conv_state = manager.get_state(conv_id)
        current = conv_state.persisted.thinking_level if conv_state else None
        if current:
            if _thinking_level_error(config, model_name, current) is None:
                thinking_level = current
            else:
                manager.set_flag(conv_id, "thinking_level", None)

    await ws_send(
        {
            "type": WSMessageType.MODEL_CHANGED,
            "conv_id": conv_id,
            "model": model_name,
            "thinking_level": thinking_level,
            "model_capabilities": picker_model_capabilities(config),
        }
    )


def _thinking_level_error(config, model_name: str, level: str) -> str | None:
    """Error message when ``level`` cannot apply to ``model_name``, else None.

    Validation rules (#2319): the level must be on the standard effort
    ladder; the model must reason (``reasoning_supported`` is not False);
    and when the model enumerates ``thinking_levels``, the level must be
    among them (an empty/None list means "not enumerated" — any ladder
    level is accepted best-effort).
    """
    if level not in REASONING_EFFORT_LEVELS:
        return f"Unknown thinking level: {level}"
    try:
        _pc, mc = resolve_model(config, model_name)
    except KeyError:
        return f"Unknown model: {model_name}"
    if mc.reasoning_supported is False:
        return f"Model {model_name!r} does not support reasoning"
    levels = mc.thinking_levels or []
    if levels and level not in levels:
        return f"Model {model_name!r} does not accept thinking level {level!r} (accepts: {', '.join(levels)})"
    return None


async def _handle_set_thinking_level(ws_send: WSSendCallable, index, username, msg, state) -> None:
    """Set or clear the per-conversation thinking/reasoning level override (#2319).

    An empty ``thinking_level`` clears the override ("Default": the model
    config's ``reasoning_effort`` or the provider's native default applies).
    The override is validated against the conversation's active model and
    persisted through ``PersistedTurnState``; the agent loop reads it off
    ``ctx.thinking_level`` each turn.
    """
    conv_id = msg.get("conv_id", "")
    conv = index.get(conv_id)
    if not conv or conv.user_id != username:
        await ws_send({"type": WSMessageType.ERROR, "message": "Conversation not found"})
        return

    config = state["config"]
    manager = state.get("manager")

    # Resolve the conversation's active model through the same ladder the
    # turn resolver uses, so validation checks the model that will run.
    active_model = ""
    if manager:
        conv_state = manager.get_state(conv_id)
        if conv_state:
            active_model = conv_state.persisted.active_model
    model_name = effective_turn_model(config, active_model)

    level = (msg.get("thinking_level") or "").strip().lower()
    if level:
        error = _thinking_level_error(config, model_name, level)
        if error:
            await ws_send({"type": WSMessageType.ERROR, "message": error})
            return

    if manager:
        manager.set_flag(conv_id, "thinking_level", level or None)

    await ws_send(
        {
            "type": WSMessageType.THINKING_LEVEL_CHANGED,
            "conv_id": conv_id,
            "thinking_level": level,
            "model_capabilities": picker_model_capabilities(config),
        }
    )


# Accepted ``reply_style`` values (#1284). "default" is an alias for the
# empty value: both clear the preference back to no style shaping.
_REPLY_STYLES = frozenset({"", "default", "voice"})


async def _handle_set_reply_style(ws_send: WSSendCallable, index, username, msg, state) -> None:
    """Set or clear the per-conversation reply style preference (#1284).

    An empty ``reply_style`` (or ``"default"``) clears the preference;
    ``"voice"`` turns on the spoken profile, which the ``voice_style``
    extension shapes into concise replies and verbal tool cover. The
    preference is persisted through ``PersistedTurnState`` and restored
    onto ``ctx.reply_style`` for USER/WAKE turns.
    """
    conv_id = msg.get("conv_id", "")
    conv = index.get(conv_id)
    if not conv or conv.user_id != username:
        await ws_send({"type": WSMessageType.ERROR, "message": "Conversation not found"})
        return

    style = (msg.get("reply_style") or "").strip().lower()
    if style == "default":
        style = ""
    if style not in _REPLY_STYLES:
        await ws_send({"type": WSMessageType.ERROR, "message": f"Unknown reply style: {style}"})
        return

    manager = state.get("manager")
    if manager:
        manager.set_flag(conv_id, "reply_style", style or None)

    await ws_send(
        {
            "type": WSMessageType.REPLY_STYLE_CHANGED,
            "conv_id": conv_id,
            "reply_style": style,
        }
    )


async def _handle_list_commands(ws_send: WSSendCallable, index, username, msg, state) -> None:
    """Reply with every user-invokable command, for the composer's autocomplete.

    Not conversation-scoped — the list is the same for every conversation, so
    there is no conv_id to validate. MCP prompts are read live: the helper's
    `_get_mcp_prompt_commands` resolves `get_registry` at call time, so a
    server that connected after startup shows up on the next request.
    """
    config = state["config"]
    await ws_send(
        {
            "type": WSMessageType.COMMAND_LIST,
            "commands": list_invokable_commands(config.discovered_skills),
        }
    )


async def _handle_widget_response(ws_send: WSSendCallable, index, username, msg, state) -> None:
    """Route a widget-input submission through the confirmation infra.

    Widget submits are always 'approved=True' in the confirmation sense;
    the user's selection rides on ``data``. The manager resolves the
    pending confirmation, which wakes the agent loop's pause-await.
    """
    manager = state.get("manager")
    conv_id = msg.get("conv_id", "")
    confirmation_id = msg.get("confirmation_id", "")
    # Defensive: coerce non-dict `data` to {} so on_response callbacks
    # can assume they're always handed a dict. Clients SHOULD send a
    # dict; a non-dict here means the client is malformed / malicious.
    raw_data = msg.get("data")
    data = raw_data if isinstance(raw_data, dict) else {}
    if raw_data is not None and not isinstance(raw_data, dict):
        log.warning("widget_response data is not a dict (got %s); coercing to {}", type(raw_data).__name__)

    if manager and conv_id and confirmation_id:
        await manager.respond_to_confirmation(conv_id, confirmation_id, approved=True, data=data)
    else:
        log.warning("widget_response missing manager / conv_id / confirmation_id; dropping (msg=%s)", msg)


async def _handle_confirm_response(ws_send: WSSendCallable, index, username, msg, state) -> None:
    """Route confirmation response through the manager."""
    manager = state.get("manager")
    conv_id = msg.get("conv_id", "")
    confirmation_id = msg.get("confirmation_id", "")

    raw_data = msg.get("data")
    data = raw_data if isinstance(raw_data, dict) else None
    raw_feedback = msg.get("feedback", "")
    feedback = raw_feedback.strip() if isinstance(raw_feedback, str) else ""

    if manager and conv_id and confirmation_id:
        await manager.respond_to_confirmation(
            conv_id,
            confirmation_id,
            approved=msg.get("approved", False),
            always=msg.get("always", False),
            feedback=feedback,
            data=data,
        )
    else:
        # Legacy fallback: publish to event bus for non-manager confirmations
        tool_call_id = msg.get("tool_call_id", "")
        await state["event_bus"].publish(
            {
                "type": "tool_confirm_response",
                "context_id": msg.get("context_id", ""),
                "tool": msg.get("tool", ""),
                "approved": msg.get("approved", False),
                **({"tool_call_id": tool_call_id} if tool_call_id else {}),
                **({"always": True} if msg.get("always") else {}),
                **({"feedback": feedback} if feedback else {}),
            }
        )


@dataclass
class _StreamBuffer:
    """Streamed text and thinking for the current assistant segment.

    Chunks accumulate here so a mid-turn flush emits one MESSAGE_COMPLETE
    frame instead of a partial frame per delta. The buffer is finalized by
    llm_start (new iteration), text_before_tools, confirmation_request,
    message_complete (final), or turn_complete.
    """

    text: str = ""
    thinking: str = ""

    def append(self, text: str, thinking: str) -> None:
        if text:
            self.text += text
        if thinking:
            self.thinking += thinking

    def pending(self) -> bool:
        return bool(self.text or self.thinking)

    def clear(self) -> None:
        self.text = ""
        self.thinking = ""


async def _flush_stream_buffer(
    buffer: _StreamBuffer,
    ws_send: WSSendCallable,
    conv_id: str,
    *,
    text: str = "",
    thinking: str = "",
) -> bool:
    """Emit pending streamed output as one MESSAGE_COMPLETE, then reset it.

    ``text`` and ``thinking`` serve as fallbacks when the buffer holds
    nothing: text_before_tools repeats the segment content on the event.
    Returns whether a frame was sent.
    """
    text = buffer.text or text
    thinking = buffer.thinking or thinking
    if not (text or thinking):
        return False
    frame: SrvMessageComplete = {
        "type": WSMessageType.MESSAGE_COMPLETE,
        "conv_id": conv_id,
        "role": "assistant",
        "text": text,
    }
    if thinking:
        frame["thinking"] = thinking
    await ws_send(frame)
    buffer.clear()
    return True


@dataclass
class _ConvEventContext:
    """Per-subscription state shared by the conversation event forwarders."""

    ws_send: WSSendCallable
    conv_id: str
    stream: _StreamBuffer
    config: "Config"
    # Transport state, read lazily by the forwarders that need it (event_bus
    # for auto-titling) so minimal test sockets need not supply every key.
    state: dict[str, Any]
    # The turn's last llm_end performance payload (#2253), recorded by
    # _forward_llm_end and attached to the next manager message_complete.
    # Reset on turn_start so a new turn never inherits the prior turn's
    # numbers.
    last_llm_call: dict[str, Any] | None = None
    # Streamed chunk deltas waiting for the next timed frame (#2710).
    # _forward_chunk accumulates here instead of sending per token; a
    # timer task flushes the pair as one CHUNK frame every
    # config.http.stream_frame_interval_ms. Turn boundaries drop the
    # pending pair (their own frame supersedes it) and cancel the timer.
    chunk_text: str = ""
    chunk_thinking: str = ""
    chunk_task: asyncio.Task[None] | None = None


ConvEventForwarder = Callable[[_ConvEventContext, dict[str, Any]], Awaitable[None]]


def _cancel_chunk_timer(conv_ctx: _ConvEventContext) -> None:
    """Stop the pending chunk-flush timer, if any (#2710)."""
    task = conv_ctx.chunk_task
    if task is not None and not task.done():
        task.cancel()
    conv_ctx.chunk_task = None


async def _flush_chunk_deltas(conv_ctx: _ConvEventContext) -> bool:
    """Emit the pending chunk deltas as one CHUNK frame, then reset them.

    One frame can carry many tokens (#2710): the client appends frame
    text to its streaming bubble, so a coalesced frame needs no client
    change. Returns whether a frame was sent.
    """
    _cancel_chunk_timer(conv_ctx)
    text, thinking = conv_ctx.chunk_text, conv_ctx.chunk_thinking
    conv_ctx.chunk_text = ""
    conv_ctx.chunk_thinking = ""
    if not (text or thinking):
        return False
    frame: SrvChunk = {
        "type": WSMessageType.CHUNK,
        "conv_id": conv_ctx.conv_id,
    }
    if text:
        frame["text"] = text
    if thinking:
        frame["thinking"] = thinking
    await conv_ctx.ws_send(frame)
    return True


def _drop_chunk_deltas(conv_ctx: _ConvEventContext) -> None:
    """Discard pending chunk deltas without sending them (#2710).

    Boundary frames (MESSAGE_COMPLETE from the existing flush helper,
    the final message, turn end) carry the segment's full text, so the
    unsent deltas are superseded — sending them too would only add a
    stray frame after the boundary.
    """
    _cancel_chunk_timer(conv_ctx)
    conv_ctx.chunk_text = ""
    conv_ctx.chunk_thinking = ""


async def _chunk_flush_timer(conv_ctx: _ConvEventContext, interval_sec: float) -> None:
    """Sleep one coalescing interval, then flush the pending deltas."""
    await asyncio.sleep(interval_sec)
    await _flush_chunk_deltas(conv_ctx)


def _event_conv_id(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> str:
    """The event's own conv_id when present, else the subscribed conversation's."""
    return event.get("conv_id", conv_ctx.conv_id)


async def _forward_user_message(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    # Multi-tab sync: show user messages from other tabs.
    # Sent as distinct type so the client can deduplicate
    # (the originating tab already has the message locally).
    frame: SrvUserMessage = {
        "type": WSMessageType.USER_MESSAGE,
        "conv_id": _event_conv_id(conv_ctx, event),
        "text": event.get("text", ""),
    }
    attachments = event.get("attachments")
    if attachments:
        frame["attachments"] = attachments
    await conv_ctx.ws_send(frame)


async def _forward_conversation_truncated(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    """In-place edit-and-resend (#2735): tell every subscriber the archive
    was truncated so they clear the transcript and reload from it. The
    notice says aloud what the truncation does not undo: side effects."""
    frame: SrvConversationTruncated = {
        "type": WSMessageType.CONVERSATION_TRUNCATED,
        "conv_id": _event_conv_id(conv_ctx, event),
        "notice": event.get("notice") or "",
    }
    await conv_ctx.ws_send(frame)


async def _forward_session_note(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    """Mirror a passive session note into the client transcript (#2213)."""
    frame: SrvSessionNote = {
        "type": WSMessageType.SESSION_NOTE,
        "conv_id": _event_conv_id(conv_ctx, event),
        "content": event.get("content", ""),
        "source_conv_id": event.get("source_conv_id", ""),
        "source_title": event.get("source_title", ""),
        "cross_session": bool(event.get("cross_session", False)),
        "timestamp": event.get("timestamp", ""),
    }
    await conv_ctx.ws_send(frame)


async def _forward_chunk(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    text = event.get("text", "")
    thinking = event.get("thinking", "")
    conv_ctx.stream.append(text, thinking)
    # #2710 — coalesce streamed deltas into timed frames. The per-chunk
    # frame rate multiplied client-side render cost (one re-render per
    # token); buffering the deltas and flushing on an interval lowers it
    # by the same factor. The frame shape is unchanged, so the client
    # reads a coalesced frame without any change.
    interval_ms = conv_ctx.config.http.stream_frame_interval_ms
    if interval_ms <= 0:
        # Coalescing disabled: legacy behavior, one frame per chunk.
        frame: SrvChunk = {
            "type": WSMessageType.CHUNK,
            "conv_id": _event_conv_id(conv_ctx, event),
        }
        if text:
            frame["text"] = text
        if thinking:
            frame["thinking"] = thinking
        await conv_ctx.ws_send(frame)
        return
    conv_ctx.chunk_text += text
    conv_ctx.chunk_thinking += thinking
    if conv_ctx.chunk_task is None or conv_ctx.chunk_task.done():
        conv_ctx.chunk_task = asyncio.create_task(_chunk_flush_timer(conv_ctx, interval_ms / 1000))


async def _forward_llm_start(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    # A second iteration means the previous segment is complete.
    if event.get("iteration", 1) > 1:
        # #2710 — the MESSAGE_COMPLETE below carries the segment's full
        # text, so any unsent chunk deltas are superseded by it.
        _drop_chunk_deltas(conv_ctx)
        await _flush_stream_buffer(conv_ctx.stream, conv_ctx.ws_send, _event_conv_id(conv_ctx, event))


async def _forward_llm_end(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    """Record the call's performance payload (#2253); no frame is sent.

    The numbers ride the turn's final ``message_complete`` (latest call wins),
    so the footer settles exactly once per turn.
    """
    conv_ctx.last_llm_call = {
        "ttft_ms": event.get("ttft_ms"),
        "completion_tps": event.get("completion_tps"),
        "model": event.get("model", ""),
        "fallback": bool(event.get("fallback", False)),  # #2737: fallback-model reply
    }


async def _forward_text_before_tools(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    # #2710 — flush (as MESSAGE_COMPLETE, before the tool frames) and
    # supersede any unsent chunk deltas.
    _drop_chunk_deltas(conv_ctx)
    await _flush_stream_buffer(
        conv_ctx.stream,
        conv_ctx.ws_send,
        _event_conv_id(conv_ctx, event),
        text=event.get("text", ""),
        thinking=event.get("thinking", ""),
    )


async def _forward_tool_start(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    args = event.get("args")
    command = args.get("command") if event.get("tool") == "shell" and isinstance(args, dict) else None
    await conv_ctx.ws_send(
        {
            "type": WSMessageType.TOOL_START,
            "command": command if isinstance(command, str) else "",
            "conv_id": _event_conv_id(conv_ctx, event),
            "tool": event.get("tool", ""),
            "tool_call_id": event.get("tool_call_id", ""),
        }
    )


async def _forward_tool_status(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    await conv_ctx.ws_send(
        {
            "type": WSMessageType.TOOL_STATUS,
            "conv_id": _event_conv_id(conv_ctx, event),
            "tool": event.get("tool", ""),
            "message": event.get("message", ""),
            "tool_call_id": event.get("tool_call_id", ""),
        }
    )


async def _forward_tool_end(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    await conv_ctx.ws_send(_project_tool_end(event, _event_conv_id(conv_ctx, event)))


async def _forward_canvas_update(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    conv_id = _event_conv_id(conv_ctx, event)
    if conv_id == conv_ctx.conv_id:
        await conv_ctx.ws_send(_project_canvas_update(event, conv_id))


async def _forward_sticky_set(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    conv_id = _event_conv_id(conv_ctx, event)
    if conv_id == conv_ctx.conv_id:
        frame: SrvStickySet = {
            "type": WSMessageType.STICKY_SET,
            "conv_id": conv_id,
            "widget_type": event.get("widget_type") or "",
            "data": event.get("data") or {},
        }
        await conv_ctx.ws_send(frame)


async def _forward_sticky_clear(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    conv_id = _event_conv_id(conv_ctx, event)
    if conv_id == conv_ctx.conv_id:
        clear_frame: SrvStickyClear = {
            "type": WSMessageType.STICKY_CLEAR,
            "conv_id": conv_id,
        }
        await conv_ctx.ws_send(clear_frame)


async def _forward_switch_conversation(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    conv_id = _event_conv_id(conv_ctx, event)
    if conv_id == conv_ctx.conv_id:
        switch_frame: SrvSwitchConversation = {
            "type": WSMessageType.SWITCH_CONVERSATION,
            "conv_id": conv_id,
            "target_conv_id": str(event.get("target_conv_id") or ""),
            "title": str(event.get("title") or ""),
            "reason": str(event.get("reason") or ""),
        }
        await conv_ctx.ws_send(switch_frame)


async def _forward_turn_provenance(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    provenance = event.get("provenance") or {}
    if isinstance(provenance, dict) and provenance:
        provenance_frame: SrvTurnProvenance = {
            "type": WSMessageType.TURN_PROVENANCE,
            "conv_id": _event_conv_id(conv_ctx, event),
            "provenance": provenance,
        }
        await conv_ctx.ws_send(provenance_frame)


async def _forward_confirmation_request(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    conv_id = _event_conv_id(conv_ctx, event)
    # Flush any pending streamed text or thinking before the prompt.
    # #2710 — the MESSAGE_COMPLETE supersedes unsent chunk deltas.
    _drop_chunk_deltas(conv_ctx)
    await _flush_stream_buffer(conv_ctx.stream, conv_ctx.ws_send, conv_id)
    action_type = event.get("action_type", "")
    log.info("Forwarding confirm request to web UI: %s", action_type)
    # Rebuild the request from its bus payload so this branch shares
    # the single _confirmation_to_dict projection with select-conv and
    # load-history (issue #1400). The payload carries the same field
    # names as an archive message; from_archive_message filters out
    # the "type" tag.
    req = ConfirmationRequest.from_archive_message(event)
    confirm_req = {
        "type": WSMessageType.CONFIRM_REQUEST,
        "conv_id": conv_id,
        **_confirmation_to_dict(req),
    }
    # The projection supplies every SrvConfirmRequest field; pyright
    # cannot verify required keys through the dict spread. timeout is
    # a float on the wire (the generated contract says int).
    await conv_ctx.ws_send(cast(SrvConfirmRequest, confirm_req))


async def _forward_confirmation_response(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    # Forward to all tabs so non-originating tabs clear the widget
    confirm_resp: SrvConfirmationResponse = {
        "type": WSMessageType.CONFIRMATION_RESPONSE,
        "conv_id": _event_conv_id(conv_ctx, event),
        "confirmation_id": event.get("confirmation_id", ""),
        "approved": event.get("approved", False),
    }
    data = event.get("data")
    if data is not None:
        # Widget responses ride here so other tabs can show the
        # selection in their post-submit widget state.
        confirm_resp["data"] = data
    await conv_ctx.ws_send(confirm_resp)


async def _forward_message_complete(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    suppressed = event.get("suppress_user_message")
    # Live peer-wake visibility (#2744). A suppressed wake is normally a
    # silent end with no frame — a heartbeat or background completion has
    # nothing to show. But a suppressed *cross-session* wake carries sender
    # attribution (:func:`deliver_session_message` stamps ``source_conv_id``),
    # and dropping its frame made a correctly-handled delivery
    # indistinguishable from one that never arrived until a history reload.
    # Forward it, attributed, so the open tab renders the same
    # "Message from <session>" row the replay path builds (#2286/#2342).
    suppressed_peer = bool(suppressed) and bool(event.get("source_conv_id"))
    if suppressed and not suppressed_peer:
        return  # WAKE turn ended with BACKGROUND_WAKE_OK — silent end
    thinking = event.get("thinking") or conv_ctx.stream.thinking or None
    if event.get("final"):
        conv_ctx.stream.clear()
        # #2710 — the final frame carries the whole turn's text; unsent
        # chunk deltas are superseded by it and must not arrive late as
        # a stray frame (which would resurrect a ghost streaming bubble).
        _drop_chunk_deltas(conv_ctx)
    msg_complete: SrvMessageComplete = {
        "type": WSMessageType.MESSAGE_COMPLETE,
        "conv_id": _event_conv_id(conv_ctx, event),
        "text": event.get("text", ""),
    }
    if thinking:
        msg_complete["thinking"] = thinking
    if "role" in event:
        msg_complete["role"] = event["role"]
    if "final" in event:
        msg_complete["final"] = event["final"]
    if suppressed_peer:
        msg_complete["suppress_user_message"] = True
        msg_complete["source"] = event.get("source", "session_wake")
        msg_complete["source_conv_id"] = event["source_conv_id"]
        msg_complete["source_title"] = event.get("source_title", "")
    if "usage" in event:
        msg_complete["usage"] = event["usage"]
    if "context_usage" in event:
        msg_complete["context_usage"] = event["context_usage"]
    if "context_limit" in event:
        msg_complete["context_limit"] = event["context_limit"]
    if event.get("provenance"):
        msg_complete["provenance"] = event["provenance"]
    if event.get("citations"):
        msg_complete["citations"] = event["citations"]
    # #2253 — the turn's last LLM call performance (TTFT + tok/s) rides
    # the final frame so the footer settles with the message. The manager
    # payload never carries it; the tracker recorded from llm_end does. An
    # event-supplied value always wins over the tracker.
    last_call = event.get("last_call")
    if last_call is None:
        last_call = conv_ctx.last_llm_call
    if last_call is not None:
        msg_complete["last_call"] = last_call
    await conv_ctx.ws_send(msg_complete)


async def _forward_turn_start(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    # #2253 — a new turn starts a fresh performance tracker; the previous
    # turn's llm_end numbers must not ride its message_complete.
    conv_ctx.last_llm_call = None
    await conv_ctx.ws_send({"type": WSMessageType.TURN_START, "conv_id": _event_conv_id(conv_ctx, event)})


async def _forward_turn_complete(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    conv_ctx.stream.clear()
    # #2710 — a finished turn leaves no pending chunk deltas: the timer
    # is cancelled so no stray CHUNK frame can arrive after the turn.
    _drop_chunk_deltas(conv_ctx)
    conv_id = _event_conv_id(conv_ctx, event)
    turn_complete: SrvTurnComplete = {
        "type": WSMessageType.TURN_COMPLETE,
        "conv_id": conv_id,
    }
    # #1000 — the settle outcome ("completed" | "cancelled" | "failed").
    # Optional on the wire: older servers omit it and clients behave as before.
    if "reason" in event:
        turn_complete["reason"] = event["reason"]
    await conv_ctx.ws_send(turn_complete)
    # #1072 — refine the sidebar title in the background after the turn.
    # Fire-and-forget: titling must not add latency to turn delivery. The
    # task self-dedupes across tabs of the same conversation and skips
    # titles the user set manually.
    asyncio.create_task(maybe_auto_title(conv_ctx.config, conv_id, conv_ctx.state["event_bus"]))


async def _forward_error(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    forwarded: SrvError = {
        "type": WSMessageType.ERROR,
        "conv_id": _event_conv_id(conv_ctx, event),
        "message": event.get("message", ""),
    }
    # #2188 — `kind: turn_error` lets clients render a failed turn as a
    # persistent inline error instead of a transient toast.
    if event.get("kind"):
        forwarded["kind"] = event["kind"]
    await conv_ctx.ws_send(forwarded)


async def _forward_recovery_decision(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    await conv_ctx.ws_send(
        {
            "type": WSMessageType.RECOVERY_DECISION,
            "conv_id": _event_conv_id(conv_ctx, event),
            "action": event.get("action", ""),
            "phase": event.get("phase", ""),
            "committed_output": event.get("committed_output", False),
            "retry_exhausted": event.get("retry_exhausted", False),
        }
    )


async def _forward_shell_approval(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    await conv_ctx.ws_send(
        {
            "type": WSMessageType.SHELL_APPROVAL,
            "conv_id": _event_conv_id(conv_ctx, event),
            "command": event.get("command", ""),
            "risk": event.get("risk", ""),
            "reason": event.get("reason", ""),
            "approved": event.get("approved", False),
        }
    )


async def _forward_reflection_result(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    visibility = conv_ctx.config.reflection.visibility
    passed = event.get("passed", True)
    if visibility == "hidden":
        return
    if visibility == "visible" and passed:
        return
    await conv_ctx.ws_send(
        {
            "type": WSMessageType.REFLECTION_RESULT,
            "conv_id": _event_conv_id(conv_ctx, event),
            "passed": passed,
            "critique": event.get("critique", ""),
            "retry_number": event.get("retry_number", 0),
            "raw_response": (event.get("raw_response", "") if visibility == "debug" else ""),
            "error": event.get("error", ""),
        }
    )


async def _forward_background_event(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    await conv_ctx.ws_send(
        {
            "type": WSMessageType.BACKGROUND_EVENT,
            "conv_id": _event_conv_id(conv_ctx, event),
            "record": event.get("record", {}),
        }
    )


async def _forward_compaction_end(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    # #1005 — forward the success flag so the web UI can mark a failed
    # compaction as such (the old notice read "compacted" even on
    # failure). The context-meter correction is carried by
    # message_complete.context_usage, not this frame.
    compaction_done: SrvCompactionDone = {
        "type": WSMessageType.COMPACTION_DONE,
        "conv_id": _event_conv_id(conv_ctx, event),
        "before_messages": event.get("before_messages", 0),
        "after_messages": event.get("after_messages", 0),
        "success": event.get("success", True),
    }
    if "elapsed_sec" in event and event["elapsed_sec"] is not None:
        compaction_done["elapsed_sec"] = int(round(event["elapsed_sec"]))
    if "estimated_tokens_before" in event and event["estimated_tokens_before"] is not None:
        compaction_done["estimated_tokens_before"] = event["estimated_tokens_before"]
    if "estimated_tokens_after" in event and event["estimated_tokens_after"] is not None:
        compaction_done["estimated_tokens_after"] = event["estimated_tokens_after"]
    if "history_tokens_before" in event and event["history_tokens_before"] is not None:
        compaction_done["history_tokens_before"] = event["history_tokens_before"]
    if "history_tokens_after" in event and event["history_tokens_after"] is not None:
        compaction_done["history_tokens_after"] = event["history_tokens_after"]
    await conv_ctx.ws_send(compaction_done)


_CONV_EVENT_FORWARDERS: dict[str, ConvEventForwarder] = {
    # "stream_done" needs no forwarder: llm_start or message_complete
    # finalizes the stream buffer.
    "user_message": _forward_user_message,
    "conversation_truncated": _forward_conversation_truncated,
    "session_note": _forward_session_note,
    "chunk": _forward_chunk,
    "llm_start": _forward_llm_start,
    "llm_end": _forward_llm_end,
    "text_before_tools": _forward_text_before_tools,
    "tool_start": _forward_tool_start,
    "tool_status": _forward_tool_status,
    "tool_end": _forward_tool_end,
    "canvas_update": _forward_canvas_update,
    "sticky_set": _forward_sticky_set,
    "sticky_clear": _forward_sticky_clear,
    "switch_conversation": _forward_switch_conversation,
    "turn_provenance": _forward_turn_provenance,
    "confirmation_request": _forward_confirmation_request,
    "confirmation_response": _forward_confirmation_response,
    "message_complete": _forward_message_complete,
    "turn_start": _forward_turn_start,
    "turn_complete": _forward_turn_complete,
    "error": _forward_error,
    "recovery_decision": _forward_recovery_decision,
    "shell_approval": _forward_shell_approval,
    "reflection_result": _forward_reflection_result,
    "background_event": _forward_background_event,
    "compaction_end": _forward_compaction_end,
}


async def _dispatch_conv_event(conv_ctx: _ConvEventContext, event: dict[str, Any]) -> None:
    """Route one manager event to its forwarder; unknown types are ignored."""
    forwarder = _CONV_EVENT_FORWARDERS.get(event.get("type", ""))
    if forwarder is not None:
        await forwarder(conv_ctx, event)


def _subscribe_to_conv(state, conv_id):
    """Subscribe this WebSocket to a conversation's event stream.

    Unsubscribes from all other conversations first — the web UI only
    shows one conversation at a time, so stale subscriptions just waste
    bandwidth pushing events the client will ignore.
    """
    manager = state.get("manager")
    if not manager:
        return
    subscriptions = state.setdefault("conv_subscriptions", {})
    if conv_id in subscriptions:
        return  # already subscribed

    # Unsubscribe from other conversations
    for old_id, old_sub_id in list(subscriptions.items()):
        if old_id != conv_id:
            manager.unsubscribe(old_id, old_sub_id)
            del subscriptions[old_id]

    conv_ctx = _ConvEventContext(
        ws_send=state["ws_send"],
        conv_id=conv_id,
        stream=_StreamBuffer(),
        config=state["config"],
        state=state,
    )

    async def on_conv_event(event):
        """Format manager events as WebSocket JSON messages."""
        await _dispatch_conv_event(conv_ctx, event)

    sub_id = manager.subscribe(conv_id, on_conv_event)
    subscriptions[conv_id] = sub_id


def _unsubscribe_all(state):
    """Unsubscribe from all conversation event streams."""
    manager = state.get("manager")
    if not manager:
        return
    subscriptions = state.get("conv_subscriptions", {})
    for conv_id, sub_id in subscriptions.items():
        manager.unsubscribe(conv_id, sub_id)
    subscriptions.clear()


_HANDLERS = {
    WSMessageType.SELECT_CONV: _handle_select_conv,
    WSMessageType.LOAD_HISTORY: _handle_load_history,
    WSMessageType.SEND: _handle_send,
    WSMessageType.EDIT_MESSAGE: _handle_edit_message,
    WSMessageType.CANCEL_TURN: _handle_cancel_turn,
    WSMessageType.SET_EFFORT: _handle_set_model,  # backward compat for old web UI
    WSMessageType.SET_MODEL: _handle_set_model,
    WSMessageType.SET_THINKING_LEVEL: _handle_set_thinking_level,
    WSMessageType.SET_REPLY_STYLE: _handle_set_reply_style,
    WSMessageType.CONFIRM_RESPONSE: _handle_confirm_response,
    WSMessageType.WIDGET_RESPONSE: _handle_widget_response,
    WSMessageType.LIST_COMMANDS: _handle_list_commands,
}


# -- Notification event forwarding --------------------------------------------


def _make_notification_forwarder(ws_send: WSSendCallable):
    """Build an event-bus subscriber that forwards notification events
    to a single WebSocket's ``ws_send``.

    The bus dispatches every event to every subscriber; this callback
    filters by ``event["type"]`` and copies the fields the frontend
    needs. Other event types are ignored.
    """

    async def _forward(event: dict):
        t = event.get("type")
        if t == "notification_created":
            await ws_send(
                {
                    "type": WSMessageType.NOTIFICATION_CREATED,
                    "record": event["record"],
                    "unread_count": event["unread_count"],
                }
            )
        elif t == "notification_read":
            await ws_send(
                {
                    "type": WSMessageType.NOTIFICATION_READ,
                    "ids": event["ids"],
                    "unread_count": event["unread_count"],
                }
            )

    return _forward


def _make_aside_forwarder(ws_send: WSSendCallable):
    """Forward aside events (#2150) from the global bus to one socket.

    Asides are out-of-band: they are never tied to a conversation, so the
    forwarder has no conversation filter — every open tab receives the push
    and its margin tray updates in place.
    """

    async def _forward(event: dict):
        t = event.get("type")
        if t == "aside_created":
            await ws_send({"type": WSMessageType.ASIDE_CREATED, "aside": event.get("aside") or {}})
        elif t == "aside_resolved":
            await ws_send(
                {
                    "type": WSMessageType.ASIDE_RESOLVED,
                    "id": event.get("id") or "",
                    "status": event.get("status") or "",
                }
            )
        elif t == "aside_snoozed":
            await ws_send(
                {"type": WSMessageType.ASIDE_SNOOZED, "snooze_until": float(event.get("snooze_until") or 0.0)}
            )

    return _forward


def _make_vault_change_forwarder(ws_send: WSSendCallable):
    """Forward `vault_changed` events from the global bus to a single socket.

    Mirrors `_make_notification_forwarder`: filter by event type, send the
    matching wire shape to the client. The bus dispatches every event to
    every subscriber, so per-event filtering is required.
    """

    async def _forward(event: dict):
        if event.get("type") != VAULT_CHANGED_EVENT_TYPE:
            return
        # `... or ""` (not `, ""` default) coerces both missing keys AND
        # explicit None values to empty string, keeping the wire contract
        # stable even if a publisher sends a JSON null.
        await ws_send(
            {
                "type": WSMessageType.VAULT_CHANGED,
                "path": event.get("path") or "",
                "kind": event.get("kind") or "",
            }
        )

    return _forward


def _make_calendar_changed_forwarder(ws_send: WSSendCallable):
    """Forward calendar_changed events to one socket (no conversation filter)."""

    async def _forward(event: dict):
        if event.get("type") != "calendar_changed":
            return
        await ws_send(
            {
                "type": WSMessageType.CALENDAR_CHANGED,
                "conv_id": event.get("conv_id") or "",
                "event_id": event.get("event_id") or "",
                "action": event.get("action") or "",
            }
        )

    return _forward


def _make_models_available_forwarder(ws_send: WSSendCallable, config):
    """Forward `models_changed` events from the global bus to one socket.

    Published when the model catalog or its default-model pointer changes
    (#1211); the socket re-sends the full `models_available` payload so
    every open tab refreshes its picker without a reload.
    """

    async def _forward(event: dict):
        if event.get("type") != MODELS_CHANGED_EVENT_TYPE:
            return
        await ws_send(
            {
                "type": WSMessageType.MODELS_AVAILABLE,
                "available_models": picker_models(config),
                "default_model": effective_default_model(config),
                "model_groups": picker_model_groups(config),
                "model_capabilities": picker_model_capabilities(config),
            }
        )

    return _forward


def _make_conversation_status_forwarder(ws_send: WSSendCallable, config, index, username: str):
    """Forward `conversation_status` events from the global bus to a single socket.

    Only forwards events for conversations visible to ``username``, preventing
    cross-user visibility leaks for private conversations.
    """
    from .conversations import can_read_conversation, is_web_conv_for_user

    async def _forward(event: dict):
        if event.get("type") != "conversation_status":
            return
        conv_id = event.get("conv_id", "")
        if not conv_id:
            return

        if conv_id.startswith("web-"):
            if not is_web_conv_for_user(conv_id, username):
                return
        elif not can_read_conversation(config, index, conv_id, username):
            return

        await ws_send(
            {
                "type": WSMessageType.CONVERSATION_STATUS,
                "conv_id": conv_id,
                "status": event.get("status", "idle"),
            }
        )

    return _forward


def _make_conv_renamed_forwarder(ws_send: WSSendCallable, username: str):
    """Forward `conv_renamed` events from the global bus to a single socket.

    Auto-titling (#1072) only renames web conversations, whose conv_ids are
    namespaced per user (``web-{username}-{hex}``), so comparing the parsed
    username portion is the cross-user visibility guard (#1132).
    """
    from .conversations import is_web_conv_for_user

    async def _forward(event: dict):
        if event.get("type") != "conv_renamed":
            return
        conv_id = event.get("conv_id", "")
        if not is_web_conv_for_user(conv_id, username):
            return
        await ws_send(
            {
                "type": WSMessageType.CONV_RENAMED,
                "conv_id": conv_id,
                "title": event.get("title", ""),
                "updated_at": event.get("updated_at", ""),
            }
        )

    return _forward


# -- Main WebSocket handler ----------------------------------------------------


def _make_ws_send(websocket: WebSocket) -> WSSendCallable:
    """Build the per-connection ``ws_send`` used by all message handlers.

    Client disconnections mid-send (``WebSocketDisconnect`` /
    ``RuntimeError``) are expected and logged at DEBUG. Message
    serialization failures (``TypeError`` / ``ValueError``) are
    server-side bugs, not disconnects, so they are logged at ERROR with
    a full traceback (#164). Anything else propagates to the connection
    loop, which logs it with a traceback and closes the socket.
    """

    async def ws_send(msg: ServerMessage) -> None:
        try:
            await websocket.send_json(msg)
        except (WebSocketDisconnect, RuntimeError) as exc:
            log.debug("ws send failed (client disconnected): %s", exc)
        except (TypeError, ValueError) as exc:
            log.error("ws send failed to serialize message: %s", exc, exc_info=True)

    return ws_send


async def websocket_chat(websocket: WebSocket, config, event_bus, app_ctx, manager=None, terminal_registry=None):
    """Handle a WebSocket chat connection."""
    from .auth import get_current_user
    from .conversations import ConversationIndex

    username = get_current_user(websocket, config)
    if not username:
        await websocket.close(code=4001, reason="Not authenticated")
        return

    await websocket.accept()
    log.info(f"WebSocket connected: {username}")

    ws_send = _make_ws_send(websocket)

    # Send available models immediately so the picker is visible before
    # any conversation is selected (hand-authored + enabled discovered, #1211)
    picker = picker_models(config)
    if picker:
        await ws_send(
            {
                "type": WSMessageType.MODELS_AVAILABLE,
                "available_models": picker,
                "default_model": effective_default_model(config),
                "model_groups": picker_model_groups(config),
                "model_capabilities": picker_model_capabilities(config),
            }
        )

    index = ConversationIndex(config)
    state = {
        "config": config,
        "event_bus": event_bus,
        "app_ctx": app_ctx,
        "websocket": websocket,
        "ws_send": ws_send,
        "manager": manager,
        "terminal_registry": terminal_registry,
    }

    # Forward notification events from the global event bus to this socket.
    # The bus dispatches every event to every subscriber, so the forwarder
    # filters by type. Subscribe immediately before entering the try block
    # so no setup code runs between subscribe() and the finally that
    # unsubscribes — otherwise a raise during setup could leak the
    # subscriber. See docs/behavior/notifications.md for the push architecture.
    notif_sub_id = event_bus.subscribe(_make_notification_forwarder(ws_send))
    aside_sub_id = event_bus.subscribe(_make_aside_forwarder(ws_send))
    vault_sub_id = event_bus.subscribe(_make_vault_change_forwarder(ws_send))
    models_sub_id = event_bus.subscribe(_make_models_available_forwarder(ws_send, config))
    status_sub_id = event_bus.subscribe(_make_conversation_status_forwarder(ws_send, config, index, username))
    renamed_sub_id = event_bus.subscribe(_make_conv_renamed_forwarder(ws_send, username))
    calendar_sub_id = event_bus.subscribe(_make_calendar_changed_forwarder(ws_send))

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                await ws_send({"type": WSMessageType.ERROR, "message": "Invalid JSON"})
                continue

            msg_type = msg.get("type", "")
            handler = _HANDLERS.get(msg_type)
            if handler:
                await handler(ws_send, index, username, msg, state)
            else:
                log.warning("ws: unknown inbound message type from %s: %r", username, msg_type)
                await ws_send({"type": WSMessageType.ERROR, "message": f"Unknown message type: {msg_type}"})

    except WebSocketDisconnect:
        log.info(f"WebSocket disconnected: {username}")
    except Exception as e:
        log.error(f"WebSocket error for {username}: {e}", exc_info=True)
    finally:
        event_bus.unsubscribe(notif_sub_id)
        event_bus.unsubscribe(aside_sub_id)
        event_bus.unsubscribe(vault_sub_id)
        event_bus.unsubscribe(models_sub_id)
        event_bus.unsubscribe(status_sub_id)
        event_bus.unsubscribe(renamed_sub_id)
        event_bus.unsubscribe(calendar_sub_id)
        _unsubscribe_all(state)


async def websocket_terminal(websocket: WebSocket, config, registry) -> None:
    """Handle a WebSocket terminal connection: attach to a PTY session,
    replay its ring buffer, then relay input/resize/ping control frames.

    Human-only surface — the agent has no access to this route or registry.
    """
    from .auth import get_current_user

    username = get_current_user(websocket, config)
    if not username:
        await websocket.close(code=4001, reason="Not authenticated")
        return
    if not config.terminal.enabled:
        await websocket.close(code=4003, reason="Terminals disabled")
        return

    conv_id = websocket.path_params["conv_id"]
    tab_id = websocket.path_params["tab_id"]
    await websocket.accept()
    session = registry.get(conv_id, tab_id)
    if session is None and tab_id == VISOR_TAB_ID:
        # The visor pane (issue #2172) is a stable get-or-spawn key: its
        # WebSocket attaches to the conversation's visor shell, spawning one
        # on first open. Hide/reveal toggles and a server restart therefore
        # reuse (or cleanly replace) the same session instead of tombstoning.
        cwd, shell = default_terminal_target(config)
        session = await registry.ensure(conv_id, tab_id, cwd, shell)
    if session is None:
        # The tab exists (canvas.json is on disk) but the PTY does not: the
        # registry is in-memory only, so a server restart leaves every
        # terminal tab pointing at nothing. reason="no_session" tells the
        # widget this is a tombstone to close, not a shell that just exited.
        await websocket.send_json({"type": "session_ended", "reason": "no_session", "exit_status": None})
        await websocket.close()
        return

    async def send_bytes(chunk: bytes) -> None:
        await websocket.send_bytes(chunk)

    async def send_json(obj: dict) -> None:
        await websocket.send_json(obj)

    await registry.attach(session, send_bytes, send_json)
    # Replay ring buffer, then signal done.
    if session.buffer:
        await websocket.send_bytes(bytes(session.buffer))
    await websocket.send_json({"type": "buffer_replay_done"})
    try:
        while True:
            msg = await websocket.receive()
            if msg["type"] == "websocket.disconnect":
                break
            text = msg.get("text")
            if text is None:
                continue  # ignore binary client frames (protocol uses text control frames)
            try:
                ctrl = json.loads(text)
                mtype = ctrl.get("type")
                if mtype == "input":
                    await registry.write_input(session, ctrl["data"].encode("utf-8"))
                elif mtype == "resize":
                    await registry.set_viewport(session, id(websocket), int(ctrl["cols"]), int(ctrl["rows"]))
                    size = registry._min_viewport(session)
                    if size:
                        await websocket.send_json({"type": "size_changed", "cols": size[0], "rows": size[1]})
                # "ping" and unknown types: ignore
            except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                log.debug("terminal control-frame drop conv=%s: %s", conv_id, exc)
    finally:
        await registry.detach(session, send_bytes)
        await registry.drop_viewport(session, id(websocket))
