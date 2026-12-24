"""Moving files without ever overwriting one: the engine under rename and undo.

* :func:`execute` moves files in two phases: every file first to a
  temporary name in its own folder, then every temporary file to its
  target, journaling each completed step. Swaps (``a <-> b``), cycles and
  chains are therefore safe. A file whose second step fails goes back to
  where it was.
* :func:`move_no_replace` is one move; it refuses an existing target.
* :func:`drop_blocked_targets` finds, before anything moves, the moves
  whose target is taken by something that is not moving away.
* :class:`InterruptGuard` holds Ctrl+C while a file moves and its journal
  line is written, so the two always happen together.
* :func:`find_leftover_temp_files` and :func:`run_leftovers` find temporary
  files an interrupted run left behind.

Known limit, stated honestly: "never overwrite" uses ``os.link`` +
``os.unlink`` where the file system supports hard links: creating the link
fails atomically if the target exists. Where it does not (FAT, exFAT, some
network shares), Pictonym checks that the target does not exist and then
calls ``os.rename``; a file that another program creates in the instant
between those two calls could be replaced. A crash between ``link`` and
``unlink`` leaves the file under both names; :mod:`.undo` removes the extra
one. The log says so when a run has to use the second method.
"""

from __future__ import annotations

import logging
import os
import signal
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from . import naming
from .journal import TMP_PREFIX, Intent, Journal
from .paths import join_path, listdir, os_error_text, parent_folder, same_entry
from .plan import Item
from .scanner import is_image_name

log = logging.getLogger(__name__)


@dataclass(eq=False)  # compared by identity, so moves can go in sets
class Move:
    """One file to move: ``source`` -> ``temp`` -> ``target`` (relative POSIX paths)."""

    source: str
    target: str
    temp: str = ""
    item: Item | None = None  # the plan item (rename only)
    intent: Intent | None = None
    # pending -> tmp -> done; or failed (never moved), back (put back), stuck (left at temp)
    state: str = "pending"
    error: str = ""


class InterruptGuard:
    """Hold Ctrl+C so that a file move and its journal line always happen together.

    While the guard is active, Ctrl+C (SIGINT) only sets a flag, and
    :meth:`check`, called between steps, turns it into ``KeyboardInterrupt``.
    Signal handlers can only be changed in the main thread; elsewhere the
    guard does nothing (Python delivers Ctrl+C to the main thread only).
    A guard that was never entered never raises.
    """

    def __init__(self) -> None:
        self.pending = False
        self._previous: Any = None
        self._installed = False

    def __enter__(self) -> InterruptGuard:
        try:
            self._previous = signal.signal(signal.SIGINT, self._note)
            self._installed = True
        except ValueError:
            pass  # not the main thread
        return self

    def _note(self, _signum: int, _frame: Any) -> None:
        self.pending = True

    def check(self) -> None:
        """Raise ``KeyboardInterrupt`` now if Ctrl+C was pressed since the last check."""
        if self.pending:
            self.pending = False
            raise KeyboardInterrupt

    def __exit__(self, *_exc: object) -> None:
        if self._installed:
            previous = self._previous if self._previous is not None else signal.default_int_handler
            signal.signal(signal.SIGINT, previous)


def execute(moves: list[Move], base_dir: Path, journal: Journal, guard: InterruptGuard) -> None:
    """Move every file in two phases, journaling each completed step.

    Phase 1 moves each source to its temporary name (``move.temp``, in the
    source's folder); phase 2 moves each temporary file to its target. A
    move that fails in phase 2 is put back. A move whose source already is
    its temporary name skips phase 1. The outcome is in each move's
    ``state``. ``guard.check()`` runs only between whole steps.
    """
    said_no_links = False  # once per run is enough
    for move in moves:
        if move.source == move.temp:
            move.state = "tmp"
            continue
        try:
            linked = move_no_replace(base_dir / move.source, base_dir / move.temp)
        except OSError as exc:
            move.state, move.error = "failed", os_error_text(exc)
            log.error("cannot move %s: %s", move.source, move.error)
        else:
            if not linked and not said_no_links:
                said_no_links = True
                log.info(
                    "No hard links on this drive, so each new name is only checked right before the move; "
                    "do not let another program add files here meanwhile"
                )
            journal.write({"step": "tmp", "from": move.source, "to": move.temp})
            move.state = "tmp"
            log.debug("%s -> %s", move.source, move.temp)
        guard.check()

    for move in moves:
        if move.state != "tmp":
            continue
        try:
            move_no_replace(base_dir / move.temp, base_dir / move.target)
        except OSError as exc:
            move.error = (
                "target appeared meanwhile" if isinstance(exc, FileExistsError) else os_error_text(exc)
            )
            log.error("cannot move %s to %s: %s", move.source, move.target, move.error)
            _put_back(move, base_dir, journal)
        else:
            journal.write({"step": "final", "from": move.temp, "to": move.target})
            move.state = "done"
            log.info("%s -> %s", move.source, move.target)
        guard.check()


