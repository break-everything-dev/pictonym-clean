"""Talking to the person at the terminal.

Both commands ask before changing anything (:func:`confirm`); without a
terminal they need ``--yes``. ``assess`` uses the same question before it
sends images to another computer. Rename and undo end by printing the exact next command
(:func:`command_line`), which must work when copied, so it carries
``--state-dir`` when that is not the default.
"""

from __future__ import annotations

import logging
import os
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


def is_terminal(stdin_isatty: bool | None = None) -> bool:
    """Is there someone to answer a question? (``stdin_isatty`` overrides the check, for tests.)"""
    if stdin_isatty is None:
        return sys.stdin is not None and sys.stdin.isatty()
    return stdin_isatty


def can_ask_on_stderr() -> bool:
    """Would a question on stderr be seen and answered?

    No if stdin or stderr is not a terminal (``2> log`` would hide the question
    and wait forever), or if the command runs in the background of a shell.
    """
    if not is_terminal() or sys.stderr is None or not sys.stderr.isatty():
        return False
    try:
        return os.tcgetpgrp(sys.stdin.fileno()) == os.getpgrp()
    except (AttributeError, OSError, ValueError):  # no process groups here (Windows)
        return True


def ask_on_stderr(question: str) -> str:
    """Like ``input``, but the question goes to stderr, so it shows even if stdout is redirected."""
    sys.stderr.write(question)
    sys.stderr.flush()
    return input()


def confirm(
    question: str,
    yes: bool,
    out: IO[str],
    input_fn: Callable[[str], str],
    stdin_isatty: bool | None,
    cancelled: str = "nothing was changed",
    declined: int = EXIT_OK,
) -> int | None:
    """Ask ``question [y/N]``. Returns ``None`` to go ahead, or the exit code to stop with.

    ``cancelled`` completes the message after a "no", and ``declined`` is its
    exit code.
    """
    if yes:
        return None
    if not is_terminal(stdin_isatty):
        log.error("not a terminal: add --yes to go ahead without being asked")
        return EXIT_ERROR
    out.flush()
    try:
        answer = input_fn(f"{question} [y/N] ")
    except EOFError:
        answer = ""
    except KeyboardInterrupt:
        print(f"\nCancelled; {cancelled}.", file=out)
        return EXIT_INTERRUPTED
    if answer.strip().lower() in ("y", "yes"):
        return None
    print(f"Cancelled; {cancelled}.", file=out)
    return declined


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
