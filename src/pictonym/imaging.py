"""Preparing an image for the model: open, orient, shrink, flatten, re-encode.

Every image is converted to a JPEG before it is sent, whatever its format
and whatever the backend, so any model can look at any format Pillow can
read. The original file is only read, never modified.

Only the pixels are sent. Whatever else the file holds (EXIF with camera and
GPS data, comments, XMP, colour profiles, thumbnails) stays here.

HEIC/HEIF files need the optional ``pillow-heif`` package; without it they
fail with a clear message instead of crashing the run.
"""

from __future__ import annotations

import io
import logging
from pathlib import Path

from PIL import Image, ImageOps

log = logging.getLogger(__name__)

JPEG_QUALITY = 90
MIME_TYPE = "image/jpeg"
# Transparent areas are flattened onto mid-grey: neutral for both light and dark images.
BACKGROUND = (128, 128, 128)
HEIF_EXTENSIONS = frozenset({".heic", ".heif"})
# How to add HEIC support to an installed Pictonym, for both ways the README installs it.
HEIF_HINT = (
    "HEIC/HEIF images need the pillow-heif package. Add it with `pipx inject pictonym pillow-heif`, "
    "or `pip install pillow-heif` in the virtual environment Pictonym runs in"
)

_heif_checked = False
_heif_available = False


class ImageError(Exception):
    """The image cannot be read or converted. The message is short and meant for people."""


def _heif_support() -> bool:
    """Register the optional HEIC/HEIF opener once; return whether it is available."""
    global _heif_checked, _heif_available
    if not _heif_checked:
        _heif_checked = True
        try:
            from pillow_heif import register_heif_opener  # optional dependency
        except ImportError:
            log.warning("%s", HEIF_HINT)  # once; each image then fails with a short reason
            _heif_available = False
        else:
            register_heif_opener()
            _heif_available = True
    return _heif_available


def prepare_image(path: Path, max_side: int) -> tuple[bytes, str]:
    """Return the image as JPEG bytes (longest side at most ``max_side``) and its MIME type.

    Raises :class:`ImageError` if the file cannot be read as an image.
    """
    if path.suffix.lower() in HEIF_EXTENSIONS and not _heif_support():
        raise ImageError("HEIC/HEIF needs the pillow-heif package")
    try:
        with Image.open(path) as img:
            # For big JPEGs, let the decoder skip detail we would throw away anyway.
            img.draft("RGB", (max_side, max_side))
            img.load()  # first frame of animated images; forces decoding errors to show here
            image = ImageOps.exif_transpose(img)
            image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)  # never upscales
            image = pixels_only(to_rgb(image))
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=JPEG_QUALITY)
    except Image.DecompressionBombError:
        raise ImageError("image is too large to open safely") from None
    except Image.UnidentifiedImageError:
        raise ImageError("cannot read image (unknown or damaged format)") from None
    except FileNotFoundError:
        raise ImageError("file disappeared") from None
    except Exception as exc:  # Pillow plugins raise many different types for damaged files
        log.debug("Pillow failed on %s", path, exc_info=True)
        raise ImageError(f"cannot read image ({_short(exc)})") from None
    return buffer.getvalue(), MIME_TYPE


def pixels_only(image: Image.Image) -> Image.Image:
    """A copy without any embedded data. Pillow would otherwise pass some of it on (JPEG comments)."""
    clean = Image.new(image.mode, image.size)
    clean.paste(image)
    return clean


def to_rgb(image: Image.Image) -> Image.Image:
    """Convert any Pillow mode to RGB, flattening transparency onto mid-grey."""
    if image.mode in ("I;16", "I;16B", "I;16L", "I"):
        # 16/32-bit greyscale: scale down to 8 bits instead of clipping to white.
        image = image.convert("I").point(lambda value: value * (1 / 256)).convert("L")
    has_alpha = image.mode in ("RGBA", "LA", "RGBa", "La", "PA") or (
        image.mode == "P" and "transparency" in image.info
    )
    if has_alpha:
        rgba = image.convert("RGBA")
        flat = Image.new("RGB", rgba.size, BACKGROUND)
        flat.paste(rgba, mask=rgba.getchannel("A"))
        return flat
    if image.mode != "RGB":
        return image.convert("RGB")
    return image


def _short(exc: Exception) -> str:
    text = " ".join(str(exc).split()) or type(exc).__name__
    return text if len(text) <= 80 else text[:77] + "..."
