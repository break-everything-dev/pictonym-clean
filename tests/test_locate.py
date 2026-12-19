"""Tests for recognising a renamed file on disk (inode first, then size and time or content)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from pictonym.journal import Intent
from pictonym.locate import NOT_OURS, SAME_CONTENT, SAME_INODE, Listings, locate_files, recognise

TIME = 1_700_000_000_000_000_000


def make(base: Path, name: str, content: bytes, mtime_ns: int = TIME) -> Path:
    path = base / name
    path.write_bytes(content)
    os.utime(path, ns=(mtime_ns, mtime_ns))
    return path


def intent_for(path: Path, *, source: str = "a.jpg", target: str = "b.jpg") -> Intent:
    info = path.stat()
    return Intent(
        source=source,
        temp=".pictonym-tmp-run-0.jpg",
        target=target,
        size=info.st_size,
        mtime_ns=info.st_mtime_ns,
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        device=info.st_dev,
        inode=info.st_ino,
    )


def how(base: Path, name: str, intent: Intent) -> int:
    return recognise(base, name, intent, Listings(base))


def test_same_inode_size_and_time(tmp_path):
    intent = intent_for(make(tmp_path, "b.jpg", b"picture"))
    assert how(tmp_path, "b.jpg", intent) == SAME_INODE


def test_lookalike_with_equal_size_and_time_is_not_ours(tmp_path):
    intent = intent_for(make(tmp_path, "b.jpg", b"picture"))
    make(tmp_path, "a.jpg", b"PICTURE")  # another file: same size, same time, other inode and content
    assert how(tmp_path, "a.jpg", intent) == NOT_OURS


def test_copy_on_another_disk_is_recognised_by_content(tmp_path):
    original = make(tmp_path, "b.jpg", b"picture")
    intent = intent_for(original)
    copy = make(tmp_path, "copy.jpg", b"picture")  # made while the original exists: another inode
    copy.replace(original)  # same content and time, new inode (moved to another disk, remounted)
    assert how(tmp_path, "b.jpg", intent) == SAME_CONTENT


def test_touched_file_is_ours_but_edited_file_is_not(tmp_path):
    path = make(tmp_path, "b.jpg", b"picture")
    intent = intent_for(path)
    os.utime(path, ns=(TIME + 5, TIME + 5))
    assert how(tmp_path, "b.jpg", intent) == SAME_INODE
    path.write_bytes(b"PICTURE")  # edited in place: same inode and size, other content
    assert how(tmp_path, "b.jpg", intent) == NOT_OURS


def test_old_journal_without_inode_uses_size_and_time(tmp_path):
    intent = intent_for(make(tmp_path, "b.jpg", b"picture"))
    intent.device = intent.inode = None
    make(tmp_path, "a.jpg", b"PICTURE")
    assert how(tmp_path, "a.jpg", intent) == SAME_CONTENT  # cannot be told apart without the inode


def test_each_name_goes_to_one_file(tmp_path):
    # Hard-linked a.jpg and b.jpg were renamed a -> x and b -> a: the same inode
    # is now at x.jpg and a.jpg. a.jpg is the only place for b's file.
    shared = make(tmp_path, "a.jpg", b"picture")
    os.link(shared, tmp_path / "x.jpg")
    first = intent_for(shared, source="a.jpg", target="x.jpg")
    second = intent_for(shared, source="b.jpg", target="a.jpg")
    assert locate_files([first, second], tmp_path, Listings(tmp_path)) == ["x.jpg", "a.jpg"]
