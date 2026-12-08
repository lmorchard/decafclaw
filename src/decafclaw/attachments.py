"""Attachment storage — save, read, and list conversation file attachments.

Deletion is not this module's job: removing a conversation `rmtree`s its whole
`{conv_id}/` directory (uploads included) via `conversation_paths.delete_conversation_files`.
"""

import base64
import logging
import mimetypes
from datetime import datetime
from pathlib import Path

from decafclaw.conversation_paths import conversation_dir, remap_legacy_rel_path

log = logging.getLogger(__name__)

# Global candidate set of MIME types we inline as a document part (`file_data`)
# rather than reducing to a text placeholder. Every entry must have evidence a
# model reads the format: PDF via Gemini `inlineData` (a one-page PDF
# round-tripped through the model returned its printed text verbatim, #2255);
# the `text/*` formats verified working the same way (#2259).
#
# This set is only the candidate pool — each provider declares the subset it
# can actually represent via `Provider.inline_document_mime_types`
# (decafclaw.llm.types), and a provider degrades `file_data` parts outside its
# subset to a text placeholder at request-translation time instead of sending
# a payload type the endpoint may reject with HTTP 400 (#2259).
#
# Deliberately narrow — extend only with evidence. `application/json` is
# explicitly excluded (unverified); OOXML (docx/xlsx/pptx) and audio/video
# remain out of the candidate set (#2259).
INLINE_DOCUMENT_MIME_TYPES = frozenset(
    {
        "application/pdf",
        "text/plain",
        "text/markdown",
        "text/csv",
        "text/html",
    }
)


def file_data_placeholder_text(filename: str, mime: str) -> str:
    """Canonical placeholder text for a file the model does not receive inline.

    Shared by `resolve_attachments` (MIME types outside the candidate set) and
    the provider-level degradation in :mod:`decafclaw.llm.inline_documents`
    (`file_data` parts a provider cannot represent, #2259), so both paths — and
    the model reading them — speak with one voice.
    """
    return f"[file: {filename} ({mime})]"


def uploads_dir(config, conv_id: str) -> Path:
    """Return the uploads directory for a conversation (does not create it).

    Delegates to `conversation_dir` so the user-controlled `conv_id` is
    sanitized and sandboxed under the conversations root (#587).
    """
    return conversation_dir(config, conv_id) / "uploads"


def save_attachment(config, conv_id: str, filename: str, data: bytes, content_type: str) -> dict:
    """Save a file, returning attachment metadata."""
    dest_dir = uploads_dir(config, conv_id)
    dest_dir.mkdir(parents=True, exist_ok=True)

    # Sanitize filename to prevent path traversal
    filename = Path(filename).name
    if not filename:
        filename = "upload"

    # Always generate a unique name with timestamp to avoid collisions
    # and make files distinguishable (e.g., multiple clipboard pastes)
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    # Normalize generic clipboard paste names
    if stem == "image":
        stem = "paste"
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    filename = f"{stem}-{ts}{suffix}"
    dest = dest_dir / filename
    # Verify resolved path stays within dest_dir
    if not dest.resolve().is_relative_to(dest_dir.resolve()):
        raise ValueError(f"Invalid filename: {filename}")
    # Handle sub-second collisions
    counter = 1
    while dest.exists():
        filename = f"{stem}-{ts}-{counter}{suffix}"
        dest = dest_dir / filename
        counter += 1

    # Write original file
    dest.write_bytes(data)

    # Build workspace-relative path
    rel_path = str(dest.relative_to(config.workspace_path))

    return {"filename": filename, "path": rel_path, "mime_type": content_type}


def read_attachment_bytes(config, attachment: dict) -> bytes | None:
    """Read a file and return its raw content."""
    rel_path = attachment.get("path", "")
    if not rel_path:
        return None
    full_path = config.workspace_path / rel_path

    if full_path.exists():
        return full_path.read_bytes()

    # Attachments saved before `make migrate-sessions` (#1112) store
    # conversations/{id}/... rel paths; the file now lives under sessions/.
    remapped = remap_legacy_rel_path(config, rel_path)
    if remapped is not None:
        return (config.workspace_path / remapped).read_bytes()

    log.warning(f"Attachment file not found: {full_path}")
    return None


def read_attachment_base64(config, attachment: dict) -> str | None:
    """Read a file and return its base64-encoded content."""
    data = read_attachment_bytes(config, attachment)
    if data is not None:
        return base64.b64encode(data).decode("ascii")
    return None


def list_conversation_attachments(config, conv_id: str) -> list[dict]:
    """List all attachments for a conversation."""
    dest_dir = uploads_dir(config, conv_id)
    if not dest_dir.exists():
        return []
    results = []
    for f in sorted(dest_dir.iterdir()):
        if f.is_file():
            mime = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
            rel_path = str(f.relative_to(config.workspace_path))
            results.append(
                {
                    "filename": f.name,
                    "path": rel_path,
                    "mime_type": mime,
                    "size_bytes": f.stat().st_size,
                }
            )
    return results


def resolve_attachments(config, message: dict) -> dict:
    """Transform a message with attachments into multimodal content for the LLM.

    Messages without attachments pass through unchanged. The archive stores
    plain text + attachment metadata; this builds the ephemeral content array.
    """
    atts = message.get("attachments")
    if not atts:
        return message

    content_parts: list[dict] = []
    text = message.get("content", "")
    if text:
        content_parts.append({"type": "text", "text": text})

    for att in atts:
        b64_data = read_attachment_base64(config, att)
        if b64_data is None:
            content_parts.append(
                {
                    "type": "text",
                    "text": f"[attachment missing: {att.get('filename', '?')}]",
                }
            )
            continue

        mime = att.get("mime_type", "application/octet-stream")
        # TODO(#137): MIME type is client-supplied — validate with magic bytes
        # server-side to avoid embedding content the model shouldn't receive.
        if mime.startswith("image/"):
            content_parts.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{b64_data}"},
                }
            )
        elif mime in INLINE_DOCUMENT_MIME_TYPES:
            # Documents the model can read directly. `file_data` is the
            # canonical part for a non-image inline payload: Vertex maps it to
            # `inlineData`, OpenAI Responses to `input_file`. Providers that
            # cannot represent it (including OpenAI-compatible chat endpoints)
            # degrade it to text rather than sending an unrecognised part type
            # (#2259).
            content_parts.append(
                {
                    "type": "file_data",
                    "file_data": {
                        "mime_type": mime,
                        "data": f"data:{mime};base64,{b64_data}",
                        "filename": att.get("filename", "document"),
                    },
                }
            )
        else:
            # Everything else is represented as a textual placeholder: we have
            # no verified passthrough format for these modalities, and sending
            # undeclared bytes risks a rejected request.
            content_parts.append(
                {
                    "type": "text",
                    "text": file_data_placeholder_text(att.get("filename", "?"), mime),
                }
            )

    # Return message with multimodal content, stripping attachments key
    result = {k: v for k, v in message.items() if k != "attachments"}
    result["content"] = content_parts
    return result
