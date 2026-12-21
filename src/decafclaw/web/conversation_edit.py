"""In-place edit and resend for conversation turns (#2735).

Frequent prompt retries used to pollute the sidebar with near-duplicate
branched conversations. This module adds the in-place alternative: revise a
user message, and the server truncates ``archive.jsonl`` back to before that
turn, broadcasts the truncation to the conversation's subscribers, and
enqueues the revised text as a normal turn — the edited message reloads
cleanly across tabs and page refreshes because the archive stays the single
source of truth.

Truncation is final (no ``.bak``): Fork (#1581) remains the non-destructive
branching path, and the issue's explicit limits route users who want to keep
the original branch there. Tool side effects are never reverted; the
broadcast carries a notice saying so.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from ..archive import parse_timestamp, read_archive, read_compacted_history, write_archive
from .conversation_fork import ForkError, turn_boundary

if TYPE_CHECKING:
    from ..config import Config
    from ..conversation_manager import ConversationManager
    from .conversations import ConversationIndex

#: Safety notice carried on the ``conversation_truncated`` broadcast: the
#: truncation removes transcript rows, never the side effects they recorded.
EDIT_NOTICE = (
    "Edited message resent in place — later turns were removed from this "
    "conversation. Earlier tool and file side effects remain on disk; use "
    "Fork (branch) to keep the original turn instead."
)


class EditError(ValueError):
    """User-facing edit refusal (bad anchor, active turn, compacted history)."""


def resolve_user_anchor(messages: list[dict], message_timestamp: str) -> int:
    """Resolve the requested timestamp to the index of the user message to edit.

    The web UI sends the timestamp because it renders merged display rows that
    do not map 1:1 onto raw archive lines (same reasoning as fork's
    ``resolve_anchor``). Only ``role: "user"`` rows are editable: a timestamp
    that matches just non-user rows is a refusal, not a silent retarget.
    """
    if not messages:
        raise EditError("conversation has no messages to edit")
    if not message_timestamp:
        raise EditError("message_timestamp is required")
    matches = [i for i, m in enumerate(messages) if m.get("timestamp", "") == message_timestamp]
    if not matches:
        raise EditError("message not found in conversation archive")
    user_matches = [i for i in matches if messages[i].get("role") == "user"]
    if not user_matches:
        raise EditError("only user messages can be edited in place")
    return user_matches[-1]


def resolve_edit_cut(messages: list[dict], anchor: int) -> int:
    """Index of the last archive row to KEEP when truncating before ``anchor``.

    Mirrors fork's turn-boundary walk so the truncated history never ends on
    an assistant turn with unanswered ``tool_calls`` (a cancelled turn can
    leave one behind before the next user message); some providers reject
    those. ``-1`` when the anchor is the first row: nothing is kept.
    """
    if anchor <= 0:
        return -1
    try:
        return turn_boundary(messages, anchor - 1)
    except ForkError as exc:
        raise EditError(str(exc)) from exc


def anchor_attachments(messages: list[dict], anchor: int) -> list[dict] | None:
    """The anchored user row's attachment metadata, for the resent turn.

    Keeping the archived references (rather than trusting the client to echo
    them) is what makes "keeping existing attachment references intact" true
    regardless of client version; the upload files themselves are never
    touched by truncation.
    """
    attachments = messages[anchor].get("attachments")
    return attachments if attachments else None


def assert_outside_compaction(compacted: list[dict] | None, messages: list[dict], anchor: int) -> None:
    """Refuse an anchor whose turn the compaction sidecar already summarizes.

    ``restore_history`` serves the sidecar plus archive rows newer than its
    last row, so an anchor inside the compacted range would reappear from the
    sidecar after truncation — orphaned tool calls and broken history. The
    refusal is explicit; Fork remains the branching path for compacted
    histories. Rows with unparseable timestamps skip the guard (legacy
    archives must stay editable).
    """
    if not compacted:
        return
    last_ts = parse_timestamp(compacted[-1].get("timestamp"))
    anchor_ts = parse_timestamp(messages[anchor].get("timestamp"))
    if last_ts is not None and anchor_ts is not None and anchor_ts <= last_ts:
        raise EditError(
            "that message is inside the compacted history, so an in-place edit "
            "cannot reach it — use Fork (branch) to continue from it instead"
        )


async def edit_and_resend(
    config: "Config",
    index: "ConversationIndex",
    manager: "ConversationManager | None",
    username: str,
    conv_id: str,
    message_timestamp: str,
    text: str,
) -> None:
    """Truncate before the anchored user turn, then resend ``text``.

    Every guard runs before any write, so a refusal leaves ``archive.jsonl``
    byte-identical. On success the order is: truncate → broadcast → enqueue,
    so subscribers reload from the truncated archive before the new turn's
    events arrive.
    """
    conv = index.get(conv_id)
    if not conv or conv.user_id != username:
        raise EditError("Conversation not found")
    if manager is None:
        raise EditError("Chat service unavailable")
    state = manager.get_state(conv_id)
    if state is not None and (state.busy or state.pending_confirmation is not None):
        raise EditError("Cannot edit while a turn is active or a confirmation is pending")
    text = (text or "").strip()
    if not text:
        raise EditError("Edited text must not be empty")

    messages = await asyncio.to_thread(read_archive, config, conv_id)
    anchor = resolve_user_anchor(messages, message_timestamp)
    compacted = await asyncio.to_thread(read_compacted_history, config, conv_id)
    assert_outside_compaction(compacted, messages, anchor)
    attachments = anchor_attachments(messages, anchor)
    cut = resolve_edit_cut(messages, anchor)
    await asyncio.to_thread(write_archive, config, conv_id, messages[: cut + 1])

    # Multi-tab sync: every subscriber of this conversation reloads from the
    # truncated archive. The notice keeps the side-effects fact in front of
    # the user at the moment the transcript changes under them.
    await manager.emit(
        conv_id,
        {"type": "conversation_truncated", "conv_id": conv_id, "notice": EDIT_NOTICE},
    )

    def context_setup(ctx):
        from ..media import LocalFileMediaHandler

        ctx.media_handler = LocalFileMediaHandler(config)
        ctx.channel_name = "web"
        ctx.thread_id = ""
        ctx.transport = "web"

    await manager.send_message(
        conv_id,
        text,
        user_id=username,
        context_setup=context_setup,
        attachments=attachments,
    )
    index.touch(conv_id)
