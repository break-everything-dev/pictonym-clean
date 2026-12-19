"""The answer cache: ``STATE/cache.jsonl``, one parsed model answer per line.

Each line is a JSON object::

    {"key", "file_sha256", "backend", "model", "prompt_hash", "max_side", "created", "result"}

``result`` holds the parsed, style-neutral answer (names as lowercase words
separated by spaces), so changing ``--style`` reuses cached answers.

The file is append-only. It is read into a dict at start (the last line for a
key wins; damaged lines are skipped with a warning). Every new answer is
appended and flushed at once, so an interrupted ``assess`` resumes where it
stopped. Writes are serialised with a lock, so worker threads can share one
cache. The cache never holds image data or API keys.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from pathlib import Path
from typing import IO, Any

from pictonym.logs import iso_now

log = logging.getLogger(__name__)

CACHE_FILE_NAME = "cache.jsonl"


def cache_key(file_sha256: str, backend: str, model: str, prompt_hash: str, max_side: int) -> str:
    """SHA-256 of ``file_sha256|backend|model|prompt_hash|max_side``."""
    material = f"{file_sha256}|{backend}|{model}|{prompt_hash}|{max_side}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class AnswerCache:
    """Cached answers for one state folder. Use as a context manager, or call :meth:`close`."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._entries: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._file: IO[str] | None = None
        self._load()

    def __enter__(self) -> AnswerCache:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def __len__(self) -> int:
        return len(self._entries)

    def _load(self) -> None:
        if not self.path.exists():
            return
        with self.path.open("r", encoding="utf-8", errors="replace") as fh:
            for number, line in enumerate(fh, start=1):
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                    key = entry["key"]
                    result = entry["result"]
                    if not isinstance(key, str) or not isinstance(result, dict):
                        raise TypeError("wrong field types")
                except (ValueError, KeyError, TypeError):
                    log.warning("%s line %d is damaged; skipping it", self.path, number)
                    continue
                self._entries[key] = result
        log.debug("loaded %d cached answer(s) from %s", len(self._entries), self.path)

    def get(self, key: str) -> dict[str, Any] | None:
        """The cached result for ``key``, or ``None``."""
        with self._lock:
            return self._entries.get(key)

    def put(
        self,
        *,
        file_sha256: str,
        backend: str,
        model: str,
        prompt_hash: str,
        max_side: int,
        result: dict[str, Any],
    ) -> str:
        """Store a parsed answer, append it to the file and flush. Returns its key."""
        key = cache_key(file_sha256, backend, model, prompt_hash, max_side)
        entry = {
            "key": key,
            "file_sha256": file_sha256,
            "backend": backend,
            "model": model,
            "prompt_hash": prompt_hash,
            "max_side": max_side,
            "created": iso_now(),
            "result": result,
        }
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with self._lock:
            self._entries[key] = result
            fh = self._open_for_append()
            fh.write(line)
            fh.flush()
        return key

    def _open_for_append(self) -> IO[str]:
        if self._file is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            needs_newline = (
                self.path.exists() and self.path.stat().st_size > 0 and not _ends_with_newline(self.path)
            )
            self._file = self.path.open("a", encoding="utf-8")
            if needs_newline:
                # A previous run was cut off mid-line; start ours on a fresh line.
                self._file.write("\n")
        return self._file

    def close(self) -> None:
        """Close the file (entries stay readable)."""
        with self._lock:
            if self._file is not None:
                self._file.close()
                self._file = None


def _ends_with_newline(path: Path) -> bool:
    with path.open("rb") as fh:
        fh.seek(-1, 2)
        return fh.read(1) == b"\n"
