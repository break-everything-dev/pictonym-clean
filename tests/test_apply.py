"""Tests for rename (two-phase moves + journal) and undo, on real files in tmp_path."""

from __future__ import annotations

import io
import json
import logging
import os
from pathlib import Path

import pytest

from pictonym import apply
from pictonym.apply import find_leftover_temp_files, latest_journal, latest_plan, run_rename, run_undo
from pictonym.plan import FAILED, PLANNED, UNCHANGED, Candidate, Item, Plan, save_plan

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def base(tmp_path: Path) -> Path:
    folder = tmp_path / "images"
    folder.mkdir()
    return folder


@pytest.fixture
def state(base: Path) -> Path:
    return base / ".pictonym"  # the default state folder lives inside the base folder


def write_files(base: Path, *names: str) -> None:
    """Create files whose content is their own original name, to follow them around."""
    for name in names:
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)


def item(base: Path, source: str, target: str | None, status: str = PLANNED) -> Item:
    info = (base / source).stat()
    stem = Path(target).stem if target else ""
    return Item(
        source=source,
        size=info.st_size,
        mtime_ns=info.st_mtime_ns,
        sha256="0" * 64,
        status=status,
        candidates=[Candidate(stem, 90)] if target else [],
        chosen_rank=1 if target else None,
        target=target,
    )


def save(
    state: Path,
    base: Path,
    items: list[Item],
    *,
    allow_new_folders: bool = True,
    name: str = "plan-20261219-101500.json",
    base_dir: str | None = None,
) -> Path:
    plan = Plan(
        base_dir=base_dir if base_dir is not None else str(base),
        created="2026-12-19T10:15:00+00:00",
        settings={"style": "kebab", "organize": allow_new_folders, "allow_new_folders": allow_new_folders},
        items=items,
    )
    path = state / "plans" / name
    save_plan(plan, path)
    return path


def plan_moves(state: Path, base: Path, moves: dict[str, str], **options) -> Path:
    return save(state, base, [item(base, source, target) for source, target in moves.items()], **options)


def rename(plan_path: Path | None, base: Path, state: Path, **options) -> tuple[int, str]:
    out = io.StringIO()
    options.setdefault("yes", True)
    options.setdefault("dry_run", False)
    code = run_rename(plan_path, base, state, out=out, **options)
    return code, out.getvalue()


def undo(base: Path, state: Path, journal: Path | None = None, **options) -> tuple[int, str]:
    out = io.StringIO()
    options.setdefault("yes", True)
    code = run_undo(journal, base, state, out=out, **options)
    return code, out.getvalue()


def contents(base: Path) -> dict[str, str]:
    """Every file under ``base`` (except the state folder) -> its content."""
    result = {}
    for path in sorted(base.rglob("*")):
        relative = path.relative_to(base).as_posix()
        if relative.startswith(".pictonym/") or not path.is_file():
            continue
        result[relative] = path.read_text()
    return result


def journal_lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def crash_after(monkeypatch: pytest.MonkeyPatch, moves_allowed: int) -> None:
    """Make every file move after the first ``moves_allowed`` raise, like a power cut."""
    real_move = apply._move_no_replace
    done = []

    def move_then_crash(source: Path, target: Path) -> None:
        if len(done) == moves_allowed:
            raise RuntimeError("simulated crash")
        done.append(target)
        real_move(source, target)

    monkeypatch.setattr(apply, "_move_no_replace", move_then_crash)


# ---------------------------------------------------------------------------
# rename: the happy paths
# ---------------------------------------------------------------------------


def test_simple_rename_writes_journal(base, state):
    write_files(base, "IMG_0042.JPG")
    plan_path = plan_moves(state, base, {"IMG_0042.JPG": "misty-alpine-lake.jpg"})

    code, out = rename(plan_path, base, state)

    assert code == 0
    assert contents(base) == {"misty-alpine-lake.jpg": "IMG_0042.JPG"}
    journal = latest_journal(state)
    assert journal is not None and f"Journal: {journal}" in out
    header, *steps = journal_lines(journal)
    assert header["format"] == "pictonym-journal" and header["command"] == "rename"
    assert header["plan"] == str(plan_path)
    assert [step["step"] for step in steps] == ["tmp", "final"]
    assert steps[0]["from"] == "IMG_0042.JPG" and steps[0]["to"].startswith(".pictonym-tmp-")
    assert steps[1]["to"] == "misty-alpine-lake.jpg"
    assert "Renamed 1 file." in out and "misty-alpine-lake.jpg" in out


