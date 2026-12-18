"""Tests for the over-cap image downscale helper (#1011).

Images over ``http.max_image_embed_bytes`` used to reach the LLM only as the
#137 text placeholder. :func:`decafclaw.image_downscale.downscale_for_embed`
now builds a smaller copy (JPEG, or PNG when transparency is present) that
fits the byte budget, so the model can see large photos. These tests build
real images in memory with Pillow and check the helper's contract directly;
the wiring into ``resolve_attachments`` is covered in
``tests/test_resolve_attachments.py``.
"""

import io
import struct
import warnings
from pathlib import Path

import pytest
from PIL import Image

from decafclaw.image_downscale import downscale_for_embed, image_size


def _gradient(w: int, h: int) -> Image.Image:
    """Smooth RGB gradient — compresses like a photo, not like noise."""
    ramp = Image.linear_gradient("L").resize((w, h))
    return Image.merge("RGB", (ramp, ramp.point(lambda v: 255 - v), ramp))


def _noise(w: int, h: int) -> Image.Image:
    """High-entropy image: every encode stays large, even downscaled."""
    return Image.effect_noise((w, h), 100).convert("RGB")


def _jpeg_bytes(img: Image.Image, quality: int = 95, exif: bytes | None = None) -> bytes:
    buf = io.BytesIO()
    kwargs = {"quality": quality}
    if exif is not None:  # Pillow 13 rejects an explicit exif=None
        kwargs["exif"] = exif
    img.save(buf, "JPEG", **kwargs)
    return buf.getvalue()


def _write(src: Path, data: bytes) -> Path:
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(data)
    return src


def _gps_exif_jpeg() -> bytes:
    """A small JPEG whose EXIF carries a GPS IFD pointer tag (0x8825).

    Built by hand (APP1 segment inserted after SOI) because Pillow's
    ``Exif`` class cannot serialize a GPS IFD from a dict.
    """
    base = _jpeg_bytes(Image.new("RGB", (64, 64), (0, 255, 0)))
    tiff = b"II*\x00" + struct.pack("<I", 8)  # TIFF header, IFD0 at offset 8
    tiff += struct.pack("<H", 1)  # IFD0: one entry
    tiff += struct.pack("<HHII", 0x8825, 4, 1, 26)  # GPS IFD pointer -> offset 26
    tiff += struct.pack("<I", 0)  # no next IFD
    tiff += struct.pack("<H", 0)  # GPS IFD: zero entries
    app1 = b"Exif\x00\x00" + tiff
    seg = b"\xff\xe1" + struct.pack(">H", len(app1) + 2) + app1
    return base[:2] + seg + base[2:]


# -- The downscale contract ----------------------------------------------------


def test_large_jpeg_is_downscaled_within_caps(tmp_path):
    """A 4000x3000 JPEG comes out with longest edge <= max_dimension and
    encoded size <= max_bytes (#1011 test 1)."""
    src = _write(tmp_path / "photo.jpg", _jpeg_bytes(_gradient(4000, 3000)))
    result = downscale_for_embed(src, max_bytes=100_000, max_dimension=2048)

    assert result is not None, "a 4000x3000 photo must downscale within these caps"
    data, mime = result
    assert mime == "image/jpeg"
    assert len(data) <= 100_000
    with Image.open(io.BytesIO(data)) as im:
        w, h = im.size
    assert max(w, h) <= 2048


def test_exif_orientation_is_applied(tmp_path):
    """A JPEG with EXIF orientation 'rotate 90' comes out upright: width and
    height swapped, and never scaled up (#1011 test 2)."""
    img = _gradient(200, 100)  # landscape source pixels
    exif = img.getexif()
    exif[274] = 6  # Orientation: rotate 90 CW
    src = _write(tmp_path / "phone.jpg", _jpeg_bytes(img, exif=exif.tobytes()))

    result = downscale_for_embed(src, max_bytes=10_000_000, max_dimension=2048)

    assert result is not None
    with Image.open(io.BytesIO(result[0])) as im:
        # Upright display of a rotated-90 200x100 photo is 100x200 portrait.
        assert im.size == (100, 200)


