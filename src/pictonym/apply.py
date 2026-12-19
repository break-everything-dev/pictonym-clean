"""Applying a plan to disk (``rename``) and reversing it (``undo``).

These are the only two commands that move the user's files, so the rules
are strict (DESIGN "Rename" and "Undo"):

* Everything is checked again against the disk first. A problem with one
  file skips that file; it never aborts the run.
* Nothing is ever overwritten. Files move in two phases (current name ->
  temporary name in its own folder -> new name), so swaps (``a <-> b``),
  cycles and chains are safe. A file whose second step fails goes back to
  its old name.
* Every completed step is written to a journal and fsynced at once, so even
  after a crash ``undo`` can put everything back.

Journal format (JSON Lines in ``STATE/journal/``). The first line is a
header::

    {"format": "pictonym-journal", "version": 1, "command": "rename",
     "run_id": "...", "created": "...", "base_dir": "...", "plan": "..."}

Every following line is one completed step, with paths relative to the
base folder::

    {"step": "mkdir", "path": "nature"}                  folder created
    {"step": "tmp",   "from": "a.jpg", "to": ".pictonym-tmp-<run>-0.jpg"}
    {"step": "final", "from": ".pictonym-tmp-<run>-0.jpg", "to": "lake.jpg"}
    {"step": "back",  "from": ".pictonym-tmp-<run>-0.jpg", "to": "a.jpg"}

``back`` puts a file whose final step failed back under its old name.

``undo`` collapses a journal's moves into "where each file is now -> where
it was before" (``a -> tmp -> lake`` becomes ``lake -> a``; a file stopped
by a crash at its temporary name moves from there), moves those files with
the same two-phase method, then removes the folders the rename created if
they are empty. It writes its own journal (``undo-<timestamp>.jsonl``, same
steps plus ``rmdir``) and renames the rename journal to ``*.jsonl.undone``
once every file is back. If some could not be restored, the journal stays
active so ``undo`` can be run again after fixing the cause; files already
back are recognised and left alone.

Known limits, stated honestly:

* "Never overwrite" uses ``os.link`` + ``os.unlink`` where the file system
  supports hard links: creating the link fails atomically if the target
  exists. Where it does not (FAT, exFAT, some network shares), Pictonym
  checks that the target does not exist and then calls ``os.rename``; a file
  that another program creates in the instant between those two calls could
  be replaced. A crash between ``link`` and ``unlink`` leaves the file under
  both names (nothing is lost).
* A step is journaled right *after* it happens. A crash in the instant
  between a move and its journal line leaves that one move unrecorded; the
  file is then under its temporary or final name, and the log shows which.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shlex
import stat
import sys
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import IO, Any

from .plan import FAILED, PLANNED, UNCHANGED, Item, PlanError, load_plan
from .table import render_moves, render_table

log = logging.getLogger(__name__)

JOURNAL_FORMAT = "pictonym-journal"
JOURNAL_VERSION = 1
TMP_PREFIX = ".pictonym-tmp-"

# Step names (see the module docstring).
MOVE_STEPS = ("tmp", "final", "back")
FOLDER_STEPS = ("mkdir", "rmdir")

# Exit codes (DESIGN "Command line").
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_PARTIAL = 3

# "plan-20261219-101500.json", "rename-20261219-102000-2.jsonl" (second run in the same second)
_STAMPED_NAME = re.compile(r"^[a-z]+-(\d{8}-\d{6})(?:-(\d+))?\.")


class JournalError(Exception):
    """The journal is missing, unreadable or not a Pictonym journal."""


# ---------------------------------------------------------------------------
# Finding plans, journals and leftovers
# ---------------------------------------------------------------------------


def latest_plan(state_dir: Path) -> Path | None:
    """The newest ``plans/plan-*.json`` in ``state_dir`` (by name), or ``None``."""
    return _newest((state_dir / "plans").glob("plan-*.json"))


def latest_journal(state_dir: Path) -> Path | None:
    """The newest rename journal that has not been undone yet, or ``None``.

    Undone journals are renamed to ``*.jsonl.undone`` and so do not match.
    """
    return _newest((state_dir / "journal").glob("rename-*.jsonl"))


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


def _newest(paths: Iterable[Path]) -> Path | None:
    """Pick the newest time-stamped file name.

    Names sort by their timestamp; a ``-2`` added for a second run in the
    same second sorts after the plain name.
    """

    def order(path: Path) -> tuple[str, int]:
        match = _STAMPED_NAME.match(path.name)
        if match is None:
            return (path.name, 0)
        return (match.group(1), int(match.group(2) or 1))

    files = [path for path in paths if path.is_file()]
    return max(files, key=order) if files else None


# ---------------------------------------------------------------------------
# Moving files safely (shared by rename and undo)
# ---------------------------------------------------------------------------


@dataclass(eq=False)  # compared by identity, so moves can go in sets
class _Move:
    """One file to move: ``source`` -> ``temp`` -> ``target`` (relative POSIX paths)."""

    source: str
    target: str
    item: Item | None = None  # the plan item (rename only)
    temp: str = ""
    # pending -> tmp -> done; or failed (never moved), back (put back), stuck (left at temp)
    state: str = "pending"
    error: str = ""


def _drop_blocked_targets(moves: list[_Move], base_dir: Path) -> tuple[list[_Move], list[tuple[_Move, str]]]:
    """Remove moves whose target is taken by a file that is not moving away.

    A target that exists (ignoring case) is fine only if it is the source of
    a move: another one (swaps, chains) or this one itself (``Foo.JPG`` ->
    ``foo.jpg`` on a case-insensitive file system, where the listing may
    show the source under another spelling; ``os.path.samefile`` spots
    that). Dropping one move can make another unsafe (in a swap, if one side
    stays, the other has nowhere to go), so this repeats until stable.
    Returns the remaining moves and ``(move, reason)`` for each dropped one.
    """
    listings: dict[str, dict[str, list[str]]] = {}
    dropped: list[tuple[_Move, str]] = []
    while True:
        moving = {move.source for move in moves}
        blocked = []
        for move in moves:
            folder = _parent(move.target)
            for name in _existing_names(base_dir, folder, listings).get(
                PurePosixPath(move.target).name.casefold(), []
            ):
                relative = _join(folder, name)
                if relative not in moving and not _same_file(base_dir / relative, base_dir / move.source):
                    blocked.append((move, f"{relative} already exists"))
                    break
        if not blocked:
            return moves, dropped
        dropped.extend(blocked)
        blocked_moves = {move for move, _reason in blocked}
        moves = [move for move in moves if move not in blocked_moves]


def _execute(moves: list[_Move], base_dir: Path, journal: _Journal) -> None:
    """Move every file in two phases, journaling each completed step.

    Phase 1 moves each source to a temporary name in its own folder; phase 2
    moves each temporary file to its target. A move that fails in phase 2
    is put back under its old name. The outcome is in each move's ``state``.
    """
    for index, move in enumerate(moves):
        temp_name = f"{TMP_PREFIX}{journal.run_id}-{index}{PurePosixPath(move.source).suffix}"
        move.temp = _join(_parent(move.source), temp_name)
        try:
            _move_no_replace(base_dir / move.source, base_dir / move.temp)
        except OSError as exc:
            move.state, move.error = "failed", _reason(exc)
            log.error("cannot move %s: %s", move.source, move.error)
            continue
        journal.write({"step": "tmp", "from": move.source, "to": move.temp})
        move.state = "tmp"
        log.debug("%s -> %s", move.source, move.temp)

    for move in moves:
        if move.state != "tmp":
            continue
        try:
            _move_no_replace(base_dir / move.temp, base_dir / move.target)
        except OSError as exc:
            move.error = "target appeared meanwhile" if isinstance(exc, FileExistsError) else _reason(exc)
            log.error("cannot move %s to %s: %s", move.source, move.target, move.error)
            _put_back(move, base_dir, journal)
            continue
        journal.write({"step": "final", "from": move.temp, "to": move.target})
        move.state = "done"
        log.info("%s -> %s", move.source, move.target)


def _put_back(move: _Move, base_dir: Path, journal: _Journal) -> None:
    """Return a file whose final step failed to its old name, if that is still free."""
    try:
        _move_no_replace(base_dir / move.temp, base_dir / move.source)
    except OSError as exc:
        move.state = "stuck"
        log.error(
            "cannot put %s back (%s); it is at %s, `pictonym undo` restores it",
            move.source,
            _reason(exc),
            move.temp,
        )
        return
    journal.write({"step": "back", "from": move.temp, "to": move.source})
    move.state = "back"
    log.info("kept %s under its old name", move.source)


def _move_no_replace(source: Path, target: Path) -> None:
    """Move ``source`` to ``target``; raise :class:`FileExistsError` if ``target`` exists.

    See the module docstring for how this avoids overwriting and its limits.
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
        return
    os.unlink(source)


