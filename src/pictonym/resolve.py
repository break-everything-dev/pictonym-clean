"""Choosing one final file name (and folder) for every image in a batch.

The model gives each image a few scored name candidates. This module turns
them into one target path per image so that:

* no two images in one folder share a name. Names are compared by stem,
  case-insensitively, ignoring the extension (``Lake.png`` clashes with
  ``lake.jpg``);
* no image takes the name of an image that is not moving: images outside
  the batch, and images whose assessment failed (only the current names of
  images being renamed are free). Other files (``notes.txt``) only reserve
  their exact full name;
* an image whose current name is one of its own candidates keeps it, even
  if another image likes that name more ("incumbents keep their names");
* otherwise the *total* value over all images is as high as possible.
  Clashes are settled once, globally, so one image never grabs a name at the
  cost of leaving another with a poor second choice when a better
  arrangement exists;
* an image that gets none of its names gets its top name plus the lowest
  free number (``misty-lake-2``).

Values: a real name is worth ``score + score/1000 + 1/1000`` (the tiny
bonuses let the more confident image keep a name when totals would
otherwise be equal, and make a real name beat a numbered one of the same
value, even at score 0); being numbered is worth
``max(top_score - suffix_penalty, 0)``. Ties that remain go to the file that
comes first in path order, then to the better-ranked name.

See "Name resolution" in ``docs/dev/DESIGN.md``. Nothing here touches the
disk except listing folders.
"""

from __future__ import annotations

import heapq
import logging
import math
import os
from collections import deque
from pathlib import Path, PurePosixPath

from . import naming
from .plan import FAILED, PLANNED, UNCHANGED, Item
from .scanner import is_image_name, list_subfolders

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# The assignment problem
# ---------------------------------------------------------------------------


def max_weight_assignment(values: list[list[float | None]]) -> list[int]:
    """Pick one column per row so that the sum of the picked values is largest.

    ``values[r][c]`` is the value of giving column ``c`` to row ``r``, or
    ``None`` if that pairing is forbidden. Every row needs its own column and
    no column is used twice, so there must be at least as many columns as
    rows. Returns ``result`` with ``result[r]`` = the column chosen for row
    ``r``. Raises :class:`ValueError` if the matrix is malformed or if no
    assignment avoids the forbidden cells. Deterministic.

    >>> max_weight_assignment([[90, 85, None], [90, None, 64.5]])
    [1, 0]
    """
    if not values:
        return []
    n_cols = len(values[0])
    if any(len(row) != n_cols for row in values):
        raise ValueError("all rows must have the same number of columns")
    rows = [{col: value for col, value in enumerate(row) if value is not None} for row in values]
    return sparse_max_weight_assignment(rows, n_cols)