def test_png_with_alpha_stays_png(tmp_path):
    """An image with an alpha channel is encoded as PNG and keeps its alpha
    (#1011 test 3)."""
    img = Image.new("RGBA", (100, 100), (255, 0, 0, 128))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    src = _write(tmp_path / "logo.png", buf.getvalue())

    result = downscale_for_embed(src, max_bytes=10_000_000, max_dimension=2048)

    assert result is not None
    data, mime = result
    assert mime == "image/png"
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    with Image.open(io.BytesIO(data)) as im:
        assert "A" in im.getbands()


def test_animated_gif_uses_first_frame(tmp_path):
    """An animated GIF over the cap yields a single-frame image (#1011 test 4)."""
    frames = [Image.new("RGB", (80, 60), color) for color in ((255, 0, 0), (0, 0, 255), (0, 255, 0))]
    buf = io.BytesIO()
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:], duration=100)
    src = _write(tmp_path / "anim.gif", buf.getvalue())
    # Sanity: the source really is animated.
    with Image.open(src) as im:
        assert getattr(im, "n_frames", 1) > 1

    result = downscale_for_embed(src, max_bytes=10_000_000, max_dimension=2048)

    assert result is not None
    with Image.open(io.BytesIO(result[0])) as im:
        assert getattr(im, "n_frames", 1) == 1
        assert im.size == (80, 60)


def test_copy_has_no_exif_data(tmp_path):
    """The copy carries no EXIF data: a GPS tag written into the source is
    gone from the copy (#1011 test 5)."""
    src = _write(tmp_path / "gps.jpg", _gps_exif_jpeg())
    with Image.open(src) as im:
        assert 0x8825 in im.getexif(), "test setup: source must carry the GPS tag"

    result = downscale_for_embed(src, max_bytes=10_000_000, max_dimension=2048)

    assert result is not None
    with Image.open(io.BytesIO(result[0])) as im:
        assert 0x8825 not in im.getexif()
        assert not list(im.getexif().keys())


def test_non_image_bytes_return_none(tmp_path):
    """Non-image bytes return None instead of raising (#1011 test 6a)."""
    src = _write(tmp_path / "fake.jpg", b"this is not an image, just text")
    assert downscale_for_embed(src, max_bytes=1_000_000, max_dimension=2048) is None


@pytest.mark.parametrize("max_pixels", [100, 3000])
def test_decompression_bomb_returns_none_without_warning(tmp_path, monkeypatch, max_pixels):
    """A header claiming a huge size returns None and leaves no
    DecompressionBombWarning behind (#1011 test 6b).

    ``max_pixels=100`` puts the image past the error threshold (2x the
    limit); ``max_pixels=3000`` lands it in the warning band, which the
    helper must promote to an error and swallow.
    """
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", max_pixels)
    src = _write(tmp_path / "bomb.jpg", _jpeg_bytes(_gradient(64, 64)))

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = downscale_for_embed(src, max_bytes=1_000_000, max_dimension=2048)

    assert result is None
    assert not any(issubclass(w.category, Image.DecompressionBombWarning) for w in caught)


def test_no_size_step_fits_max_bytes_returns_none(tmp_path):
    """When even the 512 px floor encode exceeds max_bytes, return None
    instead of looping forever (#1011 test 7)."""
    src = _write(tmp_path / "noisy.jpg", _jpeg_bytes(_noise(640, 480), quality=90))
    # ~200 KB of noise; any encode is far above 100 bytes.
    assert downscale_for_embed(src, max_bytes=100, max_dimension=2048) is None


def test_image_size_probes_path_and_bytes(tmp_path):
    """image_size reports dimensions for a path and for encoded bytes, and
    None for non-images."""
    src = _write(tmp_path / "photo.jpg", _jpeg_bytes(_gradient(320, 200)))
    assert image_size(src) == (320, 200)
    data = src.read_bytes()
    assert image_size(data) == (320, 200)
    assert image_size(b"not an image") is None
