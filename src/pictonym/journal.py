"""The rename journal: what a rename meant to do and did, so undo can reverse it.

A journal is a JSON Lines file in ``STATE/journal/``, with paths relative
to the base folder. ``rename`` writes ``rename-<timestamp>.jsonl``::

    {"format": "pictonym-journal", "version": 1, "command": "rename",
     "run_id": "...", "created": "...", "base_dir": "...", "plan": "..."}
    {"step": "intent", "source": "a.jpg", "temp": ".pictonym-tmp-<run>-0.jpg",
     "target": "lake.jpg", "size": 123, "mtime_ns": 1, "sha256": "..."}
    {"step": "mkdir", "path": "nature"}                  folder created
    {"step": "tmp",   "from": "a.jpg", "to": ".pictonym-tmp-<run>-0.jpg"}
    {"step": "final", "from": ".pictonym-tmp-<run>-0.jpg", "to": "lake.jpg"}
    {"step": "back",  "from": ".pictonym-tmp-<run>-0.jpg", "to": "a.jpg"}

The *intent* lines come first, all written and fsynced before any file
moves. They name each file's source, temporary and target names and how to
recognise it (size, modification time, SHA-256). Whatever happens later
(Ctrl+C, a crash, ``kill -9``), every file is under one of those three
names, and :mod:`.undo` finds it there; it relies on the intents, not on
the steps. Each step line is fsynced as soon as its move is done; ``back``
puts a file whose final move failed back under its old name. ``undo``
writes the same kind of file (``undo-<timestamp>.jsonl``) with ``unlink``,
``park`` and ``rmdir`` steps too.

When every file of a rename is back, its journal is renamed to
``*.jsonl.undone`` (:func:`mark_undone`) and is no longer picked as the
newest journal of its folder (:func:`latest_journal`).
"""

from __future__ import annotations

import json
import logging
import os
import secrets
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import IO, Any

from .paths import newest_first, safe_relative, same_folder

log = logging.getLogger(__name__)

JOURNAL_FORMAT = "pictonym-journal"
JOURNAL_VERSION = 1
# Temporary names are ".pictonym-tmp-<run id>-<index><extension>", in the file's own folder.
TMP_PREFIX = ".pictonym-tmp-"

# Journal step names (see the module docstring).
MOVE_STEPS = ("tmp", "final", "back", "park")
PATH_STEPS = ("mkdir", "rmdir", "unlink")
INTENT_STEP = "intent"


class JournalError(Exception):
    """The journal is missing, unreadable or not a Pictonym journal."""


@dataclass
class Intent:
    """One file a rename means to move, as written to the journal before any move."""

    source: str
    temp: str
    target: str
    size: int
    mtime_ns: int
    sha256: str = ""

    def to_json(self) -> dict[str, Any]:
        return {"step": INTENT_STEP, **self.__dict__}


@dataclass
class JournalData:
    header: dict[str, Any]
    intents: list[Intent]
    created_folders: list[str]


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


class Journal:
    """An append-only JSON Lines file; every line is flushed and fsynced."""

    def __init__(self, path: Path, handle: IO[str], command: str, run_id: str) -> None:
        self.path = path
        self.command = command
        self.run_id = run_id
        self._handle = handle

    @classmethod
    def create(cls, folder: Path, command: str, run_id: str | None = None) -> Journal:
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
# Reading and finding journals
# ---------------------------------------------------------------------------


def read_journal(path: Path) -> JournalData:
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

    data = JournalData(header=records[0], intents=[], created_folders=[])
    for step in records[1:]:
        kind = step.get("step")
        try:
            if kind == INTENT_STEP:
                intent = Intent(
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
        if any(not isinstance(p, str) or safe_relative(p) is None for p in paths):
            raise JournalError(f"{path} has a path outside the folder: {step}")
    return data


def read_header(path: Path) -> dict[str, Any] | None:
    """The first line of a journal, or ``None`` if it cannot be read."""
    try:
        with path.open(encoding="utf-8") as handle:
            header = json.loads(handle.readline())
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return header if isinstance(header, dict) else None


def latest_journal(state_dir: Path, base_dir: Path | None = None, *, undone: bool = False) -> Path | None:
    """The newest rename journal not yet undone (or, with ``undone``, the newest undone one).

    With ``base_dir``, only journals for that folder count. A journal whose
    header cannot be read is returned anyway, so the caller reports it.
    """
    pattern = "rename-*.jsonl.undone" if undone else "rename-*.jsonl"
    for path in newest_first((state_dir / "journal").glob(pattern)):
        if base_dir is None:
            return path
        header = read_header(path)
        if header is None or same_folder(str(header.get("base_dir", "")), base_dir):
            return path
    return None


def journal_of_plan(state_dir: Path, plan_path: Path, base_dir: Path) -> tuple[Path, dict[str, Any]] | None:
    """The active (not undone) journal of an earlier rename with this plan, if any."""
    wanted = str(plan_path.resolve())
    for path in newest_first((state_dir / "journal").glob("rename-*.jsonl")):
        header = read_header(path)
        if header and header.get("plan") == wanted and same_folder(str(header.get("base_dir", "")), base_dir):
            return path, header
    return None


def mark_undone(journal_path: Path) -> None:
    """Rename ``x.jsonl`` to ``x.jsonl.undone`` so it is not picked again."""
    if journal_path.name.endswith(".undone"):
        return
    try:
        os.replace(journal_path, journal_path.with_name(journal_path.name + ".undone"))
    except OSError as exc:
        log.warning("cannot mark %s as undone: %s", journal_path, exc)
