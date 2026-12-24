"""Companion files: other files that belong to an image and share its name.

Photo software keeps edits and captions in *sidecars* (``IMG_0042.xmp``,
``IMG_0042.JPG.xmp``), cameras store a raw file next to the JPEG
(``IMG_0042.CR2``), and a "live photo" is an image plus a video
(``IMG_0042.MOV``). They are tied to the image by its name only.

Pictonym renames images and nothing else, so renaming such an image breaks
the tie. ``rename`` uses :func:`find_companions` to say so before it asks, and
``--skip-companions`` leaves those images alone.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path, PurePosixPath

from .paths import join_path, listdir, parent_folder
from .scanner import is_image_name


def find_companions(images: Iterable[str], base_dir: Path) -> dict[str, list[str]]:
    """The companion files of each image that has any (relative POSIX paths, sorted).

    A companion is a visible file in the same folder that is not itself an
    image and is named like the image, ignoring case: either with another
    extension (``IMG_0042.xmp``) or with something added to the full name
    (``IMG_0042.JPG.xmp``).
    """
    indexes: dict[str, _FolderIndex] = {}
    found: dict[str, list[str]] = {}
    for image in images:
        folder = parent_folder(image)
        if folder not in indexes:
            indexes[folder] = _FolderIndex(base_dir / folder if folder else base_dir)
        names = indexes[folder].companions_of(PurePosixPath(image).name)
        if names:
            found[image] = [join_path(folder, name) for name in names]
    return found


class _FolderIndex:
    """The non-image files of one folder, by the image name or stem they could belong to."""

    def __init__(self, folder: Path) -> None:
        self._by_key: dict[str, set[str]] = {}
        for name in listdir(folder):
            if name.startswith(".") or is_image_name(name) or not (folder / name).is_file():
                continue
            # "IMG_0042.JPG.xmp" may belong to "IMG_0042" (any image extension) or "IMG_0042.JPG".
            parts = name.casefold().split(".")
            for end in range(1, len(parts)):
                self._by_key.setdefault(".".join(parts[:end]), set()).add(name)

    def companions_of(self, image_name: str) -> list[str]:
        name = image_name.casefold()
        full = self._by_key.get(name, set())
        stem = PurePosixPath(name).stem
        # By stem only with a single extension added: "lake.part.1.txt" is not "lake.jpg"'s.
        same_stem = {n for n in self._by_key.get(stem, set()) if PurePosixPath(n.casefold()).stem == stem}
        return sorted(full | same_stem)
