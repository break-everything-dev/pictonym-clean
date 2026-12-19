"""``rename``: applying a plan to disk.

:func:`run_rename` is the command. It finds the plan (:func:`latest_plan`:
the newest plan made for this folder, so several folders can share one
``--state-dir``), refuses a plan made for another folder or one already
applied, checks every item against the disk (:mod:`.validate`), shows the
table and asks. Then it:

1. writes the journal's intent lines (:mod:`.journal`) before any file moves;
2. creates the folders the plan needs;
3. moves the files in two phases (:mod:`.moves`), journaling each step.

Ctrl+C during the moves is held until the current step is done; then every
file already moved is put back (:func:`.undo.restore_files`) and the
command exits with code 130.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import IO, Any

from .console import command_line, confirm, plural
from .constants import EXIT_ERROR, EXIT_INTERRUPTED, EXIT_OK, EXIT_PARTIAL
from .journal import TMP_PREFIX, Intent, Journal, JournalError, journal_of_plan, mark_undone, read_journal
from .moves import InterruptGuard, Move, execute, run_leftovers
from .paths import join_path, listdir, newest_first, os_error_text, parent_folder, safe_relative, same_folder
from .plan import FAILED, PLANNED, UNCHANGED, Item, PlanError, load_plan
from .scanner import scan
from .table import render_table
from .undo import restore_files
from .validate import CHANGED, MISSING, validate_plan

log = logging.getLogger(__name__)


def latest_plan(state_dir: Path, base_dir: Path | None = None) -> Path | None:
    """The newest ``plans/plan-*.json`` in ``state_dir`` (by name), or ``None``.

    With ``base_dir``, only plans made for that folder count, so several
    folders can share one ``--state-dir``. A plan that cannot be read is
    returned anyway, so the caller reports it instead of quietly using an
    older one.
    """
    for path in newest_first((state_dir / "plans").glob("plan-*.json")):
        if base_dir is None:
            return path
        recorded = _plan_base_dir(path)
        if recorded is None or same_folder(recorded, base_dir):
            return path
    return None


def _plan_base_dir(path: Path) -> str | None:
    try:
        return str(json.loads(path.read_text(encoding="utf-8"))["base_dir"])
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError):
        return None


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
    assess_command = command_line("assess", base_dir, state_dir)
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
    if not same_folder(plan.base_dir, base_dir):
        log.error(
            "the plan %s was made for %s, not for %s; run `%s` to make a plan for this folder",
            plan_path,
            plan.base_dir,
            base_dir,
            assess_command,
        )
        return EXIT_ERROR
    log.info("plan: %s", plan_path)

    applied = journal_of_plan(state_dir, plan_path, base_dir)
    if applied is not None:
        journal_path, header = applied
        try:
            earlier_intents = read_journal(journal_path).intents
        except JournalError as exc:
            log.error("%s", exc)
            return EXIT_ERROR
        if run_leftovers(base_dir, earlier_intents, str(header.get("run_id", ""))):
            log.error(
                "an earlier rename with this plan was interrupted (journal %s); run `%s` first",
                journal_path,
                command_line("undo", base_dir, state_dir),
            )
            return EXIT_ERROR
        print(
            f"This plan was already applied at {header.get('created', '?')} (journal {journal_path}).",
            file=out,
        )
        return EXIT_OK

    _warn_about_leftovers(plan.items, base_dir)
    allow_new_folders = plan.settings.get("allow_new_folders") is True
    moves, skipped = validate_plan(plan.items, base_dir, allow_new_folders)

    print(render_table(plan.items, skipped=skipped), file=out)
    counts = _Counts.of(plan.items, moves, skipped)
    print(counts.before_line(), file=out)
    changed = sum(1 for reason in skipped.values() if reason in (CHANGED, MISSING))
    if changed:
        print(
            f"{plural(changed, 'image')} changed or missing since assess; run `{assess_command}` "
            "again to include them (cached answers make it quick).",
            file=out,
        )
    new_images = _images_not_in_plan(plan.items, plan.settings, base_dir, state_dir)
    if new_images:
        print(
            f"{plural(new_images, 'image')} in the folder {'is' if new_images == 1 else 'are'} not in this "
            f"plan (added since assess); run `{assess_command}` to include them.",
            file=out,
        )
    partial = EXIT_PARTIAL if skipped else EXIT_OK
    if not moves:
        print("Nothing to rename.", file=out)
        return partial
    if dry_run:
        print(f"Dry run: {plural(len(moves), 'file')} would be renamed; nothing was changed.", file=out)
        return partial

    stop = confirm(f"Rename {plural(len(moves), 'file')}?", yes, out, input_fn, stdin_isatty)
    if stop is not None:
        return stop

    run_id = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    intents = []
    for index, move in enumerate(moves):
        temp_name = f"{TMP_PREFIX}{run_id}-{index}{PurePosixPath(move.source).suffix}"
        move.temp = join_path(parent_folder(move.source), temp_name)
        try:
            info = os.lstat(base_dir / move.source)
        except OSError as exc:  # gone since the check a moment ago
            move.state, move.error = "failed", os_error_text(exc)
            log.error("cannot move %s: %s", move.source, move.error)
            continue
        sha256 = move.item.sha256 if move.item else ""
        move.intent = Intent(move.source, move.temp, move.target, info.st_size, info.st_mtime_ns, sha256)
        intents.append(move.intent)
    try:
        journal = Journal.create(state_dir / "journal", "rename", run_id)
    except OSError as exc:
        log.error("cannot write the rename journal in %s: %s", state_dir / "journal", exc)
        return EXIT_ERROR

    created: list[str] = []
    with InterruptGuard() as guard:
        try:
            journal.write_header(base_dir=base_dir, plan=str(plan_path.resolve()))
            journal.write_all([intent.to_json() for intent in intents])
            guard.check()
            ready = [move for move in moves if move.state == "pending"]
            _create_folders(ready, base_dir, journal, guard, created)
            execute(ready, base_dir, journal, guard)
        except KeyboardInterrupt:
            return _roll_back(intents, created, base_dir, state_dir, journal)
        except BaseException:
            log.error(
                "rename stopped early; `%s` puts back what was moved (journal %s)",
                command_line("undo", base_dir, state_dir),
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
    print(f"To reverse: {command_line('undo', base_dir, state_dir)}", file=out)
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
    def of(cls, items: list[Item], moves: list[Move], skipped: dict[str, str]) -> _Counts:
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

    def record_run(self, moves: list[Move]) -> None:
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


def _warn_about_leftovers(items: list[Item], base_dir: Path) -> None:
    """Warn if an earlier, interrupted rename left temporary files where this one works."""
    folders = set()
    for item in items:
        if item.status != PLANNED:
            continue
        for path in (item.source, item.target):
            relative = safe_relative(path) if path else None
            if relative is not None:
                folders.add(parent_folder(str(relative)))
    leftovers = sorted(
        join_path(folder, name)
        for folder in folders
        for name in listdir(base_dir / folder if folder else base_dir)
        if name.startswith(TMP_PREFIX)
    )
    if leftovers:
        log.warning(
            "found %s left by an interrupted rename (%s%s); `pictonym undo` restores them, "
            "best before renaming again",
            plural(len(leftovers), "temporary file"),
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


def _create_folders(
    moves: list[Move], base_dir: Path, journal: Journal, guard: InterruptGuard, created: list[str]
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
            log.error("cannot create folder %s/: %s", folder, os_error_text(exc))
        else:
            journal.write({"step": "mkdir", "path": folder})
            created.append(folder)
            log.info("created folder %s/", folder)
        guard.check()


def _roll_back(
    intents: list[Intent], created: list[str], base_dir: Path, state_dir: Path, journal: Journal
) -> int:
    """After Ctrl+C: put every file already moved back, then report in one line."""
    log.info("interrupted: putting back the files already renamed")
    with InterruptGuard():  # a second Ctrl+C must not stop the roll-back halfway
        report = restore_files(intents, created, journal.run_id, base_dir, journal)
    journal.close()
    if report.complete and not report.changed:
        mark_undone(journal.path)
        log.warning("Interrupted: every file is back under its old name; nothing was renamed.")
    else:
        log.error(
            "Interrupted: %s could not be put back; `%s` restores them (journal %s).",
            plural(len(report.blocked) + len(report.leftovers) + len(report.changed), "file"),
            command_line("undo", base_dir, state_dir),
            journal.path,
        )
    return EXIT_INTERRUPTED
