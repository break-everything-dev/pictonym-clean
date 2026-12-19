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

from .constants import EXIT_ERROR, EXIT_INTERRUPTED, EXIT_OK, STATE_DIR_NAME

log = logging.getLogger(__name__)


def command_line(verb: str, base_dir: Path, state_dir: Path) -> str:
    """The exact command to run next, with ``--state-dir`` when it is not the default."""
    words = ["pictonym", verb, str(base_dir)]
    if Path(state_dir).resolve() != (Path(base_dir) / STATE_DIR_NAME).resolve():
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
