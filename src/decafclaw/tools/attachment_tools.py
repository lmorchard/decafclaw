"""Attachment tools — list and retrieve conversation file attachments."""

import json
from typing import TYPE_CHECKING, Any

from ..attachments import (
    list_conversation_attachments,
    read_attachment_base64,
    read_attachment_bytes,
    read_attachment_header,
    sniff_image_mime,
)
from ..media import ToolResult, WidgetRequest, media_uploads_to_platform

if TYPE_CHECKING:
    from decafclaw.context import Context


def _should_provide_media(handler: Any) -> bool:
    """Check whether the active media handler uploads to an external platform.

    For local handlers (web, terminal), files are already stored locally in
    uploads/ and referenced in the result text, so returning media items would
    cause duplicate files and duplicate markdown image references.
    """
    return media_uploads_to_platform(handler)


async def tool_list_attachments(ctx: "Context") -> str | ToolResult:
    """List files uploaded to the current conversation."""
    conv_id = ctx.conv_id or ctx.channel_id
    if not conv_id:
        return ToolResult(text="[error: no conversation context]")

    items = list_conversation_attachments(ctx.config, conv_id)
    if not items:
        return ToolResult(text="No attachments in this conversation.")

    widget = WidgetRequest(
        widget_type="data_table",
        data={
            "caption": f"list_attachments: {len(items)} attachment(s)",
            "columns": [
                {"key": "filename", "label": "Filename"},
                {"key": "mime_type", "label": "Type"},
                {"key": "size", "label": "Size (bytes)", "type": "bytes"},
            ],
            "rows": items,
        },
        target="inline",
    )
    return ToolResult(
        text=json.dumps(items, indent=2),
        data={"attachments": items},
        widget=widget,
    )


async def tool_get_attachment(ctx: "Context", filename: str) -> str | ToolResult:
    """Retrieve a file's content from the conversation uploads."""
    conv_id = ctx.conv_id or ctx.channel_id
    if not conv_id:
        return ToolResult(text="[error: no conversation context]")

    items = list_conversation_attachments(ctx.config, conv_id)
    match = next((i for i in items if i["filename"] == filename), None)
    if not match:
        return ToolResult(text=f"[error: attachment not found: {filename}]")

    mime = match.get("mime_type", "application/octet-stream")

    if mime.startswith("image/"):
        # #137: the extension guess behind `mime` is not authoritative.
        # Confirm a real image via magic bytes and apply the same embed cap
        # as `resolve_attachments` before handing the file over as image
        # media. Unconfirmed or oversized files fall through to the generic
        # file description below.
        header = read_attachment_header(ctx.config, match)
        size = match.get("size_bytes", 0)
        confirmed_image = header is not None and sniff_image_mime(header) is not None
        if confirmed_image and size <= ctx.config.http.max_image_embed_bytes:
            raw_data = read_attachment_bytes(ctx.config, match)
            if raw_data is None:
                return ToolResult(text=f"[error: could not read file: {filename}]")
            # Include workspace path as markdown image so the assistant can
            # embed it in responses (web UI rewrites to /api/workspace/ URLs)
            path = match["path"]
            media = []
            if _should_provide_media(ctx.media_handler):
                media = [
                    {
                        "type": "file",
                        "filename": filename,
                        "data": raw_data,
                        "content_type": mime,
                    }
                ]
            return ToolResult(
                text=f"Image attachment: {filename} ({mime})\n\n![{filename}]({path})",
                media=media,
            )

    if mime.startswith("text/"):
        full_path = ctx.config.workspace_path / match["path"]
        max_lines = 200  # same cap as workspace_read
        try:
            lines = full_path.read_text().splitlines(keepends=True)
            if len(lines) > max_lines:
                content = "".join(lines[:max_lines])
                return f"File: {filename} (showing first {max_lines} of {len(lines)} lines)\n\n{content}"
            return f"File: {filename}\n\n{''.join(lines)}"
        except Exception as e:
            return ToolResult(text=f"[error reading {filename}: {e}]")

    b64 = read_attachment_base64(ctx.config, match)
    if b64 is None:
        return ToolResult(text=f"[error: could not read file: {filename}]")
    return f"File: {filename} ({mime}), base64 string length {len(b64)} characters."


ATTACHMENT_TOOLS = {
    "list_attachments": tool_list_attachments,
    "get_attachment": tool_get_attachment,
}

ATTACHMENT_TOOL_DEFINITIONS = [
    {
        "type": "function",
        "priority": "normal",
        "writes": False,
        "summary": "List files uploaded to this conversation.",
        "function": {
            "name": "list_attachments",
            "description": (
                "List all files uploaded to the current conversation. "
                "Returns filename, path, MIME type, and size for each. "
                "Useful after compaction to rediscover attachment files "
                "that were dropped from the summary."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "writes": False,
        "summary": "Fetch a conversation attachment by filename.",
        "function": {
            "name": "get_attachment",
            "description": (
                "Retrieve a specific attachment from the current conversation "
                "by filename. For images, returns the image data. For text files, "
                "returns the file content. Use after list_attachments to re-examine "
                "a file that was dropped by compaction."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {
                        "type": "string",
                        "description": "The filename to retrieve (from list_attachments output)",
                    },
                },
                "required": ["filename"],
            },
        },
    },
]