# ---------------------------------------------------------------------------
# rename
# ---------------------------------------------------------------------------


def run_rename(
    plan_path: Path | None,
    base_dir: Path,
    state_dir: Path,
    *,
    yes: bool,
    dry_run: bool,
    out: IO[str] = sys.stdout,
    input_fn: Callable[[str], str] = input,
    stdin_isatty: bool | None = None,
) -> int:
    """Apply a plan: validate, show the table, confirm, move files, journal.

    ``plan_path`` ``None`` means the newest plan in ``state_dir``. Returns
    the exit code: 0 all done, 1 nothing could be done (no or bad plan,
    refused confirmation without a terminal), 3 finished but some items were
    skipped or failed. Items that already failed in ``assess`` do not change
    the exit code; ``assess`` reported them.
    """
    if plan_path is None:
        plan_path = latest_plan(state_dir)
        if plan_path is None:
            log.error("no plan found in %s; run `pictonym assess` first", state_dir / "plans")
            return EXIT_ERROR
    try:
        plan = load_plan(plan_path)
    except PlanError as exc:
        log.error("%s", exc)
        return EXIT_ERROR
    if not base_dir.is_dir():
        log.error("folder not found: %s", base_dir)
        return EXIT_ERROR
    log.info("plan: %s", plan_path)
    _warn_if_other_folder(plan.base_dir, base_dir, "plan")
    _warn_about_leftovers(plan.items, base_dir)

    allow_new_folders = plan.settings.get("allow_new_folders") is True
    moves, skipped = _validate(plan.items, base_dir, allow_new_folders)

    print(render_table(plan.items, skipped=skipped), file=out)
    print(_plan_summary(plan.items, moves, skipped), file=out)
    partial = EXIT_PARTIAL if skipped else EXIT_OK
    if not moves:
        print("Nothing to rename.", file=out)
        return partial
    if dry_run:
        print(f"Dry run: {_count(len(moves), 'file')} would be renamed; nothing was changed.", file=out)
        return partial

    stop = _confirm(f"Rename {_count(len(moves), 'file')}?", yes, out, input_fn, stdin_isatty)
    if stop is not None:
        return stop

    try:
        journal = _Journal.create(state_dir / "journal", "rename")
    except OSError as exc:
        log.error("cannot write the rename journal in %s: %s", state_dir / "journal", exc)
        return EXIT_ERROR
    try:
        journal.write_header(base_dir=base_dir, plan=str(plan_path))
        _create_folders(moves, base_dir, journal)
        _execute(moves, base_dir, journal)
    except BaseException:
        log.error("rename stopped early; `pictonym undo` puts back what was moved (%s)", journal.path)
        raise
    finally:
        journal.close()

    done = sum(1 for move in moves if move.state == "done")
    failed = len(moves) - done
    if failed:
        print(f"Renamed {done} of {_count(len(moves), 'file')}; {failed} failed (see the log).", file=out)
    else:
        print(f"Renamed {_count(done, 'file')}.", file=out)
    for move in moves:
        if move.state == "stuck":
            print(f"  {move.source} is still at {move.temp}; `pictonym undo` puts it back.", file=out)
    print(f"Journal: {journal.path}", file=out)
    print(f"To reverse: pictonym undo {shlex.quote(str(base_dir))}", file=out)
    return EXIT_PARTIAL if (failed or skipped) else EXIT_OK


