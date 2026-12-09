"""Spawn a fresh conversation from a side-question thread (#2196, #2318).

The side-question drawer can promote an explanation into a regular
conversation. Unlike :mod:`.conversation_fork`, nothing is copied from the
parent: the new conversation is seeded with the side-question thread —
every exchange up to the clicked answer (or, for direct API callers, just
the ``question``/``answer`` pair) — plus a system note citing the parent
conversation (``conv://<parent_id>``) and carrying its id as
``parent_conv_id`` metadata for a visible return link. Cross-conversation
read tools already exist for pulling in more parent context when the
follow-up conversation needs it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..archive import write_archive
from .conversations import ConversationIndex

if TYPE_CHECKING:
    from ..config import Config
    from .conversations import ConversationMeta


SPAWN_PROVENANCE_TEMPLATE = (
    "This conversation was spawned from a side question asked in conversation "
    "conv://{parent_conv_id}. It was seeded with that exchange only; use the "
    "cross-conversation read tools if more context from the parent is needed."
)

# Title fallback when the caller supplies none: the question itself, collapsed
# to one line and capped like the websocket transport's first-message titling.
TITLE_MAX_CHARS = 100


def side_question_provenance_note(parent_conv_id: str) -> str:
    """Provenance system note for a conversation spawned from ``parent_conv_id``."""
    return SPAWN_PROVENANCE_TEMPLATE.format(parent_conv_id=parent_conv_id)


def usable_side_entries(side_history: list[dict[str, str]] | None) -> list[dict[str, str]]:
    """Normalize a side-question thread to the seedable exchanges (#2318).

    Returns ``{role, content}`` dicts for user/assistant entries with
    non-empty content, in order. Tool/system entries and blanks are dropped
    so a spawn never seeds an empty or malformed exchange.
    """
    if not side_history:
        return []
    entries = []
    for message in side_history:
        role = message.get("role")
        content = (message.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            entries.append({"role": role, "content": content})
    return entries


def spawn_side_question_conversation(
    config: "Config",
    index: ConversationIndex,
    user_id: str,
    parent_conv_id: str,
    *,
    question: str = "",
    answer: str = "",
    side_history: list[dict[str, str]] | None = None,
    title: str = "",
) -> "ConversationMeta":
    """Create a new top-level conversation seeded with a side thread (#2196, #2318).

    The archive receives a provenance system note citing the parent (with
    ``parent_conv_id`` metadata for the visible return link), then the side
    exchanges in order: every entry of ``side_history`` when the caller
    supplies a usable thread, otherwise just ``question`` plus — when
    non-empty — ``answer``. Parent history is not copied. ``title`` defaults
    to a single-line truncation of the question, or of the latest user
    message in ``side_history``.

    Returns the new conversation's metadata. A seeding failure deletes the
    half-created conversation, mirroring the fork path.
    """
    entries = usable_side_entries(side_history)
    messages: list[dict] = [
        {
            "role": "system",
            "content": side_question_provenance_note(parent_conv_id),
            "parent_conv_id": parent_conv_id,
        },
    ]
    if entries:
        messages.extend(entries)
        if not question:
            # Title fallback: the latest question the thread asked.
            question = next((m["content"] for m in reversed(entries) if m["role"] == "user"), "")
    else:
        messages.append({"role": "user", "content": question})
        if answer:
            messages.append({"role": "assistant", "content": answer})
    conv = index.create(user_id, title=title or " ".join(question.split())[:TITLE_MAX_CHARS])
    try:
        write_archive(config, conv.conv_id, messages)
    except BaseException:
        index.delete(conv.conv_id)
        raise
    return conv
