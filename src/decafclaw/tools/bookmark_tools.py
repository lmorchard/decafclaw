"""Bookmark tools — save pages to Linkding with immediate vault ingestion (#2154).

``linkding_save`` creates the bookmark on the user's self-hosted Linkding
service and, when warm readability text is supplied, seeds the vault with
a source note under ``agent/pages/sources/`` right away — no batch scrape,
no second fetch. Tags auto-suggest from the existing vault tag taxonomy
when the caller omits them. See ``docs/behavior/linkding-save.md``.
"""

import logging
from typing import TYPE_CHECKING

from ..linkding import LinkdingError, save_bookmark
from ..media import ToolResult

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)


def _format_save_result(result: dict) -> str:
    """Human-readable summary of a successful save for the tool text."""
    lines: list[str] = []
    bookmark = result.get("bookmark") or {}
    bookmark_url = str(bookmark.get("source_url") or bookmark.get("url") or "")
    lines.append(f"Saved bookmark to Linkding: {bookmark_url or '(see data)'}")

    tags = result.get("tags") or []
    if tags:
        suffix = " (auto-suggested from vault tag taxonomy)" if result.get("suggested_tags") else ""
        lines.append(f"Tags: {', '.join(str(t) for t in tags)}{suffix}")

    note = result.get("vault_note")
    if note:
        verb = "created" if note.get("created") else "updated"
        if note.get("indexed"):
            lines.append(f"Vault source note {verb}: {note.get('path')} (indexed for search)")
        else:
            lines.append(f"Vault source note {verb}: {note.get('path')} (embedding index failed; not searchable yet)")
    elif result.get("vault_note_error"):
        lines.append(f"Warning: vault source note write failed: {result['vault_note_error']}")
    else:
        lines.append("No warm content supplied; vault note skipped (pass `content` to ingest immediately)")
    return "\n".join(lines)


async def tool_linkding_save(
    ctx: "Context",
    url: str,
    title: str = "",
    description: str = "",
    tags: list[str] | None = None,
    unread: bool = True,
    content: str = "",
) -> ToolResult:
    """Save a URL as a Linkding bookmark and ingest its text into the vault."""
    log.info(f"[tool:linkding_save] url={url}")
    try:
        result = await save_bookmark(
            ctx.config,
            url=url,
            title=title,
            description=description,
            tags=tags,
            unread=unread,
            content=content,
            event_bus=ctx.event_bus,
        )
    except LinkdingError as exc:
        return ToolResult(text=f"[error: {exc}]")
    except Exception as exc:  # noqa: BLE001 — surface unexpected failures as tool errors
        log.exception("linkding_save failed")
        return ToolResult(text=f"[error: {exc}]")
    return ToolResult(text=_format_save_result(result), data=result)


BOOKMARK_TOOLS = {"linkding_save": tool_linkding_save}

BOOKMARK_TOOL_DEFINITIONS = [
    {
        "type": "function",
        "priority": "normal",
        "writes": True,
        "summary": "Save a URL as a Linkding bookmark and ingest its text into the vault.",
        "function": {
            "name": "linkding_save",
            "description": (
                "Save a URL as a bookmark in the user's Linkding service "
                "(self-hosted bookmark manager, REST API) and immediately seed "
                "the vault with the page text so it is searchable without a "
                "later batch scrape. Pass `content` with readability text you "
                "already have in hand (e.g. extracted from a browser tab); the "
                "vault source note is written under agent/pages/sources/ and "
                "indexed. When `tags` is omitted, tags are auto-suggested from "
                "the existing vault tag taxonomy. Use this for 'save this "
                "bookmark/page/article' requests. It does not fetch or extract "
                "page content itself — supply `content` from text you already "
                "have, or fetch it first with the web tools."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "The page URL to bookmark.",
                    },
                    "title": {
                        "type": "string",
                        "description": "Bookmark title (optional).",
                    },
                    "description": {
                        "type": "string",
                        "description": "Short description/summary (optional).",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Tags for the bookmark. Omit to auto-suggest from the existing vault tag taxonomy."
                        ),
                    },
                    "unread": {
                        "type": "boolean",
                        "description": "Mark the bookmark unread in Linkding (default true).",
                    },
                    "content": {
                        "type": "string",
                        "description": (
                            "Warm readability text of the page, if you already "
                            "have it. When supplied, a vault source note is "
                            "created/updated immediately and indexed for "
                            "search; omit to save the bookmark only."
                        ),
                    },
                },
                "required": ["url"],
            },
        },
    },
]
