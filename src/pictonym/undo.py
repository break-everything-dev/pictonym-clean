"""``undo``: putting the files of a rename back, from its journal.

:func:`run_undo` is the command. :func:`restore_files` does the work; it is
also what :mod:`.rename` runs when Ctrl+C stops a rename halfway.

How files are found: the journal's intent lines name each file's source,
temporary and target names (see :mod:`.journal`), and undo looks under all
three (see :mod:`.locate` for how a file is recognised); anything else
there belongs to someone else and is never touched. If the temporary name
is a second hard link to the file (a crash between the two halves of a
move), that link is removed; only the run's own temporary names are ever
removed. Files go back with the same two-phase method as
rename (:mod:`.moves`), through the run's own temporary names, so an
interrupted undo leaves files where the next undo looks too. A file that
cannot go back because its old name is taken is moved from its temporary
name to its visible new name, never left hidden. Finally, folders the
rename created are removed if empty.

The rename journal is marked done when every file is back, or was skipped
because the user changed or deleted it since the rename, and no temporary
file of that run is left. Otherwise it stays active so ``undo`` can be run
again after fixing the cause.

Which journal: the newest one of this folder that is not undone yet (see
:func:`pictonym.paths.folder_relation`: a journal kept in the folder's own
``.pictonym`` belongs to it even after the folder was renamed or moved).
A journal that records no renames is set aside with a warning.
"""

from __future__ import annotations

import logging
import os
import shlex
import stat
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import IO

from .console import check_folder, command_line, confirm, plural
from .constants import EXIT_ERROR, EXIT_INTERRUPTED, EXIT_OK, EXIT_PARTIAL
from .journal import Intent, Journal, JournalError, latest_journal, mark_undone, read_header, read_journal
from .locate import NOT_OURS, Listings, locate_files, recognise
from .moves import InterruptGuard, Move, drop_blocked_targets, execute, move_no_replace, run_leftovers
from .paths import GONE, os_error_text, parent_folder, same_inode, symlink_or_file_on_the_way
from .table import render_moves

log = logging.getLogger(__name__)


@dataclass
class UndoReport:
    """What an undo did; see :func:`restore_files`."""

    restored: int = 0
    already_back: int = 0
    changed: list[str] = field(default_factory=list)  # files changed or deleted since the rename
    blocked: list[str] = field(default_factory=list)  # files that could not go back
    leftovers: list[str] = field(default_factory=list)  # temporary files of the run still there

    @property
    def complete(self) -> bool:
        """Every file is back or was changed by the user, and nothing is left hidden."""
        return not self.blocked and not self.leftovers


def run_undo(
    journal_path: Path | None,
    base_dir: Path,
    state_dir: Path,
    *,
    yes: bool,
    out: IO[str] = sys.stdout,
    input_fn: Callable[[str], str] = input,
    stdin_isatty: bool | None = None,
) -> int:
    """Reverse a rename from its journal (see the module docstring).

    ``journal_path`` ``None`` means the newest rename journal for
    ``base_dir`` not yet undone. Returns 0 (done, or nothing to undo), 1
    (bad journal, a journal for another folder or an undo journal, no
    terminal to confirm on) or 3 (some files were skipped).
    """
    if journal_path is None:
        journal_path = _pick_journal(state_dir, base_dir, out)
        if journal_path is None:
            return EXIT_OK
    try:
        data = read_journal(journal_path)
    except JournalError as exc:
        log.error("%s", exc)
        return EXIT_ERROR
    if data.header.get("command") != "rename":
        log.error("%s is not a rename journal; give one of the rename-*.jsonl journals", journal_path)
        return EXIT_ERROR
    if not base_dir.is_dir():
        log.error("folder not found: %s", base_dir)
        return EXIT_ERROR
    if not check_folder("journal", journal_path, str(data.header.get("base_dir", "")), base_dir):
        return EXIT_ERROR
    log.info("journal: %s", journal_path)
    run_id = str(data.header.get("run_id", ""))

    pairs, changed = _preview_undo(data.intents, base_dir)
    print(f"Undo {journal_path.name} (renamed {data.header.get('created', '?')}):", file=out)
    if pairs:
        print(render_moves(pairs), file=out)
        stop = confirm(f"Undo {plural(len(pairs), 'rename')}?", yes, out, input_fn, stdin_isatty)
        if stop is not None:
            return stop
    elif not changed:
        print("Nothing to undo: every file is already back.", file=out)

    with InterruptGuard() as guard:
        try:
            journal = Journal.create(
                state_dir / "journal", "undo", base_dir=base_dir, extra={"journal": str(journal_path)}
            )
        except OSError as exc:
            log.error("cannot write the undo journal in %s: %s", state_dir / "journal", exc)
            return EXIT_ERROR
        try:
            report = restore_files(data.intents, data.created_folders, run_id, base_dir, journal, guard)
        except KeyboardInterrupt:
            log.warning("Interrupted. Run `%s` again to finish.", command_line("undo", base_dir, state_dir))
            return EXIT_INTERRUPTED
        finally:
            journal.close()

    if report.restored:
        print(f"Restored {plural(report.restored, 'file')}.", file=out)
    if report.leftovers:
        print(f"Still hidden: {', '.join(report.leftovers)}.", file=out)
    if not report.complete:
        problems = len(report.blocked) + len(report.leftovers)
        print(
            f"{plural(problems, 'file')} could not be restored; fix the cause (see the log) "
            f"and run `{command_line('undo', base_dir, state_dir)}` again.",
            file=out,
        )
        return EXIT_PARTIAL
    mark_undone(journal_path)
    if report.changed:
        print(
            f"Partly undone: {plural(len(report.changed), 'file')} had changed or been deleted since "
            "the rename and were left alone.",
            file=out,
        )
        return EXIT_PARTIAL
    return EXIT_OK


