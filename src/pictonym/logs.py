"""Logging setup: one detailed log file per run plus short messages on the console.

* File: ``STATE/logs/<YYYYMMDD-HHMMSS>-<command>.log`` (``-2``, ``-3``... for
  more runs in the same second) at DEBUG level, each
  line ``2026-12-19T10:15:00.123+00:00 LEVEL logger: message`` (local time
  with UTC offset and milliseconds).
  The file is created once the state folder exists: right away in a folder
  Pictonym has worked in before, otherwise when the run has something to
  keep there (:func:`open_log_file`). A run that stops before that, such as a
  mistyped command, leaves nothing behind.
* Console: stderr at INFO (DEBUG with ``-v``, WARNING with ``-q``). Warnings
  and errors are prefixed so they stand out. Results tables go to stdout and
  are not logged here.

Only the ``pictonym`` logger hierarchy is configured, so third-party
libraries stay quiet.
"""

from __future__ import annotations

import logging
import sys
from datetime import datetime
from pathlib import Path

from pictonym.urls import hide_url_login

LOGGER_NAME = "pictonym"
FILE_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def run_timestamp(now: datetime | None = None) -> str:
    """Local time as ``YYYYMMDD-HHMMSS``, used in log, plan and journal file names."""
    return (now or datetime.now()).strftime("%Y%m%d-%H%M%S")


def iso_now() -> str:
    """Current local time as ISO 8601 with UTC offset, for timestamps inside files."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


class IsoFormatter(logging.Formatter):
    """Formats record times as ISO 8601 with milliseconds and the UTC offset; hides logins in URLs."""

    def format(self, record: logging.LogRecord) -> str:
        return hide_url_login(super().format(record))

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        return datetime.fromtimestamp(record.created).astimezone().isoformat(timespec="milliseconds")


class ConsoleFormatter(logging.Formatter):
    """Plain message for INFO and DEBUG; ``warning:`` / ``error:`` prefix above that."""

    def format(self, record: logging.LogRecord) -> str:
        message = hide_url_login(super().format(record))
        if record.levelno >= logging.ERROR:
            return f"error: {message}"
        if record.levelno >= logging.WARNING:
            return f"warning: {message}"
        return message


def console_level(verbose: bool, quiet: bool) -> int:
    """Console level for the ``-v`` / ``-q`` flags."""
    if verbose:
        return logging.DEBUG
    if quiet:
        return logging.WARNING
    return logging.INFO


def setup_console(verbose: bool = False, quiet: bool = False) -> None:
    """Send pictonym's log messages to stderr. Replaces any earlier setup."""
    logger = logging.getLogger(LOGGER_NAME)
    shutdown_logging()
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    console = logging.StreamHandler(sys.stderr)
    console.setLevel(console_level(verbose, quiet))
    console.setFormatter(ConsoleFormatter("%(message)s"))
    logger.addHandler(console)


class RunLog(logging.Handler):
    """The log file of one run, created only when the state folder exists.

    Until then records wait in memory; :meth:`open` writes them out. If the
    state folder never appears, nothing is written.
    """

    def __init__(self, state_dir: Path, stem: str) -> None:
        super().__init__(logging.DEBUG)
        self.path: Path | None = None  # set once the file exists
        self._state_dir = state_dir
        self._stem = stem
        self._waiting: list[logging.LogRecord] = []
        self._file: logging.FileHandler | None = None

    def open(self) -> None:
        """Create ``STATE/logs`` and the file, unless already done. Raises ``OSError`` if it cannot."""
        if self._file is not None:
            return
        log_dir = self._state_dir / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        path = log_dir / f"{self._stem}.log"
        number = 2
        while path.exists():  # a second run in the same second gets its own file
            path = log_dir / f"{self._stem}-{number}.log"
            number += 1
        # backslashreplace: a file name that is not valid UTF-8 must not break logging.
        self._file = logging.FileHandler(path, mode="a", encoding="utf-8", errors="backslashreplace")
        self._file.setFormatter(IsoFormatter(FILE_FORMAT))
        self.path = path
        for record in self._waiting:
            self._file.handle(record)
        self._waiting.clear()

    def emit(self, record: logging.LogRecord) -> None:
        if self._file is None and self._state_dir.is_dir():  # created by this run meanwhile
            try:
                self.open()
            except OSError:
                self.handleError(record)
        if self._file is None:
            self._waiting.append(record)
        else:
            self._file.handle(record)

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
        super().close()


def setup_logging(
    state_dir: Path,
    command: str,
    *,
    verbose: bool = False,
    quiet: bool = False,
    timestamp: str | None = None,
) -> RunLog:
    """Configure console and file logging for one run and return the run's log.

    In a folder with a state folder the file is opened at once; raises
    ``OSError`` if it cannot be.
    """
    setup_console(verbose, quiet)
    run_log = RunLog(state_dir, f"{timestamp or run_timestamp()}-{command}")
    if state_dir.exists():
        run_log.open()
    logging.getLogger(LOGGER_NAME).addHandler(run_log)
    return run_log


def open_log_file() -> Path | None:
    """Create the run's log file now (and the state folder with it) and return its path.

    Raises ``OSError`` if it cannot; ``None`` if no log was set up.
    """
    for handler in logging.getLogger(LOGGER_NAME).handlers:
        if isinstance(handler, RunLog):
            handler.open()
            return handler.path
    return None


def shutdown_logging() -> None:
    """Close and remove the handlers installed by :func:`setup_logging`."""
    logger = logging.getLogger(LOGGER_NAME)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    logger.propagate = True  # back to the logging defaults