def _warn_about_leftovers(items: list[Item], base_dir: Path) -> None:
    """Warn if an earlier, interrupted rename left temporary files where this one works."""
    folders = set()
    for item in items:
        if item.status != PLANNED:
            continue
        for path in (item.source, item.target):
            relative = _safe_relative(path) if path else None
            if relative is not None:
                folders.add(_parent(str(relative)))
    leftovers = sorted(
        _join(folder, name)
        for folder in folders
        for name in _listdir(base_dir / folder if folder else base_dir)
        if name.startswith(TMP_PREFIX)
    )
    if leftovers:
        log.warning(
            "found %s left by an interrupted rename (%s%s); `pictonym undo` restores them, "
            "best before renaming again",
            _count(len(leftovers), "temporary file"),
            ", ".join(leftovers[:3]),
            ", ..." if len(leftovers) > 3 else "",
        )


def _plan_summary(items: list[Item], moves: list[_Move], skipped: dict[str, str]) -> str:
    """One line such as ``3 to rename, 1 unchanged, 1 skipped.``"""
    unchanged = sum(1 for item in items if item.status == UNCHANGED)
    unchanged += sum(
        1
        for item in items
        if item.status == PLANNED and item.target == item.source and item.source not in skipped
    )
    failed = sum(1 for item in items if item.status == FAILED)
    parts = [f"{len(moves)} to rename"]
    if unchanged:
        parts.append(f"{unchanged} unchanged")
    if failed:
        parts.append(f"{failed} failed in assess")
    if skipped:
        parts.append(f"{len(skipped)} skipped")
    return ", ".join(parts) + "."