def sparse_max_weight_assignment(rows: list[dict[int, float]], n_cols: int) -> list[int]:
    """:func:`max_weight_assignment` for a matrix given as ``{column: value}`` per row.

    Columns missing from a row's dict are forbidden for that row. This is
    the form the name solver uses: each image has only a handful of
    candidate names, so most cells are forbidden.

    The algorithm is the classic Hungarian method with potentials
    (Kuhn-Munkres in its shortest-augmenting-path form). It minimises cost,
    so it works on ``cost = -value``. Rows are added one at a time. For each
    new row, Dijkstra's shortest-path search (on "reduced" costs, which the
    potentials keep non-negative) runs over alternating paths: from the new
    row to a column, from a taken column to the row that holds it, and so on,
    until it reaches a free column. Every row on that path then shifts by
    one column, and the potentials are updated so the next search is valid
    again. Only the cells that exist are ever looked at, which is what keeps
    sparse problems fast.
    """
    n_rows = len(rows)
    if n_rows > n_cols:
        raise ValueError(f"{n_rows} rows cannot each get one of only {n_cols} columns")
    if any(not 0 <= col < n_cols for row in rows for col in row):
        raise ValueError("column index out of range")

    # 1-based to keep the textbook's shape: column 0 is a virtual column the
    # new row starts from, and owner[c] == 0 means column c is free.
    cost = [{col + 1: -value for col, value in row.items()} for row in rows]
    row_pot = [0] * (n_rows + 1)  # potential of each row (whole numbers stay whole)
    col_pot = [0] * (n_cols + 1)  # potential of each column
    owner = [0] * (n_cols + 1)  # owner[c] = row holding column c (0 = free)
    came_from = [0] * (n_cols + 1)  # previous column on the shortest path found

    for row in range(1, n_rows + 1):
        cells = cost[row - 1]
        if not cells:
            raise ValueError("no assignment avoids the forbidden cells")
        # Give the new row the potential that makes its cheapest cell's
        # reduced cost 0, so no reduced cost is negative and Dijkstra applies.
        row_pot[row] = min(c - col_pot[col] for col, c in cells.items())
        free_col, total, settled, distance = _shortest_path_to_free_column(
            row, cost, row_pot, col_pot, owner, came_from
        )

        # Update potentials: rows and columns on the search tree shift by how
        # much of the path lay beyond them; the edges they use stay tight.
        row_pot[row] += total
        for col in settled:
            shift = total - distance[col]
            row_pot[owner[col]] += shift
            col_pot[col] -= shift
        # Flip the path: every row on it moves to the next column.
        owner[0] = row
        current_col = free_col
        while current_col != 0:
            previous = came_from[current_col]
            owner[current_col] = owner[previous]
            current_col = previous

    result = [0] * n_rows
    for col in range(1, n_cols + 1):
        if owner[col]:
            result[owner[col] - 1] = col - 1
    return result


def _shortest_path_to_free_column(
    row: int,
    cost: list[dict[int, float]],
    row_pot: list[float],
    col_pot: list[float],
    owner: list[int],
    came_from: list[int],
) -> tuple[int, float, list[int], dict[int, float]]:
    """Dijkstra from a new ``row`` over alternating paths, to the nearest free column.

    A path goes from the new row to a column; if that column is taken, on to
    the row holding it (for free: that edge is tight) and from there to
    another column, and so on. Lengths are sums of reduced costs
    (``cost - row potential - column potential``), which are never negative.
    Fills ``came_from`` along the way and returns the free column reached,
    the path length to it, the taken columns passed on the way (in order)
    and every column's distance. Raises :class:`ValueError` if no free
    column can be reached.
    """
    distance: dict[int, float] = {}  # best known path length to each reached column
    done: set[int] = set()
    settled: list[int] = []
    heap: list[tuple[float, int]] = []
    column, holder, length = 0, row, 0.0  # start: the virtual column 0, held by the new row
    while True:
        for col, c in cost[holder - 1].items():
            if col in done:
                continue
            candidate = length + c - row_pot[holder] - col_pot[col]
            if candidate < distance.get(col, math.inf):
                distance[col] = candidate
                came_from[col] = column
                heapq.heappush(heap, (candidate, col))
        while True:
            if not heap:
                # Every path from the new row ends in a taken column whose
                # row has nowhere else to go: more rows than usable columns.
                raise ValueError("no assignment avoids the forbidden cells")
            length, column = heapq.heappop(heap)
            if column not in done and length <= distance[column]:
                break  # otherwise an outdated heap entry
        done.add(column)
        if owner[column] == 0:
            return column, length, settled, distance
        settled.append(column)
        holder = owner[column]


# ---------------------------------------------------------------------------
# Resolving the batch
# ---------------------------------------------------------------------------


