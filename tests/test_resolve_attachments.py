"""Tests for resolve_attachments in attachments.py."""

import base64
import io
import os
from unittest.mock import MagicMock

import pytest
from PIL import Image

import decafclaw.attachments
from decafclaw.attachments import list_conversation_attachments, resolve_attachments, save_attachment, uploads_dir

PNG_HEADER = b"\x89PNG\r\n\x1a\n"


def test_message_without_attachments_passes_through(config):
    """Messages without attachments are returned unchanged."""
    msg = {"role": "user", "content": "hello"}
    result = resolve_attachments(config, msg)
    assert result is msg


def test_image_attachment_becomes_multimodal(config):
    """A message with an image attachment becomes a multimodal content array."""
    # Create a real attachment file via save_attachment
    pixel = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
        b"\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00"
        b"\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00"
        b"\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    att = save_attachment(config, "test-conv", "photo.png", pixel, "image/png")

    msg = {"role": "user", "content": "look at this", "attachments": [att]}
    result = resolve_attachments(config, msg)

    assert "attachments" not in result
    assert isinstance(result["content"], list)
    # First part is the text
    assert result["content"][0] == {"type": "text", "text": "look at this"}
    # Second part is the image_url
    img_part = result["content"][1]
    assert img_part["type"] == "image_url"
    assert img_part["image_url"]["url"].startswith("data:image/png;base64,")


def test_missing_file_gets_placeholder(config):
    """An attachment whose file is missing gets a textual placeholder."""
    att = {
        "filename": "gone.png",
        "path": "conversations/test-conv/uploads/gone.png",
        "mime_type": "image/png",
    }
    msg = {"role": "user", "content": "see this", "attachments": [att]}
    result = resolve_attachments(config, msg)

    assert isinstance(result["content"], list)
    # Text content still present
    assert result["content"][0] == {"type": "text", "text": "see this"}
    # Missing file placeholder
    placeholder = result["content"][1]
    assert placeholder["type"] == "text"
    assert "attachment missing" in placeholder["text"]
    assert "gone.png" in placeholder["text"]


# -- Inline documents (#2255) --------------------------------------------------
#
# Before #2255 every non-image attachment became the text placeholder
# "[file: name (mime)]" — a PDF attached and the model never saw it. Gemini reads
# PDFs directly via inlineData (verified: a one-page PDF round-tripped through
# the model returned its printed text), so documents now travel as a `file_data`
# part and each provider maps it to its own representation.

PDF_BYTES = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]"
    b"/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>endobj\n"
    b"4 0 obj<</Length 44>>stream\nBT /F1 18 Tf 20 100 Td (HELLO-VERTEX) Tj ET\nendstream endobj\n"
    b"5 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj\n"
    b"trailer<</Root 1 0 R>>\n%%EOF\n"
)


def test_pdf_attachment_becomes_file_data(config):
    """A PDF is inlined as a document, not reduced to a text placeholder."""
    att = save_attachment(config, "test-conv", "report.pdf", PDF_BYTES, "application/pdf")

    msg = {"role": "user", "content": "summarize", "attachments": [att]}
    result = resolve_attachments(config, msg)

    assert result["content"][0] == {"type": "text", "text": "summarize"}
    doc = result["content"][1]
    assert doc["type"] == "file_data", "PDF must not degrade to a text placeholder"
    assert doc["file_data"]["mime_type"] == "application/pdf"
    assert doc["file_data"]["data"].startswith("data:application/pdf;base64,")
    assert doc["file_data"]["filename"]


@pytest.mark.parametrize(
    "mime",
    [
        "audio/mpeg",
        "video/mp4",
        "application/json",
        "application/zip",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ],
)
def test_other_modalities_still_get_a_placeholder(config, mime):
    """Only formats we have verified stay inline; everything else is a notice.

    Sending undeclared bytes for an unverified modality risks a rejected
    request, so the conservative default is preserved. `application/json` is
    explicitly excluded from the candidate set (#2259).
    """
    att = save_attachment(config, "test-conv", "thing.bin", b"\x00\x01\x02", mime)

    msg = {"role": "user", "content": "see this", "attachments": [att]}
    result = resolve_attachments(config, msg)

    part = result["content"][1]
    assert part["type"] == "text"
    assert "[file:" in part["text"]
    assert mime in part["text"]


@pytest.mark.parametrize(
    "mime",
    [
        "text/plain",
        "text/markdown",
        "text/csv",
        "text/html",
    ],
)
def test_verified_text_formats_inline_as_file_data(config, mime):
    """The text/* formats verified readable via Gemini `inlineData` inline (#2259)."""
    att = save_attachment(config, "test-conv", "notes.txt", b"hello world", mime)

    msg = {"role": "user", "content": "read this", "attachments": [att]}
    result = resolve_attachments(config, msg)

    part = result["content"][1]
    assert part["type"] == "file_data", f"{mime} must not degrade to a text placeholder"
    assert part["file_data"]["mime_type"] == mime
    assert part["file_data"]["data"].startswith(f"data:{mime};base64,")


