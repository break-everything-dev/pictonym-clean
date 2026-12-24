"""Tests for rename (two-phase moves + journal) and undo, on real files in tmp_path."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import signal
from pathlib import Path

import pytest

from pictonym import moves as move_engine
from pictonym.apply import find_leftover_temp_files, latest_journal, latest_plan, run_rename, run_undo
from pictonym.plan import FAILED, PLANNED, UNCHANGED, Candidate, Item, Plan, save_plan
from pictonym.validate import validate_plan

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
    path = base / source
    info = path.stat()
    stem = Path(target).stem if target else ""
    return Item(
        source=source,
        size=info.st_size,
        mtime_ns=info.st_mtime_ns,
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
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


def steps_of(path: Path) -> list[str]:
    return [line["step"] for line in journal_lines(path)[1:]]


def crash_after(monkeypatch: pytest.MonkeyPatch, moves_allowed: int) -> None:
    """Make every file move after the first ``moves_allowed`` raise, like a crash."""
    real_move = move_engine.move_no_replace
    done = []

    def move_then_crash(source: Path, target: Path) -> None:
        if len(done) == moves_allowed:
            raise RuntimeError("simulated crash")
        done.append(target)
        real_move(source, target)

    monkeypatch.setattr(move_engine, "move_no_replace", move_then_crash)


def ctrl_c_after(monkeypatch: pytest.MonkeyPatch, moves_allowed: int) -> None:
    """Send a real SIGINT to this process right after the first ``moves_allowed`` moves."""
    real_move = move_engine.move_no_replace
    done = []

    def move_then_signal(source: Path, target: Path) -> None:
        real_move(source, target)
        done.append(target)
        if len(done) == moves_allowed:
            os.kill(os.getpid(), signal.SIGINT)

    monkeypatch.setattr(move_engine, "move_no_replace", move_then_signal)


# ---------------------------------------------------------------------------
# rename: the happy paths
# ---------------------------------------------------------------------------


def test_simple_rename_writes_intents_then_steps(base, state):
    write_files(base, "IMG_0042.JPG")
    plan_path = plan_moves(state, base, {"IMG_0042.JPG": "misty-alpine-lake.jpg"})

    code, out = rename(plan_path, base, state)

    assert code == 0
    assert contents(base) == {"misty-alpine-lake.jpg": "IMG_0042.JPG"}
    journal = latest_journal(state, base)
    assert journal is not None and f"Journal: {journal}" in out
    header, intent, *steps = journal_lines(journal)
    assert header["format"] == "pictonym-journal" and header["command"] == "rename"
    assert header["plan"] == str(plan_path.resolve())
    assert intent["step"] == "intent" and intent["source"] == "IMG_0042.JPG"
    assert intent["target"] == "misty-alpine-lake.jpg" and intent["temp"].startswith(".pictonym-tmp-")
    assert intent["size"] == len("IMG_0042.JPG")
    assert [step["step"] for step in steps] == ["tmp", "final"]
    assert "1 renamed, 0 unchanged, 0 skipped, 0 failed (1 in the plan)." in out
    assert f"To reverse: pictonym undo {base}" in out and "--state-dir" not in out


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


def test_target_that_is_the_source_entry_itself_is_accepted(base, monkeypatch):
    # On a case-insensitive file system the folder lists "Foo.JPG" while the
    # target is spelt "foo.jpg", and both names lead to the same entry.
    write_files(base, "Foo.JPG")
    real_lstat = os.lstat

    def case_insensitive_lstat(path, *args, **kwargs):
        if Path(path).name == "foo.jpg":
            path = Path(path).with_name("Foo.JPG")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(move_engine, "listdir", lambda path: ["Foo.JPG"] if Path(path) == base else [])
    monkeypatch.setattr(os, "lstat", case_insensitive_lstat)
    moves, skipped = validate_plan([item(base, "Foo.JPG", "FOO.jpg")], base, allow_new_folders=False)
    assert skipped == {}
    assert [(move.source, move.target) for move in moves] == [("Foo.JPG", "FOO.jpg")]


def test_unchanged_and_failed_items_are_left_alone(base, state):
    write_files(base, "lake.jpg", "broken.webp", "a.jpg")
    failed = item(base, "broken.webp", None, status=FAILED)
    failed.error = "cannot read image"
    items = [item(base, "lake.jpg", "lake.jpg", status=UNCHANGED), failed, item(base, "a.jpg", "pond.jpg")]
    code, out = rename(save(state, base, items), base, state)
    assert code == 0
    assert contents(base) == {"lake.jpg": "lake.jpg", "broken.webp": "broken.webp", "pond.jpg": "a.jpg"}
    assert "1 to rename, 1 unchanged, 0 skipped, 1 failed in assess (3 in the plan)." in out
    assert "1 renamed, 1 unchanged, 0 skipped, 1 failed (3 in the plan)." in out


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
    assert latest_plan(state, base).name == "plan-20261219-101500-2.json"
    assert rename(None, base, state)[0] == 0
    assert contents(base) == {"newest.jpg": "a.jpg"}


def test_shared_state_dir_picks_the_plan_and_journal_of_each_folder(tmp_path):
    shared = tmp_path / "pictonym-state"
    first, second = tmp_path / "first", tmp_path / "second"
    write_files(first, "a.jpg")
    write_files(second, "b.jpg")
    plan_moves(shared, first, {"a.jpg": "lake.jpg"}, name="plan-20261219-100000.json")
    plan_moves(shared, second, {"b.jpg": "hill.jpg"}, name="plan-20261219-110000.json")

    code, out = rename(None, first, shared)
    assert code == 0 and contents(first) == {"lake.jpg": "a.jpg"}
    assert f"To reverse: pictonym undo {first} --state-dir {shared}" in out
    assert rename(None, second, shared)[0] == 0
    assert contents(second) == {"hill.jpg": "b.jpg"}

    assert undo(first, shared)[0] == 0
    assert contents(first) == {"a.jpg": "a.jpg"} and contents(second) == {"hill.jpg": "b.jpg"}


def test_moving_into_new_folders_and_undo_removes_them(base, state):
    write_files(base, "a.jpg", "b.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "nature/forest/lake.jpg", "b.jpg": "nature/pond.jpg"})

    assert rename(plan_path, base, state)[0] == 0
    assert contents(base) == {"nature/forest/lake.jpg": "a.jpg", "nature/pond.jpg": "b.jpg"}
    journal = latest_journal(state, base)
    mkdirs = [line["path"] for line in journal_lines(journal) if line.get("step") == "mkdir"]
    assert mkdirs == ["nature", "nature/forest"]

    code, out = undo(base, state)
    assert code == 0
    assert contents(base) == {"a.jpg": "a.jpg", "b.jpg": "b.jpg"}
    assert not (base / "nature").exists()
    assert not journal.exists() and journal.with_name(journal.name + ".undone").exists()
    assert latest_journal(state, base) is None
    assert "Restored 2 files." in out
    undo_journals = list((state / "journal").glob("undo-*.jsonl"))
    assert len(undo_journals) == 1
    assert steps_of(undo_journals[0]).count("rmdir") == 2


def test_undo_keeps_created_folder_that_is_not_empty(base, state):
    write_files(base, "a.jpg")
    rename(plan_moves(state, base, {"a.jpg": "nature/lake.jpg"}), base, state)
    (base / "nature" / "notes.txt").write_text("added later")
    assert undo(base, state)[0] == 0
    assert contents(base) == {"a.jpg": "a.jpg", "nature/notes.txt": "added later"}


def test_rename_then_undo_of_a_swap_and_a_chain(base, state):
    write_files(base, "a.jpg", "b.jpg", "c.jpg", "d.jpg")
    moves = {"a.jpg": "b.jpg", "b.jpg": "a.jpg", "c.jpg": "d.jpg", "d.jpg": "e.jpg"}
    rename(plan_moves(state, base, moves), base, state)
    assert undo(base, state)[0] == 0
    assert contents(base) == {"a.jpg": "a.jpg", "b.jpg": "b.jpg", "c.jpg": "c.jpg", "d.jpg": "d.jpg"}
    assert find_leftover_temp_files(base) == []


# ---------------------------------------------------------------------------
# rename: validation
# ---------------------------------------------------------------------------


def test_changed_file_is_skipped_with_a_hint(base, state):
    write_files(base, "a.jpg", "b.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg", "b.jpg": "pond.jpg"})
    (base / "a.jpg").write_text("edited after assess")

    code, out = rename(plan_path, base, state)

    assert code == 3
    assert contents(base) == {"a.jpg": "edited after assess", "pond.jpg": "b.jpg"}
    assert "skipped: changed since assess" in out
    assert f"1 image changed or missing since assess; run `pictonym assess {base}` again" in out


def test_touched_file_with_same_content_is_renamed(base, state):
    write_files(base, "a.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg"})
    os.utime(base / "a.jpg", ns=(1, 1))  # same size and content, new modification time
    assert rename(plan_path, base, state)[0] == 0
    assert contents(base) == {"lake.jpg": "a.jpg"}


def test_same_size_different_content_is_skipped(base, state):
    write_files(base, "a.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg"})
    (base / "a.jpg").write_text("A.JPG")  # same length, other bytes
    code, out = rename(plan_path, base, state)
    assert code == 3 and "skipped: changed since assess" in out


def test_images_not_in_the_plan_are_counted(base, state):
    write_files(base, "a.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg"})
    write_files(base, "new-one.png", "new-two.webp", "notes.txt")
    code, out = rename(plan_path, base, state, dry_run=True)
    assert code == 0
    assert (
        f"2 images in the folder are not in this plan (added since assess); run `pictonym assess {base}`"
        in out
    )


def test_changed_side_of_a_swap_blocks_the_other_side(base, state):
    write_files(base, "a.jpg", "b.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "b.jpg", "b.jpg": "a.jpg"})
    (base / "a.jpg").write_text("A.JPG")

    code, out = rename(plan_path, base, state)

    assert code == 3
    assert contents(base) == {"a.jpg": "A.JPG", "b.jpg": "b.jpg"}
    assert "skipped: a.jpg already exists" in out
    assert "Nothing to rename." in out
    assert latest_journal(state, base) is None


def test_edited_plan_with_duplicate_target(base, state):
    write_files(base, "a.jpg", "b.jpg", "c.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg", "b.jpg": "LAKE.jpg", "c.jpg": "pond.jpg"})
    code, out = rename(plan_path, base, state)
    assert code == 3
    assert contents(base) == {"a.jpg": "a.jpg", "b.jpg": "b.jpg", "pond.jpg": "c.jpg"}
    assert "same name as" in out


def test_targets_with_the_same_stem_clash(base, state):
    write_files(base, "a.jpg", "b.png")
    code, out = rename(plan_moves(state, base, {"a.jpg": "lake.jpg", "b.png": "lake.png"}), base, state)
    assert code == 3
    assert contents(base) == {"a.jpg": "a.jpg", "b.png": "b.png"}


def test_image_with_the_same_stem_blocks_but_other_files_do_not(base, state):
    write_files(base, "a.jpg", "b.jpg", "lake.PNG", "notes.txt")
    code, out = rename(plan_moves(state, base, {"a.jpg": "lake.jpg", "b.jpg": "notes.jpg"}), base, state)
    assert code == 3
    assert contents(base) == {
        "a.jpg": "a.jpg",
        "notes.jpg": "b.jpg",
        "lake.PNG": "lake.PNG",
        "notes.txt": "notes.txt",
    }
    assert "skipped: lake.PNG has the same name" in out


def test_symlink_to_the_source_is_not_the_source(base, state):
    write_files(base, "v.jpg")
    (base / "fav.jpg").symlink_to("v.jpg")
    code, out = rename(plan_moves(state, base, {"v.jpg": "fav.jpg"}), base, state)
    assert code == 3
    assert (base / "fav.jpg").is_symlink() and (base / "v.jpg").read_text() == "v.jpg"
    assert "skipped: fav.jpg already exists" in out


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


def test_plan_for_another_folder_is_refused(base, state, tmp_path, caplog):
    # ACCEPTANCE 18(b): `rename Other --plan Wallpapers/.pictonym/plans/plan.json`
    other = tmp_path / "other"
    write_files(other, "a.jpg")
    write_files(base, "a.jpg")
    plan_path = plan_moves(other / ".pictonym", other, {"a.jpg": "lake.jpg"})
    with caplog.at_level(logging.ERROR, logger="pictonym"):
        code, _out = rename(plan_path, base, state)
    assert code == 1
    assert contents(base) == {"a.jpg": "a.jpg"} and contents(other) == {"a.jpg": "a.jpg"}
    assert str(other) in caplog.text and str(base) in caplog.text


def test_missing_or_bad_plan_is_an_error(base, state, caplog):
    with caplog.at_level(logging.ERROR, logger="pictonym"):
        assert rename(None, base, state)[0] == 1
    assert "no plan found" in caplog.text and f"pictonym assess {base}" in caplog.text
    bad = state / "plans" / "plan-20261219-101500.json"
    bad.parent.mkdir(parents=True)
    bad.write_text("{not json")
    assert rename(None, base, state)[0] == 1  # the newest plan is broken: reported, not skipped


# ---------------------------------------------------------------------------
# rename: confirmation, dry run, repeats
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

    with caplog.at_level(logging.ERROR, logger="pictonym"):
        code, _out = rename(plan_path, base, state, yes=False, input_fn=no_input, stdin_isatty=False)
    assert code == 1
    assert contents(base) == {"a.jpg": "a.jpg"}
    assert "not a terminal: add --yes" in caplog.text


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


def test_ctrl_c_at_the_prompt_changes_nothing(base, state):
    write_files(base, "a.jpg")

    def interrupted(prompt: str) -> str:
        raise KeyboardInterrupt

    code, out = rename(
        plan_moves(state, base, {"a.jpg": "lake.jpg"}),
        base,
        state,
        yes=False,
        input_fn=interrupted,
        stdin_isatty=True,
    )
    assert code == 130 and "nothing was changed" in out
    assert contents(base) == {"a.jpg": "a.jpg"}


def test_running_rename_twice_says_it_was_applied(base, state, caplog):
    write_files(base, "a.jpg", "b.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg", "b.jpg": "pond.jpg"})
    assert rename(plan_path, base, state)[0] == 0
    with caplog.at_level(logging.WARNING, logger="pictonym"):
        code, out = rename(None, base, state)
    assert code == 0
    assert out.startswith("This plan was already applied at ") and len(out.splitlines()) == 1
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert contents(base) == {"lake.jpg": "a.jpg", "pond.jpg": "b.jpg"}


def test_plan_can_be_applied_again_after_undo(base, state):
    write_files(base, "a.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg"})
    rename(plan_path, base, state)
    undo(base, state)
    assert rename(plan_path, base, state)[0] == 0  # a redo
    assert contents(base) == {"lake.jpg": "a.jpg"}


# ---------------------------------------------------------------------------
# rename: trouble during the run
# ---------------------------------------------------------------------------


def test_target_appearing_mid_run_fails_only_that_item(base, state, monkeypatch):
    write_files(base, "a.jpg", "b.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg", "b.jpg": "pond.jpg"})
    real_move = move_engine.move_no_replace

    def move_with_intruder(source: Path, target: Path) -> None:
        if target.name == "lake.jpg":
            target.write_text("intruder")  # another program creates the file just now
        real_move(source, target)

    monkeypatch.setattr(move_engine, "move_no_replace", move_with_intruder)
    code, out = rename(plan_path, base, state)

    assert code == 3
    assert contents(base) == {"a.jpg": "a.jpg", "lake.jpg": "intruder", "pond.jpg": "b.jpg"}
    assert find_leftover_temp_files(base) == []
    assert "1 renamed, 0 unchanged, 0 skipped, 1 failed (2 in the plan)." in out
    assert steps_of(latest_journal(state, base)) == ["intent", "intent", "tmp", "tmp", "back", "final"]


def test_file_deleted_while_the_prompt_waits_fails_only_that_item(base, state):
    write_files(base, "a.jpg", "b.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg", "b.jpg": "pond.jpg"})

    def delete_then_answer(prompt: str) -> str:
        (base / "b.jpg").unlink()
        return "y"

    code, out = rename(plan_path, base, state, yes=False, input_fn=delete_then_answer, stdin_isatty=True)
    assert code == 3
    assert contents(base) == {"lake.jpg": "a.jpg"}
    assert "1 renamed, 0 unchanged, 0 skipped, 1 failed (2 in the plan)." in out


@pytest.mark.parametrize("moves_before_ctrl_c", [1, 4, 6])
def test_ctrl_c_during_rename_puts_everything_back(base, state, monkeypatch, caplog, moves_before_ctrl_c):
    write_files(base, "a.jpg", "b.jpg", "c.jpg", "d.jpg")
    moves = {"a.jpg": "b.jpg", "b.jpg": "c.jpg", "c.jpg": "a.jpg", "d.jpg": "nature/lake.jpg"}
    plan_path = plan_moves(state, base, moves)
    ctrl_c_after(monkeypatch, moves_before_ctrl_c)

    with caplog.at_level(logging.WARNING, logger="pictonym"):
        code, _out = rename(plan_path, base, state)

    assert code == 130
    assert contents(base) == {"a.jpg": "a.jpg", "b.jpg": "b.jpg", "c.jpg": "c.jpg", "d.jpg": "d.jpg"}
    assert find_leftover_temp_files(base) == [] and not (base / "nature").exists()
    assert "Interrupted: every file is back under its old name" in caplog.text
    assert latest_journal(state, base) is None  # nothing left to undo
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_ctrl_c_between_link_and_unlink_waits_for_the_move(base, state, monkeypatch):
    write_files(base, "a.jpg", "b.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg", "b.jpg": "pond.jpg"})
    real_link = os.link
    calls = []

    def link_then_signal(source, target, *args, **kwargs):
        real_link(source, target, *args, **kwargs)
        calls.append(target)
        if len(calls) == 3:  # in the middle of the first final move
            os.kill(os.getpid(), signal.SIGINT)

    monkeypatch.setattr(os, "link", link_then_signal)
    code, _out = rename(plan_path, base, state)
    assert code == 130
    assert contents(base) == {"a.jpg": "a.jpg", "b.jpg": "b.jpg"}
    assert find_leftover_temp_files(base) == []
    # The interrupted move finished and was journaled before the roll-back,
    # so no extra link had to be cleaned up.
    journal = next((state / "journal").glob("rename-*.jsonl.undone"))
    steps = steps_of(journal)
    assert steps[: steps.index("final") + 1] == ["intent", "intent", "tmp", "tmp", "final"]
    assert "unlink" not in steps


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


def test_kill_between_link_and_unlink_leaves_an_extra_link_that_undo_removes(base, state, monkeypatch):
    # kill -9 after os.link(temp, target) but before os.unlink(temp): the
    # file has two names and the journal has no "final" line.
    write_files(base, "a.jpg", "b.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "b.jpg", "b.jpg": "pond.jpg"})
    real_unlink = os.unlink
    calls = []

    def unlink_then_die(path, *args, **kwargs):
        calls.append(path)
        if len(calls) == 3:
            raise SystemExit("killed")
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink_then_die)
    with pytest.raises(SystemExit):
        rename(plan_path, base, state)
    monkeypatch.undo()
    assert (base / "b.jpg").stat().st_nlink == 2  # the target and the temporary name

    code, out = undo(base, state)
    assert code == 0, out
    assert contents(base) == {"a.jpg": "a.jpg", "b.jpg": "b.jpg"}
    assert (base / "a.jpg").stat().st_nlink == 1
    assert find_leftover_temp_files(base) == []
    assert latest_journal(state, base) is None


def test_crash_after_ctrl_c_roll_back_can_still_be_undone(base, state, monkeypatch):
    write_files(base, "a.jpg", "b.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "b.jpg", "b.jpg": "a.jpg"})
    crash_after(monkeypatch, 3)
    with pytest.raises(RuntimeError):
        rename(plan_path, base, state)
    monkeypatch.undo()
    assert undo(base, state)[0] == 0
    assert contents(base) == {"a.jpg": "a.jpg", "b.jpg": "b.jpg"}


def test_rename_warns_about_leftovers_from_an_interrupted_run(base, state, monkeypatch, caplog):
    write_files(base, "a.jpg", "b.jpg")
    crash_after(monkeypatch, 1)
    with pytest.raises(RuntimeError):
        rename(plan_moves(state, base, {"a.jpg": "lake.jpg", "b.jpg": "pond.jpg"}), base, state)
    monkeypatch.undo()
    leftovers = find_leftover_temp_files(base)
    assert len(leftovers) == 1 and leftovers[0].parent == base

    plan_path = plan_moves(state, base, {"b.jpg": "pond.jpg"}, name="plan-20261219-110000.json")
    with caplog.at_level(logging.WARNING, logger="pictonym"):
        assert rename(plan_path, base, state)[0] == 0
    warnings = [
        record.getMessage() for record in caplog.records if "interrupted rename" in record.getMessage()
    ]
    assert len(warnings) == 1 and "pictonym undo" in warnings[0] and leftovers[0].name in warnings[0]


def test_rerunning_an_interrupted_plan_points_to_undo(base, state, monkeypatch, caplog):
    write_files(base, "a.jpg", "b.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg", "b.jpg": "pond.jpg"})
    crash_after(monkeypatch, 1)
    with pytest.raises(RuntimeError):
        rename(plan_path, base, state)
    monkeypatch.undo()
    with caplog.at_level(logging.ERROR, logger="pictonym"):
        assert rename(plan_path, base, state)[0] == 1
    assert "was interrupted" in caplog.text and f"pictonym undo {base}" in caplog.text


def test_damaged_last_journal_line_is_ignored(base, state):
    write_files(base, "a.jpg")
    rename(plan_moves(state, base, {"a.jpg": "lake.jpg"}), base, state)
    journal = latest_journal(state, base)
    with journal.open("a") as handle:
        handle.write('{"step": "fin')  # a crash while writing the next line
    assert undo(base, state)[0] == 0
    assert contents(base) == {"a.jpg": "a.jpg"}


# ---------------------------------------------------------------------------
# undo
# ---------------------------------------------------------------------------


def test_undo_with_nothing_to_undo(base, state):
    code, out = undo(base, state)
    assert code == 0 and out == f"Nothing to undo in {base}.\n"


def test_undo_twice_says_already_undone(base, state):
    write_files(base, "a.jpg")
    rename(plan_moves(state, base, {"a.jpg": "lake.jpg"}), base, state)
    assert undo(base, state)[0] == 0
    code, out = undo(base, state)
    assert code == 0 and out.startswith("Already undone")
    assert contents(base) == {"a.jpg": "a.jpg"}


def test_several_renames_are_undone_newest_first(base, state):
    write_files(base, "a.jpg")
    rename(plan_moves(state, base, {"a.jpg": "lake.jpg"}, name="plan-20261219-100000.json"), base, state)
    second = save(state, base, [item(base, "lake.jpg", "misty_lake.jpg")], name="plan-20261219-110000.json")
    rename(second, base, state)
    assert undo(base, state)[0] == 0
    assert contents(base) == {"lake.jpg": "a.jpg"}
    assert undo(base, state)[0] == 0
    assert contents(base) == {"a.jpg": "a.jpg"}
    assert undo(base, state)[0] == 0


def test_undo_non_tty_without_yes_refuses(base, state):
    write_files(base, "a.jpg")
    rename(plan_moves(state, base, {"a.jpg": "lake.jpg"}), base, state)
    code, _out = undo(base, state, yes=False, stdin_isatty=False)
    assert code == 1
    assert contents(base) == {"lake.jpg": "a.jpg"}
    assert latest_journal(state, base) is not None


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


def test_undo_after_the_user_changed_things(base, state):
    # Scenario: one file renamed by hand, one deleted, one replaced, and a new
    # file created under an original name.
    write_files(base, "a.jpg", "b.jpg", "c.jpg", "IMG_0042.JPG", "e.jpg")
    moves = {"a.jpg": "lake.jpg", "b.jpg": "pond.jpg", "c.jpg": "hill.jpg", "IMG_0042.JPG": "sky.jpg"}
    moves["e.jpg"] = "road.jpg"
    rename(plan_moves(state, base, moves), base, state)
    (base / "lake.jpg").rename(base / "renamed-by-hand.jpg")
    (base / "pond.jpg").unlink()
    (base / "hill.jpg").write_text("someone else's picture")
    (base / "IMG_0042.JPG").write_text("a new file with an original name")

    code, out = undo(base, state)

    assert code == 3
    assert contents(base) == {
        "renamed-by-hand.jpg": "a.jpg",
        "hill.jpg": "someone else's picture",
        "IMG_0042.JPG": "a new file with an original name",
        "sky.jpg": "IMG_0042.JPG",  # visible under its new name, never at a temporary one
        "e.jpg": "e.jpg",
    }
    assert find_leftover_temp_files(base) == []
    assert "Restored 1 file." in out and "1 file could not be restored" in out
    journal = latest_journal(state, base)
    assert journal is not None  # still active: the taken name can be fixed

    # The user moves the new file away; undo again finishes, skipping the files they changed.
    (base / "IMG_0042.JPG").rename(base / "kept.jpg")
    code, out = undo(base, state)
    assert code == 3
    assert "Partly undone: 3 files had changed or been deleted" in out
    assert contents(base)["IMG_0042.JPG"] == "IMG_0042.JPG"
    assert latest_journal(state, base) is None  # done, so it cannot block older journals


def test_undo_refuses_an_undo_journal_and_another_folders_journal(base, state, tmp_path, caplog):
    write_files(base, "a.jpg")
    rename(plan_moves(state, base, {"a.jpg": "lake.jpg"}), base, state)
    rename_journal = latest_journal(state, base)
    undo(base, state)
    undo_journal = next((state / "journal").glob("undo-*.jsonl"))
    with caplog.at_level(logging.ERROR, logger="pictonym"):
        assert undo(base, state, undo_journal)[0] == 1
    assert "not a rename journal" in caplog.text

    other = tmp_path / "other"
    other.mkdir()
    done = rename_journal.with_name(rename_journal.name + ".undone")
    assert undo(other, state, done)[0] == 1
    assert str(other) in caplog.text and str(base) in caplog.text


def test_damaged_or_foreign_journal_is_refused(base, state):
    folder = state / "journal"
    folder.mkdir(parents=True)
    header = json.dumps(
        {"format": "pictonym-journal", "version": 1, "command": "rename", "base_dir": str(base)}
    )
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
        (folder / name).write_text(json.dumps({"format": "pictonym-journal", "version": 1}) + "\n")
    assert latest_journal(state).name == "rename-20261219-102000-2.jsonl"


# ---------------------------------------------------------------------------
# Fix round 2: moved folders, partly applied plans, look-alike files,
# hard links, empty journals
# ---------------------------------------------------------------------------


def test_undo_after_the_folder_was_moved(base, state, tmp_path, caplog):
    write_files(base, "x.jpg", "y.jpg")
    rename(plan_moves(state, base, {"x.jpg": "ex.jpg", "y.jpg": "why.jpg"}), base, state)
    moved = tmp_path / "renamed-folder"
    base.rename(moved)

    with caplog.at_level(logging.INFO, logger="pictonym"):
        code, out = undo(moved, moved / ".pictonym")
    assert code == 0, out
    assert contents(moved) == {"x.jpg": "x.jpg", "y.jpg": "y.jpg"}
    assert "it is kept in" in caplog.text  # a note that the journal names the old path


def test_explicit_journal_after_the_folder_was_moved(base, state, tmp_path):
    write_files(base, "x.jpg")
    rename(plan_moves(state, base, {"x.jpg": "ex.jpg"}), base, state)
    journal = latest_journal(state, base)
    moved = tmp_path / "renamed-folder"
    base.rename(moved)
    moved_journal = moved / ".pictonym" / "journal" / journal.name
    assert undo(moved, moved / ".pictonym", moved_journal)[0] == 0
    assert contents(moved) == {"x.jpg": "x.jpg"}


def test_rename_with_a_plan_of_a_moved_folder(base, state, tmp_path):
    write_files(base, "x.jpg")
    plan_moves(state, base, {"x.jpg": "ex.jpg"})
    moved = tmp_path / "renamed-folder"
    base.rename(moved)
    assert rename(None, moved, moved / ".pictonym")[0] == 0
    assert contents(moved) == {"ex.jpg": "x.jpg"}


def test_copied_folder_uses_its_own_plan_and_journal(base, state, tmp_path):
    # The plan and journal name the original folder, which still exists, but they
    # are kept in the copy's own .pictonym, so they belong to the copy.
    import shutil

    write_files(base, "x.jpg")
    rename(plan_moves(state, base, {"x.jpg": "ex.jpg"}), base, state)
    copy = tmp_path / "copy"
    shutil.copytree(base, copy)
    assert undo(copy, copy / ".pictonym")[0] == 0
    assert contents(copy) == {"x.jpg": "x.jpg"}
    assert contents(base) == {"ex.jpg": "x.jpg"}  # the original is untouched


def test_shared_state_dir_and_a_moved_folder(tmp_path, caplog):
    shared = tmp_path / "pictonym-state"
    first = tmp_path / "first"
    write_files(first, "a.jpg")
    rename(plan_moves(shared, first, {"a.jpg": "lake.jpg"}), first, shared)
    moved = tmp_path / "moved"
    first.rename(moved)

    code, out = undo(moved, shared)  # nothing for this path, but a journal for the vanished one
    assert code == 0 and "Nothing to undo" in out and "--journal" in out and str(first) in out
    journal = latest_journal(shared, moved, relations=("gone",))
    with caplog.at_level(logging.WARNING, logger="pictonym"):
        assert undo(moved, shared, journal)[0] == 0
    assert "no longer exists" in caplog.text
    assert contents(moved) == {"a.jpg": "a.jpg"}


def test_shared_state_dir_refuses_another_existing_folders_journal(tmp_path, caplog):
    shared = tmp_path / "pictonym-state"
    first, second = tmp_path / "first", tmp_path / "second"
    write_files(first, "a.jpg")
    second.mkdir()
    rename(plan_moves(shared, first, {"a.jpg": "lake.jpg"}), first, shared)
    journal = latest_journal(shared, first)
    with caplog.at_level(logging.ERROR, logger="pictonym"):
        assert undo(second, shared, journal)[0] == 1
    assert str(first) in caplog.text and str(second) in caplog.text
    assert contents(first) == {"lake.jpg": "a.jpg"}


def test_partly_applied_plan_renames_the_rest_later(base, state, monkeypatch):
    write_files(base, "a.jpg", "b.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg", "b.jpg": "pond.jpg"})
    real_move = move_engine.move_no_replace

    def blocked_once(source: Path, target: Path) -> None:
        if target.name == "pond.jpg":
            raise PermissionError(13, "Permission denied")
        real_move(source, target)

    monkeypatch.setattr(move_engine, "move_no_replace", blocked_once)
    assert rename(plan_path, base, state)[0] == 3
    monkeypatch.undo()
    assert contents(base) == {"lake.jpg": "a.jpg", "b.jpg": "b.jpg"}

    code, out = rename(plan_path, base, state)  # the cause is fixed: the rest is renamed
    assert code == 0, out
    assert "1 item of this plan was already renamed at" in out
    assert "1 renamed, 1 renamed earlier, 0 unchanged, 0 skipped, 0 failed (2 in the plan)." in out
    assert "renamed earlier" in out.splitlines()[2]  # the table row of a.jpg
    assert contents(base) == {"lake.jpg": "a.jpg", "pond.jpg": "b.jpg"}

    code, out = rename(plan_path, base, state)
    assert code == 0 and out.startswith("This plan was already applied at ")

    assert undo(base, state)[0] == 0  # the second run
    assert contents(base) == {"lake.jpg": "a.jpg", "b.jpg": "b.jpg"}
    assert undo(base, state)[0] == 0  # the first run
    assert contents(base) == {"a.jpg": "a.jpg", "b.jpg": "b.jpg"}


def test_plan_with_an_item_skipped_earlier_is_not_applied(base, state):
    write_files(base, "a.jpg", "b.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg", "b.jpg": "pond.jpg"})
    (base / "b.jpg").write_text("edited after assess")
    assert rename(plan_path, base, state)[0] == 3
    code, out = rename(plan_path, base, state)
    assert code == 3 and "skipped: changed since assess" in out and "already applied" not in out


def test_swap_of_files_with_equal_size_and_time_is_undone(base, state):
    write_files(base, "a.jpg", "b.jpg", "c.jpg")
    for name in ("a.jpg", "b.jpg", "c.jpg"):
        os.utime(base / name, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    rename(plan_moves(state, base, {"a.jpg": "b.jpg", "b.jpg": "a.jpg", "c.jpg": "sea.jpg"}), base, state)
    assert contents(base) == {"a.jpg": "b.jpg", "b.jpg": "a.jpg", "sea.jpg": "c.jpg"}

    code, out = undo(base, state)
    assert code == 0, out
    assert contents(base) == {"a.jpg": "a.jpg", "b.jpg": "b.jpg", "c.jpg": "c.jpg"}


def test_undo_keeps_hard_links_the_user_made(base, state):
    write_files(base, "a.jpg", "c.jpg")
    os.link(base / "a.jpg", base / "b.jpg")  # a deduplication tool made these one file
    rename(plan_moves(state, base, {"a.jpg": "x.jpg", "b.jpg": "a.jpg", "c.jpg": "sea.jpg"}), base, state)
    assert sorted(contents(base)) == ["a.jpg", "sea.jpg", "x.jpg"]

    code, out = undo(base, state)
    assert code == 0, out
    assert contents(base) == {"a.jpg": "a.jpg", "b.jpg": "a.jpg", "c.jpg": "c.jpg"}
    assert (base / "a.jpg").stat().st_nlink == 2 and os.path.samefile(base / "a.jpg", base / "b.jpg")
    assert "unlink" not in steps_of(next((state / "journal").glob("undo-*.jsonl")))


def test_journal_lines_record_the_inode(base, state):
    write_files(base, "a.jpg")
    rename(plan_moves(state, base, {"a.jpg": "lake.jpg"}), base, state)
    intent = journal_lines(latest_journal(state, base))[1]
    info = (base / "lake.jpg").stat()
    assert (intent["device"], intent["inode"]) == (info.st_dev, info.st_ino)


def test_journal_is_never_left_half_written(base, state, monkeypatch, caplog):
    write_files(base, "a.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg"})
    real_fsync = os.fsync

    def disk_full(fd: int) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fsync", disk_full)
    with caplog.at_level(logging.ERROR, logger="pictonym"):
        assert rename(plan_path, base, state)[0] == 1
    monkeypatch.setattr(os, "fsync", real_fsync)
    assert "cannot write the rename journal" in caplog.text
    assert contents(base) == {"a.jpg": "a.jpg"}
    assert list((state / "journal").iterdir()) == []  # no empty or partial journal, no temporary file


def test_ctrl_c_while_the_journal_is_written_changes_nothing(base, state, monkeypatch):
    write_files(base, "a.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg"})
    real_fsync = os.fsync
    calls = []

    def fsync_then_signal(fd: int) -> None:
        real_fsync(fd)
        if not calls:
            calls.append(fd)
            os.kill(os.getpid(), signal.SIGINT)  # held by the guard until the journal is complete

    monkeypatch.setattr(os, "fsync", fsync_then_signal)
    code, _out = rename(plan_path, base, state)
    assert code == 130
    assert contents(base) == {"a.jpg": "a.jpg"}
    assert latest_journal(state, base) is None  # complete, then marked undone


def test_empty_and_intentless_journals_do_not_block_undo(base, state, caplog):
    write_files(base, "a.jpg")
    rename(plan_moves(state, base, {"a.jpg": "lake.jpg"}), base, state)
    folder = state / "journal"
    (folder / "rename-29991231-235958.jsonl").write_text("")  # an empty file from an older version
    header = {"format": "pictonym-journal", "version": 1, "command": "rename", "base_dir": str(base)}
    (folder / "rename-29991231-235959.jsonl").write_text(json.dumps(header) + "\n")  # header only
    with caplog.at_level(logging.WARNING, logger="pictonym"):
        code, out = undo(base, state)
    assert code == 0, out
    assert contents(base) == {"a.jpg": "a.jpg"}
    assert "it is empty" in caplog.text and "records no renames" in caplog.text


# ---------------------------------------------------------------------------
# Companion files (sidecars, raw files, paired videos)
# ---------------------------------------------------------------------------


def test_companions_are_named_before_the_question(base, state):
    write_files(base, "IMG_0042.JPG", "IMG_0042.xmp", "img_0042.jpg.json", "IMG_0043.JPG", "notes.txt")
    plan_path = plan_moves(state, base, {"IMG_0042.JPG": "lake.jpg", "IMG_0043.JPG": "hill.jpg"})
    out = io.StringIO()
    asked = []

    def answer(question: str) -> str:
        asked.append(out.getvalue())  # what was on screen when the question came
        return "y"

    code = run_rename(
        plan_path, base, state, yes=False, dry_run=False, out=out, input_fn=answer, stdin_isatty=True
    )
    assert code == 0
    assert "1 image to rename has companion files" in asked[0]
    assert "IMG_0042.JPG: IMG_0042.xmp, img_0042.jpg.json" in asked[0]
    assert "--skip-companions" in asked[0]
    # Only the images were renamed.
    assert set(contents(base)) == {"lake.jpg", "hill.jpg", "IMG_0042.xmp", "img_0042.jpg.json", "notes.txt"}


def test_no_companions_no_message(base, state):
    write_files(base, "a.jpg", "b.txt")
    _code, out = rename(plan_moves(state, base, {"a.jpg": "lake.jpg"}), base, state)
    assert "companion files" not in out


def test_skip_companions_leaves_those_images_alone(base, state):
    write_files(base, "a.jpg", "a.xmp", "b.jpg", "c.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg", "b.jpg": "hill.jpg"})
    code, out = rename(plan_path, base, state, skip_companions=True)
    assert code == 0  # leaving them out was the user's wish, not a problem
    assert "has a companion file (a.xmp)" in out and "1 renamed" in out and "1 skipped" in out
    assert contents(base) == {"a.jpg": "a.jpg", "a.xmp": "a.xmp", "hill.jpg": "b.jpg", "c.jpg": "c.jpg"}
    # The same plan can still be finished later without the option.
    code, out = rename(plan_path, base, state)
    assert code == 0 and contents(base)["lake.jpg"] == "a.jpg"


def test_name_of_a_left_out_image_is_not_given_away(base, state):
    write_files(base, "a.jpg", "a.xmp", "b.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "lake.jpg", "b.jpg": "a.jpg"})
    code, _out = rename(plan_path, base, state, skip_companions=True)
    assert code == 3
    assert contents(base) == {"a.jpg": "a.jpg", "a.xmp": "a.xmp", "b.jpg": "b.jpg"}


# ---------------------------------------------------------------------------
# File systems without hard links
# ---------------------------------------------------------------------------


def test_run_without_hard_links_says_so_once(base, state, monkeypatch, caplog):
    write_files(base, "a.jpg", "b.jpg", "c.jpg")
    plan_path = plan_moves(state, base, {"a.jpg": "b.jpg", "b.jpg": "a.jpg", "c.jpg": "lake.jpg"})

    def no_links(source, target, **_options):
        raise PermissionError(1, "Operation not permitted")

    with caplog.at_level(logging.INFO, logger="pictonym"):
        monkeypatch.setattr(os, "link", no_links)
        code, _out = rename(plan_path, base, state)
    assert code == 0
    assert contents(base) == {"b.jpg": "a.jpg", "a.jpg": "b.jpg", "lake.jpg": "c.jpg"}
    assert caplog.text.count("No hard links on this drive") == 1


def test_run_with_hard_links_says_nothing_about_them(base, state, caplog):
    write_files(base, "a.jpg")
    with caplog.at_level(logging.INFO, logger="pictonym"):
        rename(plan_moves(state, base, {"a.jpg": "lake.jpg"}), base, state)
    assert "hard links" not in caplog.text
