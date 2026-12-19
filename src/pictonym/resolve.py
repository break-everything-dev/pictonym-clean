"""Choosing one final file name (and folder) for every image in a batch.

The model gives each image a few scored name candidates. This module turns
them into one target path per image so that:

* no two images in one folder share a name. Names are compared by stem,
  case-insensitively, ignoring the extension (``Lake.png`` clashes with
  ``lake.jpg``);
* no image takes the name of something already in its destination folder
  that is not moving: other files, folders, and images that failed (only the
  current names of images that are being renamed are free);
* the *total* value over all images is as high as possible. Clashes are
  settled once, globally, with the Hungarian algorithm, so one image never
  grabs a name at the cost of leaving another with a poor second choice when
  a better arrangement exists;
* an image that cannot get any of its names gets its top name plus the
  lowest free number (``misty-lake-2``).

Values: a real name is worth ``score + score/1000`` (the tiny bonus lets
the more confident image keep a name when totals would otherwise be equal,
and makes a real name beat a numbered one of the same value); being
numbered is worth ``max(top_score - suffix_penalty, 0)``. Ties that remain
go to the file that comes first in path order, then to the better-ranked
name.

See "Name resolution" in ``docs/dev/DESIGN.md``. Nothing here touches the
disk except listing folders.
"""

from __future__ import annotations

import logging
import math
import os
from pathlib import Path, PurePosixPath

from . import naming
from .plan import FAILED, PLANNED, UNCHANGED, Item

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
    assignment avoids the forbidden cells.

    This is the classic O(rows^2 * columns) Hungarian algorithm with
    potentials (Kuhn-Munkres, in the shortest-augmenting-path form). It
    minimises cost, so it works on ``cost = -value``. The result is
    deterministic: the same matrix always gives the same answer.

    >>> max_weight_assignment([[90, 85, None], [90, None, 64.5]])
    [1, 0]
    """
    n_rows = len(values)
    if n_rows == 0:
        return []
    n_cols = len(values[0])
    if any(len(row) != n_cols for row in values):
        raise ValueError("all rows must have the same number of columns")
    if n_rows > n_cols:
        raise ValueError(f"{n_rows} rows cannot each get one of only {n_cols} columns")

    # cost[r][c] is None for a forbidden cell. Forbidden cells are skipped
    # outright instead of being given a huge cost, so no arithmetic is ever
    # done with infinity except as "nothing found yet".
    cost = [[None if v is None else -v for v in row] for row in values]

    # The algorithm is easiest to read 1-based: index 0 of the column arrays
    # is a virtual column that the row currently being added starts from.
    row_pot = [0] * (n_rows + 1)  # potential u[i] of row i (stays a whole number for whole-number input)
    col_pot = [0] * (n_cols + 1)  # potential v[j] of column j
    owner = [0] * (n_cols + 1)  # owner[j] = row holding column j (0 = free)
    came_from = [0] * (n_cols + 1)  # previous column on the augmenting path

    for row in range(1, n_rows + 1):
        # Add rows one at a time. Grow a tree of alternating paths from the
        # new row (Dijkstra-like, on reduced costs) until a free column is
        # reached, then flip the path so every row on it moves one step.
        owner[0] = row
        current_col = 0
        best_reduced = [math.inf] * (n_cols + 1)  # cheapest known way to reach each column
        in_tree = [False] * (n_cols + 1)
        while True:
            in_tree[current_col] = True
            r = owner[current_col]
            delta = math.inf
            next_col = 0
            for col in range(1, n_cols + 1):
                if in_tree[col]:
                    continue
                c = cost[r - 1][col - 1]
                if c is not None:
                    reduced = c - row_pot[r] - col_pot[col]
                    if reduced < best_reduced[col]:
                        best_reduced[col] = reduced
                        came_from[col] = current_col
                if best_reduced[col] < delta:
                    delta = best_reduced[col]
                    next_col = col
            if next_col == 0:
                # Every row in the tree can only reach columns that are
                # already in the tree: more rows than usable columns.
                raise ValueError("no assignment avoids the forbidden cells")
            # Shift potentials so the cheapest edge becomes tight (reduced
            # cost 0) while all edges in the tree stay tight.
            for col in range(n_cols + 1):
                if in_tree[col]:
                    row_pot[owner[col]] += delta
                    col_pot[col] -= delta
                else:
                    best_reduced[col] -= delta
            current_col = next_col
            if owner[current_col] == 0:
                break  # reached a free column
        # Flip the augmenting path back to the virtual column.
        while current_col != 0:
            previous = came_from[current_col]
            owner[current_col] = owner[previous]
            current_col = previous

    result = [0] * n_rows
    for col in range(1, n_cols + 1):
        if owner[col]:
            result[owner[col] - 1] = col - 1
    return result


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
) -> None:
    """Fill in ``target``, ``chosen_rank``, ``fallback`` and ``status`` of each item.

    ``items`` have relative POSIX ``source`` paths, ``candidates`` that are
    already normalised and styled stems (best first) and ``category`` that is
    an already-normalised folder name or ``None``. Items with status
    ``failed`` are left untouched and keep their current names (which are
    therefore reserved). An item without any candidate is marked ``failed``.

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
        existing, blocked = _subfolders(base_dir)
    else:
        existing, blocked = [], set()
    new_folders: dict[str, str] = {}  # casefolded name -> spelling used for a folder to create
    for item in active:
        folder = _destination(item, organize, allow_new_folders, existing, blocked, new_folders)
        by_folder.setdefault(folder, []).append(item)

    # 2-5. Names, folder by folder (folders are independent of each other).
    for folder in sorted(by_folder):
        reserved = _reserved_keys(base_dir, folder, moving_sources)
        stems = _resolve_folder(by_folder[folder], reserved, style, suffix_penalty)
        for item in by_folder[folder]:
            extension = naming.normalize_extension(PurePosixPath(item.source).suffix)
            name = stems[item.source] + extension
            item.target = f"{folder}/{name}" if folder else name
            # 6. Nothing to do if the file already has exactly this path.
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


