"""Process-lifetime registry of ephemeral conversations (#2798).

An ephemeral conversation lives only in this process: no ``archive.jsonl``,
no session directory, no ``ConversationIndex`` entry, no crash recovery.
The registry is the single in-memory lookup that makes that contract hold
everywhere at once:

- :func:`decafclaw.archive.append_message` consults :func:`is_ephemeral`
  and skips the write, so every archive writer (agent loop, tool results,
  websocket user rows, model rows, confirmations) inherits "no disk";
- :mod:`decafclaw.inbox` keeps queued turns in memory for ephemeral ids;
- ``ConversationManager`` marks conversations ephemeral, restores per-turn
  context flags (``ctx.ephemeral``, ``ctx.skip_vault_retrieval``), and
  enforces the idle TTL (:data:`ephemeral_lifecycle.EPHEMERAL_IDLE_TTL_SEC`);
- ``ConversationIndex`` resolves ephemeral ids in memory so the websocket
  ownership gates keep working without a disk record.

The registry dies with the process — which is exactly the restart behaviour
the lifecycle requires: after a restart every probe of an old ephemeral id
reports "unknown" (no index entry, no archive, no manager state).
"""

import time

# conv_id -> record dict (the ConversationMeta fields, via dataclasses.asdict)
_records: dict[str, dict] = {}
# conv_id -> last activity (time.monotonic()); drives the idle TTL
_last_activity: dict[str, float] = {}


def mark_ephemeral(conv_id: str, record: dict | None = None) -> None:
    """Register ``conv_id`` as ephemeral, optionally storing its record.

    Also (re)starts the idle-TTL clock. Idempotent: re-marking an already
    ephemeral conversation replaces the record and refreshes activity.
    """
    _records[conv_id] = dict(record) if record is not None else {}
    _last_activity[conv_id] = time.monotonic()


def unmark_ephemeral(conv_id: str) -> None:
    """Remove ``conv_id`` from the registry (close, TTL drop, tests)."""
    _records.pop(conv_id, None)
    _last_activity.pop(conv_id, None)


def is_ephemeral(conv_id: str) -> bool:
    """True when ``conv_id`` is an ephemeral conversation of this process."""
    return conv_id in _records


def get_record(conv_id: str) -> dict | None:
    """Copy of the in-memory record for ``conv_id``, or None."""
    rec = _records.get(conv_id)
    return dict(rec) if rec is not None else None


def note_activity(conv_id: str) -> None:
    """Refresh the idle-TTL clock for an ephemeral conversation.

    No-op for ids that are not ephemeral — activity bookkeeping must not
    create registry entries.
    """
    if conv_id in _last_activity:
        _last_activity[conv_id] = time.monotonic()


def last_activity(conv_id: str) -> float | None:
    """Monotonic timestamp of ``conv_id``'s last activity, or None."""
    return _last_activity.get(conv_id)


def ephemeral_conv_ids() -> frozenset[str]:
    """Snapshot of every ephemeral conv id known to this process."""
    return frozenset(_records)


def clear_ephemeral() -> None:
    """Drop all registry state. For tests and process teardown."""
    _records.clear()
    _last_activity.clear()
