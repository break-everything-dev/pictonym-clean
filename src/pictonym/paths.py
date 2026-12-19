"""Small helpers for the files and folders that rename and undo touch.

Plans and journals store paths relative to the base folder, with POSIX
separators. These helpers keep such paths honest: :func:`safe_relative`
refuses anything that could leave the base folder,
:func:`symlink_or_file_on_the_way` stops a move through a symlinked folder,
and :func:`same_entry` tells "the same directory entry" (a case-insensitive
file system showing ``Foo.JPG`` as ``foo.jpg``) from "another file". The
rest are one-liners shared by :mod:`.journal`, :mod:`.moves`,
:mod:`.validate`, :mod:`.rename` and :mod:`.undo`.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

from .constants import STATE_DIR_NAME
from .scanner import sha256_file

# "plan-20261219-101500.json", "rename-20261219-102000-2.jsonl" (second run in the same second)
_STAMPED_NAME = re.compile(r"^[a-z]+-(\d{8}-\d{6})(?:-(\d+))?\.")


def safe_relative(text: str) -> PurePosixPath | None:
    """Parse a relative POSIX path that cannot leave the base folder, or return ``None``."""
    if not text or "\x00" in text:
        return None
    path = PurePosixPath(text)
    if path.is_absolute() or not path.parts or ".." in path.parts:
        return None
    return path


def is_hidden(path: PurePosixPath) -> bool:
    """Hidden names are refused: the scanner skips them and the state folder is one."""
    return any(part.startswith(".") for part in path.parts)


def parent_folder(relative: str) -> str:
    """Folder part of a relative path, ``""`` for the base folder."""
    parent = str(PurePosixPath(relative).parent)
    return "" if parent == "." else parent


def join_path(folder: str, name: str) -> str:
    return f"{folder}/{name}" if folder and folder != "." else name


def symlink_or_file_on_the_way(base_dir: Path, folder: PurePosixPath) -> bool:
    """True if an existing part of ``folder`` is a symlink or not a folder."""
    current = base_dir
    for part in folder.parts:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return False
        except OSError:
            return True
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return True
    return False


def same_inode(first: os.stat_result, second: os.stat_result) -> bool:
    return (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


def same_entry(first: Path, second: Path) -> bool:
    """True if both paths name the same directory entry (not following symlinks).

    On a case-insensitive file system ``foo.jpg`` and ``Foo.JPG`` are one
    entry. Two hard links share an inode too, but they are two entries; they
    are told apart by the link count, unless the names differ only in case.
    """
    try:
        first_info, second_info = os.lstat(first), os.lstat(second)
    except OSError:
        return False
    if not same_inode(first_info, second_info):
        return False
    return first_info.st_nlink == 1 or str(first).casefold() == str(second).casefold()


def sha256_or_none(path: Path) -> str | None:
    try:
        return sha256_file(path)
    except OSError:
        return None


def listdir(path: Path) -> list[str]:
    try:
        return os.listdir(path)
    except OSError:
        return []


def os_error_text(exc: OSError) -> str:
    return exc.strerror or str(exc)


def same_folder(recorded: str, base_dir: Path) -> bool:
    """True if ``recorded`` (from a plan or journal) is the folder ``base_dir``."""
    try:
        return bool(recorded) and os.path.samefile(recorded, base_dir)
    except OSError:
        return False


# How a plan or journal relates to the folder it is used with (see folder_relation).
SAME = "same"  # made for this folder
MOVED = "moved"  # made for another path, but kept in this folder's own state folder
GONE = "gone"  # made for a folder that no longer exists (maybe this one, moved)
OTHER = "other"  # made for another folder that still exists


def folder_relation(recorded: str, base_dir: Path, stored_at: Path) -> str:
    """Does a plan or journal (kept at ``stored_at``, made for ``recorded``) belong to ``base_dir``?

    A file kept in ``base_dir/.pictonym`` belongs to ``base_dir`` even if it
    names another path: the folder was renamed, moved or remounted since.
    With another state folder, a recorded folder that no longer exists may
    be this one, moved; only a recorded folder that still exists and is a
    different folder is certainly someone else's.
    """
    if same_folder(recorded, base_dir):
        return SAME
    if Path(stored_at).resolve().is_relative_to((Path(base_dir) / STATE_DIR_NAME).resolve()):
        return MOVED
    if recorded and not os.path.exists(recorded):
        return GONE
    return OTHER


def is_default_state_dir(base_dir: Path, state_dir: Path) -> bool:
    """True if ``state_dir`` is ``base_dir/.pictonym``."""
    return Path(state_dir).resolve() == (Path(base_dir) / STATE_DIR_NAME).resolve()


def newest_first(paths: Iterable[Path]) -> list[Path]:
    """Time-stamped files, newest first. A ``-2`` added for a second run in the
    same second sorts after the plain name."""

    def order(path: Path) -> tuple[str, int]:
        match = _STAMPED_NAME.match(path.name)
        if match is None:
            return (path.name, 0)
        return (match.group(1), int(match.group(2) or 1))

    return sorted((path for path in paths if path.is_file()), key=order, reverse=True)
