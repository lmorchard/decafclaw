"""Attachment storage — save, read, and list conversation file attachments.

Deletion is not this module's job: removing a conversation `rmtree`s its whole
`{conv_id}/` directory (uploads included) via `conversation_paths.delete_conversation_files`.
"""

import base64
import hashlib
import logging
import mimetypes
import os
import re
from datetime import datetime
from pathlib import Path

from decafclaw.conversation_paths import conversation_dir, remap_legacy_rel_path
from decafclaw.image_downscale import downscale_for_embed, image_size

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


# Magic-byte table for `sniff_image_mime` (#137). Manual signature checks — no
# libmagic dependency. SVG/BMP/TIFF are deliberately absent: no magic-byte
# check identifies them as embeddable, so files claimed as those formats are
# downgraded rather than embedded.
_HEIF_BRANDS = {
    b"heic": "image/heic",
    b"heix": "image/heic",
    b"mif1": "image/heif",
    b"msf1": "image/heif",
}


def sniff_image_mime(header: bytes) -> str | None:
    """Identify an image format from a file's first bytes ("magic bytes").

    Returns the image MIME type for a recognized header (PNG, JPEG, GIF,
    WebP, HEIC/HEIF), else ``None`` (#137). Short or empty input simply
    fails every signature check and returns ``None``.
    """
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith(b"GIF87a") or header.startswith(b"GIF89a"):
        return "image/gif"
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return "image/webp"
    if header[4:8] == b"ftyp":
        mime = _HEIF_BRANDS.get(header[8:12])
        if mime is not None:
            return mime
    return None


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

    # Server-side MIME validation (#137): the client's claim is untrusted.
    # Real images are stored with the sniffed type whatever was claimed; an
    # image claim that magic bytes do not confirm is downgraded rather than
    # rejected, so the file is never embedded as an image downstream.
    sniffed = sniff_image_mime(data)
    if sniffed is not None:
        content_type = sniffed
    elif content_type.startswith("image/"):
        log.info(
            f"Attachment {filename}: client claimed {content_type} but magic bytes "
            "are not a known image; storing application/octet-stream"
        )
        content_type = "application/octet-stream"

    return {"filename": filename, "path": rel_path, "mime_type": content_type}


def _attachment_path(config, attachment: dict) -> Path | None:
    """Resolve an attachment's on-disk path, following legacy remaps.

    Attachments saved before `make migrate-sessions` (#1112) store
    conversations/{id}/... rel paths; the file now lives under sessions/.
    Returns ``None`` when no candidate exists.
    """
    rel_path = attachment.get("path", "")
    if not rel_path:
        return None
    full_path = config.workspace_path / rel_path
    if full_path.exists():
        return full_path
    remapped = remap_legacy_rel_path(config, rel_path)
    if remapped is not None:
        return config.workspace_path / remapped
    return None


def read_attachment_header(config, attachment: dict, nbytes: int = 32) -> bytes | None:
    """Read only the first ``nbytes`` of an attachment file.

    Enough for magic-byte sniffing (#137) without reading (or encoding) a
    large file in full. Returns ``None`` when the file cannot be found.
    """
    full_path = _attachment_path(config, attachment)
    if full_path is None:
        return None
    try:
        with full_path.open("rb") as f:
            return f.read(nbytes)
    except OSError as e:
        log.warning(f"Attachment header unreadable: {full_path}: {e}")
        return None


def read_attachment_bytes(config, attachment: dict) -> bytes | None:
    """Read a file and return its raw content."""
    full_path = _attachment_path(config, attachment)
    if full_path is None:
        log.warning(f"Attachment file not found: {attachment.get('path', '')}")
        return None
    return full_path.read_bytes()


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


def _embed_cache_path(src: Path, max_dimension: int, max_bytes: int) -> Path | None:
    """Path of the cached downscaled copy for ``src``, or None if unstattable.

    The cache lives at ``<conversation_dir>/embed_cache/`` — a sibling of
    ``uploads/`` inside the conversation dir, so `list_conversation_attachments`
    never lists it and `delete_conversation_files` removes it with the
    conversation (#1011). The file name encodes source name, size, mtime, and
    both embed settings, so a changed source or setting produces a new key.
    """
    try:
        st = src.stat()
    except OSError:
        return None
    key = f"{src.name}|{st.st_size}|{st.st_mtime_ns}|{max_dimension}|{max_bytes}"
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", Path(src.name).stem)[:48] or "image"
    suffix = Path(src.name).suffix[:10]
    # src is <conversation_dir>/uploads/<name>; the cache is a sibling of
    # uploads/ inside the conversation dir.
    return src.parent.parent / "embed_cache" / f"{stem}-{digest}{suffix}"


