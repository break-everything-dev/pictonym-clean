"""Which plan ``rename`` applies, and how much of it earlier runs already did.

* :func:`latest_plan` / :func:`find_plan`: the newest plan of a folder, or
  the one given with ``--plan``. A plan made for another folder is refused;
  one kept in the folder's own ``.pictonym`` belongs to it even after the
  folder was renamed or moved (see :func:`pictonym.paths.folder_relation`).
* :class:`EarlierRuns`: the items an earlier run of the same plan already
  renamed. A plan counts as applied only when every planned item reached
  its target; otherwise ``rename`` checks and moves the rest.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .console import check_folder, command_line
from .constants import EXIT_ERROR
from .journal import JournalError, journals_of_plan, read_journal
from .locate import Listings, locate_files
from .moves import run_leftovers
from .paths import GONE, MOVED, SAME, folder_relation, newest_first
from .plan import PLANNED, Item, Plan, PlanError, load_plan

log = logging.getLogger(__name__)


def latest_plan(
    state_dir: Path, base_dir: Path | None = None, *, relations: tuple[str, ...] = (SAME, MOVED)
) -> Path | None:
    """The newest ``plans/plan-*.json`` in ``state_dir`` (by name), or ``None``.

    With ``base_dir``, only plans that belong to that folder count (see
    :func:`pictonym.paths.folder_relation`; ``relations`` says which kinds),
    so several folders can share one ``--state-dir``. A plan that cannot be
    read is returned anyway, so the caller reports it instead of quietly
    using an older one.
    """
    for path in newest_first((state_dir / "plans").glob("plan-*.json")):
        if base_dir is None:
            return path
        recorded = _plan_base_dir(path)
        if recorded is None or folder_relation(recorded, base_dir, path) in relations:
            return path
    return None


def _plan_base_dir(path: Path) -> str | None:
    try:
        return str(json.loads(path.read_text(encoding="utf-8"))["base_dir"])
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError):
        return None


def find_plan(plan_path: Path | None, base_dir: Path, state_dir: Path) -> tuple[Path, Plan] | int:
    """Load the given plan, or the newest one of this folder; an exit code if there is none to use."""
    assess_command = command_line("assess", base_dir, state_dir)
    if plan_path is None:
        plan_path = latest_plan(state_dir, base_dir)
        if plan_path is None:
            _explain_no_plan(base_dir, state_dir, assess_command)
            return EXIT_ERROR
    try:
        plan = load_plan(plan_path)
    except PlanError as exc:
        log.error("%s", exc)
        return EXIT_ERROR
    if not base_dir.is_dir():
        log.error("folder not found: %s", base_dir)
        return EXIT_ERROR
    hint = f"; run `{assess_command}` to make a plan for this folder"
    if not check_folder("plan", plan_path, plan.base_dir, base_dir, hint):
        return EXIT_ERROR
    log.info("plan: %s", plan_path)
    return plan_path, plan


def _explain_no_plan(base_dir: Path, state_dir: Path, assess_command: str) -> None:
    gone = latest_plan(state_dir, base_dir, relations=(GONE,))
    if gone is not None:
        log.error(
            "no plan found for %s in %s; the newest plan there is for %s, which no longer exists. "
            "If this is that folder, moved or renamed, run `%s --plan %s`; otherwise run `%s`",
            base_dir,
            state_dir / "plans",
            _plan_base_dir(gone),
            command_line("rename", base_dir, state_dir),
            gone,
            assess_command,
        )
        return
    elsewhere = " (the plans there are for other folders)" if latest_plan(state_dir) else ""
    log.error(
        "no plan found for %s in %s%s; run `%s` first",
        base_dir,
        state_dir / "plans",
        elsewhere,
        assess_command,
    )


@dataclass
class EarlierRuns:
    """What earlier runs of the same plan did: ``done`` maps each source they renamed to when."""

    done: dict[str, str]
    journal: Path | None = None  # the newest of those journals
    when: str = "?"
    stop: int | None = None  # an exit code if this plan must not run now

    @classmethod
    def find(cls, state_dir: Path, plan_path: Path, base_dir: Path) -> EarlierRuns:
        """An item is done if its file is at its target now (found as in :mod:`.locate`)."""
        found = cls(done={})
        for journal_path, header in journals_of_plan(state_dir, plan_path, base_dir):
            try:
                intents = read_journal(journal_path).intents
            except JournalError as exc:
                log.error("%s", exc)
                return cls(done={}, stop=EXIT_ERROR)
            if run_leftovers(base_dir, intents, str(header.get("run_id", ""))):
                log.error(
                    "an earlier rename with this plan was interrupted (journal %s); run `%s` first",
                    journal_path,
                    command_line("undo", base_dir, state_dir),
                )
                return cls(done={}, stop=EXIT_ERROR)
            if found.journal is None:
                found.journal, found.when = journal_path, str(header.get("created", "?"))
            for intent, where in zip(
                intents, locate_files(intents, base_dir, Listings(base_dir)), strict=True
            ):
                if where == intent.target:
                    found.done.setdefault(intent.source, str(header.get("created", "?")))
        return found


def needs_move(item: Item) -> bool:
    """A planned item whose target differs from its source."""
    if item.status != PLANNED or not item.target:
        return False
    return str(PurePosixPath(str(item.target))) != str(PurePosixPath(item.source))
