"""Tests for the plain-text result table."""

from __future__ import annotations

from pictonym.plan import FAILED, PLANNED, UNCHANGED, Candidate, Item
from pictonym.table import MAX_NOTE_WIDTH, MAX_PATH_WIDTH, ordinal, render_moves, render_table


def make_item(
    source: str,
    target: str | None,
    candidates: list[tuple[str, int]],
    *,
    rank: int | None = 1,
    fallback: bool = False,
    status: str = PLANNED,
    error: str | None = None,
) -> Item:
    return Item(
        source=source,
        size=1,
        mtime_ns=1,
        sha256="0" * 64,
        status=status,
        error=error,
        candidates=[Candidate(name, score) for name, score in candidates],
        chosen_rank=rank,
        fallback=fallback,
        target=target,
    )


def test_design_example_layout():
    items = [
        make_item("IMG_0042.JPG", "misty-alpine-lake.jpg", [("misty-alpine-lake", 92)]),
        make_item(
            "download (3).png",
            "neon-city-street.png",
            [("rainy-city-street", 88), ("neon-city-street", 81)],
            rank=2,
        ),
        make_item("wallpaper.jpg", "misty-alpine-lake-2.jpg", [("misty-alpine-lake", 90)], fallback=True),
        make_item("broken.webp", None, [], rank=None, status=FAILED, error="cannot read image"),
    ]
    assert render_table(items) == "\n".join(
        [
            " #  current           new                      score  note",
            " 1  IMG_0042.JPG      misty-alpine-lake.jpg       92",
            " 2  download (3).png  neon-city-street.png        81  2nd choice (clash)",
            " 3  wallpaper.jpg     misty-alpine-lake-2.jpg     90  numbered (clash)",
            " 4  broken.webp       -                            -  failed: cannot read image",
        ]
    )


def test_notes_for_unchanged_moved_and_third_choice():
    items = [
        make_item("lake.jpg", "lake.jpg", [("lake", 90)], status=UNCHANGED),
        make_item("a.jpg", "nature/forest.jpg", [("forest", 80)]),
        make_item("b.jpg", "pond.jpg", [("lake", 90), ("water", 85), ("pond", 70)], rank=3),
        make_item("c.jpg", "space/galaxy-2.jpg", [("galaxy", 75)], fallback=True),
    ]
    lines = render_table(items).splitlines()
    assert lines[1].endswith("90  unchanged")
    assert lines[2].endswith("80  moved to nature/")
    assert lines[3].endswith("70  3rd choice (clash)")
    assert lines[4].endswith("75  numbered (clash), moved to space/")


def test_skipped_and_edited_rows():
    items = [
        make_item("a.jpg", "lake.jpg", [("lake", 90)]),
        make_item("b.jpg", "my-own-name.jpg", [("forest", 80)]),
    ]
    lines = render_table(items, skipped={"a.jpg": "changed since assess"}).splitlines()
    assert lines[1].endswith("90  skipped: changed since assess")
    assert lines[2].endswith("-  edited")


def test_failed_without_reason_and_unknown_score():
    items = [
        make_item("a.jpg", None, [], rank=None, status=FAILED),
        make_item("b.jpg", "x.jpg", [], rank=None),
    ]
    lines = render_table(items).splitlines()
    assert lines[1].endswith("-  failed: unknown error")
    assert lines[2].rstrip().endswith("-")


def test_score_column_is_right_aligned():
    items = [
        make_item("a.jpg", "lake.jpg", [("lake", 100)]),
        make_item("b.jpg", "pond.jpg", [("pond", 7)]),
    ]
    lines = render_table(items).splitlines()
    end = lines[0].index("score") + len("score")
    assert lines[1][:end].endswith("100")
    assert lines[2][:end].endswith("  7")


def test_long_cells_are_shortened_with_ellipsis():
    long_source = "a" * 100 + ".jpg"
    long_error = "x" * 200
    items = [
        make_item(long_source, "lake.jpg", [("lake", 90)]),
        make_item("b.jpg", None, [], rank=None, status=FAILED, error=long_error),
    ]
    lines = render_table(items).splitlines()
    assert "…" in lines[1] and lines[1].split()[1].endswith(".jpg")
    assert len(lines[1].split()[1]) == MAX_PATH_WIDTH
    assert "…" in lines[2]
    assert all(len(line) < 4 + MAX_PATH_WIDTH * 2 + 5 + MAX_NOTE_WIDTH + 12 for line in lines)


def test_control_characters_cannot_break_rows():
    items = [make_item("bad\nname\t.jpg", "lake.jpg", [("lake", 90)])]
    table = render_table(items)
    assert len(table.splitlines()) == 2
    assert "bad?name?.jpg" in table


def test_row_numbers_widen_for_many_items():
    items = [make_item(f"{n}.jpg", f"name-{n}.jpg", [(f"name-{n}", 50)]) for n in range(12)]
    lines = render_table(items).splitlines()
    assert lines[0].startswith("  #  current")
    assert lines[1].startswith("  1  ")
    assert lines[12].startswith(" 12  ")


def test_empty_table_has_only_the_header():
    assert render_table([]).splitlines() == [" #  current  new  score  note"]


def test_ordinals():
    expected = {1: "1st", 2: "2nd", 3: "3rd", 4: "4th", 11: "11th", 12: "12th", 13: "13th", 21: "21st"}
    expected.update({22: "22nd", 23: "23rd", 101: "101st", 111: "111th", 112: "112th"})
    assert {n: ordinal(n) for n in expected} == expected


def test_render_moves_aligns_arrows():
    text = render_moves([("lake.jpg", "a.jpg"), ("nature/forest-path.jpg", "IMG_1.JPG")])
    assert text.splitlines() == [
        "  lake.jpg                ->  a.jpg",
        "  nature/forest-path.jpg  ->  IMG_1.JPG",
    ]
    assert render_moves([]) == ""


def test_wide_and_combining_characters_keep_columns_aligned():
    items = [
        make_item("名前.webp", "lake.webp", [("lake", 90)]),
        make_item("\U0001f305 sunrise.png", "sunrise.png", [("sunrise", 80)]),
        make_item("cafe\u0301.jpg", "cafe.jpg", [("cafe", 70)]),  # decomposed é
        make_item("plain.jpg", "plain-name.jpg", [("plain-name", 60)]),
    ]
    # CJK characters and this emoji take two terminal columns, the combining accent none.
    assert render_table(items).splitlines()[1:] == [
        " 1  名前.webp       lake.webp          90",
        " 2  \U0001f305 sunrise.png  sunrise.png        80",
        " 3  cafe\u0301.jpg        cafe.jpg           70",
        " 4  plain.jpg       plain-name.jpg     60",
    ]


def test_wide_names_are_shortened_by_display_width():
    from pictonym.table import MAX_PATH_WIDTH, display_width

    items = [make_item("名" * 60 + ".jpg", "lake.jpg", [("lake", 90)])]
    current = render_table(items).splitlines()[1].split("  ")[1]
    assert "…" in current and current.endswith(".jpg")
    assert display_width(current) <= MAX_PATH_WIDTH