def _read_embed_cache(cache_path: Path) -> tuple[bytes, str] | None:
    """Read a cached downscaled copy, or None when unreadable/corrupt.

    A cache file that cannot be read is not an error (#1011): the caller
    builds the copy in memory instead. Corrupt bytes (magic check fails)
    are treated the same way, so the next write replaces them.
    """
    try:
        data = cache_path.read_bytes()
    except OSError:
        return None
    mime = sniff_image_mime(data[:32])
    if mime is None:
        return None
    return data, mime


def _write_embed_cache(cache_path: Path, data: bytes) -> None:
    """Atomically store a downscaled copy; failures are not errors (#1011).

    Writes a temp file then renames, so an interrupted write never leaves a
    partial image. An unwritable cache just means the next turn resizes
    again in memory.
    """
    tmp = cache_path.with_name(f"{cache_path.name}.{os.getpid()}.tmp")
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(data)
        os.replace(tmp, cache_path)
    except OSError as e:
        log.debug("embed cache write failed for %s: %s", cache_path, e)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _downscaled_embed(config, src: Path, embed_cap: int) -> tuple[bytes, str] | None:
    """Cached downscaled copy of an over-cap image, or None on failure.

    Resize happens once per source/settings key: the copy is stored under
    ``<conversation_dir>/embed_cache/`` and reused on later turns (#1011).
    """
    max_dimension = config.http.image_embed_max_dimension
    cache_path = _embed_cache_path(src, max_dimension, embed_cap)
    if cache_path is not None:
        cached = _read_embed_cache(cache_path)
        if cached is not None:
            return cached
    result = downscale_for_embed(src, embed_cap, max_dimension)
    if result is None:
        return None
    data, mime = result
    if cache_path is not None:
        _write_embed_cache(cache_path, data)
    return data, mime


def _downscale_note(filename: str, src: Path, data: bytes, size: int, embed_cap: int) -> str:
    """Short text part telling the model its image was downscaled (#1011).

    Names the original and new pixel dimensions when both can be probed, so
    the agent knows fine detail may be missing.
    """
    orig = image_size(src)
    new = image_size(data)
    dims = ""
    if orig is not None and new is not None:
        dims = f" ({orig[0]}x{orig[1]} -> {new[0]}x{new[1]} px)"
    return (
        f"[image: {filename} was downscaled for the model{dims} "
        f"({size} bytes > {embed_cap} byte embed cap); fine detail may be missing]"
    )


def resolve_tool_media(config, message: dict) -> dict:
    """Inline a tool result's image media for the outbound provider request.

    Tools (including MCP servers) save produced images through a
    ``MediaHandler`` into per-conversation storage and archive a render
    descriptor on the tool message's ``media`` list (#2044). Vision models can
    only see the frame when those bytes ride the request, so this builds the
    ephemeral multimodal content array from the descriptors — reusing the same
    magic-byte confirmation, size cap, and downscale path as user attachments
    (#137, #1011, #2694).

    Only ``image/*`` media with a workspace ``path`` are inlined; every other
    media item keeps its existing text representation. A missing file degrades
    to the same placeholder user attachments use. The archived message is never
    mutated: ``resolve_attachments`` returns a new message. Returns
    ``message`` unchanged when it carries no inlinable image media.
    """
    if message.get("role") != "tool":
        return message
    media = message.get("media")
    if not media:
        return message

    attachments = [
        {
            "filename": item.get("filename") or "image",
            "path": item.get("path") or "",
            "mime_type": item.get("content_type") or "",
        }
        for item in media
        if isinstance(item, dict) and item.get("path") and str(item.get("content_type") or "").startswith("image/")
    ]
    if not attachments:
        return message

    # ``media`` is an archive-only render descriptor; keep it out of the wire
    # message once the image parts carry the bytes.
    base = {k: v for k, v in message.items() if k != "media"}
    return resolve_attachments(config, {**base, "attachments": attachments})


