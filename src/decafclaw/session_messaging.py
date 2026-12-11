"""Session-scoped asynchronous inter-conversation message passing (#1114).

A "session" is a parent conversation plus its delegated children (the
#1112 layout: a standalone conversation is its own single-conversation
session; delegated children live under the parent's session as
``{parent}--child-{hex}``).

This module owns the asynchronous, inter-conversation messaging inside a
session:

- child-conversation id conventions (``is_child_conv_id`` /
  ``parent_conv_id_of``);
- the delivery primitive (``deliver_session_message``) that enqueues a
  peer message into a target conversation as an asynchronous turn.

Delivery semantics: messages are delivered as ``TurnKind.WAKE`` turns —
the same agent-side wake path background jobs use — so a delivered
message triggers a real handling turn. A delivered message never
interrupts active processing (#1114 success condition 3): the manager's
busy check queues it behind any in-flight turn (one turn per
conversation at a time), and it is not rendered as a ``user_message``.
Wakes are rate-limited per conversation (``wake_max_per_window`` within
``wake_window_sec``); excess deliveries are dropped, marked by the
``rate_limited`` flag on the returned ``TurnFuture``. Child-to-sibling
wakes carry an extra ping-pong guard (#2300): a child that already
handled ``SIBLING_WAKE_MAX_PER_WINDOW`` sibling wakes inside
``SIBLING_WAKE_WINDOW_SEC`` drops the excess, marked by the
``sibling_dropped`` flag.
"""

import logging
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from decafclaw.context import Context
    from decafclaw.conversation_manager import TurnFuture

log = logging.getLogger(__name__)

# Sibling ping-pong guard (#2300). Two delegated specialists that message
# each other via `session_send` can wake-loop: each reply wakes the other.
# The general wake limiter (wake_max_per_window / wake_window_sec) bounds
# wakes per conversation, but a slow sibling loop still churns turns
# indefinitely within it. This guard counts the sibling wakes a child
# conversation RECEIVES and drops the excess inside the window.
#
# State is module-level, keyed by target conv id. The check-and-record runs
# with no await between the count and the append, so it is atomic on the
# single-threaded event loop without a lock (an asyncio.Lock would bind to
# the first loop that touches it and break across event loops).
SIBLING_WAKE_MAX_PER_WINDOW = 6
SIBLING_WAKE_WINDOW_SEC = 300

_sibling_wake_times: dict[str, list[float]] = {}


def reset_sibling_wake_guard() -> None:
    """Clear the sibling-wake guard state (test seam)."""
    _sibling_wake_times.clear()


def _record_sibling_wake(target_conv_id: str) -> bool:
    """Count one sibling wake against ``target_conv_id``; False when over cap.

    Returns True when the wake is allowed (and records it), False when the
    target already handled ``SIBLING_WAKE_MAX_PER_WINDOW`` sibling wakes
    inside ``SIBLING_WAKE_WINDOW_SEC``.
    """
    hits = _sibling_wake_times.setdefault(target_conv_id, [])
    now = time.monotonic()
    cutoff = now - SIBLING_WAKE_WINDOW_SEC
    hits[:] = [t for t in hits if t > cutoff]
    if len(hits) >= SIBLING_WAKE_MAX_PER_WINDOW:
        return False
    hits.append(now)
    return True


def is_child_conv_id(conv_id: str, parent_conv_id: str) -> bool:
    """True when ``conv_id`` is a delegated child of ``parent_conv_id``.

    Child ids follow the ``{parent}--child-{hex}`` convention (#1112).
    Standalone conversations are not children of themselves.
    """
    return bool(parent_conv_id) and conv_id.startswith(f"{parent_conv_id}--child-")


def parent_conv_id_of(conv_id: str) -> str | None:
    """Return the session-root parent conversation id for a conv id, else ``None``.

    A non-child conversation has no parent. The marker search is anchored
    past position 0 so a parent whose own id merely contains the marker
    prefix shape is not misread. Splits at the FIRST marker, so a
    grandchild (``{root}--child-X--child-Y``) maps to the root parent —
    "parent" means the session owner.
    """
    marker = "--child-"
    idx = conv_id.find(marker)
    if idx <= 0:
        return None
    return conv_id[:idx]


async def deliver_session_message(
    manager,
    target_conv_id: str,
    source_conv_id: str,
    text: str,
    *,
    context_setup=None,
    user_id: str = "",
    metadata_extra: dict | None = None,
) -> "TurnFuture":
    """Deliver an asynchronous peer message into the target conversation.

    The message is enqueued as a ``TurnKind.WAKE`` turn in
    ``target_conv_id`` and resolved when that conversation's turn
    completes. WAKE is the agent-side handling-turn kind: it queues
    behind an in-flight turn instead of interrupting it (even when
    ``agent.turn_on_new_message`` is ``"cancel"`` — that interaction is
    USER-kind only), is not rendered as a ``user_message`` event, and is
    rate-limited per conversation — excess deliveries resolve
    immediately with ``future.rate_limited`` set, so check that
    attribute right after the call when drop feedback matters.

    Delivery is asynchronous from the caller's perspective: the call
    returns the manager's future without blocking on the target's
    in-flight work.

    Args:
        manager: ConversationManager owning the target conversation.
        target_conv_id: Conversation receiving the peer message.
        source_conv_id: Originating conversation (parent or peer) — recorded
            on the delivered turn's metadata for audit/debug.
        text: Message body to inject as the turn prompt.
        context_setup: Optional context setup closure for the delivered turn.
        user_id: User id to stamp on the delivered turn.
        metadata_extra: Optional extra metadata entries merged onto the
            delivered turn (e.g. ``cross_session`` / ``source_title`` #2177).

    Returns:
        The manager's ``TurnFuture`` the delivered turn resolves on; its
        ``rate_limited`` flag marks a drop by the wake rate limiter and its
        ``sibling_dropped`` flag a drop by the sibling ping-pong guard.
        Errors and timeouts surface through the target's turn machinery
        as usual.
    """
    # Deferred: circular dep — tools/__init__ imports this module during
    # context_composer init, and conversation_manager imports
    # context_composer at module level (same cycle delegate.py cuts).
    from .conversation_manager import TurnFuture, TurnKind

    # Sibling ping-pong guard (#2300): a child sending to a sibling child of
    # the same session root is the shape that wake-loops when the two reply
    # to each other. Bound the sibling wakes a target receives per window;
    # the general wake rate limiter still applies on top inside enqueue_turn.
    sender_root = parent_conv_id_of(source_conv_id)
    if sender_root and is_child_conv_id(target_conv_id, sender_root):
        if not _record_sibling_wake(target_conv_id):
            log.warning(
                "Sibling ping-pong guard: dropping session message %s -> %s (%d sibling wakes in last %ds)",
                source_conv_id[:8],
                target_conv_id[:8],
                SIBLING_WAKE_MAX_PER_WINDOW,
                SIBLING_WAKE_WINDOW_SEC,
            )
            dropped = TurnFuture()
            dropped.set_result(None)
            dropped.sibling_dropped = True
            return dropped

    future = await manager.enqueue_turn(
        target_conv_id,
        kind=TurnKind.WAKE,
        prompt=text,
        history=[],
        context_setup=context_setup,
        user_id=user_id,
        metadata={"source_conv_id": source_conv_id, "session_message": True, **(metadata_extra or {})},
    )
    return future
