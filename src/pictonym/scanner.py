"""Finding the images to assess, and fingerprinting them.

Rules (see DESIGN "Scanning"):

* Only known image extensions, case-insensitive.
* Hidden files and folders (leading ``.``) are skipped, and so is the state
  folder wherever it is. Symlinks are skipped.
* Non-recursive unless asked.
* Names that are not valid UTF-8 are skipped with a warning, because they
  could not be written to the plan.
* Results are sorted by relative POSIX path, so runs are deterministic.

A fingerprint (size, ``mtime_ns``, SHA-256) identifies the file's content
for the cache and lets ``rename`` notice files that changed after assess.
"""

from __future__ import annotations

import hashlib
import logging
import os
from dataclasses import dataclass
from pathlib import Path

from pictonym.constants import STATE_DIR_NAME

log = logging.getLogger(__name__)

IMAGE_EXTENSIONS = frozenset(
    {
        ".jpg",
        ".jpeg",
        ".jpe",
        ".jfif",
        ".png",
        ".webp",
        ".gif",
        ".bmp",
        ".tif",
        ".tiff",
        ".avif",
        ".heic",
        ".heif",
    }
)
_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class ImageFile:
    """An image found by the scanner."""

    path: Path  # absolute
    relpath: str  # relative to the base folder, POSIX separators


@dataclass(frozen=True)
class Fingerprint:
    """What identifies a file's content and version."""

    size: int
    mtime_ns: int
    sha256: str


def is_image_name(name: str) -> bool:
    """True if the file name has one of the supported image extensions."""
    return Path(name).suffix.lower() in IMAGE_EXTENSIONS


def _is_hidden(name: str) -> bool:
    return name.startswith(".")


def scan(
    base_dir: Path, *, recursive: bool = False, state_dir: Path | None = None, quiet: bool = False
) -> list[ImageFile]:
    """List the images under ``base_dir``, sorted by relative path.

    Logs how many images were found and how many files were skipped and why
    (nothing when none were found: the caller says that better). Files whose
    names are not valid UTF-8 are skipped with a warning per folder, because
    their names could not be written to the plan or the log. ``quiet`` keeps
    all of this at debug level, for a second look such as "are there images
    in subfolders?".
    """
    report = log.debug if quiet else log.info
    warn = log.debug if quiet else log.warning
    base_dir = base_dir.resolve()
    skip_dir = state_dir.resolve() if state_dir is not None else None
    found: list[ImageFile] = []
    skipped = {"hidden": 0, "symlink": 0, "not an image": 0, "name not UTF-8": 0}
    for dirpath, dirnames, filenames in os.walk(base_dir):
        current = Path(dirpath)
        if recursive:
            # Prune in place so os.walk does not descend into skipped folders.
            dirnames[:] = sorted(d for d in dirnames if _keep_folder(current / d, skip_dir))
        else:
            dirnames[:] = []
        not_utf8 = 0
        for name in filenames:
            path = current / name
            relpath = path.relative_to(base_dir).as_posix()
            reason = _skip_reason(path, name)
            if reason is None and not is_valid_utf8(relpath):
                reason = "name not UTF-8"
                not_utf8 += 1
            if reason:
                skipped[reason] += 1
                log.debug("skipping %s (%s)", printable(relpath), reason)
                continue
            found.append(ImageFile(path=path, relpath=relpath))
        if not_utf8:
            warn(
                "skipping %d image(s) in %s whose names are not valid UTF-8; rename them to include them",
                not_utf8,
                printable(str(current)),
            )
    found.sort(key=lambda f: f.relpath)
    details = ", ".join(f"{count} {reason}" for reason, count in skipped.items() if count)
    (report if found else log.debug)(
        "Found %d image(s) in %s%s",
        len(found),
        printable(str(base_dir)),
        f" (skipped: {details})" if details else "",
    )
    return found


def _skip_reason(path: Path, name: str) -> str | None:
    """Why a file is not assessed (hidden, symlink, not an image), or None."""
    if _is_hidden(name):
        return "hidden"
    if path.is_symlink():
        return "symlink"
    if not is_image_name(name):
        return "not an image"
    return None


def is_valid_utf8(text: str) -> bool:
    """False for names with bytes that are not UTF-8 (Python keeps them as surrogate escapes)."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def printable(text: str) -> str:
    """``text`` with undecodable bytes shown as escapes, safe to log or print."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _keep_folder(path: Path, skip_dir: Path | None) -> bool:
    """Should the scanner descend into this subfolder?"""
    if _is_hidden(path.name) or path.name == STATE_DIR_NAME:
        return False
    if path.is_symlink():
        log.debug("skipping symlinked folder %s", path)
        return False
    return skip_dir is None or path.resolve() != skip_dir


def list_subfolders(base_dir: Path, state_dir: Path | None = None) -> list[str]:
    """Names of the visible subfolders directly in ``base_dir`` (theme folders), sorted."""
    skip_dir = state_dir.resolve() if state_dir is not None else None
    names = []
    for entry in base_dir.iterdir():
        if entry.is_dir() and _keep_folder(entry, skip_dir) and is_valid_utf8(entry.name):
            names.append(entry.name)
    return sorted(names, key=str.casefold)


def sha256_file(path: Path) -> str:
    """SHA-256 of the file's bytes, as hex."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def fingerprint(path: Path) -> Fingerprint:
    """Size, modification time and SHA-256 of a file. Raises ``OSError`` if unreadable."""
    stat = path.stat()
    return Fingerprint(size=stat.st_size, mtime_ns=stat.st_mtime_ns, sha256=sha256_file(path))
