"""Provider-level degradation of inline document parts (#2259).

:func:`decafclaw.attachments.resolve_attachments` inlines every candidate MIME
type as a canonical ``file_data`` part, but not every provider can represent
every such payload — sending an unrecognised part type risks an HTTP 400 from
the endpoint. Each provider declares the subset it can represent via
``Provider.inline_document_mime_types`` (:mod:`decafclaw.llm.types`), and the
helpers here replace ``file_data`` parts outside that subset with the same text
placeholder ``resolve_attachments`` uses for unverified formats, at provider
request-translation time. A provider that declares nothing (or an empty set)
degrades every inline document.
"""

from __future__ import annotations

from typing import Any

from ..attachments import file_data_placeholder_text


def _file_data_placeholder(part: dict[str, Any]) -> dict[str, Any]:
    """Text placeholder part standing in for an unsupported ``file_data`` part."""
    file_data = part.get("file_data") or {}
    mime = file_data.get("mime_type", "application/octet-stream")
    return {
        "type": "text",
        "text": file_data_placeholder_text(file_data.get("filename", "document"), mime),
    }


def degrade_file_data_parts(parts: list[dict[str, Any]], supported: frozenset[str]) -> list[dict[str, Any]]:
    """Replace ``file_data`` parts whose MIME type is outside `supported`.

    Non-``file_data`` parts pass through untouched. Returns `parts` unchanged
    (the same object) when nothing needs replacing, so callers keep identity —
    and with it the prompt-cache prefix — on turns where nothing degraded.
    """
    degraded = False
    out: list[dict[str, Any]] = []
    for part in parts:
        if isinstance(part, dict) and part.get("type") == "file_data":
            file_data = part.get("file_data") or {}
            if file_data.get("mime_type", "") not in supported:
                out.append(_file_data_placeholder(part))
                degraded = True
                continue
        out.append(part)
    return out if degraded else parts


def degrade_file_data_messages(messages: list[dict[str, Any]], supported: frozenset[str]) -> list[dict[str, Any]]:
    """Apply :func:`degrade_file_data_parts` to every message's list content.

    Messages with string content pass through by reference; only messages whose
    list content contains an unsupported ``file_data`` part are copied.
    """
    changed = False
    out: list[dict[str, Any]] = []
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            new_content = degrade_file_data_parts(content, supported)
            if new_content is not content:
                message = dict(message)
                message["content"] = new_content
                changed = True
        out.append(message)
    return out if changed else messages