def _pick_journal(state_dir: Path, base_dir: Path, out: IO[str]) -> Path | None:
    """The newest journal of this folder with renames to undo; ``None`` after saying why not."""
    while True:
        path = latest_journal(state_dir, base_dir)
        if path is None:
            break
        try:
            if read_journal(path).intents:
                return path
        except JournalError:
            return path  # run_undo reports it
        log.warning("setting %s aside: it records no renames (a run stopped before moving anything)", path)
        mark_undone(path)

    last = latest_journal(state_dir, base_dir, undone=True)
    if last is not None:
        header = read_header(last) or {}
        print(f"Already undone: the last rename ({header.get('created', '?')}) was undone.", file=out)
        return None
    print(f"Nothing to undo in {base_dir}.", file=out)
    other = latest_journal(state_dir, base_dir, relations=(GONE,))
    if other is not None:
        recorded = (read_header(other) or {}).get("base_dir", "?")
        command = command_line("undo", base_dir, state_dir) + " --journal " + shlex.quote(str(other))
        print(
            f"The newest journal in {state_dir} is for {recorded}, which no longer exists. "
            f"If this is that folder, moved or renamed, run: {command}",
            file=out,
        )
    return None


# ---------------------------------------------------------------------------
# Finding the files and putting them back
# ---------------------------------------------------------------------------


def _preview_undo(intents: list[Intent], base_dir: Path) -> tuple[list[tuple[str, str]], list[str]]:
    """Read-only look at what undo would do: ``(now, before)`` pairs and changed files."""
    pairs, changed = [], []
    for intent, current in zip(intents, locate_files(intents, base_dir, Listings(base_dir)), strict=True):
        if current is None:
            changed.append(intent.source)
        elif current != intent.source:
            pairs.append((current, intent.source))
    return sorted(pairs, key=lambda pair: pair[1]), changed


