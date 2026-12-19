"""The plain-text result table printed by ``assess`` and ``rename``.

::

     #  current           new                      score  note
     1  IMG_0042.JPG      misty-alpine-lake.jpg       92
     2  download (3).png  neon-city-street.png        81  2nd choice (clash)
     3  wallpaper.jpg     misty-alpine-lake-2.jpg     90  numbered (clash)
     4  broken.webp       -                            -  failed: cannot read image

Pure formatting: no colours, no terminal queries, no I/O. Column widths
follow the content up to a cap; longer cells are shortened with ``…``.
Widths are measured in terminal columns, so names with CJK characters or
emoji (two columns each) and decomposed accents (zero) still line up.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from pathlib import PurePosixPath

from . import naming
from .plan import FAILED, UNCHANGED, Item

# Widest a column may get before its cells are shortened.
MAX_PATH_WIDTH = 40
MAX_NOTE_WIDTH = 60

ELLIPSIS = "…"
GAP = "  "


def render_table(
    items: list[Item], *, skipped: Mapping[str, str] | None = None, notes: Mapping[str, str] | None = None
) -> str:
    """Return the result table for ``items`` (one row each, in the given order).

    ``skipped`` optionally maps an item's ``source`` to the reason ``rename``
    will not touch it; such rows get the note ``skipped: <reason>``.
    ``notes`` maps a ``source`` to a note shown as is (such as "renamed
    earlier"). The returned text ends without a newline.
    """
    skipped = skipped or {}
    notes = notes or {}
    header = ("#", "current", "new", "score", "note")
    rows = [header]
    for number, item in enumerate(items, start=1):
        rows.append(
            (
                str(number),
                _shorten(_printable(item.source), MAX_PATH_WIDTH),
                _shorten(_printable(item.target or "-") if item.status != FAILED else "-", MAX_PATH_WIDTH),
                _score(item),
                _shorten(
                    _printable(notes.get(item.source) or _note(item, skipped.get(item.source))),
                    MAX_NOTE_WIDTH,
                ),
            )
        )

    widths = [max(display_width(row[col]) for row in rows) for col in range(4)]
    lines = []
    for number, current, new, score, note in rows:
        cells = [
            _pad(number, widths[0], right=True),
            _pad(current, widths[1]),
            _pad(new, widths[2]),
            _pad(score, widths[3], right=True),
            note,
        ]
        lines.append((" " + GAP.join(cells)).rstrip())
    return "\n".join(lines)


def render_moves(pairs: list[tuple[str, str]]) -> str:
    """Return an indented ``from  ->  to`` list (used by ``undo`` to show what it will do)."""
    shown = [
        (_shorten(_printable(old), MAX_PATH_WIDTH), _shorten(_printable(new), MAX_PATH_WIDTH))
        for old, new in pairs
    ]
    width = max((display_width(old) for old, _new in shown), default=0)
    return "\n".join(f"  {_pad(old, width)}  ->  {new}" for old, new in shown)


def ordinal(number: int) -> str:
    """``1`` -> ``1st``, ``2`` -> ``2nd``, ``11`` -> ``11th``, ``23`` -> ``23rd``."""
    suffix = {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    if 11 <= number % 100 <= 13:
        suffix = "th"  # 11th, 12th, 13th
    return f"{number}{suffix}"


def _chosen_score(item: Item) -> int | None:
    """Score of the candidate the item's name is based on, if known."""
    rank = item.chosen_rank
    if isinstance(rank, int) and 1 <= rank <= len(item.candidates):
        return item.candidates[rank - 1].score
    return None


def _score(item: Item) -> str:
    if item.status == FAILED or _edited(item):
        return "-"
    score = _chosen_score(item)
    return "-" if score is None else str(score)


def _edited(item: Item) -> bool:
    """True when the target no longer matches the chosen candidate (edited plan)."""
    rank = item.chosen_rank
    if not item.target or not isinstance(rank, int) or not 1 <= rank <= len(item.candidates):
        return False
    stem = naming.name_key(PurePosixPath(item.target).stem)
    chosen = naming.name_key(item.candidates[rank - 1].name)
    if item.fallback:
        return not stem.startswith(chosen)
    return stem != chosen


def _note(item: Item, skip_reason: str | None) -> str:
    """The note column: why an item did not simply get its top name."""
    if item.status == FAILED:
        return f"failed: {item.error or 'unknown error'}"
    if skip_reason:
        return f"skipped: {skip_reason}"
    parts = []
    if item.status == UNCHANGED or item.target == item.source:
        parts.append("unchanged")
    elif _edited(item):
        parts.append("edited")
    elif item.fallback:
        parts.append("numbered (clash)")
    elif isinstance(item.chosen_rank, int) and item.chosen_rank > 1:
        parts.append(f"{ordinal(item.chosen_rank)} choice (clash)")
    if item.target:
        old_folder = PurePosixPath(item.source).parent
        new_folder = PurePosixPath(item.target).parent
        if old_folder != new_folder:
            shown = "./" if str(new_folder) == "." else f"{new_folder}/"
            parts.append(f"moved to {shown}")
    return ", ".join(parts)


def _printable(text: str) -> str:
    """Replace characters that would break a table row (newlines, tabs, undecodable bytes)."""
    return "".join(ch if ch.isprintable() else "?" for ch in text)


def display_width(text: str) -> int:
    """Terminal columns ``text`` takes: 2 for wide (CJK, most emoji), 0 for combining marks.

    >>> display_width("lake.jpg"), display_width("名前.webp"), display_width("cafe\u0301")
    (8, 9, 4)
    """
    return sum(_char_width(ch) for ch in text)


def _char_width(ch: str) -> int:
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _pad(text: str, width: int, *, right: bool = False) -> str:
    """Pad ``text`` with spaces to ``width`` columns (on the left if ``right``)."""
    padding = " " * max(width - display_width(text), 0)
    return padding + text if right else text + padding


def _shorten(text: str, width: int) -> str:
    """Cut ``text`` to ``width`` columns, keeping its start and end around ``…``.

    The end is kept because it holds the extension and the distinguishing
    part of numbered names.

    >>> _shorten("a-very-long-file-name.jpg", 12)
    'a-very…e.jpg'
    """
    if display_width(text) <= width:
        return text
    tail_budget = (width - 1) // 2
    head_budget = width - 1 - tail_budget
    return _take(text, head_budget) + ELLIPSIS + _take(text[::-1], tail_budget)[::-1]


def _take(text: str, budget: int) -> str:
    """The longest start of ``text`` that fits in ``budget`` columns."""
    used = 0
    for index, ch in enumerate(text):
        used += _char_width(ch)
        if used > budget:
            return text[:index]
    return text
