"""The rename journal: what a rename meant to do and did, so undo can reverse it.

A journal is a JSON Lines file in ``STATE/journal/``, with paths relative
to the base folder. ``rename`` writes ``rename-<timestamp>.jsonl``::

    {"format": "pictonym-journal", "version": 1, "command": "rename",
     "run_id": "...", "created": "...", "base_dir": "...", "plan": "..."}
    {"step": "intent", "source": "a.jpg", "temp": ".pictonym-tmp-<run>-0.jpg",
     "target": "lake.jpg", "size": 123, "mtime_ns": 1, "sha256": "...",
     "device": 2049, "inode": 1234}
    {"step": "mkdir", "path": "nature"}                  folder created
    {"step": "tmp",   "from": "a.jpg", "to": ".pictonym-tmp-<run>-0.jpg"}
    {"step": "final", "from": ".pictonym-tmp-<run>-0.jpg", "to": "lake.jpg"}
    {"step": "back",  "from": ".pictonym-tmp-<run>-0.jpg", "to": "a.jpg"}

The *intent* lines come first, written together with the header before any
file moves. They name each file's source, temporary and target names and
how to recognise it (device and inode, size, modification time, SHA-256). Whatever happens later
(Ctrl+C, a crash, ``kill -9``), every file is under one of those three
names, and :mod:`.undo` finds it there; it relies on the intents, not on
the steps. Each step line is fsynced as soon as its move is done; ``back``
puts a file whose final move failed back under its old name. ``undo``
writes the same kind of file (``undo-<timestamp>.jsonl``) with ``unlink``,
``park`` and ``rmdir`` steps too.

A journal never exists half-written: :meth:`Journal.create` writes the
header and the intents to a hidden temporary file, forces it to disk and
only then gives it its real name.

When every file of a rename is back, its journal is renamed to
``*.jsonl.undone`` (:func:`mark_undone`) and is no longer picked as the
newest journal of its folder (:func:`latest_journal`). A journal kept in a
folder's own ``.pictonym`` belongs to that folder even after the folder was
renamed, moved or remounted (:func:`pictonym.paths.folder_relation`).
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

from .paths import MOVED, SAME, folder_relation, newest_first, safe_relative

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
    device: int | None = None  # st_dev and st_ino: link() and rename() keep them,
    inode: int | None = None  # so they tell apart files of equal size and time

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
    def create(
        cls,
        folder: Path,
        command: str,
        *,
        base_dir: Path,
        run_id: str | None = None,
        extra: dict[str, str] | None = None,
        lines: list[dict[str, Any]] | None = None,
    ) -> Journal:
        """Create ``folder/<command>-<timestamp>.jsonl`` with its header and first ``lines``.

        Everything is written to a hidden temporary file and forced to disk
        before the journal gets its real name (``-2``, ``-3``... if taken),
        so Ctrl+C, a crash or a full disk leaves no journal or a complete
        one, never an empty or half-written one.
        """
        folder.mkdir(parents=True, exist_ok=True)
        now = datetime.now()
        stamp = now.strftime("%Y%m%d-%H%M%S")
        run_id = run_id or f"{stamp}-{secrets.token_hex(3)}"
        header = {
            "format": JOURNAL_FORMAT,
            "version": JOURNAL_VERSION,
            "command": command,
            "run_id": run_id,
            "created": now.astimezone().isoformat(timespec="seconds"),
            "base_dir": str(base_dir.absolute()),
            **(extra or {}),
        }
        temp = folder / f".{command}-{run_id}.jsonl.tmp"
        try:
            with temp.open("x", encoding="utf-8") as handle:
                for record in [header, *(lines or [])]:
                    handle.write(json.dumps(record, ensure_ascii=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            path = _give_name(temp, folder, command, stamp)
        finally:
            temp.unlink(missing_ok=True)
        _fsync_folder(folder)
        return cls(path, path.open("a", encoding="utf-8"), command, run_id)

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


def _give_name(temp: Path, folder: Path, command: str, stamp: str) -> Path:
    """Give the finished temporary file the first free journal name; never replace one."""
    number = 1
    while True:
        path = folder / (f"{command}-{stamp}.jsonl" if number == 1 else f"{command}-{stamp}-{number}.jsonl")
        try:
            os.link(temp, path)  # fails if the name is taken
            return path
        except FileExistsError:
            pass
        except OSError:  # no hard links on this file system
            if not os.path.lexists(path):
                os.rename(temp, path)
                return path
        number += 1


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
                    device=None if step.get("device") is None else int(step["device"]),
                    inode=None if step.get("inode") is None else int(step["inode"]),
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


def latest_journal(
    state_dir: Path,
    base_dir: Path | None = None,
    *,
    undone: bool = False,
    relations: tuple[str, ...] = (SAME, MOVED),
) -> Path | None:
    """The newest rename journal not yet undone (or, with ``undone``, the newest undone one).

    With ``base_dir``, only journals that belong to that folder count (see
    :func:`pictonym.paths.folder_relation`; ``relations`` says which kinds).
    An empty journal is skipped with a warning; one whose header cannot be
    read is returned anyway, so the caller reports it.
    """
    pattern = "rename-*.jsonl.undone" if undone else "rename-*.jsonl"
    for path in newest_first((state_dir / "journal").glob(pattern)):
        if _is_empty(path):
            log.warning("skipping %s: it is empty (left by an interrupted run)", path)
            continue
        if base_dir is None:
            return path
        header = read_header(path)
        if header is None or folder_relation(str(header.get("base_dir", "")), base_dir, path) in relations:
            return path
    return None


def journals_of_plan(state_dir: Path, plan_path: Path, base_dir: Path) -> list[tuple[Path, dict[str, Any]]]:
    """The active (not undone) journals of earlier renames with this plan, newest first."""
    wanted = plan_path.resolve()
    found = []
    for path in newest_first((state_dir / "journal").glob("rename-*.jsonl")):
        header = read_header(path)
        if not header:
            continue
        relation = folder_relation(str(header.get("base_dir", "")), base_dir, path)
        recorded_plan = Path(str(header.get("plan", "")))
        if (relation == SAME and recorded_plan == wanted) or (
            relation == MOVED and recorded_plan.name == wanted.name
        ):
            found.append((path, header))
    return found


def _is_empty(path: Path) -> bool:
    try:
        return path.stat().st_size == 0
    except OSError:
        return False


def mark_undone(journal_path: Path) -> None:
    """Rename ``x.jsonl`` to ``x.jsonl.undone`` so it is not picked again."""
    if journal_path.name.endswith(".undone"):
        return
    try:
        os.replace(journal_path, journal_path.with_name(journal_path.name + ".undone"))
    except OSError as exc:
        log.warning("cannot mark %s as undone: %s", journal_path, exc)