def _validate(
    items: list[Item], base_dir: Path, allow_new_folders: bool
) -> tuple[list[_Move], dict[str, str]]:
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
    moves: list[_Move] = []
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
            moves.append(_Move(source=source, target=target, item=item))

    # Targets must be unique, ignoring case.
    by_target: dict[str, list[_Move]] = {}
    for move in moves:
        by_target.setdefault(move.target.casefold(), []).append(move)
    for group in by_target.values():
        if len(group) > 1:
            for move in group:
                others = ", ".join(other.source for other in group if other is not move)
                skip(move.item, f"same target as {others}")
    moves = [move for move in moves if move.item.source not in skipped]

    moves, dropped = _drop_blocked_targets(moves, base_dir)
    for move, reason in dropped:
        skip(move.item, reason)
    return moves, skipped


def _check_item(item: Item, base_dir: Path, allow_new_folders: bool) -> str | None:
    """Checks that need only this item. Returns why it must be skipped, or ``None``."""
    source = _safe_relative(item.source)
    if source is None or _is_hidden(source):
        return "source is not a visible path inside the folder"
    if _symlink_or_file_on_the_way(base_dir, source.parent):
        return "source folder is a symlink or not a folder"
    try:
        info = os.lstat(base_dir / source)
    except FileNotFoundError:
        return "source file is missing"
    except OSError as exc:
        return f"cannot read source: {exc.strerror}"
    if not stat.S_ISREG(info.st_mode):
        return "source is not a regular file"
    if info.st_size != item.size or info.st_mtime_ns != item.mtime_ns:
        return "changed since assess"

    if not item.target:
        return "no target"
    target = _safe_relative(str(item.target))
    if target is None:
        return "target is outside the folder"
    if _is_hidden(target):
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
            for name in _listdir(base_dir / parent):
                if name.casefold() == part.casefold():
                    return f"{_join(str(parent), name)}/ exists (differs only in case)"
            return None  # this folder and the ones below it will be created
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return f"{current} is a symlink or not a folder"
    return None


def _create_folders(moves: list[_Move], base_dir: Path, journal: _Journal) -> None:
    """Create the missing folders the targets need, parents first, journaling each."""
    needed: set[str] = set()
    for move in moves:
        current = PurePosixPath()
        for part in PurePosixPath(move.target).parent.parts:
            current = current / part
            if not os.path.lexists(base_dir / current):
                needed.add(str(current))
    for folder in sorted(needed, key=lambda folder: (folder.count("/"), folder)):
        try:
            os.mkdir(base_dir / folder)
        except FileExistsError:
            log.debug("folder %s/ appeared meanwhile; not ours to remove", folder)
            continue
        except OSError as exc:
            # The moves into it will fail one by one and be put back.
            log.error("cannot create folder %s/: %s", folder, _reason(exc))
            continue
        journal.write({"step": "mkdir", "path": folder})
        log.info("created folder %s/", folder)


