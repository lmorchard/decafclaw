"""Downscale oversized image attachments before LLM embedding (#1011).

An image over ``http.max_image_embed_bytes`` used to reach the LLM only as
the #137 text placeholder. This module builds a smaller copy of the image
instead: the stored original is never modified, and when no copy fits the
byte budget the caller falls back to that placeholder (fail-open).

The copy encodes as JPEG (quality 85) when it has no transparency, or PNG
when it does (alpha channel or transparency key), so transparency survives.
EXIF orientation is applied before resizing so a phone photo is not
sideways; no EXIF data (including GPS location) is written into the copy,
while any ICC color profile is kept. Only the first frame of an animated
GIF/WebP is used.

Every Pillow failure — unidentified formats, decompression bombs, corrupt
data — is logged at debug level and returns ``None``. ``DecompressionBombWarning``
is promoted to an error inside this module so it can never leak into logs
or test output.
"""

import io
import logging
import warnings
from pathlib import Path

from PIL import Image, ImageOps

log = logging.getLogger(__name__)

# Longest edge, in pixels, the byte-budget retry loop shrinks to before
# giving up: below this the copy would lose too much detail to be useful,
# so return None and let the caller fall back to the #137 placeholder.
_MIN_EDGE_PX = 512

# JPEG quality for the copy: the usual photo compromise between size and
# detail.
_JPEG_QUALITY = 85

# Each retry that still exceeds the byte budget shrinks the longest edge by
# this factor.
_STEP_FACTOR = 0.75


def _encode(im: Image.Image, has_transparency: bool, icc: bytes | None) -> tuple[bytes, str]:
    """Encode one image frame as JPEG or PNG bytes plus its MIME type.

    Images with transparency (alpha channel or transparency key) go to PNG
    so transparency is kept; everything else goes to JPEG. The ICC profile,
    if any, is preserved; no EXIF is written.
    """
    buf = io.BytesIO()
    if has_transparency:
        im.save(buf, "PNG", icc_profile=icc)
        return buf.getvalue(), "image/png"
    if im.mode != "RGB":
        im = im.convert("RGB")
    im.save(buf, "JPEG", quality=_JPEG_QUALITY, icc_profile=icc)
    return buf.getvalue(), "image/jpeg"


def downscale_for_embed(src: Path, max_bytes: int, max_dimension: int) -> tuple[bytes, str] | None:
    """Build a copy of ``src`` small enough to embed, or ``None`` on failure.

    Returns ``(data, mime_type)``: JPEG bytes (``image/jpeg``) when the image
    has no transparency, PNG bytes (``image/png``) when it does. The longest
    edge is scaled to at most ``max_dimension`` px (aspect ratio kept, never
    scaled up); if the encode still exceeds ``max_bytes`` the edge shrinks by
    0.75x per retry, down to ``_MIN_EDGE_PX`` px, then gives up.

    ``DecompressionBombWarning`` is promoted to an error here, so a bomb
    header yields ``None`` without leaving a warning behind. All other
    Pillow failures (unidentified formats, corrupt data, decompression-bomb
    errors) are caught, logged at debug level, and returned as ``None``.
    """
    name = src.name if isinstance(src, Path) else "<in-memory image>"
    try:
        with warnings.catch_warnings():
            # Promote the bomb *warning* to an error so it is handled like
            # DecompressionBombError below and never leaks into test output.
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(src) as im:
                # Apply EXIF orientation first so a phone photo is not
                # sideways after resizing.
                im = ImageOps.exif_transpose(im)
                icc = im.info.get("icc_profile")
                has_transparency = "A" in im.getbands() or "transparency" in im.info
                width, height = im.size
                longest = max(width, height)
                if longest < 1:
                    return None
                edge = min(longest, max(1, max_dimension))
                while True:
                    if edge == longest:
                        candidate = im
                    else:
                        scale = edge / longest
                        candidate = im.resize(
                            (max(1, round(width * scale)), max(1, round(height * scale))),
                            Image.Resampling.LANCZOS,
                        )
                    data, mime = _encode(candidate, has_transparency, icc)
                    if len(data) <= max_bytes:
                        return data, mime
                    if edge <= _MIN_EDGE_PX:
                        return None  # shrinking further would go below the floor
                    nxt = int(edge * _STEP_FACTOR)
                    if nxt < _MIN_EDGE_PX:
                        return None
                    edge = nxt
    except Exception as e:
        log.debug("image downscale failed for %s: %s", name, e)
        return None


def image_size(source: Path | bytes | bytearray) -> tuple[int, int] | None:
    """Return ``(width, height)`` of an image at a path or encoded bytes.

    Header-only probe (no pixel decode) used for the notice text that
    accompanies a downscaled embed. Bomb warnings are promoted to errors,
    so a huge claimed size yields ``None`` instead of a warning.
    """
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            fp = io.BytesIO(source) if isinstance(source, (bytes, bytearray)) else source
            with Image.open(fp) as im:
                return im.size
    except Exception as e:
        log.debug("image size probe failed: %s", e)
        return None