def _subfolders(base_dir: Path) -> tuple[list[str], set[str]]:
    """Existing folders directly inside ``base_dir`` that categories may use.

    Returns ``(folders, blocked)``: ``folders`` are the sorted names of real
    (non-symlink, non-hidden) folders, and ``blocked`` holds casefolded names
    of other entries (files, symlinks) that make creating a folder of that
    name impossible or unwise.
    """
    folders: list[str] = []
    blocked: set[str] = set()
    try:
        entries = list(os.scandir(base_dir))
    except OSError as exc:
        log.warning("cannot list %s: %s", base_dir, exc)
        return folders, blocked
    for entry in entries:
        if entry.is_dir(follow_symlinks=False) and not entry.name.startswith("."):
            folders.append(entry.name)
        else:
            blocked.add(entry.name.casefold())
    return sorted(folders), blocked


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
        log.info("%s: a file named %r is in the way, staying in place", item.source, category)
        return own
    if not allow_new_folders:
        log.debug("%s: folder %r does not exist and new folders are off", item.source, category)
        return own
    # Items are visited in path order, so the first spelling wins.
    return new_folders.setdefault(key, category)


def _reserved_keys(base_dir: Path, folder: str, moving_sources: set[str]) -> set[str]:
    """Name keys of entries already in ``folder`` that are not moving batch members."""
    path = base_dir / folder if folder else base_dir
    try:
        names = os.listdir(path)
    except FileNotFoundError:
        return set()  # a folder that will be created: nothing in it yet
    except OSError as exc:
        log.warning("cannot list %s: %s", path, exc)
        return set()
    reserved = set()
    for name in names:
        relative = f"{folder}/{name}" if folder else name
        if relative not in moving_sources:
            reserved.add(naming.name_key(PurePosixPath(name).stem))
    return reserved


def _resolve_folder(items: list[Item], reserved: set[str], style: str, suffix_penalty: int) -> dict[str, str]:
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
            if key and key not in reserved and key not in available:
                available[key] = (rank, candidate.name)
        options[item.source] = available

    stems: dict[str, str] = {}
    numbered: list[Item] = []
    for component in _components(items, options):
        for item, key in _solve_component(component, options, suffix_penalty):
            if key is None:
                item.chosen_rank = 1  # the top name, with a number added below
                item.fallback = True
                numbered.append(item)
            else:
                rank, name = options[item.source][key]
                item.chosen_rank = rank + 1
                item.fallback = False
                stems[item.source] = name

    # Step 5: numbered names, lowest free number first, in path order.
    taken = set(reserved) | {naming.name_key(stem) for stem in stems.values()}
    next_number: dict[str, int] = {}  # top name key -> first number worth trying
    for item in sorted(numbered, key=lambda item: item.source):
        top = item.candidates[0].name
        number = next_number.get(naming.name_key(top), 2)
        while naming.name_key(naming.with_suffix(top, number, style)) in taken:
            number += 1
        stem = naming.with_suffix(top, number, style)
        taken.add(naming.name_key(stem))
        next_number[naming.name_key(top)] = number + 1
        stems[item.source] = stem
    return stems