def test_inline_document_types_is_narrow():
    """Guard the allowlist: extending it should be a deliberate act with evidence."""
    from decafclaw.attachments import INLINE_DOCUMENT_MIME_TYPES

    # The candidate set is exactly the verified formats: PDF plus the text/*
    # formats verified readable via Gemini `inlineData` (#2255, #2259).
    assert INLINE_DOCUMENT_MIME_TYPES == frozenset(
        {
            "application/pdf",
            "text/plain",
            "text/markdown",
            "text/csv",
            "text/html",
        }
    )
    # Nothing unverified sneaks in by accident.
    assert not any(m.startswith(("audio/", "video/")) for m in INLINE_DOCUMENT_MIME_TYPES)
    assert not any("openxmlformats" in m or m.endswith("+json") for m in INLINE_DOCUMENT_MIME_TYPES)
    assert "application/json" not in INLINE_DOCUMENT_MIME_TYPES


# -- Magic-byte validation and lazy read (#137) --------------------------------


def test_stored_image_claim_with_non_image_bytes_is_not_embedded(config):
    """A legacy archive entry labelled image/png whose bytes are not an image
    becomes a text placeholder, not an image_url (#137)."""
    att = save_attachment(config, "test-conv", "fake.png", b"plain text, not an image", "application/octet-stream")
    # Simulate a pre-fix archive that stored the client's image claim.
    att["mime_type"] = "image/png"

    msg = {"role": "user", "content": "look", "attachments": [att]}
    result = resolve_attachments(config, msg)

    part = result["content"][1]
    assert part["type"] == "text"
    assert "[file:" in part["text"]
    assert att["filename"] in part["text"]
    assert not any(p["type"] == "image_url" for p in result["content"])


def test_non_image_attachment_is_never_read_or_encoded(config, monkeypatch):
    """resolve_attachments must not call read_attachment_base64 for an
    attachment it will only describe as text (#137)."""
    mock_read = MagicMock(side_effect=AssertionError("read_attachment_base64 must not be called"))
    monkeypatch.setattr("decafclaw.attachments.read_attachment_base64", mock_read)

    att = save_attachment(config, "test-conv", "archive.zip", b"\x00\x01\x02", "application/zip")
    msg = {"role": "user", "content": "see this", "attachments": [att]}
    result = resolve_attachments(config, msg)

    part = result["content"][1]
    assert part["type"] == "text"
    assert "[file:" in part["text"]
    mock_read.assert_not_called()


def test_image_over_embed_cap_gets_too_large_placeholder(config, monkeypatch):
    """An image larger than http.max_image_embed_bytes is not read in full;
    it becomes a placeholder naming the file and the cap (#137)."""
    config.http.max_image_embed_bytes = 16
    mock_read = MagicMock(side_effect=AssertionError("read_attachment_base64 must not be called"))
    monkeypatch.setattr("decafclaw.attachments.read_attachment_base64", mock_read)

    big_png = PNG_HEADER + b"x" * 64
    att = save_attachment(config, "test-conv", "big.png", big_png, "image/png")
    assert att["mime_type"] == "image/png"

    msg = {"role": "user", "content": "look", "attachments": [att]}
    result = resolve_attachments(config, msg)

    part = result["content"][1]
    assert part["type"] == "text"
    assert att["filename"] in part["text"]
    assert "too large" in part["text"]
    mock_read.assert_not_called()


def test_real_image_under_cap_is_embedded_with_sniffed_type(config):
    """A real PNG is still embedded, and the data URL uses the server-sniffed
    type rather than the client's claim (#137)."""
    att = save_attachment(config, "test-conv", "mislabeled.jpg", PNG_HEADER + b"data", "image/jpeg")
    assert att["mime_type"] == "image/png"

    msg = {"role": "user", "content": "look", "attachments": [att]}
    result = resolve_attachments(config, msg)

    img_part = result["content"][1]
    assert img_part["type"] == "image_url"
    assert img_part["image_url"]["url"].startswith("data:image/png;base64,")


# -- Over-cap downscale (#1011) -------------------------------------------------
#
# Before #1011 an image over http.max_image_embed_bytes reached the LLM only
# as the #137 "[file: ... is too large to embed]" placeholder. Now an
# oversized image is downscaled with Pillow into a cached copy that fits the
# byte budget; the placeholder remains the fail-open fallback.