def resolve_targets(
    items: list[Item],
    base_dir: Path,
    *,
    style: str,
    suffix_penalty: int,
    organize: bool,
    allow_new_folders: bool,
    state_dir: Path | None = None,
) -> None:
    """Fill in ``target``, ``chosen_rank``, ``fallback`` and ``status`` of each item.

    ``items`` have relative POSIX ``source`` paths, ``candidates`` that are
    already normalised and styled stems (best first) and ``category`` that is
    an already-normalised folder name or ``None``. Items with status
    ``failed`` are left untouched and keep their current names (which are
    therefore reserved). An item without any candidate is marked ``failed``.
    ``state_dir`` is the state folder, so a custom one inside ``base_dir`` is
    never mistaken for a theme folder.

    Every other item gets a target relative to ``base_dir``: destination
    folder + chosen stem + its own extension lower-cased. Its status becomes
    ``unchanged`` if that equals its current path, otherwise ``planned``.
    The result only depends on the inputs and the folder contents, never on
    the order of ``items``.
    """
    for item in items:
        if item.status != FAILED and not item.candidates:
            item.status = FAILED
            item.error = item.error or "no usable name"
            item.target = None

    active = sorted((item for item in items if item.status != FAILED), key=lambda item: item.source)
    sources = [item.source for item in active]
    if len(set(sources)) != len(sources):
        raise ValueError("two items have the same source path")
    moving_sources = set(sources)

    # 1. Destination folder of each item ("" is the base folder itself).
    by_folder: dict[str, list[Item]] = {}
    if organize:
        existing, blocked = _subfolders(base_dir, state_dir)
    else:
        existing, blocked = [], set()
    new_folders: dict[str, str] = {}  # casefolded name -> spelling used for a folder to create
    for item in active:
        folder = _destination(item, organize, allow_new_folders, existing, blocked, new_folders)
        by_folder.setdefault(folder, []).append(item)

    # 2-6. Names, folder by folder (folders are independent of each other).
    for folder in sorted(by_folder):
        reserved = _Reserved.in_folder(base_dir, folder, moving_sources)
        stems = _resolve_folder(folder, by_folder[folder], reserved, style, suffix_penalty)
        for item in by_folder[folder]:
            name = stems[item.source] + _extension(item)
            item.target = f"{folder}/{name}" if folder else name
            # Nothing to do if the file already has exactly this path.
            item.status = UNCHANGED if item.target == item.source else PLANNED
            log.debug(
                "%s -> %s (rank %s%s, %s)",
                item.source,
                item.target,
                item.chosen_rank,
                ", numbered" if item.fallback else "",
                item.status,
            )


def _own_folder(source: str) -> str:
    """The folder an item is in now, as a relative POSIX path ("" = base folder)."""
    parent = str(PurePosixPath(source).parent)
    return "" if parent == "." else parent


def _extension(item: Item) -> str:
    return naming.normalize_extension(PurePosixPath(item.source).suffix)


def _subfolders(base_dir: Path, state_dir: Path | None) -> tuple[list[str], set[str]]:
    """Theme folders categories may use, and names that rule out creating one.

    ``folders`` come from :func:`pictonym.scanner.list_subfolders`, so they
    agree with what the model was offered. ``blocked`` holds the casefolded
    names of every other entry in ``base_dir`` (files, symlinks, hidden or
    state folders): a new folder of that name could not or should not be
    made.
    """
    try:
        folders = list_subfolders(base_dir, state_dir)
        names = os.listdir(base_dir)
    except OSError as exc:
        log.warning("cannot list %s: %s", base_dir, exc)
        return [], set()
    usable = set(folders)
    return folders, {name.casefold() for name in names if name not in usable}


