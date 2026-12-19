"""Tests for the move engine: never overwriting, the Ctrl+C guard, leftover temporary files."""

from __future__ import annotations

import os
import signal
from pathlib import Path

import pytest

from pictonym import moves
from pictonym.moves import find_leftover_temp_files


@pytest.fixture
def base(tmp_path: Path) -> Path:
    folder = tmp_path / "images"
    folder.mkdir()
    return folder


def write_files(base: Path, *names: str) -> None:
    """Create files whose content is their own original name."""
    for name in names:
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)


def test_move_no_replace_never_overwrites(tmp_path):
    (tmp_path / "a").write_text("a")
    (tmp_path / "b").write_text("b")
    with pytest.raises(FileExistsError):
        moves.move_no_replace(tmp_path / "a", tmp_path / "b")
    assert (tmp_path / "a").read_text() == "a" and (tmp_path / "b").read_text() == "b"


def test_move_no_replace_without_hard_links(tmp_path, monkeypatch):
    def no_links(source, target):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "link", no_links)
    (tmp_path / "a").write_text("a")
    moves.move_no_replace(tmp_path / "a", tmp_path / "c")
    assert (tmp_path / "c").read_text() == "a" and not (tmp_path / "a").exists()
    (tmp_path / "b").write_text("b")
    with pytest.raises(FileExistsError):
        moves.move_no_replace(tmp_path / "c", tmp_path / "b")


def test_interrupt_guard_holds_ctrl_c_until_checked():
    with moves.InterruptGuard() as guard:
        os.kill(os.getpid(), signal.SIGINT)
        assert guard.pending  # no KeyboardInterrupt yet
        with pytest.raises(KeyboardInterrupt):
            guard.check()
        guard.check()  # only once
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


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