def _gradient_jpeg(w: int, h: int, quality: int = 95) -> bytes:
    """Smooth RGB gradient photo-like JPEG (compresses well, like a photo)."""
    ramp = Image.linear_gradient("L").resize((w, h))
    img = Image.merge("RGB", (ramp, ramp.point(lambda v: 255 - v), ramp))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def _counting_helper(monkeypatch, calls: list):
    """Wrap the real downscale helper, recording each invocation."""
    real = decafclaw.attachments.downscale_for_embed

    def counting(src, max_bytes, max_dimension):
        calls.append(src)
        return real(src, max_bytes, max_dimension)

    monkeypatch.setattr("decafclaw.attachments.downscale_for_embed", counting)


def test_over_cap_image_is_downscaled_and_original_unchanged(config):
    """An over-cap image is embedded as a downscaled copy within the cap, a
    notice text part says it was downscaled, and the stored original is
    byte-for-byte unchanged (#1011 test 8)."""
    config.http.max_image_embed_bytes = 50_000
    pixel = _gradient_jpeg(2000, 1500)  # ~100 KB, over the 50 KB cap
    att = save_attachment(config, "test-conv", "phone.jpg", pixel, "image/jpeg")
    assert att["mime_type"] == "image/jpeg"
    original = (config.workspace_path / att["path"]).read_bytes()

    msg = {"role": "user", "content": "look", "attachments": [att]}
    result = resolve_attachments(config, msg)

    img_parts = [p for p in result["content"] if p["type"] == "image_url"]
    assert len(img_parts) == 1, "an over-cap image must now be embedded as a downscaled copy"
    url = img_parts[0]["image_url"]["url"]
    assert url.startswith("data:image/jpeg;base64,")
    data = base64.b64decode(url.split(",", 1)[1])
    assert len(data) <= 50_000
    notes = [p["text"] for p in result["content"] if p["type"] == "text" and "downscaled" in p["text"]]
    assert notes, "expected a notice text part saying the image was downscaled"
    # The stored original is untouched.
    assert (config.workspace_path / att["path"]).read_bytes() == original


def test_second_resolve_call_uses_the_cache(config, monkeypatch):
    """A second resolve_attachments call for the same message reads the
    cached copy instead of resizing again (#1011 test 9)."""
    config.http.max_image_embed_bytes = 50_000
    att = save_attachment(config, "test-conv", "phone.jpg", _gradient_jpeg(2000, 1500), "image/jpeg")
    calls: list = []
    _counting_helper(monkeypatch, calls)

    msg = {"role": "user", "content": "look", "attachments": [att]}
    first = resolve_attachments(config, msg)
    second = resolve_attachments(config, msg)

    assert len(calls) == 1, "the second call must hit the embed cache, not resize again"
    for result in (first, second):
        assert any(p["type"] == "image_url" for p in result["content"])


def test_changed_source_rebuilds_the_copy(config, monkeypatch):
    """When the source file changes (mtime/size), the next call builds a new
    copy instead of serving a stale cache entry (#1011 test 10)."""
    config.http.max_image_embed_bytes = 50_000
    att = save_attachment(config, "test-conv", "phone.jpg", _gradient_jpeg(2000, 1500), "image/jpeg")
    calls: list = []
    _counting_helper(monkeypatch, calls)

    msg = {"role": "user", "content": "look", "attachments": [att]}
    resolve_attachments(config, msg)
    assert len(calls) == 1

    path = config.workspace_path / att["path"]
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 60_000_000_000))

    resolve_attachments(config, msg)
    assert len(calls) == 2, "a changed source must produce a new cache key"


def test_downscale_failure_falls_back_to_placeholder(config, monkeypatch):
    """When the helper cannot make a small enough copy (None), the #137
    'too large' placeholder is emitted unchanged (#1011 test 11)."""
    config.http.max_image_embed_bytes = 50_000
    att = save_attachment(config, "test-conv", "phone.jpg", _gradient_jpeg(2000, 1500), "image/jpeg")
    monkeypatch.setattr("decafclaw.attachments.downscale_for_embed", lambda *a, **k: None)

    msg = {"role": "user", "content": "look", "attachments": [att]}
    result = resolve_attachments(config, msg)

    part = result["content"][1]
    assert part["type"] == "text"
    assert att["filename"] in part["text"]
    assert "too large" in part["text"]
    assert not any(p["type"] == "image_url" for p in result["content"])


def test_cache_file_is_not_listed_as_attachment(config):
    """The embed_cache/ copy lives beside uploads/, so
    list_conversation_attachments never lists it (#1011 test 12)."""
    config.http.max_image_embed_bytes = 50_000
    att = save_attachment(config, "test-conv", "phone.jpg", _gradient_jpeg(2000, 1500), "image/jpeg")

    resolve_attachments(config, {"role": "user", "content": "look", "attachments": [att]})

    cache_dir = uploads_dir(config, "test-conv").parent / "embed_cache"
    assert cache_dir.is_dir() and any(cache_dir.iterdir()), "the downscaled copy should be cached"
    names = [a["filename"] for a in list_conversation_attachments(config, "test-conv")]
    assert names == [att["filename"]]