def _components(items: list[Item], options: dict[str, dict[str, tuple[int, str]]]) -> list[list[Item]]:
    """Split items into groups that share at least one available name, transitively.

    Groups never compete with each other, so each is solved on its own;
    this keeps the matrices tiny. Groups and their items are in path order.
    """
    items_by_key: dict[str, list[Item]] = {}
    for item in items:
        for key in options[item.source]:
            items_by_key.setdefault(key, []).append(item)

    seen_items: set[str] = set()
    seen_keys: set[str] = set()
    components = []
    for start in items:  # path order
        if start.source in seen_items:
            continue
        seen_items.add(start.source)
        component, to_visit = [], [start]
        while to_visit:
            item = to_visit.pop()
            component.append(item)
            for key in options[item.source]:
                if key in seen_keys:
                    continue  # every item sharing this name is already queued
                seen_keys.add(key)
                for neighbour in items_by_key[key]:
                    if neighbour.source not in seen_items:
                        seen_items.add(neighbour.source)
                        to_visit.append(neighbour)
        components.append(sorted(component, key=lambda item: item.source))
    return components


def _solve_component(
    rows: list[Item], options: dict[str, dict[str, tuple[int, str]]], suffix_penalty: int
) -> list[tuple[Item, str | None]]:
    """Pick the best set of names for one group; returns ``(item, name key or None)`` pairs.

    ``None`` means the item is numbered (its top name plus a number).

    How the problem is set up, step by step:

    1. Every item can always fall back to being numbered, so only the
       *gain* of a real name over that fallback matters:
       ``gain = (score + score/1000) - max(top_score - suffix_penalty, 0)``.
       Names with no positive gain are left out. Now every item may simply
       stay "unmatched" (= numbered), and the task is to match items to
       distinct names with the largest total gain.
    2. Everything is multiplied by 1000 so values are whole numbers and
       ties are exact: ``gain = 1001 * score - 1000 * fallback``.
    3. Gains are multiplied by ``scale`` and a small tie-break part is
       added: earlier files in path order first, then better-ranked names.
       ``scale`` is larger than any possible sum of tie-break parts, so the
       tie-break can only choose between arrangements of exactly equal gain.
    4. The Hungarian algorithm needs at least as many columns as rows and
       costs O(rows^2 * columns), so the smaller side becomes the rows.
       Items as rows: columns are the names plus one private "numbered"
       column per item, worth 0. Names as rows (1000 wallpapers sharing 5
       names): columns are the items plus one private "unused" column per
       name, worth 0.
    """
    names = sorted({key for item in rows for key in options[item.source]})
    if not names:
        return [(item, None) for item in rows]

    ranks = max(len(item.candidates) for item in rows) + 1
    scale = min(len(rows), len(names)) * (len(rows) + 1) * ranks + 1
    gain: dict[tuple[int, str], int] = {}  # (row index, name key) -> scaled gain
    for row, item in enumerate(rows):
        fallback = max(int(item.candidates[0].score) - suffix_penalty, 0)
        for key, (rank, _name) in options[item.source].items():
            exact_gain = 1001 * int(item.candidates[rank].score) - 1000 * fallback
            if exact_gain > 0:
                tie_break = (len(rows) - row) * ranks + (ranks - 1 - rank)
                gain[(row, key)] = exact_gain * scale + tie_break

    chosen_key: dict[int, str] = {}  # row index -> name key; missing = numbered
    if len(names) < len(rows):
        # Rows are names; columns are items, then one "unused" column per name.
        matrix = [
            [gain.get((row, key)) for row in range(len(rows))]
            + [0 if other == index else None for other in range(len(names))]
            for index, key in enumerate(names)
        ]
        for index, column in enumerate(max_weight_assignment(matrix)):
            if column < len(rows):
                chosen_key[column] = names[index]
    else:
        # Rows are items; columns are names, then one "numbered" column per item.
        matrix = [
            [gain.get((row, key)) for key in names]
            + [0 if other == row else None for other in range(len(rows))]
            for row in range(len(rows))
        ]
        for row, column in enumerate(max_weight_assignment(matrix)):
            if column < len(names):
                chosen_key[row] = names[column]
    return [(item, chosen_key.get(row)) for row, item in enumerate(rows)]
