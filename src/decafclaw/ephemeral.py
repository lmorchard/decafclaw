"""Ephemeral (temporary) chat registry (#2739).

A temporary chat holds its conversation in process memory only: no
``archive.jsonl``, no ``ConversationIndex`` entry, no sidecars under
``sessions/``, and nothing for the telemetry miners (``agent_miner``,
``toil``, ``improvement_scout``), ``conversation_search``, or the vault
pipeline to see. This module is the single source of truth for *which*
conversations are ephemeral and *who owns them*; the manager, the web
routes/websocket, and the refusing tools all consult it.

The registry is process-lifetime by design: a server restart drops every
ephemeral conversation by construction, which is one of the issue's
lifecycle requirements. Cleanup happens on close (``drop_ephemeral``),
after an idle TTL (``sweep_idle``, driven by ``EphemeralSweeper``), or on
restart (the registry simply is not on disk).

The module deliberately depends on nothing else in the package so the
low-level writers (``archive.py``, ``inbox.py``, ``turn_checkpoint.py``)
can consult it without import cycles.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import uuid4

log = logging.getLogger(__name__)

# conv_id -> registry entry. Process-lifetime; never persisted.
_entries: dict[str, "EphemeralEntry"] = {}


@dataclass
class EphemeralEntry:
    """In-memory record for one temporary conversation."""

    conv_id: str
    user_id: str
    title: str = ""
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    #: ``time.monotonic()`` of the last user activity; the TTL sweep measures
    #: idle time from this.
    last_activity: float = field(default_factory=time.monotonic)


def mint_conv_id(user_id: str) -> str:
    """Mint a web-conversation-shaped id for an ephemeral chat.

    Same shape as ``ConversationIndex.create`` (``web-{user}-{hex8}``) so
    ownership/classification helpers keep working, but the id is never
    written to the index file.
    """
    return f"web-{user_id}-{uuid4().hex[:8]}"


def mark_ephemeral(conv_id: str, user_id: str, title: str = "") -> EphemeralEntry:
    """Register ``conv_id`` as ephemeral, owned by ``user_id``. Idempotent."""
    entry = _entries.get(conv_id)
    if entry is None:
        entry = EphemeralEntry(conv_id=conv_id, user_id=user_id, title=title)
        _entries[conv_id] = entry
        log.info("Ephemeral chat %s opened for %s", conv_id, user_id)
    else:
        entry.last_activity = time.monotonic()
    return entry


def is_ephemeral(conv_id: str) -> bool:
    """True when ``conv_id`` is a registered temporary chat."""
    return conv_id in _entries


def owner_of(conv_id: str) -> str:
    """Owning user id for an ephemeral chat, or "" when not ephemeral."""
    entry = _entries.get(conv_id)
    return entry.user_id if entry is not None else ""


def entry_of(conv_id: str) -> EphemeralEntry | None:
    """The registry entry for ``conv_id``, or None when not ephemeral."""
    return _entries.get(conv_id)


def title_of(conv_id: str) -> str:
    """Title recorded at creation, or "" when not ephemeral."""
    entry = _entries.get(conv_id)
    return entry.title if entry is not None else ""


def touch_ephemeral(conv_id: str) -> None:
    """Mark user activity so the idle TTL sweep does not evict an active chat."""
    entry = _entries.get(conv_id)
    if entry is not None:
        entry.last_activity = time.monotonic()


def drop_ephemeral(conv_id: str) -> bool:
    """Remove ``conv_id`` from the registry. True when it was ephemeral.

    Also discards any in-memory queued-turn backlog (``inbox``), so a
    queued message cannot survive the close it was queued for.
    """
    if conv_id not in _entries:
        return False
    del _entries[conv_id]
    from . import inbox

    inbox.discard_inbox(conv_id)
    log.info("Ephemeral chat %s closed", conv_id)
    return True


def ephemeral_ids() -> list[str]:
    """Sorted conv_ids currently registered as ephemeral."""
    return sorted(_entries)


def sweep_idle(ttl_sec: float, now: float | None = None) -> list[str]:
    """Drop entries idle longer than ``ttl_sec``; return their conv_ids.

    ``ttl_sec <= 0`` disables the sweep (returns []). Busy conversations
    are the sweeper's concern, not this function's — it only measures idle
    time from ``last_activity``.
    """
    if ttl_sec <= 0:
        return []
    now = now if now is not None else time.monotonic()
    expired = [cid for cid, e in _entries.items() if now - e.last_activity >= ttl_sec]
    for cid in expired:
        drop_ephemeral(cid)
    if expired:
        log.info("Ephemeral TTL sweep dropped %d chat(s): %s", len(expired), ", ".join(sorted(expired)))
    return sorted(expired)


def clear_ephemeral() -> None:
    """Drop every registration (test isolation / forced shutdown)."""
    for conv_id in list(_entries):
        drop_ephemeral(conv_id)


__all__ = [
    "EphemeralEntry",
    "clear_ephemeral",
    "drop_ephemeral",
    "entry_of",
    "ephemeral_ids",
    "is_ephemeral",
    "mark_ephemeral",
    "mint_conv_id",
    "owner_of",
    "sweep_idle",
    "title_of",
    "touch_ephemeral",
]