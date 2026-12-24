"""Logging setup: one detailed log file per run plus short messages on the console.

* File: ``STATE/logs/<YYYYMMDD-HHMMSS>-<command>.log`` (``-2``, ``-3``... for
  more runs in the same second) at DEBUG level, each
  line ``2026-12-19T10:15:00.123+00:00 LEVEL logger: message`` (local time
  with UTC offset and milliseconds).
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


def setup_logging(
    state_dir: Path,
    command: str,
    *,
    verbose: bool = False,
    quiet: bool = False,
    timestamp: str | None = None,
) -> Path:
    """Configure console and file logging for one run and return the log file path.

    Creates ``STATE/logs`` if needed; raises ``OSError`` if it cannot.
    """
    setup_console(verbose, quiet)
    log_dir = state_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{timestamp or run_timestamp()}-{command}"
    log_path = log_dir / f"{stem}.log"
    number = 2
    while log_path.exists():  # a second run in the same second gets its own file
        log_path = log_dir / f"{stem}-{number}.log"
        number += 1
    # backslashreplace: a file name that is not valid UTF-8 must not break logging.
    file_handler = logging.FileHandler(log_path, mode="a", encoding="utf-8", errors="backslashreplace")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(IsoFormatter(FILE_FORMAT))
    logging.getLogger(LOGGER_NAME).addHandler(file_handler)
    return log_path


def shutdown_logging() -> None:
    """Close and remove the handlers installed by :func:`setup_logging`."""
    logger = logging.getLogger(LOGGER_NAME)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    logger.propagate = True  # back to the logging defaults
