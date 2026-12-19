"""Finding the files of a rename on disk, from the journal's intent lines.

Each intent names three places its file can be: the source (where it was),
the temporary name and the target (where the rename put it). Whatever
happened since (a finished rename, Ctrl+C, a crash, a half-done undo), the
file is under one of them, unless the user moved, changed or deleted it.
:mod:`.undo` uses this to put files back, and :mod:`.rename` to tell which
items of a plan an earlier run already renamed.

Recognising a file (:func:`recognise`): the inode (with the device) is the
first clue, because ``link()`` and ``rename()`` keep it, so it tells apart
two files of equal size and modification time. Size and modification time
must match too, or else the content (SHA-256). A different inode with the
same size and time is ambiguous (the folder was moved to another disk or
remounted, or it is a lookalike file) and is decided by content as well.

Placing files (:func:`locate_files`): a name can hold only one file. In odd
cases two intents can recognise the same name: hard-linked files share an
inode, and the source of one move can be the target of another. Names that
are the only choice for an intent are given out first, then inode matches
before the others, then source, temporary and target in that order.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path, PurePosixPath

from .journal import Intent
from .paths import listdir, parent_folder, sha256_or_none

# How sure we are that a name holds an intent's file.
SAME_INODE = 2
SAME_CONTENT = 1  # size and time, or content (SHA-256), but not the inode
NOT_OURS = 0


def recognise(base_dir: Path, relative: str, intent: Intent, listings: Listings) -> int:
    """Does the entry named exactly ``relative`` hold the file of ``intent``? See the module docstring."""
    info = listings.lstat(relative)
    if info is None or not stat.S_ISREG(info.st_mode) or info.st_size != intent.size:
        return NOT_OURS
    same_time = info.st_mtime_ns == intent.mtime_ns
    if intent.inode is None:  # a journal written before inodes were recorded
        return SAME_CONTENT if same_time or _same_content(base_dir, relative, intent) else NOT_OURS
    same_inode = (info.st_dev, info.st_ino) == (intent.device, intent.inode)
    if same_inode and same_time:
        return SAME_INODE
    if same_inode != same_time and _same_content(base_dir, relative, intent):
        # Same inode, new time: touched. Same time, other inode: moved or remounted.
        return SAME_INODE if same_inode else SAME_CONTENT
    return NOT_OURS


def _same_content(base_dir: Path, relative: str, intent: Intent) -> bool:
    return bool(intent.sha256) and sha256_or_none(base_dir / relative) == intent.sha256


def locate_files(intents: list[Intent], base_dir: Path, listings: Listings) -> list[str | None]:
    """Where each intent's file is now: its source, temporary or target name, or ``None``."""
    choices = []
    for intent in intents:
        found = [
            (name, how)
            for name in (intent.source, intent.temp, intent.target)
            if (how := recognise(base_dir, name, intent, listings)) != NOT_OURS
        ]
        # Inode matches first; the sort is stable, so source, temp, target stay in order.
        choices.append([name for name, how in sorted(found, key=lambda pair: -pair[1])])

    where: list[str | None] = [None] * len(intents)
    taken: set[str] = set()

    def free(index: int) -> list[str]:
        return [name for name in choices[index] if name not in taken]

    undecided = list(range(len(intents)))
    while True:
        forced = [index for index in undecided if len(free(index)) <= 1]
        if not forced:
            break
        for index in forced:  # an intent with one possible name gets it (if still free)
            options = free(index)
            if options:
                where[index] = options[0]
                taken.add(options[0])
        undecided = [index for index in undecided if index not in set(forced)]
    for index in undecided:  # several possible names: the best one still free
        options = free(index)
        if options:
            where[index] = options[0]
            taken.add(options[0])
    return where


class Listings:
    """Exact names per folder, listed once, for "is this name really there?" checks.

    On a case-insensitive file system ``lstat("Foo.JPG")`` also finds
    ``foo.jpg``; going by the folder listing tells the two apart.
    """

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self._names: dict[str, set[str]] = {}

    def lstat(self, relative: str) -> os.stat_result | None:
        """``os.lstat`` of the entry with exactly this name, or ``None``."""
        folder, name = parent_folder(relative), PurePosixPath(relative).name
        if folder not in self._names:
            self._names[folder] = set(listdir(self.base_dir / folder if folder else self.base_dir))
        if name not in self._names[folder]:
            return None
        try:
            return os.lstat(self.base_dir / relative)
        except OSError:
            return None

    def forget(self, relative: str) -> None:
        self._names.get(parent_folder(relative), set()).discard(PurePosixPath(relative).name)