def resolve_attachments_all(config, messages: list[dict]) -> list[dict]:
    """``resolve_attachments`` over a whole message list.

    Small helper so async callers can offload the list to a worker thread
    (:func:`asyncio.to_thread`) instead of running it on the event loop:
    resolving an over-cap image can downscale it with Pillow (#1011), which
    takes hundreds of milliseconds.
    """
    return [resolve_attachments(config, m) for m in messages]


def resolve_attachments(config, message: dict) -> dict:
    """Transform a message with attachments into multimodal content for the LLM.

    Messages without attachments pass through unchanged. The archive stores
    plain text + attachment metadata; this builds the ephemeral content array.

    #137: the stored MIME type is client-supplied, so image embedding is
    confirmed here with magic bytes and bounded by
    ``http.max_image_embed_bytes``. Files that are not confirmed images — and
    every attachment that will only become a text placeholder — are never
    read or base64-encoded, which keeps large non-image uploads out of the
    prompt-assembly path entirely.

    #1011: an image over the cap is downscaled with Pillow into a cached
    copy that fits (``<conversation_dir>/embed_cache/``) and embedded as
    that copy, with a text notice naming the dimensions. The stored original
    is never modified; when no copy fits, the #137 "too large" placeholder
    is emitted unchanged (fail-open).
    """
    atts = message.get("attachments")
    if not atts:
        return message

    content_parts: list[dict] = []
    text = message.get("content", "")
    if text:
        content_parts.append({"type": "text", "text": text})

    embed_cap = config.http.max_image_embed_bytes

    for att in atts:
        filename = att.get("filename", "?")
        mime = att.get("mime_type", "application/octet-stream")

        full_path = _attachment_path(config, att)
        if full_path is None:
            content_parts.append(
                {
                    "type": "text",
                    "text": f"[attachment missing: {filename}]",
                }
            )
            continue

        if mime.startswith("image/"):
            # Confirm the file really is an image before embedding it: size
            # cap first (so an oversized file is never read in full), then
            # magic bytes. A mismatch becomes the file placeholder.
            try:
                size = full_path.stat().st_size
            except OSError:
                content_parts.append(
                    {
                        "type": "text",
                        "text": f"[attachment missing: {filename}]",
                    }
                )
                continue
            if size > embed_cap:
                # Over the embed cap: build a downscaled copy instead of
                # placeholdering the image (#1011). Fail-open: when no copy
                # fits, fall back to the #137 placeholder unchanged.
                downscaled = _downscaled_embed(config, full_path, embed_cap)
                if downscaled is None:
                    content_parts.append(
                        {
                            "type": "text",
                            "text": f"[file: {filename} is too large to embed ({size} bytes > {embed_cap} bytes)]",
                        }
                    )
                    continue
                data, data_mime = downscaled
                content_parts.append(
                    {
                        "type": "text",
                        "text": _downscale_note(filename, full_path, data, size, embed_cap),
                    }
                )
                content_parts.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{data_mime};base64,{base64.b64encode(data).decode('ascii')}"},
                    }
                )
                continue
            sniffed = sniff_image_mime(read_attachment_header(config, att) or b"")
            if sniffed is None:
                content_parts.append(
                    {
                        "type": "text",
                        "text": file_data_placeholder_text(filename, mime),
                    }
                )
                continue
            b64_data = read_attachment_base64(config, att)
            if b64_data is None:
                content_parts.append(
                    {
                        "type": "text",
                        "text": f"[attachment missing: {filename}]",
                    }
                )
                continue
            content_parts.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{sniffed};base64,{b64_data}"},
                }
            )
        elif mime in INLINE_DOCUMENT_MIME_TYPES:
            # Documents the model can read directly. `file_data` is the
            # canonical part for a non-image inline payload: Vertex maps it to
            # `inlineData`, OpenAI Responses to `input_file`. Providers that
            # cannot represent it (including OpenAI-compatible chat endpoints)
            # degrade it to text rather than sending an unrecognised part type
            # (#2259).
            b64_data = read_attachment_base64(config, att)
            if b64_data is None:
                content_parts.append(
                    {
                        "type": "text",
                        "text": f"[attachment missing: {filename}]",
                    }
                )
                continue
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
            # undeclared bytes risks a rejected request. The file is never
            # read for this path (#137).
            content_parts.append(
                {
                    "type": "text",
                    "text": file_data_placeholder_text(filename, mime),
                }
            )

    # Return message with multimodal content, stripping attachments key
    result = {k: v for k, v in message.items() if k != "attachments"}
    result["content"] = content_parts
    return result
