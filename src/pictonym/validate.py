"""Checking a plan against the disk before ``rename`` moves anything.

A plan may be old or edited by hand, so every planned item is checked again
(DESIGN "Rename", steps 1-3): the source is still there and unchanged
(size and modification time, or SHA-256 if only the time changed), the
target stays inside the base folder and is not hidden, its folder exists or
may be created, no two targets in a folder share a name, and nothing that
stays put holds the target's name. A problem with one item skips that item
with a warning; it never stops the others. :func:`validate_plan` returns
the moves that are safe and the reason for each skipped item, which
:mod:`.rename` shows in the table.
"""

from __future__ import annotations

import logging
import os
import stat
from collections import Counter
from pathlib import Path, PurePosixPath

from . import naming
from .moves import Move, drop_blocked_targets
from .paths import (
    is_hidden,
    join_path,
    listdir,
    parent_folder,
    safe_relative,
    sha256_or_none,
    symlink_or_file_on_the_way,
)
from .plan import PLANNED, Item
from .scanner import is_image_name

log = logging.getLogger(__name__)

# Skip reasons that mean "assess this image again".
CHANGED = "changed since assess"
MISSING = "missing"


def validate_plan(
    items: list[Item], base_dir: Path, allow_new_folders: bool
) -> tuple[list[Move], dict[str, str]]:
    """Check every planned item against the disk (DESIGN "Rename", steps 1-3).

    Returns the moves that are safe to make and ``{source: reason}`` for
    skipped items. Each skip is logged as a warning.
    """
    skipped: dict[str, str] = {}

    def skip(item: Item, reason: str) -> None:
        skipped[item.source] = reason
        log.warning("skipping %s: %s", item.source, reason)

    planned = [item for item in items if item.status == PLANNED]
    source_count = Counter(item.source for item in planned)
    moves: list[Move] = []
    for item in planned:
        reason = _check_item(item, base_dir, allow_new_folders)
        if reason is None and source_count[item.source] > 1:
            reason = "listed more than once in the plan"
        if reason is not None:
            skip(item, reason)
            continue
        source = str(PurePosixPath(item.source))
        target = str(PurePosixPath(str(item.target)))
        if target != source:  # an item edited to keep its name is simply left alone
            moves.append(Move(source=source, target=target, item=item))

    # Two targets in one folder must not share a name: image stems must
    # differ (``lake.jpg`` and ``lake.png`` clash), other names must differ
    # ignoring case.
    by_name: dict[tuple[str, str], list[Move]] = {}
    for move in moves:
        by_name.setdefault(_name_key(move.target), []).append(move)
    for group in by_name.values():
        if len(group) > 1:
            for move in group:
                others = ", ".join(other.source for other in group if other is not move)
                skip(move.item, f"same name as {others}")
    moves = [move for move in moves if move.item.source not in skipped]

    moves, dropped = drop_blocked_targets(moves, base_dir, by_stem=True)
    for move, reason in dropped:
        skip(move.item, reason)
    return moves, skipped


def _name_key(target: str) -> tuple[str, str]:
    """What two targets in one folder must not share (see :func:`validate_plan`)."""
    path = PurePosixPath(target)
    folder = parent_folder(target).casefold()
    if is_image_name(path.name):
        return folder, "stem:" + naming.name_key(path.stem)
    return folder, "name:" + path.name.casefold()


def _check_item(item: Item, base_dir: Path, allow_new_folders: bool) -> str | None:
    """Checks that need only this item. Returns why it must be skipped, or ``None``."""
    source = safe_relative(item.source)
    if source is None or is_hidden(source):
        return "source is not a visible path inside the folder"
    if symlink_or_file_on_the_way(base_dir, source.parent):
        return "source folder is a symlink or not a folder"
    try:
        info = os.lstat(base_dir / source)
    except FileNotFoundError:
        return MISSING
    except OSError as exc:
        return f"cannot read source: {exc.strerror}"
    if not stat.S_ISREG(info.st_mode):
        return "source is not a regular file"
    if info.st_size != item.size:
        return CHANGED
    if info.st_mtime_ns != item.mtime_ns:
        # Only the time changed (touch, a sync tool): same content is fine.
        if not item.sha256 or sha256_or_none(base_dir / source) != item.sha256:
            return CHANGED
        log.debug("%s: modification time changed, content did not", item.source)

    if not item.target:
        return "no target"
    target = safe_relative(str(item.target))
    if target is None:
        return "target is outside the folder"
    if is_hidden(target):
        return "target has a hidden name"
    return _check_target_folder(base_dir, target.parent, allow_new_folders)


def _check_target_folder(base_dir: Path, folder: PurePosixPath, allow_new_folders: bool) -> str | None:
    """Check that ``folder`` exists as a real folder, or may be created."""
    current = PurePosixPath()
    for part in folder.parts:
        parent, current = current, current / part
        try:
            info = os.lstat(base_dir / current)
        except FileNotFoundError:
            if not allow_new_folders:
                return f"new folder {current}/ not allowed by the plan"
            # Do not create "Nature" next to an existing "nature".
            for name in listdir(base_dir / parent):
                if name.casefold() == part.casefold():
                    return f"{join_path(str(parent), name)}/ exists (differs only in case)"
            return None  # this folder and the ones below it will be created
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return f"{current} is a symlink or not a folder"
    return None
