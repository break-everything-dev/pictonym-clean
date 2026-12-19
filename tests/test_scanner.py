"""Finding images: extensions, hidden files, symlinks, state folder, recursion, fingerprints."""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path

import pytest

from pictonym.scanner import fingerprint, is_image_name, list_subfolders, scan


def touch(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def names(found) -> list[str]:
    return [f.relpath for f in found]


def test_extensions_are_case_insensitive():
    for name in (
        "a.jpg",
        "a.JPEG",
        "a.jpe",
        "a.jfif",
        "a.PNG",
        "a.webp",
        "a.gif",
        "a.bmp",
        "a.tif",
        "a.TIFF",
        "a.avif",
        "a.heic",
        "a.HEIF",
    ):
        assert is_image_name(name), name
    for name in ("notes.txt", "README", "a.jpg.part", "clip.mp4", "a.xmp"):
        assert not is_image_name(name), name


def test_scan_skips_hidden_non_images_and_symlinks(tmp_path):
    touch(tmp_path / "b.PNG")
    touch(tmp_path / "a.jpg")
    touch(tmp_path / ".hidden.jpg")
    touch(tmp_path / "notes.txt")
    touch(tmp_path / ".pictonym-tmp-run-1.jpg")
    (tmp_path / "fav.jpg").symlink_to(tmp_path / "a.jpg")
    touch(tmp_path / "sub" / "c.jpg")
    found = scan(tmp_path)
    assert names(found) == ["a.jpg", "b.PNG"]
    assert found[0].path == (tmp_path / "a.jpg").resolve()


def test_scan_logs_what_it_skipped(tmp_path, caplog):
    touch(tmp_path / "a.jpg")
    touch(tmp_path / ".hidden.jpg")
    touch(tmp_path / "notes.txt")
    with caplog.at_level(logging.INFO, logger="pictonym"):
        scan(tmp_path)
    assert "Found 1 image(s)" in caplog.text
    assert "1 hidden" in caplog.text and "1 not an image" in caplog.text


def test_scan_recursive_sorted_and_skips_hidden_folders_and_state(tmp_path):
    touch(tmp_path / "z.jpg")
    touch(tmp_path / "old" / "b.jpg")
    touch(tmp_path / "old" / "deeper" / "a.png")
    touch(tmp_path / ".thumbnails" / "x.png")
    touch(tmp_path / ".pictonym" / "plans" / "x.jpg")
    touch(tmp_path / "state" / "x.jpg")  # a custom, non-hidden state folder inside the base folder
    (tmp_path / "linked").symlink_to(tmp_path / "old")
    found = scan(tmp_path, recursive=True, state_dir=tmp_path / "state")
    assert names(found) == ["old/b.jpg", "old/deeper/a.png", "z.jpg"]


def test_scan_skips_names_that_are_not_utf8(tmp_path, caplog):
    touch(tmp_path / "good.jpg")
    bad = os.fsencode(tmp_path) + b"/bad\xff.jpg"
    try:
        with open(bad, "wb") as fh:
            fh.write(b"x")
    except OSError:
        pytest.skip("this file system does not accept such names")
    with caplog.at_level(logging.WARNING, logger="pictonym"):
        found = scan(tmp_path)
    assert names(found) == ["good.jpg"]
    assert "skipping 1 image(s)" in caplog.text and "not valid UTF-8" in caplog.text


def test_list_subfolders(tmp_path):
    for name in ("Space", "city", ".hidden", ".pictonym", "state"):
        (tmp_path / name).mkdir()
    touch(tmp_path / "file.jpg")
    (tmp_path / "link").symlink_to(tmp_path / "city")
    assert list_subfolders(tmp_path, state_dir=tmp_path / "state") == ["city", "Space"]


def test_fingerprint(tmp_path):
    path = touch(tmp_path / "a.jpg", b"hello")
    print_ = fingerprint(path)
    assert print_.size == 5
    assert print_.sha256 == hashlib.sha256(b"hello").hexdigest()
    assert print_.mtime_ns == path.stat().st_mtime_ns


def test_fingerprint_unreadable_raises(tmp_path):
    with pytest.raises(OSError):
        fingerprint(tmp_path / "missing.jpg")


def test_quiet_scan_logs_nothing_above_debug(tmp_path, caplog):
    touch(tmp_path / "a.jpg")
    with caplog.at_level(logging.INFO, logger="pictonym"):
        assert names(scan(tmp_path, quiet=True)) == ["a.jpg"]
        assert names(scan(tmp_path)) == ["a.jpg"]  # the same scan, reported this time
    assert sum(r.getMessage().startswith("Found") for r in caplog.records) == 1


def test_empty_scan_leaves_the_message_to_the_caller(tmp_path, caplog):
    with caplog.at_level(logging.INFO, logger="pictonym"):
        assert scan(tmp_path) == []
    assert caplog.records == []
