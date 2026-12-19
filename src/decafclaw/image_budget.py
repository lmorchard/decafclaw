"""Whole-request image + serialized-payload budget (#1143).

Many individually-acceptable images can collectively exceed a provider's
image-count or request-body limit; a token estimate or per-image cap does not
cover that failure. This module clamps the assembled multimodal request before
submission, provider-aware and deterministic.

It runs on the **outbound request view** — the message list after
:func:`decafclaw.attachments.resolve_attachments` has inlined images as base64
data-URL parts — and never mutates archive entries or the pre-resolve originals.
It returns a new message list (only messages whose images were evicted are
copied; the rest pass through by reference) plus an :class:`ImageBudgetReport`
for context diagnostics.

Dual clamp, in order: (1) image count, then (2) total serialized request bytes.
Replayed input images ride two roles: **user** messages (uploads) and **tool**
messages (tool-result media, #2694). Assistant images are model outputs and are
never replayed, so they stay excluded. Eviction is oldest-first; the newest
message's images are protected while they fit the byte room. Mirrors oh-my-pi's
``provider-image-budget`` (64 KB request envelope, count-then-byte clamp,
assistant images excluded as model outputs).

Tool-result images also get a stricter rolling retention
(``image_budget.tool_result_max_images``, default 2): in a multi-step loop only
the newest frames stay in active context, so five screenshots do not accumulate
five full frames of payload. Older frames become concise omission notices.

See docs/architecture/context-composer.md and docs/tools/file-attachments.md.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

# model_catalog imports only config_types + llm.types (both cycle-free and
# lightweight), so a module-level import is safe.
from .model_catalog import effective_default_model

log = logging.getLogger(__name__)

# Body bytes added after the clamp sees the context: injected reminders, the
# provider's own system prompt, and request fields (model, limits, thinking,
# stream). Reserved before protecting images against a body limit. Mirrors
# oh-my-pi's REQUEST_ENVELOPE_BYTES.
ENVELOPE_RESERVATION_BYTES = 64 * 1024


@dataclass
class ImageBudgetReport:
    """Outcome of :func:`apply_image_budget`, for context diagnostics.

    The limits echo the caps actually applied (``None`` = that dimension was
    unenforced for this provider type). ``inline_bytes`` is the base64 + data-URL
    size of the images that were kept; ``other_bytes`` is the serialized size of
    the non-image content (text + tool schemas); ``envelope_bytes`` is the fixed
    reservation for post-clamp request fields.
    """

    provider_type: str | None = None
    max_images: int | None = None  # count cap used (None = unenforced)
    max_request_bytes: int | None = None  # byte cap used (None = unenforced)
    max_tool_images: int | None = None  # rolling tool-result retention (None = unenforced)
    vision_unsupported: bool = False  # True when supports_vision=False forced notices
    images_included: int = 0  # image parts actually serialized to the provider
    images_omitted: int = 0  # image parts replaced by omission notices
    tool_images_included: int = 0  # of which came from tool results (#2694)
    tool_images_omitted: int = 0  # tool-result images replaced by notices
    inline_bytes: int = 0  # bytes of the included images (base64 + data-URL header)
    other_bytes: int = 0  # serialized bytes of non-image content (text + tools)
    envelope_bytes: int = ENVELOPE_RESERVATION_BYTES  # reserved for post-clamp fields


def _is_image_part(part) -> bool:
    return isinstance(part, dict) and part.get("type") == "image_url"


def _is_inline_part(part) -> bool:
    """True for any part whose bytes ride in the request body.

    Images and inline documents both consume the serialized payload, so the
    byte/count budget must see both. Before #2255 only images did, which meant
    a large PDF would have bypassed the cap entirely.
    """
    return isinstance(part, dict) and part.get("type") in ("image_url", "file_data")


def _inline_part_bytes(part: dict) -> int:
    """Serialized byte size of an inline payload (base64 is ASCII: chars == bytes)."""
    if part.get("type") == "file_data":
        data = part.get("file_data", {}).get("data", "")
        return len(data) if isinstance(data, str) else 0
    url = part.get("image_url", {}).get("url", "")
    return len(url) if isinstance(url, str) else 0


def _image_part_bytes(part: dict) -> int:
    """Retained name for the image-only path; delegates to the inline sizer."""
    return _inline_part_bytes(part)


def _image_messages(llm_history: list[dict], roles: frozenset[str]):
    """Yield ``(message_index, [part_indices])`` for replayed images by role.

    Messages are yielded in list order (oldest first); part indices are in
    content order. Only the requested roles are considered: assistant images
    are model outputs, never replayed as inputs, so counting them would inflate
    the drop budget and evict input images the provider was happy to accept.
    User messages count inline documents (``file_data``) alongside images;
    tool messages only carry images (#2694).
    """
    for i, m in enumerate(llm_history):
        if not isinstance(m, dict) or m.get("role") not in roles:
            continue
        content = m.get("content")
        if not isinstance(content, list):
            continue
        if "tool" in roles and m.get("role") == "tool":
            part_indices = [j for j, p in enumerate(content) if _is_image_part(p)]
        else:
            part_indices = [j for j, p in enumerate(content) if _is_inline_part(p)]
        if part_indices:
            yield i, part_indices


def _tool_image_messages(llm_history: list[dict]):
    """Yield image parts in tool-role messages (tool-result frames, #2694)."""
    return _image_messages(llm_history, frozenset({"tool"}))


def _resolved_tool_limit(config) -> int | None:
    """Resolve ``image_budget.tool_result_max_images``, failing open.

    ``None`` disables the rolling retention; a negative or malformed value is
    treated the same way. ``0`` omits every tool-result image.
    """
    raw = getattr(getattr(config, "image_budget", None), "tool_result_max_images", None)
    if raw is None:
        return None
    try:
        limit = int(raw)
    except (TypeError, ValueError):
        log.warning("image_budget: non-numeric tool_result_max_images=%r; disabling retention", raw)
        return None
    return limit if limit >= 0 else None


def _resolve(config, model_name: str):
    """Resolve provider type + limits + ``supports_vision`` for ``model_name``.

    Reads the config's model/provider tables directly (no import of
    :mod:`decafclaw.config`, so no cycle). Fails open: an empty or unresolvable
    model (unknown name, missing provider) yields no enforcement rather than
    breaking the turn. Returns ``(provider_type, max_images, max_request_bytes,
    supports_vision)`` with ``None`` for any unresolvable dimension.
    """
    name = model_name or ""
    if not name:
        try:
            name = effective_default_model(config) or ""
        except Exception as exc:  # fail-open on any resolution surprise
            log.debug("image_budget: default-model resolution failed: %s", exc)
            name = ""

    if not name or name not in config.model_configs:
        return None, None, None, None

    mc = config.model_configs[name]
    if mc.provider not in config.providers:
        return None, None, None, None

    provider_type = config.providers[mc.provider].type or None
    supports_vision = getattr(mc, "supports_vision", None)
    limits = config.image_budget.resolved(provider_type)
    return provider_type, limits.max_images, limits.max_request_bytes, supports_vision


def _attachment_kind(mime: str) -> str:
    """Part type an attachment resolves to: ``image_url`` or ``file_data``."""
    return "image_url" if mime.startswith("image/") else "file_data"


def _attachment_is_inline(mime: str) -> bool:
    """True when `resolve_attachments` inlines this MIME type.

    Kept in step with `decafclaw.attachments.INLINE_DOCUMENT_MIME_TYPES`; an
    attachment that resolves to a text placeholder must not be counted here, or
    the ordinal-to-filename mapping would shift.
    """
    if mime.startswith("image/"):
        return True
    from decafclaw.attachments import INLINE_DOCUMENT_MIME_TYPES

    return mime in INLINE_DOCUMENT_MIME_TYPES


def _inline_descriptors(original: dict) -> list[dict]:
    """Inlinable file descriptors from an archived message.

    User uploads archive ``attachments``; tool-result media archives a
    ``media`` render descriptor list (#2044). Both name the file and its MIME
    type, which is all the notice attribution needs.
    """
    atts = original.get("attachments")
    if atts:
        return list(atts)
    media = original.get("media")
    if media:
        return [
            {"filename": item.get("filename"), "mime_type": item.get("content_type")}
            for item in media
            if isinstance(item, dict)
        ]
    return []


def _omission_notice(
    originals: list[dict] | None,
    msg_index: int,
    image_ordinal: int = 0,
    image_part_count: int | None = None,
    kind: str = "image",
    reason: str = "provider payload limit",
) -> str:
    """Omission-notice text for an evicted inline payload.

    Attributes the pre-resolve filename to this part: the k-th inline part in a
    message maps to the k-th inlinable attachment (the order
    :func:`decafclaw.attachments.resolve_attachments` inlines them). A uniform
    fallback is used when no filename can be attributed (no ``originals``, an
    unattributable ordinal, or a missing-file shift). The filename lets the
    model — and a user — target a reread of exactly what was dropped.

    ``image_part_count`` is the number of inline parts actually present in the
    resolved message. The k-th part maps to the k-th inlinable attachment only
    when every such attachment inlined: a file missing from the workspace yields
    a text placeholder, not an inline part, which shifts the mapping. A count
    mismatch means naming a file would misattribute, so fall back to the uniform
    notice.

    ``kind`` distinguishes an image from an inline document in the fallback text
    (#2255) — "image omitted" would be wrong for a PDF. ``reason`` distinguishes
    the provider payload clamp from the rolling tool-result retention (#2694).
    """
    noun = "document" if kind == "file_data" else "image"
    if originals is not None and 0 <= msg_index < len(originals):
        atts = _inline_descriptors(originals[msg_index])
        names = [
            a.get("filename")
            for a in atts
            if _attachment_is_inline(a.get("mime_type") or "") and _attachment_kind(a.get("mime_type") or "") == kind
        ]
        if image_part_count is not None and len(names) != image_part_count:
            return f"[{noun} omitted: {reason}]"
        if 0 <= image_ordinal < len(names) and names[image_ordinal]:
            return f"[{noun} omitted: {reason} ({names[image_ordinal]})]"
    return f"[{noun} omitted: {reason}]"


def _other_serialized_bytes(llm_history: list[dict], tools: list[dict] | None) -> int:
    """Serialized UTF-8 byte size of the request's non-image content.

    JSON-serializes the messages with image parts removed (text + structure)
    plus any tool definitions. Base64 image bytes are excluded here — they are
    accounted separately against the byte budget. Non-ASCII text is counted in
    UTF-8 bytes (``ensure_ascii=False`` + encode). This is a provider-agnostic
    estimate of the OpenAI-format body; the fixed envelope reservation absorbs
    each provider's structural differences (see module docstring).
    """
    stripped = []
    for m in llm_history:
        content = m.get("content") if isinstance(m, dict) else None
        if isinstance(content, list):
            m2 = dict(m)
            m2["content"] = [p for p in content if not _is_inline_part(p)]
            stripped.append(m2)
        else:
            stripped.append(m)
    body = {"messages": stripped}
    if tools:
        body["tools"] = tools
    return len(json.dumps(body, ensure_ascii=False).encode("utf-8"))


def _plan_evictions(
    llm_history: list[dict],
    img_msgs: list[tuple[int, list[int]]],
    tool_msgs: list[tuple[int, list[int]]],
    *,
    max_images: int | None,
    max_request_bytes: int | None,
    max_tool_images: int | None,
    supports_vision: bool | None,
    tools: list[dict] | None,
) -> tuple[dict[int, dict[int, str | None]], int]:
    """Choose which image parts to evict, with the notice reason for each.

    Returns ``(evict_by_msg, other_bytes)``: part indices per message mapped to
    their notice reason (``None`` = provider payload limit), and the measured
    non-image serialized bytes (0 when the byte dimension is unenforced).
    """
    # part evictions mapped to their notice reason; None = provider payload limit
    evict_by_msg: dict[int, dict[int, str | None]] = {}

    def mark(msg_index: int, part_index: int, reason: str | None = None) -> None:
        evict_by_msg.setdefault(msg_index, {}).setdefault(part_index, reason)

    def is_evicted(msg_index: int, part_index: int) -> bool:
        return part_index in evict_by_msg.get(msg_index, {})

    if supports_vision is False:
        # The model cannot see images: every image part becomes a notice. No
        # budget math — sending pixels to a non-vision model is pure waste.
        for mi, pidxs in img_msgs:
            for pi in pidxs:
                mark(mi, pi)
        return evict_by_msg, 0

    # -- Tool-result rolling retention (newest frames kept, #2694) --
    if max_tool_images is not None:
        tool_images = [(mi, pi) for mi, pidxs in tool_msgs for pi in pidxs]
        excess = len(tool_images) - max_tool_images
        for mi, pi in tool_images[: max(excess, 0)]:  # list order = oldest first
            mark(mi, pi, "tool-result retention")

    # -- Count clamp (oldest-first, part-level) --
    if max_images is not None:
        survivors = [(mi, pi) for mi, pidxs in img_msgs for pi in pidxs if not is_evicted(mi, pi)]
        excess = len(survivors) - max_images
        for mi, pi in survivors[: max(excess, 0)]:
            mark(mi, pi)

    if max_request_bytes is None:
        return evict_by_msg, 0

    # -- Byte clamp (protect newest while they fit; evict oldest-first) --
    other_bytes = _other_serialized_bytes(llm_history, tools)
    image_room = max_request_bytes - other_bytes - ENVELOPE_RESERVATION_BYTES
    if image_room <= 0:
        # Non-image content alone fills the body; no image can fit.
        for mi, pidxs in img_msgs:
            for pi in pidxs:
                mark(mi, pi)
        return evict_by_msg, other_bytes

    kept = 0
    for mi, pidxs in reversed(img_msgs):  # newest first
        surviving = [pi for pi in pidxs if not is_evicted(mi, pi)]
        msg_bytes = sum(_image_part_bytes(llm_history[mi]["content"][pi]) for pi in surviving)
        if msg_bytes == 0:
            continue
        if kept + msg_bytes <= image_room:
            kept += msg_bytes  # keep this message's images
        else:
            for pi in surviving:
                mark(mi, pi)
    return evict_by_msg, other_bytes


def apply_image_budget(
    config,
    model_name: str,
    llm_history: list[dict],
    originals: list[dict] | None = None,
    tools: list[dict] | None = None,
) -> tuple[list[dict], ImageBudgetReport]:
    """Clamp the outbound request's images to the provider's count/byte limits.

    Args:
        config: The agent :class:`~decafclaw.config.Config` (supplies the
            ``image_budget`` limits and the model/provider tables).
        model_name: The active model name (a ``model_configs`` key); empty falls
            back to the effective default. Resolved fresh on every call, so a
            provider/config change between calls uses the new limits.
        llm_history: The message list **after** ``resolve_attachments`` and
            ``resolve_tool_media`` (the outbound request view). Image parts in
            user- and tool-role messages are the clamp target. Never mutated.
        originals: The message list **before** ``resolve_attachments`` (same
            order as ``llm_history``), used to attribute filenames to omission
            notices. Optional; a uniform fallback is used without it.
        tools: Tool definitions sent with the request, counted toward the byte
            budget's non-image bytes. Optional (side-question paths send none).

    Returns:
        ``(new_llm_history, report)``. ``new_llm_history`` is the input list
        unchanged (same object) when nothing was evicted, else a new list whose
        evicted image parts are replaced by omission-notice text parts.
    """
    provider_type, max_images, max_request_bytes, supports_vision = _resolve(config, model_name)
    max_tool_images = _resolved_tool_limit(config)

    tool_msgs = list(_tool_image_messages(llm_history))
    # Every replayed input image, in message order (oldest first), so the
    # count/byte clamps treat uploads and tool frames on one timeline.
    img_msgs = list(_image_messages(llm_history, frozenset({"user", "tool"})))
    total_images = sum(len(p) for _, p in img_msgs)

    evict_by_msg, other_bytes = _plan_evictions(
        llm_history,
        img_msgs,
        tool_msgs,
        max_images=max_images,
        max_request_bytes=max_request_bytes,
        max_tool_images=max_tool_images,
        supports_vision=supports_vision,
        tools=tools,
    )

    # -- Apply evictions (copy only affected messages; never mutate originals) --
    new_history = _apply_evictions(llm_history, originals, evict_by_msg)

    # -- Report --
    included = 0
    inline_bytes = 0
    for mi, pidxs in img_msgs:
        for pi in pidxs:
            if pi in evict_by_msg.get(mi, {}):
                continue
            included += 1
            inline_bytes += _inline_part_bytes(llm_history[mi]["content"][pi])

    tool_included = 0
    for mi, pidxs in tool_msgs:
        for pi in pidxs:
            if pi not in evict_by_msg.get(mi, {}):
                tool_included += 1
    total_tool = sum(len(p) for _, p in tool_msgs)

    report = ImageBudgetReport(
        provider_type=provider_type,
        max_images=max_images,
        max_request_bytes=max_request_bytes,
        max_tool_images=max_tool_images,
        vision_unsupported=supports_vision is False,
        images_included=included,
        images_omitted=total_images - included,
        tool_images_included=tool_included,
        tool_images_omitted=total_tool - tool_included,
        inline_bytes=inline_bytes,
        other_bytes=other_bytes,  # measured in the byte clamp above (0 when unenforced)
        envelope_bytes=ENVELOPE_RESERVATION_BYTES if max_request_bytes is not None else 0,
    )

    if report.images_omitted:
        log.info(
            "image_budget[%s]: omitted %d/%d images (%d tool-result; %d inline bytes kept; other=%dB)",
            provider_type or "?",
            report.images_omitted,
            total_images,
            report.tool_images_omitted,
            inline_bytes,
            report.other_bytes,
        )

    return new_history, report


def _apply_evictions(
    llm_history: list[dict],
    originals: list[dict] | None,
    evict_by_msg: dict[int, dict[int, str | None]],
) -> list[dict]:
    """Return a new message list with evicted image parts replaced by notices.

    Messages without evictions pass through by reference (identity preserved, so
    unchanged turns keep their prompt-cache prefix). A message with any eviction
    is copied with each evicted image part replaced by an omission-notice text
    part, in place. The input list and its messages are never mutated. Each
    evicted part carries its notice reason (``None`` = provider payload limit).
    """
    if not evict_by_msg:
        return llm_history

    new = []
    for i, m in enumerate(llm_history):
        part_reasons = evict_by_msg.get(i)
        content = m.get("content") if isinstance(m, dict) else None
        if not part_reasons or not isinstance(content, list):
            new.append(m)
            continue
        # Map each content index to its ordinal among the message's image parts,
        # so a notice names the specific attachment that was dropped. The part
        # count guards filename attribution against missing-file shifts (see
        # _omission_notice).
        ordinal = 0
        kind = "image_url"
        image_part_count = sum(1 for p in content if _is_inline_part(p) and p.get("type") == kind)
        new_content = []
        for j, p in enumerate(content):
            if _is_inline_part(p):
                if j in part_reasons:
                    new_content.append(
                        {
                            "type": "text",
                            "text": _omission_notice(
                                originals,
                                i,
                                ordinal,
                                image_part_count,
                                p.get("type", "image_url"),
                                part_reasons[j] or "provider payload limit",
                            ),
                        }
                    )
                else:
                    new_content.append(p)
                ordinal += 1
            else:
                new_content.append(p)
        m2 = dict(m)
        m2["content"] = new_content
        new.append(m2)
    return new