def _put_back(move: Move, base_dir: Path, journal: Journal) -> None:
    """Return a file whose final step failed to where it was, if that is still free."""
    if move.source == move.temp:
        move.state = "stuck"
        return
    try:
        move_no_replace(base_dir / move.temp, base_dir / move.source)
    except OSError as exc:
        move.state = "stuck"
        log.error("cannot put %s back (%s); it is at %s", move.source, os_error_text(exc), move.temp)
        return
    journal.write({"step": "back", "from": move.temp, "to": move.source})
    move.state = "back"
    log.info("%s stays as it was", move.source)


def move_no_replace(source: Path, target: Path) -> bool:
    """Move ``source`` to ``target``; raise :class:`FileExistsError` if ``target`` exists.

    Returns ``True`` if a hard link made that check watertight, ``False`` if
    the file system has none and the target was only checked right before the
    move. See the module docstring.
    """
    if os.path.lexists(target):
        raise FileExistsError(target)
    try:
        os.link(source, target)
    except FileExistsError:
        raise
    except OSError:
        # No hard links here (or another reason link() refuses): fall back to
        # check-then-rename. rename() reports real problems (missing source,
        # permissions) itself.
        if os.path.lexists(target):
            raise FileExistsError(target) from None
        os.rename(source, target)
        return False
    os.unlink(source)
    return True


def drop_blocked_targets(
    moves: list[Move], base_dir: Path, *, by_stem: bool
) -> tuple[list[Move], list[tuple[Move, str]]]:
    """Remove moves whose target is taken by something that is not moving away.

    A target is taken by an existing entry of the same name, ignoring case,
    and (with ``by_stem``, for renames) by an image with the same stem: image
    stems must be unique in a folder. Fine are: the source of another move
    (swaps, chains) and this move's own source (``Foo.JPG`` -> ``foo.jpg`` on
    a case-insensitive file system, where the folder may list the source
    under the target's spelling). Dropping one move can make another unsafe
    (in a swap, if one side stays, the other has nowhere to go), so this
    repeats until stable. Returns the remaining moves and ``(move, reason)``
    for each dropped one.
    """
    indexes: dict[str, _FolderIndex] = {}
    dropped: list[tuple[Move, str]] = []
    while True:
        moving = {move.source for move in moves}
        blocked = []
        for move in moves:
            folder = parent_folder(move.target)
            if folder not in indexes:
                indexes[folder] = _FolderIndex(listdir(base_dir / folder if folder else base_dir))
            reason = indexes[folder].conflict(move, folder, base_dir, moving, by_stem)
            if reason is not None:
                blocked.append((move, reason))
        if not blocked:
            return moves, dropped
        dropped.extend(blocked)
        blocked_moves = {move for move, _reason in blocked}
        moves = [move for move in moves if move not in blocked_moves]


class _FolderIndex:
    """The names in one folder, grouped by casefolded full name and by image stem."""

    def __init__(self, names: list[str]) -> None:
        self.by_name: dict[str, list[str]] = {}
        self.by_stem: dict[str, list[str]] = {}
        for name in sorted(names):
            self.by_name.setdefault(name.casefold(), []).append(name)
            if is_image_name(name):
                self.by_stem.setdefault(naming.name_key(PurePosixPath(name).stem), []).append(name)

    def conflict(
        self, move: Move, folder: str, base_dir: Path, moving: set[str], by_stem: bool
    ) -> str | None:
        """Why ``move.target`` is taken, or ``None`` if it is free."""
        name = PurePosixPath(move.target).name
        found = [(existing, "already exists") for existing in self.by_name.get(name.casefold(), [])]
        if by_stem and is_image_name(name):
            stem_key = naming.name_key(PurePosixPath(name).stem)
            found += [(existing, "has the same name") for existing in self.by_stem.get(stem_key, [])]
        for existing, problem in found:
            relative = join_path(folder, existing)
            if relative not in moving and not same_entry(base_dir / relative, base_dir / move.source):
                return f"{relative} {problem}"
        return None


def find_leftover_temp_files(base_dir: Path) -> list[Path]:
    """Temporary files (``.pictonym-tmp-*``) that an interrupted rename left behind.

    Searches ``base_dir`` and its subfolders, skipping hidden folders (such
    as the state folder) and symlinked ones. ``pictonym undo`` restores
    these files from the journal. Sorted for stable output.
    """
    found = []
    for folder, subfolders, files in os.walk(base_dir):
        subfolders[:] = sorted(name for name in subfolders if not name.startswith("."))
        found.extend(Path(folder) / name for name in files if name.startswith(TMP_PREFIX))
    return sorted(found)


def run_leftovers(base_dir: Path, intents: list[Intent], run_id: str) -> list[str]:
    """Temporary files of run ``run_id`` that are still on disk."""
    if not run_id:
        return []
    prefix = f"{TMP_PREFIX}{run_id}-"
    folders = {parent_folder(intent.temp) for intent in intents}
    return sorted(
        join_path(folder, name)
        for folder in folders
        for name in listdir(base_dir / folder if folder else base_dir)
        if name.startswith(prefix)
    )