def _destination(
    item: Item,
    organize: bool,
    allow_new_folders: bool,
    existing: list[str],
    blocked: set[str],
    new_folders: dict[str, str],
) -> str:
    """Pick the folder an item goes to (DESIGN "Name resolution", step 1)."""
    own = _own_folder(item.source)
    category = (item.category or "").strip()
    if not organize or not category:
        return own
    if "/" in category or "\\" in category or category.startswith("."):
        log.warning("%s: ignoring unusable category %r", item.source, category)
        return own
    key = category.casefold()
    if category in existing:
        return category  # an existing folder, same spelling
    same_but_case = [folder for folder in existing if folder.casefold() == key]
    if same_but_case:
        return same_but_case[0]  # an existing folder: use its real spelling
    if key in blocked:
        log.info("%s: something named %r is in the way, staying in place", item.source, category)
        return own
    if not allow_new_folders:
        log.debug("%s: folder %r does not exist and new folders are off", item.source, category)
        return own
    # Items are visited in path order, so the first spelling wins.
    return new_folders.setdefault(key, category)


class _Reserved:
    """Names in one destination folder that the batch must not take.

    ``stems``: name keys of images that are not moving (images clash by
    stem, whatever their extension). ``full_names``: casefolded full names
    of every other entry that is not moving; they only clash with a target
    of exactly that name.
    """

    def __init__(self, stems: set[str], full_names: set[str]) -> None:
        self.stems = stems
        self.full_names = full_names

    @classmethod
    def in_folder(cls, base_dir: Path, folder: str, moving_sources: set[str]) -> _Reserved:
        path = base_dir / folder if folder else base_dir
        try:
            names = os.listdir(path)
        except FileNotFoundError:
            return cls(set(), set())  # a folder that will be created: nothing in it yet
        except OSError as exc:
            log.warning("cannot list %s: %s", path, exc)
            return cls(set(), set())
        stems, full_names = set(), set()
        for name in names:
            if (f"{folder}/{name}" if folder else name) in moving_sources:
                continue  # this file moves, so its name is free
            if is_image_name(name):
                stems.add(naming.name_key(PurePosixPath(name).stem))
            else:
                full_names.add(name.casefold())
        return cls(stems, full_names)

    def allows(self, stem: str, extension: str) -> bool:
        """May an image be called ``stem + extension`` here?"""
        return (
            naming.name_key(stem) not in self.stems and (stem + extension).casefold() not in self.full_names
        )


def _resolve_folder(
    folder: str, items: list[Item], reserved: _Reserved, style: str, suffix_penalty: int
) -> dict[str, str]:
    """Choose a unique stem for every item going to one folder.

    Sets ``chosen_rank`` and ``fallback`` on the items and returns
    ``{source: stem}``. ``items`` are in path order.
    """
    # Available names per item: name key -> (0-based rank, styled name). If
    # two candidates share a key, the better-ranked one is kept.
    options: dict[str, dict[str, tuple[int, str]]] = {}
    for item in items:
        available: dict[str, tuple[int, str]] = {}
        for rank, candidate in enumerate(item.candidates):
            key = naming.name_key(candidate.name)
            if key and key not in available and reserved.allows(candidate.name, _extension(item)):
                available[key] = (rank, candidate.name)
        options[item.source] = available

    stems: dict[str, str] = {}

    def give(item: Item, key: str) -> None:
        rank, name = options[item.source][key]
        item.chosen_rank, item.fallback = rank + 1, False
        stems[item.source] = name

    # Incumbents keep their names: an image already called by one of its own
    # candidates keeps it. If several claim one name, the one already called
    # exactly that (case and all, so it would stay unchanged) keeps it:
    # ``misty-alpine-lake.jpg`` beats ``Misty-Alpine-Lake.PNG``. If that does
    # not decide (``sunset.jpg`` and ``sunset.png``), the normal rules do.
    claims: dict[str, list[Item]] = {}
    for item in items:
        key = naming.name_key(PurePosixPath(item.source).stem)
        if _own_folder(item.source) == folder and key in options[item.source]:
            claims.setdefault(key, []).append(item)
    kept = {}
    for key, group in claims.items():
        exact = [item for item in group if _unchanged_with(item, folder, options[item.source][key][1])]
        if len(group) == 1 or len(exact) == 1:
            kept[key] = group[0] if len(group) == 1 else exact[0]
    for key, item in kept.items():
        give(item, key)
    others = [item for item in items if item.source not in stems]
    for item in others:
        for key in kept:
            options[item.source].pop(key, None)

    numbered = []
    for item, key in _assign(others, options, suffix_penalty):
        if key is None:
            item.chosen_rank, item.fallback = 1, True  # the top name, numbered below
            numbered.append(item)
        else:
            give(item, key)

    # Numbered names: the lowest free number, in path order.
    taken = set(reserved.stems) | {naming.name_key(stem) for stem in stems.values()}
    next_number: dict[tuple[str, str], int] = {}  # (top name key, extension) -> first number to try
    for item in sorted(numbered, key=lambda item: item.source):
        top, extension = item.candidates[0].name, _extension(item)
        memo_key = (naming.name_key(top), extension)
        number = next_number.get(memo_key, 2)
        while True:
            stem = naming.with_suffix(top, number, style)
            if naming.name_key(stem) not in taken and reserved.allows(stem, extension):
                break
            number += 1
        taken.add(naming.name_key(stem))
        next_number[memo_key] = number + 1
        stems[item.source] = stem
    return stems


