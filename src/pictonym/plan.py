"""The plan file: what ``assess`` decided and ``rename`` will apply.

A plan is plain, indented JSON so people can read it and even edit the
``target`` of an item before renaming. See ``docs/dev/DESIGN.md`` for the
format. This module only converts between JSON and dataclasses and checks
the basic shape; ``apply`` re-validates targets against the disk.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

PLAN_FORMAT = "pictonym-plan"
PLAN_VERSION = 1

# Item statuses.
PLANNED = "planned"  # will be renamed/moved by `rename`
UNCHANGED = "unchanged"  # already has the chosen name and folder
FAILED = "failed"  # no usable model answer; the file is left alone
STATUSES = (PLANNED, UNCHANGED, FAILED)


class PlanError(Exception):
    """The plan file is missing, unreadable or not a Pictonym plan."""


@dataclass
class Candidate:
    """One name proposed by the model (already normalised and styled)."""

    name: str
    score: int
    rationale: str = ""


@dataclass
class Item:
    """One image in the plan. Paths are relative to the base folder, POSIX style."""

    source: str
    size: int
    mtime_ns: int
    sha256: str
    status: str = PLANNED
    error: str | None = None
    description: str = ""
    candidates: list[Candidate] = field(default_factory=list)
    category: str | None = None
    chosen_rank: int | None = None  # 1-based rank of the chosen candidate
    fallback: bool = False  # True when a numbered duplicate had to be used
    target: str | None = None  # relative path after renaming


@dataclass
class Plan:
    base_dir: str
    created: str
    settings: dict[str, Any]
    items: list[Item] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "format": PLAN_FORMAT,
            "version": PLAN_VERSION,
            "created": self.created,
            "base_dir": self.base_dir,
            "settings": self.settings,
            "items": [asdict(item) for item in self.items],
        }


def save_plan(plan: Plan, path: Path) -> None:
    """Write the plan atomically (temp file + rename), creating parent folders."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(plan.to_json(), fh, indent=2, ensure_ascii=False)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def load_plan(path: Path) -> Plan:
    """Read a plan file, raising :class:`PlanError` with a readable reason."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise PlanError(f"plan not found: {path}") from None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PlanError(f"cannot read plan {path}: {exc}") from None
    if not isinstance(data, dict) or data.get("format") != PLAN_FORMAT:
        raise PlanError(f"{path} is not a Pictonym plan")
    if data.get("version") != PLAN_VERSION:
        raise PlanError(
            f"{path} has plan version {data.get('version')!r}; this Pictonym reads version {PLAN_VERSION}"
        )
    try:
        items = [_item_from_json(raw) for raw in data["items"]]
        return Plan(
            base_dir=str(data["base_dir"]),
            created=str(data["created"]),
            settings=dict(data["settings"]),
            items=items,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise PlanError(f"{path} is damaged: {exc}") from None


def _item_from_json(raw: dict[str, Any]) -> Item:
    candidates = [
        Candidate(name=str(c["name"]), score=int(c["score"]), rationale=str(c.get("rationale", "")))
        for c in raw.get("candidates", [])
    ]
    status = raw.get("status", PLANNED)
    if status not in STATUSES:
        raise ValueError(f"unknown status {status!r} for {raw.get('source')!r}")
    return Item(
        source=str(raw["source"]),
        size=int(raw["size"]),
        mtime_ns=int(raw["mtime_ns"]),
        sha256=str(raw["sha256"]),
        status=status,
        error=raw.get("error"),
        description=str(raw.get("description", "")),
        candidates=candidates,
        category=raw.get("category"),
        chosen_rank=raw.get("chosen_rank"),
        fallback=bool(raw.get("fallback", False)),
        target=raw.get("target"),
    )