def restore_files(
    intents: list[Intent],
    created_folders: list[str],
    run_id: str,
    base_dir: Path,
    journal: Journal,
    guard: InterruptGuard | None = None,
) -> UndoReport:
    """Put every file of a rename back under its source name, as far as possible.

    Used by ``undo`` and by the roll-back after Ctrl+C. See the module
    docstring for the method. Never overwrites; never moves a file that is
    not recognised as the one the rename moved.
    """
    guard = guard or InterruptGuard()
    report = UndoReport()
    listings = Listings(base_dir)

    # 1. Remove extra links under temporary names, left by a crash between link() and unlink().
    for intent in intents:
        _drop_extra_temp_link(intent, base_dir, listings, journal)

    # 2. Find each file and decide what to do with it.
    moves: list[Move] = []
    for intent, current in zip(intents, locate_files(intents, base_dir, listings), strict=True):
        if current == intent.source:
            report.already_back += 1
            continue
        if current is None:
            log.warning(
                "not restoring %s: the renamed file was changed or deleted since the rename", intent.source
            )
            report.changed.append(intent.source)
            continue
        problem = _restore_problem(intent, current, base_dir)
        if problem is not None:
            log.warning("cannot restore %s: %s", intent.source, problem)
            report.blocked.append(intent.source)
            continue
        moves.append(Move(source=current, target=intent.source, temp=intent.temp, intent=intent))

    moves, dropped = drop_blocked_targets(moves, base_dir, by_stem=False)
    for move, reason in dropped:
        log.warning("cannot restore %s from %s: %s", move.target, move.source, reason)
        report.blocked.append(move.target)

    # 3. Move them back, two-phase, through the run's own temporary names.
    execute(moves, base_dir, journal, guard)
    report.restored = sum(1 for move in moves if move.state == "done")
    report.blocked.extend(move.target for move in moves if move.state != "done")

    # 4. A file that could not go back must not stay hidden: give it its new name again.
    after = Listings(base_dir)
    for intent in intents:
        if recognise(base_dir, intent.temp, intent, after) == NOT_OURS or os.path.lexists(
            base_dir / intent.target
        ):
            continue
        try:
            move_no_replace(base_dir / intent.temp, base_dir / intent.target)
        except OSError as exc:
            log.error("cannot move %s to %s: %s", intent.temp, intent.target, os_error_text(exc))
        else:
            journal.write({"step": "park", "from": intent.temp, "to": intent.target})
            log.info("%s stays as %s", intent.source, intent.target)

    # 5. Remove the folders the rename created, if they are empty.
    for folder in reversed(created_folders):
        _remove_created_folder(folder, base_dir, journal)

    report.leftovers = run_leftovers(base_dir, intents, run_id)
    for leftover in report.leftovers:
        log.warning("temporary file %s is still there", leftover)
    return report


def _drop_extra_temp_link(intent: Intent, base_dir: Path, listings: Listings, journal: Journal) -> None:
    """Remove the temporary name if it is a second hard link to the file under its source or target.

    Every crash between the two halves of a move (link, then unlink) leaves
    the file under its temporary name and one other name, so removing the
    temporary link loses nothing. Only the run's own temporary names are
    ever removed: hard links the user made are left alone. A name only
    counts if the folder lists it with exactly that spelling, and only while
    the file has more than one link, so on a case-insensitive file system
    two spellings of one entry are never mistaken for two links.
    """
    temp_info = listings.lstat(intent.temp)
    if temp_info is None or not stat.S_ISREG(temp_info.st_mode) or temp_info.st_nlink < 2:
        return
    for other in (intent.source, intent.target):
        info = listings.lstat(other)
        if info is None or not same_inode(info, temp_info):
            continue
        try:
            os.unlink(base_dir / intent.temp)
        except OSError as exc:
            log.warning("cannot remove the extra link %s: %s", intent.temp, os_error_text(exc))
            return
        listings.forget(intent.temp)
        journal.write({"step": "unlink", "path": intent.temp, "same_as": other})
        log.info("removed %s, an extra link to %s left by an interrupted run", intent.temp, other)
        return


def _restore_problem(intent: Intent, current: str, base_dir: Path) -> str | None:
    """Why the file at ``current`` cannot be moved back to ``intent.source``, or ``None``."""
    for relative in (intent.source, current):
        if symlink_or_file_on_the_way(base_dir, PurePosixPath(relative).parent):
            return f"the folder of {relative} is now a symlink or a file"
    folder = parent_folder(intent.source)
    if folder and not (base_dir / folder).is_dir():
        return f"folder {folder}/ no longer exists"
    return None


def _remove_created_folder(folder: str, base_dir: Path, journal: Journal) -> None:
    """Remove a folder the rename created, but only if it is empty."""
    path = base_dir / folder
    if not path.is_dir() or path.is_symlink():
        return
    try:
        path.rmdir()
    except OSError:
        log.info("kept folder %s/: it is not empty", folder)
        return
    journal.write({"step": "rmdir", "path": folder})
    log.info("removed folder %s/", folder)