def _unchanged_with(item: Item, folder: str, stem: str) -> bool:
    """Would ``item`` keep exactly its current path if it were called ``stem``?"""
    name = stem + _extension(item)
    return (f"{folder}/{name}" if folder else name) == item.source


def _assign(
    items: list[Item], options: dict[str, dict[str, tuple[int, str]]], suffix_penalty: int
) -> list[tuple[Item, str | None]]:
    """Best names for items that compete in one folder: ``(item, name key or None)``.

    ``None`` means the item is numbered. Steps:

    1. Every item can always fall back to being numbered, so only the
       *gain* of a real name over that fallback matters. In thousandths of a
       point, so everything is a whole number and ties are exact:
       ``gain = 1001 * score + 1 - 1000 * max(top_score - suffix_penalty, 0)``.
       Names without a positive gain are never chosen and are dropped.
    2. Safe shortcut: if an item's best name is wanted by no other item, it
       gets that name at once (that is its best possible outcome and costs
       nobody anything). This repeats as items drop out.
    3. The rest is split into groups linked by shared names, and each group
       is solved with the Hungarian algorithm (:func:`_solve_group`).
    """
    gains: dict[str, dict[str, int]] = {}
    for item in items:
        fallback = max(int(item.candidates[0].score) - suffix_penalty, 0)
        gains[item.source] = {}
        for key, (rank, _name) in options[item.source].items():
            gain = 1001 * int(item.candidates[rank].score) + 1 - 1000 * fallback
            if gain > 0:
                gains[item.source][key] = gain

    chosen = _uncontested_best_names(items, options, gains)
    rest = [item for item in items if item.source not in chosen and gains[item.source]]
    for group in _groups(rest, gains):
        chosen.update(_solve_group(group, options, gains))
    return [(item, chosen.get(item.source)) for item in items]


def _best_key(item: Item, options: dict[str, dict[str, tuple[int, str]]], gains: dict[str, int]) -> str:
    """The item's most valuable name: highest gain, then best rank."""
    return max(gains, key=lambda key: (gains[key], -options[item.source][key][0]))


def _uncontested_best_names(
    items: list[Item], options: dict[str, dict[str, tuple[int, str]]], gains: dict[str, dict[str, int]]
) -> dict[str, str]:
    """Step 2 of :func:`_assign`: ``{source: key}`` for items whose best name nobody else wants."""
    wanted_by: dict[str, set[str]] = {}
    for item in items:
        for key in gains[item.source]:
            wanted_by.setdefault(key, set()).add(item.source)
    by_source = {item.source: item for item in items}
    chosen: dict[str, str] = {}
    to_check = deque(item for item in items if gains[item.source])  # path order
    while to_check:
        item = to_check.popleft()
        if item.source in chosen:
            continue
        best = _best_key(item, options, gains[item.source])
        if wanted_by[best] != {item.source}:
            continue
        chosen[item.source] = best
        # The item leaves the competition for its other names; whoever is
        # now alone in wanting one of them may be settled too.
        for key in gains[item.source]:
            wanted_by[key].discard(item.source)
            if len(wanted_by[key]) == 1:
                to_check.append(by_source[next(iter(wanted_by[key]))])
    return chosen


