"""Image preparation: every input becomes an upright, downscaled RGB JPEG."""

from __future__ import annotations

import io
import sys
from pathlib import Path

import pytest
from PIL import Image, PngImagePlugin

from pictonym import imaging
from pictonym.imaging import ImageError, prepare_image


def decode(data: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(data))
    image.load()
    return image


def close(colour: tuple[int, ...], expected: tuple[int, int, int], tolerance: int = 12) -> bool:
    return all(abs(a - b) <= tolerance for a, b in zip(colour[:3], expected, strict=True))


def test_large_jpeg_is_downscaled(tmp_path):
    path = tmp_path / "big.jpg"
    Image.new("RGB", (4000, 2000), (200, 30, 30)).save(path)
    data, mime = prepare_image(path, 1024)
    image = decode(data)
    assert mime == "image/jpeg" and image.format == "JPEG" and image.mode == "RGB"
    assert image.size == (1024, 512)
    assert close(image.getpixel((10, 10)), (200, 30, 30))


def test_small_images_are_not_upscaled(tmp_path):
    path = tmp_path / "small.png"
    Image.new("RGB", (100, 50), "blue").save(path)
    assert decode(prepare_image(path, 1024)[0]).size == (100, 50)


def test_transparency_is_flattened_on_grey(tmp_path):
    path = tmp_path / "logo.png"
    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    image.paste((255, 255, 255, 255), (16, 16, 48, 48))
    image.save(path)
    result = decode(prepare_image(path, 1024)[0])
    assert close(result.getpixel((2, 2)), imaging.BACKGROUND)
    assert close(result.getpixel((32, 32)), (255, 255, 255))
    assert Image.open(path).mode == "RGBA"  # the original is untouched


def test_palette_with_transparency(tmp_path):
    path = tmp_path / "pal.gif"
    image = Image.new("P", (20, 20), 0)
    image.putpalette([255, 0, 0, 0, 255, 0] + [0] * 762)
    image.info["transparency"] = 0
    image.save(path, transparency=0)
    assert close(decode(prepare_image(path, 1024)[0]).getpixel((5, 5)), imaging.BACKGROUND)


def test_animated_gif_uses_first_frame(tmp_path):
    path = tmp_path / "anim.gif"
    frames = [Image.new("RGB", (40, 40), colour) for colour in ((0, 200, 0), (200, 0, 0), (0, 0, 200))]
    frames[0].save(path, save_all=True, append_images=frames[1:], duration=100, loop=0)
    assert close(decode(prepare_image(path, 1024)[0]).getpixel((20, 20)), (0, 200, 0), tolerance=20)


def test_exif_orientation_is_applied(tmp_path):
    path = tmp_path / "rotated.jpg"
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90 degrees clockwise to display
    Image.new("RGB", (300, 100), "white").save(path, exif=exif)
    width, height = decode(prepare_image(path, 1024)[0]).size
    assert height > width


@pytest.mark.parametrize(
    ("mode", "colour"),
    [("I;16", 40000), ("L", 128), ("1", 1), ("CMYK", (0, 255, 255, 0)), ("LA", (128, 255))],
)
def test_unusual_modes_become_rgb(tmp_path, mode, colour):
    path = tmp_path / ("img.tif" if mode == "CMYK" else "img.png")
    Image.new(mode, (30, 30), colour).save(path)
    assert decode(prepare_image(path, 1024)[0]).mode == "RGB"


def test_sixteen_bit_grey_is_not_clipped_to_white(tmp_path):
    path = tmp_path / "grey16.png"
    Image.new("I;16", (10, 10), 32768).save(path)
    value = decode(prepare_image(path, 1024)[0]).getpixel((5, 5))[0]
    assert 100 < value < 160


@pytest.mark.parametrize(
    ("name", "data"),
    [("truncated.jpg", None), ("empty.png", b""), ("notreally.webp", b"just some text, not an image")],
)
def test_broken_files_raise_image_error(tmp_path, name, data):
    path = tmp_path / name
    if data is None:
        buffer = io.BytesIO()
        Image.new("RGB", (200, 200), "red").save(buffer, format="JPEG")
        data = buffer.getvalue()[: len(buffer.getvalue()) // 2]
    path.write_bytes(data)
    with pytest.raises(ImageError, match="cannot read image"):
        prepare_image(path, 1024)


def test_too_large_image(tmp_path, monkeypatch):
    path = tmp_path / "huge.png"
    Image.new("L", (300, 300), 0).save(path)
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1000)
    with pytest.raises(ImageError, match="too large"):
        prepare_image(path, 1024)


def test_heic_without_plugin_says_how_to_enable_it(tmp_path, monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "pillow_heif", None)  # makes the import fail
    monkeypatch.setattr(imaging, "_heif_checked", False)
    monkeypatch.setattr(imaging, "_heif_available", False)
    path = tmp_path / "photo.heic"
    path.write_bytes(b"\x00\x00\x00\x18ftypheic")
    for _ in range(2):
        with pytest.raises(ImageError, match="needs the pillow-heif package"):
            prepare_image(path, 1024)
    assert [r.getMessage() for r in caplog.records] == [imaging.HEIF_HINT]  # the how-to is said once


def test_heic_hint_installs_only_pillow_heif():
    # Pictonym is not on the package index, so no command may ask pip for it by name.
    assert "pipx inject pictonym pillow-heif" in imaging.HEIF_HINT
    assert "pip install pillow-heif" in imaging.HEIF_HINT
    assert "pip install pictonym" not in imaging.HEIF_HINT and "pictonym[" not in imaging.HEIF_HINT


def private_exif() -> Image.Exif:
    exif = Image.Exif()
    exif[0x010F] = "PRIVATE camera maker"
    exif[0x9286] = "PRIVATE user comment"
    exif.get_ifd(0x8825).update({1: "N", 2: (12.0, 34.0, 56.0), 3: "E", 4: (1.0, 2.0, 3.0)})  # GPS
    return exif


@pytest.mark.parametrize("name", ["photo.jpg", "photo.png", "photo.webp", "photo.tiff", "anim.gif"])
def test_only_pixels_are_sent(tmp_path, name):
    path = tmp_path / name
    options = {} if name.endswith(".gif") else {"exif": private_exif(), "dpi": (72, 72)}
    if name.endswith((".jpg", ".webp", ".png")):
        options["icc_profile"] = b"PRIVATE profile"
    if name.endswith((".jpg", ".webp")):
        options["xmp"] = b"<x:xmpmeta>PRIVATE</x:xmpmeta>"
    if name.endswith((".jpg", ".gif")):
        options["comment"] = b"PRIVATE note"
    if name.endswith(".png"):
        text = PngImagePlugin.PngInfo()
        text.add_text("Comment", "PRIVATE text")
        options["pnginfo"] = text
    Image.new("RGB", (90, 60), "teal").save(path, **options)
    assert b"PRIVATE" in path.read_bytes()  # the test file really holds it

    data, _mime = prepare_image(path, 1024)
    assert b"PRIVATE" not in data and b"Exif" not in data
    with Image.open(io.BytesIO(data)) as sent:
        assert not sent.getexif() and "comment" not in sent.info and "icc_profile" not in sent.info
        assert {segment for segment, _content in sent.applist} == {"APP0"}  # the JPEG header itself


def test_missing_file(tmp_path):
    with pytest.raises(ImageError):
        prepare_image(Path(tmp_path / "gone.jpg"), 1024)
