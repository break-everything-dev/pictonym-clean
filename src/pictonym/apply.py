"""Applying a plan to disk (``rename``) and reversing it (``undo``).

These are the only two commands that move the user's files, so the rules
are strict (DESIGN "Rename" and "Undo"):

* Everything is checked again against the disk first. A problem with one
  file skips that file; it never aborts the run. A plan or journal made for
  another folder is refused.
* Nothing is ever overwritten. Files move in two phases (current name ->
  temporary name in its own folder -> new name), so swaps (``a <-> b``),
  cycles and chains are safe. A file whose second step fails goes back to
  its old name.
* Before the first move, the journal gets one *intent* line per file: its
  source, temporary and target names plus its size, modification time and
  SHA-256. Whatever happens later (Ctrl+C, a crash, ``kill -9``), every file
  is under one of those three names, and ``undo`` finds it there.
* Ctrl+C is held back while a file moves and its journal line is written,
  so the two always happen together. Ctrl+C during ``rename`` puts every
  file already moved back, then exits with code 130.

Journal format (JSON Lines in ``STATE/journal/``), paths relative to the
base folder::

    {"format": "pictonym-journal", "version": 1, "command": "rename",
     "run_id": "...", "created": "...", "base_dir": "...", "plan": "..."}
    {"step": "intent", "source": "a.jpg", "temp": ".pictonym-tmp-<run>-0.jpg",
     "target": "lake.jpg", "size": 123, "mtime_ns": 1, "sha256": "..."}
    {"step": "mkdir", "path": "nature"}                  folder created
    {"step": "tmp",   "from": "a.jpg", "to": ".pictonym-tmp-<run>-0.jpg"}
    {"step": "final", "from": ".pictonym-tmp-<run>-0.jpg", "to": "lake.jpg"}
    {"step": "back",  "from": ".pictonym-tmp-<run>-0.jpg", "to": "a.jpg"}

``undo`` uses the intents. For each file it looks under the source,
temporary and target names. A file counts as "ours" if its size and
modification time (or, if only the time differs, its SHA-256) match the
intent; anything else there belongs to someone else and is never touched.
If two of the three names are hard links to the same file (a crash between
the two halves of a move), the extra link is removed. Files are moved back
with the same two-phase method, through the run's own temporary names, so
an interrupted undo leaves files where the next undo looks too. A file that
cannot go back because its old name is taken is moved from its temporary
name to its visible new name, never left hidden. Finally, folders the
rename created are removed if empty. Undo writes its own journal
(``undo-<timestamp>.jsonl``: the steps above plus ``unlink``, ``park`` and
``rmdir``).

The rename journal is marked done (renamed to ``*.jsonl.undone``) when every
file is back, or was skipped because the user changed or deleted it since
the rename, and no temporary file of that run is left. Otherwise it stays
active so ``undo`` can be run again after fixing the cause.

Known limits, stated honestly:

* "Never overwrite" uses ``os.link`` + ``os.unlink`` where the file system
  supports hard links: creating the link fails atomically if the target
  exists. Where it does not (FAT, exFAT, some network shares), Pictonym
  checks that the target does not exist and then calls ``os.rename``; a file
  that another program creates in the instant between those two calls could
  be replaced.
* A file is recognised by size and modification time, falling back to
  SHA-256. A different file with the same size and nanosecond modification
  time under one of the three names would be taken for ours; undo would
  then leave it where it is (it never moves a file onto another).
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shlex
import signal
import stat
import sys
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import IO, Any

from . import naming
from .constants import EXIT_ERROR, EXIT_INTERRUPTED, EXIT_OK, EXIT_PARTIAL, STATE_DIR_NAME
from .plan import FAILED, PLANNED, UNCHANGED, Item, PlanError, load_plan
from .scanner import is_image_name, scan, sha256_file
from .table import render_moves, render_table

log = logging.getLogger(__name__)

JOURNAL_FORMAT = "pictonym-journal"
JOURNAL_VERSION = 1
TMP_PREFIX = ".pictonym-tmp-"

# Journal step names (see the module docstring).
MOVE_STEPS = ("tmp", "final", "back", "park")
PATH_STEPS = ("mkdir", "rmdir", "unlink")
INTENT_STEP = "intent"

CHANGED = "changed since assess"
MISSING = "missing"

# "plan-20261219-101500.json", "rename-20261219-102000-2.jsonl" (second run in the same second)
_STAMPED_NAME = re.compile(r"^[a-z]+-(\d{8}-\d{6})(?:-(\d+))?\.")


class JournalError(Exception):
    """The journal is missing, unreadable or not a Pictonym journal."""


# ---------------------------------------------------------------------------
# Finding plans, journals and leftovers
# ---------------------------------------------------------------------------


def latest_plan(state_dir: Path, base_dir: Path | None = None) -> Path | None:
    """The newest ``plans/plan-*.json`` in ``state_dir`` (by name), or ``None``.

    With ``base_dir``, only plans made for that folder count, so several
    folders can share one ``--state-dir``. A plan that cannot be read is
    returned anyway, so the caller reports it instead of quietly using an
    older one.
    """
    for path in _newest_first((state_dir / "plans").glob("plan-*.json")):
        if base_dir is None:
            return path
        recorded = _plan_base_dir(path)
        if recorded is None or _same_folder(recorded, base_dir):
            return path
    return None


def latest_journal(state_dir: Path, base_dir: Path | None = None, *, undone: bool = False) -> Path | None:
    """The newest rename journal not yet undone (or, with ``undone``, the newest undone one).

    With ``base_dir``, only journals for that folder count. A journal whose
    header cannot be read is returned anyway, so the caller reports it.
    """
    pattern = "rename-*.jsonl.undone" if undone else "rename-*.jsonl"
    for path in _newest_first((state_dir / "journal").glob(pattern)):
        if base_dir is None:
            return path
        header = _read_header(path)
        if header is None or _same_folder(str(header.get("base_dir", "")), base_dir):
            return path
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


def _newest_first(paths: Iterable[Path]) -> list[Path]:
    """Time-stamped files, newest first. A ``-2`` added for a second run in the
    same second sorts after the plain name."""

    def order(path: Path) -> tuple[str, int]:
        match = _STAMPED_NAME.match(path.name)
        if match is None:
            return (path.name, 0)
        return (match.group(1), int(match.group(2) or 1))

    return sorted((path for path in paths if path.is_file()), key=order, reverse=True)


def _plan_base_dir(path: Path) -> str | None:
    try:
        return str(json.loads(path.read_text(encoding="utf-8"))["base_dir"])
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError):
        return None


def _read_header(path: Path) -> dict[str, Any] | None:
    """The first line of a journal, or ``None`` if it cannot be read."""
    try:
        with path.open(encoding="utf-8") as handle:
            header = json.loads(handle.readline())
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return header if isinstance(header, dict) else None


def _same_folder(recorded: str, base_dir: Path) -> bool:
    """True if ``recorded`` (from a plan or journal) is the folder ``base_dir``."""
    try:
        return bool(recorded) and os.path.samefile(recorded, base_dir)
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Moving files safely (shared by rename and undo)
# ---------------------------------------------------------------------------


@dataclass
class _Intent:
    """One file a rename means to move, as written to the journal before any move."""

    source: str
    temp: str
    target: str
    size: int
    mtime_ns: int
    sha256: str = ""

    def to_json(self) -> dict[str, Any]:
        return {"step": INTENT_STEP, **self.__dict__}


@dataclass(eq=False)  # compared by identity, so moves can go in sets
class _Move:
    """One file to move: ``source`` -> ``temp`` -> ``target`` (relative POSIX paths)."""

    source: str
    target: str
    temp: str = ""
    item: Item | None = None  # the plan item (rename only)
    intent: _Intent | None = None
    # pending -> tmp -> done; or failed (never moved), back (put back), stuck (left at temp)
    state: str = "pending"
    error: str = ""


class _InterruptGuard:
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

    def __enter__(self) -> _InterruptGuard:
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


def _drop_blocked_targets(
    moves: list[_Move], base_dir: Path, *, by_stem: bool
) -> tuple[list[_Move], list[tuple[_Move, str]]]:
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
    dropped: list[tuple[_Move, str]] = []
    while True:
        moving = {move.source for move in moves}
        blocked = []
        for move in moves:
            folder = _parent(move.target)
            if folder not in indexes:
                indexes[folder] = _FolderIndex(_listdir(base_dir / folder if folder else base_dir))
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
        self, move: _Move, folder: str, base_dir: Path, moving: set[str], by_stem: bool
    ) -> str | None:
        """Why ``move.target`` is taken, or ``None`` if it is free."""
        name = PurePosixPath(move.target).name
        found = [(existing, "already exists") for existing in self.by_name.get(name.casefold(), [])]
        if by_stem and is_image_name(name):
            stem_key = naming.name_key(PurePosixPath(name).stem)
            found += [(existing, "has the same name") for existing in self.by_stem.get(stem_key, [])]
        for existing, problem in found:
            relative = _join(folder, existing)
            if relative not in moving and not _same_entry(base_dir / relative, base_dir / move.source):
                return f"{relative} {problem}"
        return None


def _execute(moves: list[_Move], base_dir: Path, journal: _Journal, guard: _InterruptGuard) -> None:
    """Move every file in two phases, journaling each completed step.

    Phase 1 moves each source to its temporary name (``move.temp``, in the
    source's folder); phase 2 moves each temporary file to its target. A
    move that fails in phase 2 is put back. A move whose source already is
    its temporary name skips phase 1. The outcome is in each move's
    ``state``. ``guard.check()`` runs only between whole steps.
    """
    for move in moves:
        if move.source == move.temp:
            move.state = "tmp"
            continue
        try:
            _move_no_replace(base_dir / move.source, base_dir / move.temp)
        except OSError as exc:
            move.state, move.error = "failed", _reason(exc)
            log.error("cannot move %s: %s", move.source, move.error)
        else:
            journal.write({"step": "tmp", "from": move.source, "to": move.temp})
            move.state = "tmp"
            log.debug("%s -> %s", move.source, move.temp)
        guard.check()

    for move in moves:
        if move.state != "tmp":
            continue
        try:
            _move_no_replace(base_dir / move.temp, base_dir / move.target)
        except OSError as exc:
            move.error = "target appeared meanwhile" if isinstance(exc, FileExistsError) else _reason(exc)
            log.error("cannot move %s to %s: %s", move.source, move.target, move.error)
            _put_back(move, base_dir, journal)
        else:
            journal.write({"step": "final", "from": move.temp, "to": move.target})
            move.state = "done"
            log.info("%s -> %s", move.source, move.target)
        guard.check()


def _put_back(move: _Move, base_dir: Path, journal: _Journal) -> None:
    """Return a file whose final step failed to where it was, if that is still free."""
    if move.source == move.temp:
        move.state = "stuck"
        return
    try:
        _move_no_replace(base_dir / move.temp, base_dir / move.source)
    except OSError as exc:
        move.state = "stuck"
        log.error("cannot put %s back (%s); it is at %s", move.source, _reason(exc), move.temp)
        return
    journal.write({"step": "back", "from": move.temp, "to": move.source})
    move.state = "back"
    log.info("%s stays as it was", move.source)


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

    ``plan_path`` ``None`` means the newest plan for ``base_dir`` in
    ``state_dir``. Returns the exit code: 0 all done (or the plan was
    already applied), 1 nothing could be done (no or bad plan, a plan for
    another folder, no terminal to confirm on), 3 finished but some items
    were skipped or failed, 130 interrupted (after putting files back).
    Items that already failed in ``assess`` do not change the exit code.
    """
    assess_command = _command("assess", base_dir, state_dir)
    if plan_path is None:
        plan_path = latest_plan(state_dir, base_dir)
        if plan_path is None:
            elsewhere = " (the plans there are for other folders)" if latest_plan(state_dir) else ""
            log.error(
                "no plan found for %s in %s%s; run `%s` first",
                base_dir,
                state_dir / "plans",
                elsewhere,
                assess_command,
            )
            return EXIT_ERROR
    try:
        plan = load_plan(plan_path)
    except PlanError as exc:
        log.error("%s", exc)
        return EXIT_ERROR
    if not base_dir.is_dir():
        log.error("folder not found: %s", base_dir)
        return EXIT_ERROR
    if not _same_folder(plan.base_dir, base_dir):
        log.error(
            "the plan %s was made for %s, not for %s; run `%s` to make a plan for this folder",
            plan_path,
            plan.base_dir,
            base_dir,
            assess_command,
        )
        return EXIT_ERROR
    log.info("plan: %s", plan_path)

    applied = _journal_of_plan(state_dir, plan_path, base_dir)
    if applied is not None:
        journal_path, header = applied
        try:
            earlier_intents = read_journal(journal_path).intents
        except JournalError as exc:
            log.error("%s", exc)
            return EXIT_ERROR
        if _run_leftovers(base_dir, earlier_intents, str(header.get("run_id", ""))):
            log.error(
                "an earlier rename with this plan was interrupted (journal %s); run `%s` first",
                journal_path,
                _command("undo", base_dir, state_dir),
            )
            return EXIT_ERROR
        print(
            f"This plan was already applied at {header.get('created', '?')} (journal {journal_path}).",
            file=out,
        )
        return EXIT_OK

    _warn_about_leftovers(plan.items, base_dir)
    allow_new_folders = plan.settings.get("allow_new_folders") is True
    moves, skipped = _validate(plan.items, base_dir, allow_new_folders)

    print(render_table(plan.items, skipped=skipped), file=out)
    counts = _Counts.of(plan.items, moves, skipped)
    print(counts.before_line(), file=out)
    changed = sum(1 for reason in skipped.values() if reason in (CHANGED, MISSING))
    if changed:
        print(
            f"{_count(changed, 'image')} changed or missing since assess; run `{assess_command}` "
            "again to include them (cached answers make it quick).",
            file=out,
        )
    new_images = _images_not_in_plan(plan.items, plan.settings, base_dir, state_dir)
    if new_images:
        print(
            f"{_count(new_images, 'image')} in the folder {'is' if new_images == 1 else 'are'} not in this "
            f"plan (added since assess); run `{assess_command}` to include them.",
            file=out,
        )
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

    run_id = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    intents = []
    for index, move in enumerate(moves):
        temp_name = f"{TMP_PREFIX}{run_id}-{index}{PurePosixPath(move.source).suffix}"
        move.temp = _join(_parent(move.source), temp_name)
        try:
            info = os.lstat(base_dir / move.source)
        except OSError as exc:  # gone since the check a moment ago
            move.state, move.error = "failed", _reason(exc)
            log.error("cannot move %s: %s", move.source, move.error)
            continue
        sha256 = move.item.sha256 if move.item else ""
        move.intent = _Intent(move.source, move.temp, move.target, info.st_size, info.st_mtime_ns, sha256)
        intents.append(move.intent)
    try:
        journal = _Journal.create(state_dir / "journal", "rename", run_id)
    except OSError as exc:
        log.error("cannot write the rename journal in %s: %s", state_dir / "journal", exc)
        return EXIT_ERROR

    created: list[str] = []
    with _InterruptGuard() as guard:
        try:
            journal.write_header(base_dir=base_dir, plan=str(plan_path.resolve()))
            journal.write_all([intent.to_json() for intent in intents])
            guard.check()
            ready = [move for move in moves if move.state == "pending"]
            _create_folders(ready, base_dir, journal, guard, created)
            _execute(ready, base_dir, journal, guard)
        except KeyboardInterrupt:
            return _roll_back(intents, created, base_dir, state_dir, journal)
        except BaseException:
            log.error(
                "rename stopped early; `%s` puts back what was moved (journal %s)",
                _command("undo", base_dir, state_dir),
                journal.path,
            )
            raise
        finally:
            journal.close()

    counts.record_run(moves)
    print(counts.after_line(), file=out)
    for move in moves:
        if move.state == "stuck":
            print(f"  {move.source} is still at {move.temp}; `pictonym undo` puts it back.", file=out)
    print(f"Journal: {journal.path}", file=out)
    print(f"To reverse: {_command('undo', base_dir, state_dir)}", file=out)
    return EXIT_PARTIAL if (counts.failed_now or skipped) else EXIT_OK


@dataclass
class _Counts:
    """What happened to the plan's items. The numbers always add up to the item count."""

    total: int
    to_rename: int
    unchanged: int
    skipped: int
    failed_in_assess: int
    renamed: int = 0
    failed_now: int = 0

    @classmethod
    def of(cls, items: list[Item], moves: list[_Move], skipped: dict[str, str]) -> _Counts:
        planned = [item for item in items if item.status == PLANNED]
        skipped_count = sum(1 for item in planned if item.source in skipped)
        return cls(
            total=len(items),
            to_rename=len(moves),
            unchanged=sum(1 for item in items if item.status == UNCHANGED)
            + len(planned)
            - skipped_count
            - len(moves),
            skipped=skipped_count,
            failed_in_assess=sum(1 for item in items if item.status == FAILED),
        )

    def record_run(self, moves: list[_Move]) -> None:
        self.renamed = sum(1 for move in moves if move.state == "done")
        self.failed_now = len(moves) - self.renamed

    def before_line(self) -> str:
        return (
            f"{self.to_rename} to rename, {self.unchanged} unchanged, {self.skipped} skipped, "
            f"{self.failed_in_assess} failed in assess ({self.total} in the plan)."
        )

    def after_line(self) -> str:
        return (
            f"{self.renamed} renamed, {self.unchanged} unchanged, {self.skipped} skipped, "
            f"{self.failed_in_assess + self.failed_now} failed ({self.total} in the plan)."
        )


def _journal_of_plan(state_dir: Path, plan_path: Path, base_dir: Path) -> tuple[Path, dict[str, Any]] | None:
    """The active (not undone) journal of an earlier rename with this plan, if any."""
    wanted = str(plan_path.resolve())
    for path in _newest_first((state_dir / "journal").glob("rename-*.jsonl")):
        header = _read_header(path)
        if (
            header
            and header.get("plan") == wanted
            and _same_folder(str(header.get("base_dir", "")), base_dir)
        ):
            return path, header
    return None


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


def _images_not_in_plan(items: list[Item], settings: dict[str, Any], base_dir: Path, state_dir: Path) -> int:
    """How many images in the folder the plan does not know about (added since assess)."""
    try:
        found = scan(base_dir, recursive=settings.get("recursive") is True, state_dir=state_dir)
    except OSError as exc:
        log.debug("cannot scan %s for new images: %s", base_dir, exc)
        return 0
    known = {item.source for item in items}
    return sum(1 for image in found if image.relpath not in known)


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

    # Two targets in one folder must not share a name: image stems must
    # differ (``lake.jpg`` and ``lake.png`` clash), other names must differ
    # ignoring case.
    by_name: dict[tuple[str, str], list[_Move]] = {}
    for move in moves:
        by_name.setdefault(_name_key(move.target), []).append(move)
    for group in by_name.values():
        if len(group) > 1:
            for move in group:
                others = ", ".join(other.source for other in group if other is not move)
                skip(move.item, f"same name as {others}")
    moves = [move for move in moves if move.item.source not in skipped]

    moves, dropped = _drop_blocked_targets(moves, base_dir, by_stem=True)
    for move, reason in dropped:
        skip(move.item, reason)
    return moves, skipped


def _name_key(target: str) -> tuple[str, str]:
    """What two targets in one folder must not share (see :func:`_validate`)."""
    path = PurePosixPath(target)
    folder = _parent(target).casefold()
    if is_image_name(path.name):
        return folder, "stem:" + naming.name_key(path.stem)
    return folder, "name:" + path.name.casefold()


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
        return MISSING
    except OSError as exc:
        return f"cannot read source: {exc.strerror}"
    if not stat.S_ISREG(info.st_mode):
        return "source is not a regular file"
    if info.st_size != item.size:
        return CHANGED
    if info.st_mtime_ns != item.mtime_ns:
        # Only the time changed (touch, a sync tool): same content is fine.
        if not item.sha256 or _sha256_or_none(base_dir / source) != item.sha256:
            return CHANGED
        log.debug("%s: modification time changed, content did not", item.source)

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


def _create_folders(
    moves: list[_Move], base_dir: Path, journal: _Journal, guard: _InterruptGuard, created: list[str]
) -> None:
    """Create the missing folders the targets need, parents first; append each to ``created``."""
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
        except OSError as exc:
            # The moves into it will fail one by one and be put back.
            log.error("cannot create folder %s/: %s", folder, _reason(exc))
        else:
            journal.write({"step": "mkdir", "path": folder})
            created.append(folder)
            log.info("created folder %s/", folder)
        guard.check()


def _roll_back(
    intents: list[_Intent], created: list[str], base_dir: Path, state_dir: Path, journal: _Journal
) -> int:
    """After Ctrl+C: put every file already moved back, then report in one line."""
    log.info("interrupted: putting back the files already renamed")
    with _InterruptGuard():  # a second Ctrl+C must not stop the roll-back halfway
        report = _undo_intents(intents, created, journal.run_id, base_dir, journal)
    journal.close()
    if report.complete and not report.changed:
        _mark_undone(journal.path)
        log.warning("Interrupted: every file is back under its old name; nothing was renamed.")
    else:
        log.error(
            "Interrupted: %s could not be put back; `%s` restores them (journal %s).",
            _count(len(report.blocked) + len(report.leftovers) + len(report.changed), "file"),
            _command("undo", base_dir, state_dir),
            journal.path,
        )
    return EXIT_INTERRUPTED


# ---------------------------------------------------------------------------
# undo
# ---------------------------------------------------------------------------


@dataclass
class _JournalData:
    header: dict[str, Any]
    intents: list[_Intent]
    created_folders: list[str]


@dataclass
class _UndoReport:
    """What an undo did; see :func:`_undo_intents`."""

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
        journal_path = latest_journal(state_dir, base_dir)
        if journal_path is None:
            last = latest_journal(state_dir, base_dir, undone=True)
            if last is not None:
                header = _read_header(last) or {}
                print(f"Already undone: the last rename ({header.get('created', '?')}) was undone.", file=out)
            else:
                print(f"Nothing to undo in {base_dir}.", file=out)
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
    if not _same_folder(str(data.header.get("base_dir", "")), base_dir):
        log.error(
            "the journal %s is for %s, not for %s; undo it with that folder",
            journal_path,
            data.header.get("base_dir"),
            base_dir,
        )
        return EXIT_ERROR
    log.info("journal: %s", journal_path)
    run_id = str(data.header.get("run_id", ""))

    pairs, changed = _preview_undo(data.intents, base_dir)
    print(f"Undo {journal_path.name} (renamed {data.header.get('created', '?')}):", file=out)
    if pairs:
        print(render_moves(pairs), file=out)
        stop = _confirm(f"Undo {_count(len(pairs), 'rename')}?", yes, out, input_fn, stdin_isatty)
        if stop is not None:
            return stop
    elif not changed:
        print("Nothing to undo: every file is already back.", file=out)

    try:
        journal = _Journal.create(state_dir / "journal", "undo")
    except OSError as exc:
        log.error("cannot write the undo journal in %s: %s", state_dir / "journal", exc)
        return EXIT_ERROR
    with _InterruptGuard() as guard:
        try:
            journal.write_header(base_dir=base_dir, journal=str(journal_path))
            report = _undo_intents(data.intents, data.created_folders, run_id, base_dir, journal, guard)
        except KeyboardInterrupt:
            log.warning("Interrupted. Run `%s` again to finish.", _command("undo", base_dir, state_dir))
            return EXIT_INTERRUPTED
        finally:
            journal.close()

    if report.restored:
        print(f"Restored {_count(report.restored, 'file')}.", file=out)
    if report.leftovers:
        print(f"Still hidden: {', '.join(report.leftovers)}.", file=out)
    if not report.complete:
        problems = len(report.blocked) + len(report.leftovers)
        print(
            f"{_count(problems, 'file')} could not be restored; fix the cause (see the log) "
            f"and run `{_command('undo', base_dir, state_dir)}` again.",
            file=out,
        )
        return EXIT_PARTIAL
    _mark_undone(journal_path)
    if report.changed:
        print(
            f"Partly undone: {_count(len(report.changed), 'file')} had changed or been deleted since "
            "the rename and were left alone.",
            file=out,
        )
        return EXIT_PARTIAL
    return EXIT_OK


def read_journal(path: Path) -> _JournalData:
    """Read a journal, or raise :class:`JournalError` with a readable reason.

    A damaged *last* line (a crash while writing it) is ignored with a
    warning; damage anywhere else makes the whole journal untrusted. Every
    path must be relative and stay inside the base folder.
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

    data = _JournalData(header=records[0], intents=[], created_folders=[])
    for step in records[1:]:
        kind = step.get("step")
        try:
            if kind == INTENT_STEP:
                intent = _Intent(
                    source=step["source"],
                    temp=step["temp"],
                    target=step["target"],
                    size=int(step["size"]),
                    mtime_ns=int(step["mtime_ns"]),
                    sha256=str(step.get("sha256") or ""),
                )
                paths = [intent.source, intent.temp, intent.target]
                if not PurePosixPath(str(intent.temp)).name.startswith(TMP_PREFIX):
                    raise ValueError("bad temporary name")
                data.intents.append(intent)
            elif kind in MOVE_STEPS:
                paths = [step["from"], step["to"]]
            elif kind in PATH_STEPS:
                paths = [step["path"]]
                if kind == "mkdir":
                    data.created_folders.append(step["path"])
            else:
                raise ValueError(f"unknown step {kind!r}")
        except (KeyError, TypeError, ValueError) as exc:
            raise JournalError(f"{path} has a damaged line ({exc}): {step}") from None
        if any(not isinstance(p, str) or _safe_relative(p) is None for p in paths):
            raise JournalError(f"{path} has a path outside the folder: {step}")
    return data


def _preview_undo(intents: list[_Intent], base_dir: Path) -> tuple[list[tuple[str, str]], list[str]]:
    """Read-only look at what undo would do: ``(now, before)`` pairs and changed files."""
    pairs, changed = [], []
    listings = _Listings(base_dir)
    for intent in intents:
        if _ours(base_dir, intent.source, intent, listings):
            continue
        current = next(
            (name for name in (intent.target, intent.temp) if _ours(base_dir, name, intent, listings)), None
        )
        if current is None:
            changed.append(intent.source)
        else:
            pairs.append((current, intent.source))
    return sorted(pairs, key=lambda pair: pair[1]), changed


def _undo_intents(
    intents: list[_Intent],
    created_folders: list[str],
    run_id: str,
    base_dir: Path,
    journal: _Journal,
    guard: _InterruptGuard | None = None,
) -> _UndoReport:
    """Put every file of a rename back under its source name, as far as possible.

    Used by ``undo`` and by the roll-back after Ctrl+C. See the module
    docstring for the method. Never overwrites; never moves a file that is
    not recognised as the one the rename moved.
    """
    guard = guard or _InterruptGuard()
    report = _UndoReport()
    listings = _Listings(base_dir)

    # 1. Remove extra hard links left by a crash between link() and unlink().
    for intent in intents:
        _drop_extra_links(intent, base_dir, listings, journal)

    # 2. Find each file and decide what to do with it.
    moves: list[_Move] = []
    for intent in intents:
        if _ours(base_dir, intent.source, intent, listings):
            report.already_back += 1
            continue
        current = next(
            (name for name in (intent.target, intent.temp) if _ours(base_dir, name, intent, listings)), None
        )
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
        moves.append(_Move(source=current, target=intent.source, temp=intent.temp, intent=intent))

    moves, dropped = _drop_blocked_targets(moves, base_dir, by_stem=False)
    for move, reason in dropped:
        log.warning("cannot restore %s from %s: %s", move.target, move.source, reason)
        report.blocked.append(move.target)

    # 3. Move them back, two-phase, through the run's own temporary names.
    _execute(moves, base_dir, journal, guard)
    report.restored = sum(1 for move in moves if move.state == "done")
    report.blocked.extend(move.target for move in moves if move.state != "done")

    # 4. A file that could not go back must not stay hidden: give it its new name again.
    after = _Listings(base_dir)
    for intent in intents:
        if not _ours(base_dir, intent.temp, intent, after) or os.path.lexists(base_dir / intent.target):
            continue
        try:
            _move_no_replace(base_dir / intent.temp, base_dir / intent.target)
        except OSError as exc:
            log.error("cannot move %s to %s: %s", intent.temp, intent.target, _reason(exc))
        else:
            journal.write({"step": "park", "from": intent.temp, "to": intent.target})
            log.info("%s stays as %s", intent.source, intent.target)

    # 5. Remove the folders the rename created, if they are empty.
    for folder in reversed(created_folders):
        _remove_created_folder(folder, base_dir, journal)

    report.leftovers = _run_leftovers(base_dir, intents, run_id)
    for leftover in report.leftovers:
        log.warning("temporary file %s is still there", leftover)
    return report


def _drop_extra_links(intent: _Intent, base_dir: Path, listings: _Listings, journal: _Journal) -> None:
    """If two of a file's three names are hard links to it, remove the extra one.

    The name kept is the first of source, temporary, target. A name only
    counts if the folder lists it with exactly that spelling, and a link is
    only removed while the file has more than one, so on a case-insensitive
    file system two spellings of one entry are never mistaken for two links.
    """
    kept: list[tuple[str, os.stat_result]] = []
    for name in (intent.source, intent.temp, intent.target):
        info = listings.lstat(name)
        if info is None or not stat.S_ISREG(info.st_mode):
            continue
        twin = next((other for other, other_info in kept if _same_inode(info, other_info)), None)
        if twin is not None and info.st_nlink > 1:
            try:
                os.unlink(base_dir / name)
            except OSError as exc:
                log.warning("cannot remove the extra link %s: %s", name, _reason(exc))
                continue
            listings.forget(name)
            journal.write({"step": "unlink", "path": name, "same_as": twin})
            log.info("removed %s, an extra link to %s left by an interrupted run", name, twin)
            continue
        kept.append((name, info))


def _restore_problem(intent: _Intent, current: str, base_dir: Path) -> str | None:
    """Why the file at ``current`` cannot be moved back to ``intent.source``, or ``None``."""
    for relative in (intent.source, current):
        if _symlink_or_file_on_the_way(base_dir, PurePosixPath(relative).parent):
            return f"the folder of {relative} is now a symlink or a file"
    folder = _parent(intent.source)
    if folder and not (base_dir / folder).is_dir():
        return f"folder {folder}/ no longer exists"
    return None


def _ours(base_dir: Path, relative: str, intent: _Intent, listings: _Listings) -> bool:
    """Is the file at ``relative`` the one the intent moved (size and time, or content)?"""
    info = listings.lstat(relative)
    if info is None or not stat.S_ISREG(info.st_mode) or info.st_size != intent.size:
        return False
    if info.st_mtime_ns == intent.mtime_ns:
        return True
    return bool(intent.sha256) and _sha256_or_none(base_dir / relative) == intent.sha256


def _run_leftovers(base_dir: Path, intents: list[_Intent], run_id: str) -> list[str]:
    """Temporary files of run ``run_id`` that are still on disk."""
    if not run_id:
        return []
    prefix = f"{TMP_PREFIX}{run_id}-"
    folders = {_parent(intent.temp) for intent in intents}
    return sorted(
        _join(folder, name)
        for folder in folders
        for name in _listdir(base_dir / folder if folder else base_dir)
        if name.startswith(prefix)
    )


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


class _Listings:
    """Exact names per folder, listed once, for "is this name really there?" checks.

    On a case-insensitive file system ``lstat("Foo.JPG")`` also finds
    ``foo.jpg``; going by the folder listing tells the two apart.
    """

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self._names: dict[str, set[str]] = {}

    def lstat(self, relative: str) -> os.stat_result | None:
        """``os.lstat`` of the entry with exactly this name, or ``None``."""
        folder, name = _parent(relative), PurePosixPath(relative).name
        if folder not in self._names:
            self._names[folder] = set(_listdir(self.base_dir / folder if folder else self.base_dir))
        if name not in self._names[folder]:
            return None
        try:
            return os.lstat(self.base_dir / relative)
        except OSError:
            return None

    def forget(self, relative: str) -> None:
        self._names.get(_parent(relative), set()).discard(PurePosixPath(relative).name)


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
    def create(cls, folder: Path, command: str, run_id: str | None = None) -> _Journal:
        """Create ``folder/<command>-<timestamp>.jsonl`` (``-2``, ``-3``... if taken)."""
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        run_id = run_id or f"{stamp}-{secrets.token_hex(3)}"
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
        self.write_all([record])

    def write_all(self, records: list[dict[str, Any]]) -> None:
        """Append several lines and force them to disk once."""
        if self._handle.closed:
            return
        for record in records:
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


def _command(verb: str, base_dir: Path, state_dir: Path) -> str:
    """The exact command to run next, with ``--state-dir`` when it is not the default."""
    words = ["pictonym", verb, str(base_dir)]
    if Path(state_dir).resolve() != (Path(base_dir) / STATE_DIR_NAME).resolve():
        words += ["--state-dir", str(state_dir)]
    return shlex.join(words)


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


def _same_inode(first: os.stat_result, second: os.stat_result) -> bool:
    return (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


def _same_entry(first: Path, second: Path) -> bool:
    """True if both paths name the same directory entry (not following symlinks).

    On a case-insensitive file system ``foo.jpg`` and ``Foo.JPG`` are one
    entry. Two hard links share an inode too, but they are two entries; they
    are told apart by the link count, unless the names differ only in case.
    """
    try:
        first_info, second_info = os.lstat(first), os.lstat(second)
    except OSError:
        return False
    if not _same_inode(first_info, second_info):
        return False
    return first_info.st_nlink == 1 or str(first).casefold() == str(second).casefold()


def _sha256_or_none(path: Path) -> str | None:
    try:
        return sha256_file(path)
    except OSError:
        return None


def _listdir(path: Path) -> list[str]:
    try:
        return os.listdir(path)
    except OSError:
        return []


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
        log.error("not a terminal: add --yes to go ahead without being asked")
        return EXIT_ERROR
    out.flush()
    try:
        answer = input_fn(f"{question} [y/N] ")
    except EOFError:
        answer = ""
    except KeyboardInterrupt:
        print("\nCancelled; nothing was changed.", file=out)
        return EXIT_INTERRUPTED
    if answer.strip().lower() in ("y", "yes"):
        return None
    print("Cancelled; nothing was changed.", file=out)
    return EXIT_OK
