import asyncio
import json
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from decafclaw.conversation_paths import sidecar_path
from decafclaw.ephemeral import is_ephemeral

# In-memory queued-turn backlog for ephemeral conversations (#2739). A
# temporary chat must not write ``inbox.jsonl`` under ``sessions/``, so its
# queue lives here for the process lifetime instead; closing the chat
# (``discard_inbox``) or a restart drops it, matching the ephemeral contract.
_MEM_INBOX: dict[str, list[dict]] = {}


def _read_inbox(config, conv_id: str) -> list[dict]:
    if is_ephemeral(conv_id):
        return list(_MEM_INBOX.get(conv_id, []))
    path = sidecar_path(config, conv_id, "inbox.jsonl")
    if not path.exists():
        return []
    lines = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                lines.append(json.loads(line))
    return lines


def _write_inbox(config, conv_id: str, messages: list[dict]) -> None:
    if is_ephemeral(conv_id):
        if messages:
            _MEM_INBOX[conv_id] = list(messages)
        else:
            _MEM_INBOX.pop(conv_id, None)
        return
    path = sidecar_path(config, conv_id, "inbox.jsonl")
    if not messages:
        if path.exists():
            path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        for msg in messages:
            f.write(json.dumps(msg, separators=(",", ":")) + "\n")
    os.replace(tmp, path)


def _append_inbox(config, conv_id: str, message: dict) -> None:
    if is_ephemeral(conv_id):
        _MEM_INBOX.setdefault(conv_id, []).append(message)
        return
    path = sidecar_path(config, conv_id, "inbox.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(message, separators=(",", ":")) + "\n")


def discard_inbox(conv_id: str) -> None:
    """Drop any in-memory queued-turn backlog for ``conv_id`` (no-op otherwise)."""
    _MEM_INBOX.pop(conv_id, None)


def clear_all_inboxes() -> None:
    """Drop every in-memory backlog (test isolation)."""
    _MEM_INBOX.clear()