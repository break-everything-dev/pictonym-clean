"""Talking to the person at the terminal during rename and undo.

Both commands ask before changing anything (:func:`confirm`); without a
terminal they need ``--yes``. Both end by printing the exact next command
(:func:`command_line`), which must work when copied, so it carries
``--state-dir`` when that is not the default.
"""

from __future__ import annotations

import logging
import shlex
import sys
from collections.abc import Callable
from pathlib import Path
from typing import IO

from .constants import EXIT_ERROR, EXIT_INTERRUPTED, EXIT_OK
from .paths import GONE, MOVED, OTHER, folder_relation, is_default_state_dir

log = logging.getLogger(__name__)


def command_line(verb: str, base_dir: Path, state_dir: Path) -> str:
    """The exact command to run next, with ``--state-dir`` when it is not the default."""
    words = ["pictonym", verb, str(base_dir)]
    if not is_default_state_dir(base_dir, state_dir):
        words += ["--state-dir", str(state_dir)]
    return shlex.join(words)


def plural(number: int, word: str) -> str:
    """``1 file``, ``3 files``."""
    return f"{number} {word}{'' if number == 1 else 's'}"


def confirm(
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


def check_folder(what: str, path: Path, recorded: str, base_dir: Path, hint: str = "") -> bool:
    """Say how a plan or journal relates to ``base_dir``; ``False`` if it is another folder's.

    See :func:`pictonym.paths.folder_relation`. A file kept in the folder's own
    ``.pictonym`` gets a note in the log; one made for a folder that no
    longer exists, a warning; one made for another existing folder is refused.
    """
    relation = folder_relation(recorded, base_dir, path)
    if relation == OTHER:
        log.error("the %s %s is for %s, not for %s%s", what, path, recorded, base_dir, hint)
        return False
    if relation == MOVED:
        log.info(
            "the %s was made for %s; it is kept in %s, so it belongs there (moved or renamed)",
            what,
            recorded,
            base_dir,
        )
    elif relation == GONE:
        log.warning(
            "the %s was made for %s, which no longer exists; using it for %s (every file is checked first)",
            what,
            recorded,
            base_dir,
        )
    return True
