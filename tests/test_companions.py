"""Which files count as companions of an image."""

from __future__ import annotations

from pictonym.companions import find_companions


def write(folder, *names):
    for name in names:
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)


def test_sidecars_raw_files_and_videos(tmp_path):
    write(
        tmp_path,
        "IMG_0042.JPG", "IMG_0042.xmp", "img_0042.CR2", "IMG_0042.MOV", "IMG_0042.JPG.xmp",
        "IMG_0042.JPG.supplemental-metadata.json",
    )  # fmt: skip
    assert find_companions(["IMG_0042.JPG"], tmp_path)["IMG_0042.JPG"] == [
        "IMG_0042.JPG.supplemental-metadata.json", "IMG_0042.JPG.xmp", "IMG_0042.MOV", "IMG_0042.xmp",
        "img_0042.CR2",
    ]  # fmt: skip


def test_what_is_not_a_companion(tmp_path):
    write(
        tmp_path,
        "lake.jpg", "lake.png",  # another image is renamed on its own
        ".lake.xmp",  # hidden
        "lake-2.xmp", "lakes.xmp", "my.lake.xmp",  # other names
        "lake",  # no extension
        "lake.draft.txt",  # belongs to "lake.draft"
        "sub/lake.xmp",  # another folder
    )  # fmt: skip
    (tmp_path / "lake.d").mkdir()
    assert find_companions(["lake.jpg"], tmp_path) == {}


def test_names_with_dots_and_subfolders(tmp_path):
    write(tmp_path, "sub/a.b.jpg", "sub/a.b.xmp", "a.b.xmp", "c.jpg")
    assert find_companions(["sub/a.b.jpg", "c.jpg", "gone/x.jpg"], tmp_path) == {
        "sub/a.b.jpg": ["sub/a.b.xmp"]
    }