def _groups(items: list[Item], gains: dict[str, dict[str, int]]) -> list[list[Item]]:
    """Split items into groups that share at least one name, transitively.

    Groups never compete with each other, so each is solved on its own;
    this keeps the problems small. Groups and their items are in path order.
    """
    items_by_key: dict[str, list[Item]] = {}
    for item in items:
        for key in gains[item.source]:
            items_by_key.setdefault(key, []).append(item)

    seen_items: set[str] = set()
    seen_keys: set[str] = set()
    groups = []
    for start in items:  # path order
        if start.source in seen_items:
            continue
        seen_items.add(start.source)
        group, to_visit = [], [start]
        while to_visit:
            item = to_visit.pop()
            group.append(item)
            for key in gains[item.source]:
                if key in seen_keys:
                    continue  # every item sharing this name is already queued
                seen_keys.add(key)
                for neighbour in items_by_key[key]:
                    if neighbour.source not in seen_items:
                        seen_items.add(neighbour.source)
                        to_visit.append(neighbour)
        groups.append(sorted(group, key=lambda item: item.source))
    return groups


def _solve_group(
    rows: list[Item], options: dict[str, dict[str, tuple[int, str]]], gains: dict[str, dict[str, int]]
) -> dict[str, str]:
    """Hungarian algorithm on one group; returns ``{source: key}`` for items that get a name.

    The value of a cell is the gain multiplied by ``scale``, plus a small
    tie-break part: earlier files in path order first, then better-ranked
    names. ``scale`` is larger than any possible sum of tie-break parts, so
    the tie-break only chooses between arrangements of exactly equal gain.

    The algorithm needs at least as many columns as rows, and its cost grows
    with rows^2, so the smaller side becomes the rows. Items as rows:
    columns are the names plus one private "numbered" column per item, worth
    0. Names as rows (1000 wallpapers sharing 5 names): columns are the
    items plus one private "unused" column per name, worth 0.
    """
    names = sorted({key for item in rows for key in gains[item.source]})
    column_of_name = {key: index for index, key in enumerate(names)}
    ranks = max(len(item.candidates) for item in rows) + 1
    scale = min(len(rows), len(names)) * (len(rows) + 1) * ranks + 1

    def value(row: int, item: Item, key: str) -> int:
        rank = options[item.source][key][0]
        tie_break = (len(rows) - row) * ranks + (ranks - 1 - rank)
        return gains[item.source][key] * scale + tie_break

    chosen: dict[str, str] = {}
    if len(names) < len(rows):
        # Rows are names; columns are items, then one "unused" column per name.
        by_name: list[dict[int, float]] = [{len(rows) + index: 0} for index in range(len(names))]
        for row, item in enumerate(rows):
            for key in gains[item.source]:
                by_name[column_of_name[key]][row] = value(row, item, key)
        for index, column in enumerate(sparse_max_weight_assignment(by_name, len(rows) + len(names))):
            if column < len(rows):
                chosen[rows[column].source] = names[index]
    else:
        # Rows are items; columns are names, then one "numbered" column per item.
        by_item: list[dict[int, float]] = []
        for row, item in enumerate(rows):
            cells: dict[int, float] = {len(names) + row: 0}
            for key in gains[item.source]:
                cells[column_of_name[key]] = value(row, item, key)
            by_item.append(cells)
        for row, column in enumerate(sparse_max_weight_assignment(by_item, len(names) + len(rows))):
            if column < len(names):
                chosen[rows[row].source] = names[column]
    return chosen
