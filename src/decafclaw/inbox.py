import asyncio
import json
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from decafclaw.conversation_paths import sidecar_path
from decafclaw.ephemeral import is_ephemeral

# In-memory queued turns for ephemeral conversations (#2798): conv_id ->
# messages. The disk JSONL is the crash-recovery queue; an ephemeral
# conversation has no crash-recovery contract, so its queue must not touch
# disk either. Purged by ``purge_inbox_memory`` when the conversation is
# closed or its idle TTL drops it.
_mem_inbox: dict[str, list[dict]] = {}


def _read_inbox(config, conv_id: str) -> list[dict]:
    if is_ephemeral(conv_id):
        return list(_mem_inbox.get(conv_id, []))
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
            _mem_inbox[conv_id] = list(messages)
        else:
            _mem_inbox.pop(conv_id, None)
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
        _mem_inbox.setdefault(conv_id, []).append(message)
        return
    path = sidecar_path(config, conv_id, "inbox.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(message, separators=(",", ":")) + "\n")


def purge_inbox_memory(conv_id: str) -> None:
    """Drop any in-memory queued turns for ``conv_id`` (close/TTL cleanup)."""
    _mem_inbox.pop(conv_id, None)
