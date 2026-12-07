"""Spawn a fresh conversation from a side-question exchange (#2196).

The side-question drawer can promote an explanation into a regular
conversation. Unlike :mod:`.conversation_fork`, nothing is copied from the
parent: the new conversation is seeded with just the side exchange — the
question as a user message, the answer as an assistant message — plus a
system note citing the parent conversation (``conv://<parent_id>``).
Cross-conversation read tools already exist for pulling in more parent
context when the follow-up conversation needs it.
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


def spawn_side_question_conversation(
    config: "Config",
    index: ConversationIndex,
    user_id: str,
    parent_conv_id: str,
    *,
    question: str,
    answer: str = "",
    title: str = "",
) -> "ConversationMeta":
    """Create a new top-level conversation seeded with one side exchange (#2196).

    The archive receives a provenance system note citing the parent, the
    question as a user message, and — when non-empty — the answer as an
    assistant message. Parent history is not copied. ``title`` defaults to a
    single-line truncation of the question.

    Returns the new conversation's metadata. A seeding failure deletes the
    half-created conversation, mirroring the fork path.
    """
    messages: list[dict] = [
        {"role": "system", "content": side_question_provenance_note(parent_conv_id)},
        {"role": "user", "content": question},
    ]
    if answer:
        messages.append({"role": "assistant", "content": answer})
    conv = index.create(user_id, title=title or " ".join(question.split())[:TITLE_MAX_CHARS])
    try:
        write_archive(config, conv.conv_id, messages)
    except BaseException:
        index.delete(conv.conv_id)
        raise
    return conv
