"""Applying a plan to disk (``rename``) and reversing it (``undo``): start here.

These are the only two commands that move the user's files, so the rules
are strict (DESIGN "Rename" and "Undo"):

* Everything is checked again against the disk first. A problem with one
  file skips that file; it never aborts the run. A plan or journal made for
  another folder is refused.
* Nothing is ever overwritten. Files move in two phases (current name ->
  temporary name in its own folder -> new name), so swaps (``a <-> b``),
  cycles and chains are safe. A file whose second step fails goes back to
  its old name.
* Before the first move, the journal gets one *intent* line per file: its
  source, temporary and target names plus its size, modification time and
  SHA-256. Whatever happens later (Ctrl+C, a crash, ``kill -9``), every file
  is under one of those three names, and ``undo`` finds it there.
* Ctrl+C is held back while a file moves and its journal line is written,
  so the two always happen together. Ctrl+C during ``rename`` puts every
  file already moved back, then exits with code 130.

This module is what the CLI imports. The work is split into modules that
each do one job; read them in this order:

* :mod:`.rename`: the ``rename`` command (find the plan, check, ask, move).
* :mod:`.undo`: the ``undo`` command, and putting files back after Ctrl+C.
* :mod:`.plan_lookup`: which plan, and what earlier runs of it already did.
* :mod:`.validate`: checking a plan's items against the disk.
* :mod:`.moves`: the two-phase, never-overwrite move engine and the Ctrl+C guard.
* :mod:`.journal`: the journal file (format, writing, reading, finding).
* :mod:`.locate`: recognising a renamed file on disk.
* :mod:`.paths` and :mod:`.console`: small helpers they share.
"""

from .journal import latest_journal
from .moves import find_leftover_temp_files
from .plan_lookup import latest_plan
from .rename import run_rename
from .undo import run_undo

__all__ = ["find_leftover_temp_files", "latest_journal", "latest_plan", "run_rename", "run_undo"]