# ---------------------------------------------------------------------------
# undo
# ---------------------------------------------------------------------------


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

    ``journal_path`` ``None`` means the newest rename journal not yet
    undone. Returns 0 (everything back; the journal is marked ``.undone``),
    1 (no or bad journal, refused confirmation) or 3 (some files could not
    be restored; the journal stays active so undo can be run again).
    """
    if journal_path is None:
        journal_path = latest_journal(state_dir)
        if journal_path is None:
            log.error("nothing to undo: no rename journal in %s", state_dir / "journal")
            return EXIT_ERROR
    try:
        header, steps = read_journal(journal_path)
    except JournalError as exc:
        log.error("%s", exc)
        return EXIT_ERROR
    if not base_dir.is_dir():
        log.error("folder not found: %s", base_dir)
        return EXIT_ERROR
    log.info("journal: %s", journal_path)
    _warn_if_other_folder(header.get("base_dir"), base_dir, "journal")

    moves, problems = _undo_moves(_net_moves(steps), base_dir)
    created_folders = [step["path"] for step in steps if step["step"] == "mkdir"]
    print(f"Undo {journal_path.name} (created {header.get('created', '?')}):", file=out)
    if moves:
        print(render_moves([(move.source, move.target) for move in moves]), file=out)
    if problems:
        print(f"{_count(problems, 'file')} cannot be restored (see the log).", file=out)
    if not moves and not created_folders:
        print("Nothing to undo.", file=out)
        return _finish_undo(journal_path, problems, out)

    question = f"Undo {_count(len(moves), 'rename')}"
    if created_folders:
        question += f" and remove {_count(len(created_folders), 'created folder')} if empty"
    stop = _confirm(question + "?", yes, out, input_fn, stdin_isatty)
    if stop is not None:
        return stop

    try:
        journal = _Journal.create(state_dir / "journal", "undo")
    except OSError as exc:
        log.error("cannot write the undo journal in %s: %s", state_dir / "journal", exc)
        return EXIT_ERROR
    try:
        journal.write_header(base_dir=base_dir, journal=str(journal_path))
        _execute(moves, base_dir, journal)
        for folder in reversed(created_folders):  # children before parents
            _remove_created_folder(folder, base_dir, journal)
    except BaseException:
        log.error("undo stopped early; run `pictonym undo` again to finish (%s)", journal.path)
        raise
    finally:
        journal.close()

    restored = sum(1 for move in moves if move.state == "done")
    problems += len(moves) - restored
    print(f"Restored {_count(restored, 'file')}.", file=out)
    print(f"Undo journal: {journal.path}", file=out)
    return _finish_undo(journal_path, problems, out)


def _finish_undo(journal_path: Path, problems: int, out: IO[str]) -> int:
    """Mark the journal undone if everything is back; otherwise say how to retry."""
    if problems:
        print(
            f"{_count(problems, 'file')} could not be restored; fix the cause (see the log) "
            "and run `pictonym undo` again.",
            file=out,
        )
        return EXIT_PARTIAL
    _mark_undone(journal_path)
    return EXIT_OK


def read_journal(path: Path) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Read a journal; returns ``(header, steps)`` or raises :class:`JournalError`.

    A damaged *last* line (a crash while writing it) is ignored with a
    warning; damage anywhere else makes the whole journal untrusted. Paths
    must be relative and stay inside the base folder.
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        raise JournalError(f"journal not found: {path}") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise JournalError(f"cannot read journal {path}: {exc}") from None
    records = []
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError("not an object")
        except ValueError:
            if number == len(lines):
                log.warning("%s: ignoring an incomplete last line", path.name)
                continue
            raise JournalError(f"{path} is damaged at line {number}") from None
        records.append(record)
    if not records or records[0].get("format") != JOURNAL_FORMAT:
        raise JournalError(f"{path} is not a Pictonym journal")
    if records[0].get("version") != JOURNAL_VERSION:
        raise JournalError(f"{path} has journal version {records[0].get('version')!r}")

    steps = records[1:]
    for step in steps:
        kind = step.get("step")
        if kind in MOVE_STEPS:
            paths = [step.get("from"), step.get("to")]
        elif kind in FOLDER_STEPS:
            paths = [step.get("path")]
        else:
            raise JournalError(f"{path}: unknown step {kind!r}")
        if any(not isinstance(p, str) or _safe_relative(p) is None for p in paths):
            raise JournalError(f"{path}: a step has a path outside the folder: {step}")
    return records[0], steps


def _net_moves(steps: list[dict[str, str]]) -> list[tuple[str, str]]:
    """Collapse move steps to ``(where it is now, where it was before)`` pairs.

    ``a -> tmp -> lake`` becomes ``("lake.jpg", "a.jpg")``; a file that was
    put back (``a -> tmp -> a``) disappears. Sorted by original path.
    """
    original_of: dict[str, str] = {}  # current path -> path before the run
    for step in steps:
        if step["step"] in MOVE_STEPS:
            original = original_of.pop(step["from"], step["from"])
            original_of[step["to"]] = original
    pairs = [(now, before) for now, before in original_of.items() if now != before]
    return sorted(pairs, key=lambda pair: pair[1])


def _undo_moves(pairs: list[tuple[str, str]], base_dir: Path) -> tuple[list[_Move], int]:
    """Turn ``(now, before)`` pairs into safe moves; returns them and the number of problems.

    A file that is gone from ``now`` while ``before`` exists is taken as
    already restored (an earlier, partial undo) and is not a problem.
    """
    moves = []
    problems = 0
    for now, before in pairs:
        problem = None
        if any(_symlink_or_file_on_the_way(base_dir, PurePosixPath(p).parent) for p in (now, before)):
            problem = "a folder on the way is now a symlink or a file"
        elif not os.path.lexists(base_dir / now):
            if os.path.lexists(base_dir / before):
                log.info("%s is already back", before)
                continue
            problem = f"{now} is no longer there"
        elif _parent(before) and not (base_dir / _parent(before)).is_dir():
            problem = f"folder {_parent(before)}/ no longer exists"
        if problem is not None:
            log.warning("cannot restore %s: %s", before, problem)
            problems += 1
            continue
        moves.append(_Move(source=now, target=before))

    moves, dropped = _drop_blocked_targets(moves, base_dir)
    for move, reason in dropped:
        log.warning("cannot restore %s from %s: %s", move.target, move.source, reason)
    return moves, problems + len(dropped)


def _remove_created_folder(folder: str, base_dir: Path, journal: _Journal) -> None:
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


def _mark_undone(journal_path: Path) -> None:
    """Rename ``x.jsonl`` to ``x.jsonl.undone`` so it is not picked again."""
    if journal_path.name.endswith(".undone"):
        return
    try:
        os.replace(journal_path, journal_path.with_name(journal_path.name + ".undone"))
    except OSError as exc:
        log.warning("cannot mark %s as undone: %s", journal_path, exc)


# ---------------------------------------------------------------------------
# The journal file
# ---------------------------------------------------------------------------


class _Journal:
    """An append-only JSON Lines file; every line is flushed and fsynced."""

    def __init__(self, path: Path, handle: IO[str], command: str, run_id: str) -> None:
        self.path = path
        self.command = command
        self.run_id = run_id
        self._handle = handle

    @classmethod
    def create(cls, folder: Path, command: str) -> _Journal:
        """Create ``folder/<command>-<timestamp>.jsonl`` (``-2``, ``-3``... if taken)."""
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        run_id = f"{stamp}-{secrets.token_hex(3)}"
        number = 1
        while True:
            name = f"{command}-{stamp}.jsonl" if number == 1 else f"{command}-{stamp}-{number}.jsonl"
            try:
                handle = (folder / name).open("x", encoding="utf-8")
            except FileExistsError:
                number += 1
                continue
            _fsync_folder(folder)
            return cls(folder / name, handle, command, run_id)

    def write_header(self, *, base_dir: Path, **extra: str) -> None:
        """Write the first line: what this journal is and where it applies."""
        self.write(
            {
                "format": JOURNAL_FORMAT,
                "version": JOURNAL_VERSION,
                "command": self.command,
                "run_id": self.run_id,
                "created": datetime.now().astimezone().isoformat(timespec="seconds"),
                "base_dir": str(base_dir.absolute()),
                **extra,
            }
        )

    def write(self, record: dict[str, Any]) -> None:
        """Append one line and force it to disk before returning."""
        # ensure_ascii keeps file names with undecodable bytes writable.
        self._handle.write(json.dumps(record, ensure_ascii=True) + "\n")
        self._handle.flush()
        os.fsync(self._handle.fileno())

    def close(self) -> None:
        self._handle.close()


def _fsync_folder(folder: Path) -> None:
    """Make a newly created file's directory entry durable (best effort)."""
    try:
        fd = os.open(folder, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _safe_relative(text: str) -> PurePosixPath | None:
    """Parse a relative POSIX path that cannot leave the base folder, or return ``None``."""
    if not text or "\x00" in text:
        return None
    path = PurePosixPath(text)
    if path.is_absolute() or not path.parts or ".." in path.parts:
        return None
    return path


def _is_hidden(path: PurePosixPath) -> bool:
    """Hidden names are refused: the scanner skips them and the state folder is one."""
    return any(part.startswith(".") for part in path.parts)


def _symlink_or_file_on_the_way(base_dir: Path, folder: PurePosixPath) -> bool:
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


def _same_file(first: Path, second: Path) -> bool:
    """True if both paths are the same file on disk (False if either is missing).

    A hard link to the source also counts; its final move then fails safely
    because the target exists, and the file is put back.
    """
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _listdir(path: Path) -> list[str]:
    try:
        return os.listdir(path)
    except OSError:
        return []


def _existing_names(
    base_dir: Path, folder: str, cache: dict[str, dict[str, list[str]]]
) -> dict[str, list[str]]:
    """Names in ``folder`` grouped by their casefolded form (listed once, then cached)."""
    if folder not in cache:
        grouped: dict[str, list[str]] = {}
        for name in _listdir(base_dir / folder if folder else base_dir):
            grouped.setdefault(name.casefold(), []).append(name)
        cache[folder] = grouped
    return cache[folder]


def _parent(relative: str) -> str:
    """Folder part of a relative path, ``""`` for the base folder."""
    parent = str(PurePosixPath(relative).parent)
    return "" if parent == "." else parent


def _join(folder: str, name: str) -> str:
    return f"{folder}/{name}" if folder and folder != "." else name


def _reason(exc: OSError) -> str:
    return exc.strerror or str(exc)


def _count(number: int, word: str) -> str:
    """``1 file``, ``3 files``."""
    return f"{number} {word}{'' if number == 1 else 's'}"


def _confirm(
    question: str,
    yes: bool,
    out: IO[str],
    input_fn: Callable[[str], str],
    stdin_isatty: bool | None,
) -> int | None:
    """Ask ``question [y/N]``. Returns ``None`` to go ahead, or the exit code to stop with."""
    if yes:
        return None
    if stdin_isatty is None:
        stdin_isatty = sys.stdin is not None and sys.stdin.isatty()
    if not stdin_isatty:
        log.error("cannot ask for confirmation because input is not a terminal; add --yes to go ahead")
        return EXIT_ERROR
    out.flush()
    try:
        answer = input_fn(f"{question} [y/N] ")
    except EOFError:
        answer = ""
    if answer.strip().lower() in ("y", "yes"):
        return None
    print("Cancelled; nothing was changed.", file=out)
    return EXIT_OK


def _warn_if_other_folder(recorded: str | None, base_dir: Path, what: str) -> None:
    """Warn when a plan or journal was made for another folder; carry on with ``base_dir``."""
    if not recorded:
        return
    try:
        same = os.path.samefile(recorded, base_dir)
    except OSError:
        same = False
    if not same:
        log.warning(
            "the %s was made for %s; applying it to %s (paths are relative and files are re-checked)",
            what,
            recorded,
            base_dir,
        )