def test_swap(base, state):
    write_files(base, "a.jpg", "b.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "b.jpg", "b.jpg": "a.jpg"})
    assert rename(plan_path, base, state)[0] == 0
    assert contents(base) == {"a.jpg": "b.jpg", "b.jpg": "a.jpg"}
    assert find_leftover_temp_files(base) == []


def test_three_cycle(base, state):
    write_files(base, "a.jpg", "b.jpg", "c.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "b.jpg", "b.jpg": "c.jpg", "c.jpg": "a.jpg"})
    assert rename(plan_path, base, state)[0] == 0
    assert contents(base) == {"b.jpg": "a.jpg", "c.jpg": "b.jpg", "a.jpg": "c.jpg"}


def test_chain(base, state):
    write_files(base, "a.jpg", "b.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "b.jpg", "b.jpg": "c.jpg"})
    assert rename(plan_path, base, state)[0] == 0
    assert contents(base) == {"b.jpg": "a.jpg", "c.jpg": "b.jpg"}


def test_case_only_rename(base, state):
    write_files(base, "Lake.JPG")
    plan_path = plan_moves(state, base, {"Lake.JPG": "lake.jpg"})
    assert rename(plan_path, base, state)[0] == 0
    assert contents(base) == {"lake.jpg": "Lake.JPG"}


def test_target_that_is_the_source_itself_is_accepted(base):
    # On a case-insensitive file system, "foo.jpg" *is* "Foo.JPG". A hard link
    # reproduces "same file under the target's spelling" on any file system.
    write_files(base, "Foo.JPG")
    os.link(base / "Foo.JPG", base / "foo.jpg")
    moves, skipped = apply._validate([item(base, "Foo.JPG", "foo.jpg")], base, allow_new_folders=False)
    assert skipped == {}
    assert [(move.source, move.target) for move in moves] == [("Foo.JPG", "foo.jpg")]


def test_unchanged_and_failed_items_are_left_alone(base, state):
    write_files(base, "lake.jpg", "broken.webp", "a.jpg")
    failed = item(base, "broken.webp", None, status=FAILED)
    failed.error = "cannot read image"
    items = [item(base, "lake.jpg", "lake.jpg", status=UNCHANGED), failed, item(base, "a.jpg", "pond.jpg")]
    code, out = rename(save(state, base, items), base, state)
    assert code == 0
    assert contents(base) == {"lake.jpg": "lake.jpg", "broken.webp": "broken.webp", "pond.jpg": "a.jpg"}
    assert "1 to rename, 1 unchanged, 1 failed in assess." in out


def test_target_on_a_file_that_stays_is_skipped(base, state):
    write_files(base, "sunset.jpg", "a.jpg")
    items = [item(base, "sunset.jpg", None, status=FAILED), item(base, "a.jpg", "sunset.jpg")]
    code, out = rename(save(state, base, items), base, state)
    assert code == 3
    assert contents(base) == {"sunset.jpg": "sunset.jpg", "a.jpg": "a.jpg"}
    assert "skipped: sunset.jpg already exists" in out


def test_latest_plan_is_used_by_default(base, state):
    write_files(base, "a.jpg")
    plan_moves(state, base, {"a.jpg": "old.jpg"}, name="plan-20261219-101500.json")
    plan_moves(state, base, {"a.jpg": "newest.jpg"}, name="plan-20261219-101500-2.json")
    plan_moves(state, base, {"a.jpg": "older.jpg"}, name="plan-20261218-235959.json")
    assert latest_plan(state).name == "plan-20261219-101500-2.json"
    assert rename(None, base, state)[0] == 0
    assert contents(base) == {"newest.jpg": "a.jpg"}


def test_moving_into_new_folders_and_undo_removes_them(base, state):
    write_files(base, "a.jpg", "b.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "nature/forest/lake.jpg", "b.jpg": "nature/pond.jpg"})

    assert rename(plan_path, base, state)[0] == 0
    assert contents(base) == {"nature/forest/lake.jpg": "a.jpg", "nature/pond.jpg": "b.jpg"}
    journal = latest_journal(state)
    mkdirs = [step["path"] for step in journal_lines(journal) if step.get("step") == "mkdir"]
    assert mkdirs == ["nature", "nature/forest"]

    code, out = undo(base, state)
    assert code == 0
    assert contents(base) == {"a.jpg": "a.jpg", "b.jpg": "b.jpg"}
    assert not (base / "nature").exists()
    assert not journal.exists() and journal.with_name(journal.name + ".undone").exists()
    assert latest_journal(state) is None
    assert "Restored 2 files." in out
    undo_journals = list((state / "journal").glob("undo-*.jsonl"))
    assert len(undo_journals) == 1
    assert [step.get("step") for step in journal_lines(undo_journals[0])[1:]].count("rmdir") == 2


def test_undo_keeps_created_folder_that_is_not_empty(base, state):
    write_files(base, "a.jpg")
    rename(plan_moves(state, base, {"a.jpg": "nature/lake.jpg"}), base, state)
    (base / "nature" / "notes.txt").write_text("added later")
    assert undo(base, state)[0] == 0
    assert contents(base) == {"a.jpg": "a.jpg", "nature/notes.txt": "added later"}


def test_rename_then_undo_of_a_swap(base, state):
    write_files(base, "a.jpg", "b.jpg", "c.jpg")
    rename(plan_moves(state, base, {"a.jpg": "b.jpg", "b.jpg": "a.jpg", "c.jpg": "lake.jpg"}), base, state)
    assert undo(base, state)[0] == 0
    assert contents(base) == {"a.jpg": "a.jpg", "b.jpg": "b.jpg", "c.jpg": "c.jpg"}
    assert find_leftover_temp_files(base) == []


# ---------------------------------------------------------------------------
# rename: validation
# ---------------------------------------------------------------------------


def test_stale_file_is_skipped(base, state):
    write_files(base, "a.jpg", "b.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg", "b.jpg": "pond.jpg"})
    (base / "a.jpg").write_text("edited after assess")

    code, out = rename(plan_path, base, state)

    assert code == 3
    assert contents(base) == {"a.jpg": "edited after assess", "pond.jpg": "b.jpg"}
    assert "skipped: changed since assess" in out


def test_stale_side_of_a_swap_blocks_the_other_side(base, state):
    write_files(base, "a.jpg", "b.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "b.jpg", "b.jpg": "a.jpg"})
    os.utime(base / "a.jpg", ns=(1, 1))  # same size, different mtime

    code, out = rename(plan_path, base, state)

    assert code == 3
    assert contents(base) == {"a.jpg": "a.jpg", "b.jpg": "b.jpg"}
    assert "skipped: a.jpg already exists" in out
    assert "Nothing to rename." in out
    assert latest_journal(state) is None


def test_edited_plan_with_duplicate_target(base, state):
    write_files(base, "a.jpg", "b.jpg", "c.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg", "b.jpg": "LAKE.jpg", "c.jpg": "pond.jpg"})
    code, out = rename(plan_path, base, state)
    assert code == 3
    assert contents(base) == {"a.jpg": "a.jpg", "b.jpg": "b.jpg", "pond.jpg": "c.jpg"}
    assert "same target as" in out


@pytest.mark.parametrize("target", ["../x.jpg", "sub/../../x.jpg", ".pictonym/x.jpg", ".hidden.jpg", ""])
def test_target_outside_base_or_hidden_is_skipped(base, state, target):
    write_files(base, "a.jpg")
    plan_path = save(state, base, [item(base, "a.jpg", target or None)])
    code, _out = rename(plan_path, base, state)
    assert code == 3
    assert contents(base) == {"a.jpg": "a.jpg"}
    assert not (base.parent / "x.jpg").exists()
    assert not (state / "x.jpg").exists()


def test_absolute_target_is_skipped(base, state, tmp_path):
    write_files(base, "a.jpg")
    outside = tmp_path / "elsewhere.jpg"
    code, _out = rename(plan_moves(state, base, {"a.jpg": str(outside)}), base, state)
    assert code == 3
    assert not outside.exists()
    assert contents(base) == {"a.jpg": "a.jpg"}


def test_source_outside_base_is_skipped(base, state, tmp_path):
    (tmp_path / "secret.jpg").write_text("outside")
    write_files(base, "a.jpg")
    bad = item(base, "a.jpg", "stolen.jpg")
    bad.source = "../secret.jpg"
    code, _out = rename(save(state, base, [bad]), base, state)
    assert code == 3
    assert (tmp_path / "secret.jpg").read_text() == "outside"
    assert contents(base) == {"a.jpg": "a.jpg"}


def test_symlinked_target_folder_is_refused(base, state, tmp_path):
    (tmp_path / "outside").mkdir()
    (base / "link").symlink_to(tmp_path / "outside", target_is_directory=True)
    write_files(base, "a.jpg")
    code, _out = rename(plan_moves(state, base, {"a.jpg": "link/lake.jpg"}), base, state)
    assert code == 3
    assert list((tmp_path / "outside").iterdir()) == []


@pytest.mark.parametrize("existing", ["lake.jpg", "LAKE.jpg"])
def test_existing_file_that_is_not_moving_blocks_target(base, state, existing):
    write_files(base, "a.jpg")
    (base / existing).write_text("keep me")
    code, out = rename(plan_moves(state, base, {"a.jpg": "lake.jpg"}), base, state)
    assert code == 3
    assert contents(base) == {"a.jpg": "a.jpg", existing: "keep me"}
    assert f"skipped: {existing} already exists" in out


def test_new_folder_needs_permission_from_plan(base, state):
    write_files(base, "a.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "nature/lake.jpg"}, allow_new_folders=False)
    code, out = rename(plan_path, base, state)
    assert code == 3
    assert not (base / "nature").exists()
    assert "skipped: new folder nature/ not allowed by the plan" in out


def test_new_folder_differing_only_in_case_is_refused(base, state):
    write_files(base, "a.jpg", "Nature/x.jpg")
    code, out = rename(plan_moves(state, base, {"a.jpg": "nature/lake.jpg"}), base, state)
    assert code == 3
    assert not (base / "nature").exists()
    assert "differs only in case" in out


def test_other_base_dir_logs_warning_and_continues(base, state, caplog):
    write_files(base, "a.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg"}, base_dir="/somewhere/else")
    with caplog.at_level(logging.WARNING, logger="pictonym.apply"):
        code, _out = rename(plan_path, base, state)
    assert code == 0
    assert contents(base) == {"lake.jpg": "a.jpg"}
    assert any("/somewhere/else" in record.getMessage() for record in caplog.records)


def test_missing_or_bad_plan_is_an_error(base, state):
    assert rename(None, base, state)[0] == 1
    bad = state / "plans" / "plan-20261219-101500.json"
    bad.parent.mkdir(parents=True)
    bad.write_text("{not json")
    assert rename(bad, base, state)[0] == 1


# ---------------------------------------------------------------------------
# rename: confirmation and dry run
# ---------------------------------------------------------------------------


def test_dry_run_changes_nothing(base, state):
    write_files(base, "a.jpg", "b.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "nature/b.jpg", "b.jpg": "a.jpg"})
    code, out = rename(plan_path, base, state, yes=False, dry_run=True, stdin_isatty=False)
    assert code == 0
    assert contents(base) == {"a.jpg": "a.jpg", "b.jpg": "b.jpg"}
    assert not (state / "journal").exists()
    assert not (base / "nature").exists()
    assert "Dry run: 2 files would be renamed" in out


def test_non_tty_without_yes_refuses(base, state, caplog):
    write_files(base, "a.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg"})

    def no_input(prompt: str) -> str:
        raise AssertionError("must not prompt when stdin is not a terminal")

    with caplog.at_level(logging.ERROR, logger="pictonym.apply"):
        code, _out = rename(plan_path, base, state, yes=False, input_fn=no_input, stdin_isatty=False)
    assert code == 1
    assert contents(base) == {"a.jpg": "a.jpg"}
    assert any("--yes" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize(("answer", "renamed"), [("y", True), ("YES", True), ("n", False), ("", False)])
def test_prompt_on_a_terminal(base, state, answer, renamed):
    write_files(base, "a.jpg", "b.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg", "b.jpg": "pond.jpg"})
    prompts = []

    def fake_input(prompt: str) -> str:
        prompts.append(prompt)
        return answer

    code, _out = rename(plan_path, base, state, yes=False, input_fn=fake_input, stdin_isatty=True)
    assert code == 0
    assert prompts == ["Rename 2 files? [y/N] "]
    expected = {"lake.jpg": "a.jpg", "pond.jpg": "b.jpg"} if renamed else {"a.jpg": "a.jpg", "b.jpg": "b.jpg"}
    assert contents(base) == expected


# ---------------------------------------------------------------------------
# rename: trouble during the run
# ---------------------------------------------------------------------------


def test_target_appearing_mid_run_fails_only_that_item(base, state, monkeypatch):
    write_files(base, "a.jpg", "b.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg", "b.jpg": "pond.jpg"})
    real_move = apply._move_no_replace

    def move_with_intruder(source: Path, target: Path) -> None:
        if target.name == "lake.jpg":
            target.write_text("intruder")  # another program creates the file just now
        real_move(source, target)

    monkeypatch.setattr(apply, "_move_no_replace", move_with_intruder)
    code, out = rename(plan_path, base, state)

    assert code == 3
    assert contents(base) == {"a.jpg": "a.jpg", "lake.jpg": "intruder", "pond.jpg": "b.jpg"}
    assert find_leftover_temp_files(base) == []
    assert "Renamed 1 of 2 files; 1 failed" in out
    steps = [step["step"] for step in journal_lines(latest_journal(state))[1:]]
    assert steps == ["tmp", "tmp", "back", "final"]


def test_move_no_replace_never_overwrites(tmp_path):
    (tmp_path / "a").write_text("a")
    (tmp_path / "b").write_text("b")
    with pytest.raises(FileExistsError):
        apply._move_no_replace(tmp_path / "a", tmp_path / "b")
    assert (tmp_path / "a").read_text() == "a" and (tmp_path / "b").read_text() == "b"


def test_move_no_replace_without_hard_links(tmp_path, monkeypatch):
    def no_links(source, target):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "link", no_links)
    (tmp_path / "a").write_text("a")
    apply._move_no_replace(tmp_path / "a", tmp_path / "c")
    assert (tmp_path / "c").read_text() == "a" and not (tmp_path / "a").exists()
    (tmp_path / "b").write_text("b")
    with pytest.raises(FileExistsError):
        apply._move_no_replace(tmp_path / "c", tmp_path / "b")


def test_crash_in_the_middle_then_undo_restores_originals(base, state, monkeypatch):
    write_files(base, "a.jpg", "b.jpg", "c.jpg", "d.jpg")
    plan_path = plan_moves(
        state,
        base,
        {"a.jpg": "b.jpg", "b.jpg": "c.jpg", "c.jpg": "a.jpg", "d.jpg": "nature/lake.jpg"},
    )
    crash_after(monkeypatch, 6)  # 4 moves to temporary names, 2 final moves, then the crash
    with pytest.raises(RuntimeError):
        rename(plan_path, base, state)
    monkeypatch.undo()

    assert len(find_leftover_temp_files(base)) == 2  # the half-done state the crash left behind
    code, out = undo(base, state)

    assert code == 0, out
    assert contents(base) == {"a.jpg": "a.jpg", "b.jpg": "b.jpg", "c.jpg": "c.jpg", "d.jpg": "d.jpg"}
    assert find_leftover_temp_files(base) == []
    assert not (base / "nature").exists()


def test_rename_warns_about_leftovers_from_an_interrupted_run(base, state, monkeypatch, caplog):
    write_files(base, "a.jpg", "b.jpg", "sub/c.jpg")
    crash_after(monkeypatch, 1)
    with pytest.raises(RuntimeError):
        rename(plan_moves(state, base, {"a.jpg": "lake.jpg", "b.jpg": "pond.jpg"}), base, state)
    monkeypatch.undo()
    leftovers = find_leftover_temp_files(base)
    assert len(leftovers) == 1 and leftovers[0].parent == base

    plan_path = plan_moves(state, base, {"b.jpg": "pond.jpg"}, name="plan-20261219-110000.json")
    with caplog.at_level(logging.WARNING, logger="pictonym.apply"):
        assert rename(plan_path, base, state)[0] == 0
    warnings = [
        record.getMessage() for record in caplog.records if "interrupted rename" in record.getMessage()
    ]
    assert len(warnings) == 1 and "pictonym undo" in warnings[0] and leftovers[0].name in warnings[0]


def test_find_leftover_temp_files_skips_hidden_folders(base):
    write_files(
        base,
        ".pictonym-tmp-20261219-102000-abc123-0.jpg",
        "sub/.pictonym-tmp-20261219-102000-abc123-1.png",
        ".pictonym/.pictonym-tmp-not-searched.jpg",
        ".git/.pictonym-tmp-not-searched.jpg",
        "normal.jpg",
    )
    assert [path.relative_to(base).as_posix() for path in find_leftover_temp_files(base)] == [
        ".pictonym-tmp-20261219-102000-abc123-0.jpg",
        "sub/.pictonym-tmp-20261219-102000-abc123-1.png",
    ]


def test_damaged_last_journal_line_is_ignored(base, state):
    write_files(base, "a.jpg")
    rename(plan_moves(state, base, {"a.jpg": "lake.jpg"}), base, state)
    journal = latest_journal(state)
    with journal.open("a") as handle:
        handle.write('{"step": "fin')  # a crash while writing the next line
    assert undo(base, state)[0] == 0
    assert contents(base) == {"a.jpg": "a.jpg"}


# ---------------------------------------------------------------------------
# undo
# ---------------------------------------------------------------------------


def test_undo_without_journal_is_an_error(base, state):
    assert undo(base, state)[0] == 1


def test_undo_twice_finds_nothing_the_second_time(base, state):
    write_files(base, "a.jpg")
    rename(plan_moves(state, base, {"a.jpg": "lake.jpg"}), base, state)
    assert undo(base, state)[0] == 0
    assert undo(base, state)[0] == 1
    assert contents(base) == {"a.jpg": "a.jpg"}


def test_undo_non_tty_without_yes_refuses(base, state):
    write_files(base, "a.jpg")
    rename(plan_moves(state, base, {"a.jpg": "lake.jpg"}), base, state)
    code, _out = undo(base, state, yes=False, stdin_isatty=False)
    assert code == 1
    assert contents(base) == {"lake.jpg": "a.jpg"}
    assert latest_journal(state) is not None


def test_undo_prompt_lists_moves(base, state):
    write_files(base, "a.jpg", "b.jpg")
    rename(plan_moves(state, base, {"a.jpg": "lake.jpg", "b.jpg": "pond.jpg"}), base, state)
    prompts = []

    def fake_input(prompt: str) -> str:
        prompts.append(prompt)
        return "y"

    code, out = undo(base, state, yes=False, input_fn=fake_input, stdin_isatty=True)
    assert code == 0
    assert prompts == ["Undo 2 renames? [y/N] "]
    assert "lake.jpg  ->  a.jpg" in out


def test_undo_skips_problem_files_never_overwrites_and_can_be_retried(base, state):
    write_files(base, "a.jpg", "b.jpg", "c.jpg")
    rename(
        plan_moves(state, base, {"a.jpg": "lake.jpg", "b.jpg": "pond.jpg", "c.jpg": "hill.jpg"}),
        base,
        state,
    )
    journal = latest_journal(state)
    (base / "lake.jpg").rename(base / "renamed-by-hand.jpg")  # the user moved it
    (base / "b.jpg").write_text("new file with the old name")  # the old name is taken

    code, out = undo(base, state)

    assert code == 3
    assert contents(base) == {
        "renamed-by-hand.jpg": "a.jpg",
        "b.jpg": "new file with the old name",
        "pond.jpg": "b.jpg",  # stays under its visible name, never at a temporary one
        "c.jpg": "c.jpg",
    }
    assert find_leftover_temp_files(base) == []
    assert "Restored 1 file." in out and "2 files could not be restored" in out
    assert latest_journal(state) == journal  # still active, so undo can be run again

    # The user fixes both problems and runs undo again; c.jpg is recognised as already back.
    (base / "b.jpg").rename(base / "kept-elsewhere.jpg")
    (base / "renamed-by-hand.jpg").rename(base / "lake.jpg")
    code, out = undo(base, state)
    assert code == 0, out
    assert contents(base) == {
        "a.jpg": "a.jpg",
        "b.jpg": "b.jpg",
        "c.jpg": "c.jpg",
        "kept-elsewhere.jpg": "new file with the old name",
    }
    assert latest_journal(state) is None


def test_damaged_or_foreign_journal_is_refused(base, state):
    folder = state / "journal"
    folder.mkdir(parents=True)
    header = json.dumps({"format": "pictonym-journal", "version": 1})
    middle = folder / "rename-20261219-102000.jsonl"
    middle.write_text(header + "\n{broken\n" + json.dumps({"step": "tmp", "from": "a", "to": "b"}) + "\n")
    assert undo(base, state, middle)[0] == 1
    escape = folder / "rename-20261219-102001.jsonl"
    escape.write_text(header + "\n" + json.dumps({"step": "final", "from": "a.jpg", "to": "../x"}) + "\n")
    assert undo(base, state, escape)[0] == 1
    foreign = folder / "rename-20261219-102002.jsonl"
    foreign.write_text('{"hello": "world"}\n')
    assert undo(base, state, foreign)[0] == 1


def test_latest_journal_orders_same_second_runs(state):
    folder = state / "journal"
    folder.mkdir(parents=True)
    for name in [
        "rename-20261219-102000.jsonl",
        "rename-20261219-102000-2.jsonl",
        "rename-20261219-101000.jsonl",
        "rename-20261219-103000.jsonl.undone",
        "undo-20261219-104000.jsonl",
    ]:
        (folder / name).write_text("")
    assert latest_journal(state).name == "rename-20261219-102000-2.jsonl"
