"""Tests for name resolution: the assignment solver and the batch rules."""

from __future__ import annotations

import itertools
import random
import time
from pathlib import Path

import pytest

from pictonym.plan import FAILED, PLANNED, UNCHANGED, Candidate, Item
from pictonym.resolve import max_weight_assignment, resolve_targets

# ---------------------------------------------------------------------------
# max_weight_assignment
# ---------------------------------------------------------------------------


def brute_force_best(values: list[list[float | None]]) -> float | None:
    """Best total over every way to give each row its own column (None if impossible)."""
    rows, cols = len(values), len(values[0])
    best = None
    for chosen in itertools.permutations(range(cols), rows):
        if any(values[row][col] is None for row, col in enumerate(chosen)):
            continue
        total = sum(values[row][col] for row, col in enumerate(chosen))
        best = total if best is None else max(best, total)
    return best


def test_hungarian_matches_brute_force_on_random_matrices():
    rng = random.Random(20261219)
    for _ in range(800):
        rows = rng.randint(1, 5)
        cols = rng.randint(rows, 6)
        forbidden = rng.choice([0.0, 0.3, 0.6])
        # Halves and negatives, like real values (fallbacks end in .5 and can be -0.5).
        values = [
            [None if rng.random() < forbidden else rng.randint(-10, 200) / 2 for _ in range(cols)]
            for _ in range(rows)
        ]
        expected = brute_force_best(values)
        if expected is None:
            with pytest.raises(ValueError):
                max_weight_assignment(values)
            continue
        chosen = max_weight_assignment(values)
        assert len(chosen) == rows
        assert len(set(chosen)) == rows, "a column was used twice"
        assert all(values[row][col] is not None for row, col in enumerate(chosen))
        assert sum(values[row][col] for row, col in enumerate(chosen)) == expected


def test_hungarian_handles_many_ties_like_brute_force():
    rng = random.Random(7)
    for _ in range(300):
        rows = rng.randint(1, 4)
        cols = rng.randint(rows, 5)
        values = [[rng.choice([None, 1, 1, 2]) for _ in range(cols)] for _ in range(rows)]
        expected = brute_force_best(values)
        if expected is None:
            with pytest.raises(ValueError):
                max_weight_assignment(values)
        else:
            chosen = max_weight_assignment(values)
            assert sum(values[row][col] for row, col in enumerate(chosen)) == expected


def test_hungarian_edge_cases():
    assert max_weight_assignment([]) == []
    assert max_weight_assignment([[5]]) == [0]
    assert max_weight_assignment([[None, -3]]) == [1]
    with pytest.raises(ValueError):
        max_weight_assignment([[1], [2]])  # more rows than columns
    with pytest.raises(ValueError):
        max_weight_assignment([[1, 2], [3]])  # ragged
    with pytest.raises(ValueError):
        max_weight_assignment([[1, None], [2, None]])  # both rows need column 0


def test_hungarian_is_deterministic():
    values = [[3, 3, 3, None], [3, 3, None, 3], [3, None, 3, 3]]
    first = max_weight_assignment(values)
    assert all(max_weight_assignment(values) == first for _ in range(5))


# ---------------------------------------------------------------------------
# resolve_targets
# ---------------------------------------------------------------------------


def make_item(
    base: Path,
    source: str,
    *candidates: tuple[str, int],
    category: str | None = None,
    status: str = PLANNED,
) -> Item:
    """Create the file on disk and an assessed item for it."""
    path = base / source
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"image")
    return Item(
        source=source,
        size=5,
        mtime_ns=0,
        sha256="0" * 64,
        status=status,
        candidates=[Candidate(name, score) for name, score in candidates],
        category=category,
    )


def resolve(base: Path, items: list[Item], **overrides) -> dict[str, str | None]:
    options = {"style": "kebab", "suffix_penalty": 25, "organize": False, "allow_new_folders": True}
    options.update(overrides)
    resolve_targets(items, base, **options)
    return {item.source: item.target for item in items}


def by_source(items: list[Item]) -> dict[str, Item]:
    return {item.source: item for item in items}


def test_simple_names_keep_lowercased_extension(tmp_path):
    items = [
        make_item(tmp_path, "IMG_0042.JPG", ("misty-alpine-lake", 92)),
        make_item(tmp_path, "download (3).Jpeg", ("neon-city-street", 81)),
    ]
    assert resolve(tmp_path, items) == {
        "IMG_0042.JPG": "misty-alpine-lake.jpg",
        "download (3).Jpeg": "neon-city-street.jpeg",
    }
    assert all(item.status == PLANNED and item.chosen_rank == 1 and not item.fallback for item in items)


def test_optimum_avoids_the_terrible_second_choice_greedy_would_give(tmp_path):
    # Greedy (best score first) gives "lake" to a.jpg (90) and leaves b.jpg
    # with "puddle" (10) or "lake-2". The optimum gives a.jpg its almost
    # equally good second name instead.
    items = [
        make_item(tmp_path, "a.jpg", ("lake", 90), ("forest", 89)),
        make_item(tmp_path, "b.jpg", ("lake", 89), ("puddle", 10)),
    ]
    assert resolve(tmp_path, items) == {"a.jpg": "forest.jpg", "b.jpg": "lake.jpg"}
    a, b = items
    assert (a.chosen_rank, a.fallback) == (2, False)
    assert (b.chosen_rank, b.fallback) == (1, False)


def test_three_images_wanting_the_same_name(tmp_path):
    # Totals (penalty 25): a gets lake 229.5, b gets lake 234.5, c gets lake 245.
    items = [
        make_item(tmp_path, "a.jpg", ("lake", 90), ("pond", 80)),
        make_item(tmp_path, "b.jpg", ("lake", 85), ("shore", 70)),
        make_item(tmp_path, "c.jpg", ("lake", 95)),
    ]
    assert resolve(tmp_path, items) == {"a.jpg": "pond.jpg", "b.jpg": "shore.jpg", "c.jpg": "lake.jpg"}


def test_identical_wishes_go_to_path_order(tmp_path):
    items = [make_item(tmp_path, f"{letter}.jpg", ("lake", 90)) for letter in "cab"]
    assert resolve(tmp_path, items) == {"a.jpg": "lake.jpg", "b.jpg": "lake-2.jpg", "c.jpg": "lake-3.jpg"}
    assert [item.fallback for item in sorted(items, key=lambda item: item.source)] == [False, True, True]
    assert all(item.chosen_rank == 1 for item in items)
    # Here the bare algorithm would hand "x" to b.jpg; the tie-break gives it to a.jpg.
    items = [
        make_item(tmp_path, "b.jpg", ("x", 90), ("q", 10)),
        make_item(tmp_path, "a.jpg", ("x", 90), ("p", 10)),
    ]
    assert resolve(tmp_path, items) == {"a.jpg": "x.jpg", "b.jpg": "x-2.jpg"}


def test_more_confident_image_keeps_the_plain_name(tmp_path):
    # Without the score/1000 bonus both arrangements total 145 (90 + 55 and
    # 80 + 65), and the winner would be arbitrary.
    items = [
        make_item(tmp_path, "a.jpg", ("x", 80)),
        make_item(tmp_path, "b.jpg", ("x", 90)),
    ]
    assert resolve(tmp_path, items) == {"a.jpg": "x-2.jpg", "b.jpg": "x.jpg"}
    items = [
        make_item(tmp_path, "a.jpg", ("x", 90), ("weak", 5)),
        make_item(tmp_path, "b.jpg", ("x", 80), ("weak", 3)),
    ]
    assert resolve(tmp_path, items) == {"a.jpg": "x.jpg", "b.jpg": "x-2.jpg"}


def test_real_name_beats_numbered_name_of_equal_value(tmp_path):
    (tmp_path / "lake.jpg").write_bytes(b"someone else")
    item = make_item(tmp_path, "a.jpg", ("lake", 90), ("pond", 65))  # numbered is worth 90 - 25 = 65
    assert resolve(tmp_path, [item]) == {"a.jpg": "pond.jpg"}


def value_of_result(items: list[Item], penalty: int) -> int:
    """Total value of what resolve chose, times 1000 (whole numbers)."""
    total = 0
    for item in items:
        if item.fallback:
            total += 1000 * max(item.candidates[0].score - penalty, 0)
        else:
            total += 1001 * item.candidates[item.chosen_rank - 1].score + 1
    return total


def best_value_by_brute_force(items: list[Item], reserved: set[str], penalty: int) -> int:
    """Try every combination of names (or numbered) for every item."""
    choices = []
    for item in items:
        options = [(None, 1000 * max(item.candidates[0].score - penalty, 0))]
        for candidate in item.candidates:
            if candidate.name not in reserved:
                options.append((candidate.name, 1001 * candidate.score + 1))
        choices.append(options)
    best = 0
    for combination in itertools.product(*choices):
        names = [name for name, _value in combination if name is not None]
        if len(names) == len(set(names)):
            best = max(best, sum(value for _name, value in combination))
    return best


def test_resolve_matches_brute_force_on_random_batches(tmp_path):
    rng = random.Random(42)
    pool = ["lake", "pond", "hill", "sky", "road", "tree"]
    for case in range(400):
        folder = tmp_path / f"case-{case}"
        folder.mkdir()
        names = pool[: rng.randint(1, 6)]
        reserved = set(rng.sample(names, rng.randint(0, 1)))
        for name in reserved:
            (folder / f"{name}.png").write_bytes(b"not in the batch")
        penalty = rng.choice([0, 10, 25, 50, 100])
        items = []
        for index in range(rng.randint(1, 6)):
            picked = rng.sample(names, rng.randint(1, min(3, len(names))))
            # Half the cases use few distinct scores, so ties and the shortcut for
            # uncontested names get exercised.
            score_range = [0, 50, 80, 100] if case % 2 else list(range(101))
            scores = sorted((rng.choice(score_range) for _ in picked), reverse=True)
            items.append(make_item(folder, f"{index}.jpg", *zip(picked, scores, strict=True)))
        targets = resolve(folder, items, suffix_penalty=penalty)
        assert len({target.casefold() for target in targets.values()}) == len(items)
        assert value_of_result(items, penalty) == best_value_by_brute_force(items, reserved, penalty)


def test_thousand_images_sharing_five_names_is_fast(tmp_path):
    rng = random.Random(1000)
    names = ["sunset", "beach", "ocean", "sky", "palm"]
    items = []
    for index in range(1000):
        picked = rng.sample(names, 3)
        scores = sorted((rng.randint(40, 100) for _ in picked), reverse=True)
        items.append(make_item(tmp_path, f"img-{index:04d}.jpg", *zip(picked, scores, strict=True)))

    started = time.perf_counter()
    targets = resolve(tmp_path, items)
    assert time.perf_counter() - started < 5

    assert len({target.casefold() for target in targets.values()}) == 1000
    plain = sorted(target for target in targets.values() if target.removesuffix(".jpg") in names)
    assert plain == sorted(f"{name}.jpg" for name in names)


def test_case_only_clash_with_existing_file(tmp_path):
    (tmp_path / "Lake.PNG").write_bytes(b"not part of the batch")
    items = [make_item(tmp_path, "a.jpg", ("lake", 90), ("pond", 80))]
    assert resolve(tmp_path, items) == {"a.jpg": "pond.jpg"}


def test_case_only_clash_in_title_style(tmp_path):
    (tmp_path / "misty lake.png").write_bytes(b"an image not in the batch")
    items = [make_item(tmp_path, "a.jpg", ("Misty Lake", 90), ("Calm Water", 70))]
    assert resolve(tmp_path, items, style="title") == {"a.jpg": "Calm Water.jpg"}


def test_same_stem_with_different_extensions_clashes(tmp_path):
    items = [
        make_item(tmp_path, "a.jpg", ("lake", 90)),
        make_item(tmp_path, "b.png", ("lake", 80), ("pond", 70)),
    ]
    assert resolve(tmp_path, items) == {"a.jpg": "lake.jpg", "b.png": "pond.png"}


def test_reserved_existing_file_leads_to_lowest_free_number(tmp_path):
    (tmp_path / "lake.jpg").write_bytes(b"someone else")
    (tmp_path / "lake-2.webp").write_bytes(b"someone else")
    (tmp_path / "LAKE-3.GIF").write_bytes(b"someone else")
    items = [make_item(tmp_path, "a.jpg", ("lake", 90))]
    assert resolve(tmp_path, items) == {"a.jpg": "lake-4.jpg"}
    assert items[0].fallback


def test_other_files_only_reserve_their_exact_name(tmp_path):
    (tmp_path / "notes.txt").write_text("not an image")
    (tmp_path / "lake").mkdir()
    (tmp_path / "sky.jpg.part").write_bytes(b"an unfinished download")
    items = [
        make_item(tmp_path, "a.jpg", ("notes", 90)),
        make_item(tmp_path, "b.jpg", ("lake", 90)),
        make_item(tmp_path, "c.jpg", ("sky", 90)),
    ]
    assert resolve(tmp_path, items) == {"a.jpg": "notes.jpg", "b.jpg": "lake.jpg", "c.jpg": "sky.jpg"}


def test_score_zero_name_beats_numbered_name(tmp_path):
    item = make_item(tmp_path, "a.jpg", ("calm", 0))
    assert resolve(tmp_path, [item]) == {"a.jpg": "calm.jpg"}
    assert not item.fallback


def test_incumbent_keeps_its_name_against_a_more_confident_newcomer(tmp_path):
    items = [
        make_item(tmp_path, "sunset.jpg", ("golden-sunset", 90), ("sunset", 40)),
        make_item(tmp_path, "b.jpg", ("sunset", 95), ("dusk", 20)),
        make_item(tmp_path, "Lake.JPG", ("lake", 50)),
        make_item(tmp_path, "c.jpg", ("lake", 99)),
    ]
    targets = resolve(tmp_path, items)
    assert targets == {
        "sunset.jpg": "sunset.jpg",
        "b.jpg": "sunset-2.jpg",
        "Lake.JPG": "lake.jpg",
        "c.jpg": "lake-2.jpg",
    }
    statuses = {item.source: (item.status, item.chosen_rank) for item in items}
    assert statuses["sunset.jpg"] == (UNCHANGED, 2)
    assert statuses["Lake.JPG"] == (PLANNED, 1)


def test_two_incumbents_of_one_name_follow_the_normal_rules(tmp_path):
    items = [
        make_item(tmp_path, "sunset.jpg", ("sunset", 60), ("dusk", 55)),
        make_item(tmp_path, "sunset.png", ("sunset", 90), ("glow", 10)),
    ]
    assert resolve(tmp_path, items) == {"sunset.jpg": "dusk.jpg", "sunset.png": "sunset.png"}


def test_incumbent_moving_to_another_folder_does_not_hold_its_old_name(tmp_path):
    items = [
        make_item(tmp_path, "sunset.jpg", ("sunset", 60), category="sky"),
        make_item(tmp_path, "b.jpg", ("sunset", 90)),
    ]
    assert resolve(tmp_path, items, organize=True) == {"sunset.jpg": "sky/sunset.jpg", "b.jpg": "sunset.jpg"}


def test_equal_scores_thousand_images_over_five_hundred_names_is_fast(tmp_path):
    rng = random.Random(500)
    names = [f"name-{index}" for index in range(500)]
    items = [
        make_item(tmp_path, f"img-{index:04d}.jpg", *((name, 80) for name in rng.sample(names, 3)))
        for index in range(1000)
    ]
    started = time.perf_counter()
    targets = resolve(tmp_path, items)
    assert time.perf_counter() - started < 5
    assert len({target.casefold() for target in targets.values()}) == 1000


def test_candidate_that_looks_numbered_is_not_reused_as_a_fallback(tmp_path):
    items = [
        make_item(tmp_path, "a.jpg", ("lake", 90)),
        make_item(tmp_path, "b.jpg", ("lake", 90)),
        make_item(tmp_path, "c.jpg", ("lake-2", 50)),
    ]
    targets = resolve(tmp_path, items)
    assert targets["c.jpg"] == "lake-2.jpg"
    assert sorted([targets["a.jpg"], targets["b.jpg"]]) == ["lake-3.jpg", "lake.jpg"]


def test_suffix_penalty_decides_between_numbered_and_weak_second_name(tmp_path):
    (tmp_path / "lake.jpg").write_bytes(b"someone else")
    item = make_item(tmp_path, "a.jpg", ("lake", 90), ("mud", 20))
    assert resolve(tmp_path, [item], suffix_penalty=25) == {"a.jpg": "lake-2.jpg"}  # 64.5 > 20
    item = make_item(tmp_path, "a.jpg", ("lake", 90), ("mud", 20))
    assert resolve(tmp_path, [item], suffix_penalty=80) == {"a.jpg": "mud.jpg"}  # 9.5 < 20


def test_numbered_names_follow_style(tmp_path):
    (tmp_path / "Misty Lake.jpg").write_bytes(b"someone else")
    (tmp_path / "misty_lake.jpg").write_bytes(b"someone else")
    title = make_item(tmp_path, "a.jpg", ("Misty Lake", 90))
    assert resolve(tmp_path, [title], style="title") == {"a.jpg": "Misty Lake 2.jpg"}
    snake = make_item(tmp_path, "a.jpg", ("misty_lake", 90))
    assert resolve(tmp_path, [snake], style="snake") == {"a.jpg": "misty_lake_2.jpg"}


def test_batch_members_free_their_current_names(tmp_path):
    items = [
        make_item(tmp_path, "lake.jpg", ("forest", 90)),
        make_item(tmp_path, "b.jpg", ("lake", 90)),
    ]
    assert resolve(tmp_path, items) == {"lake.jpg": "forest.jpg", "b.jpg": "lake.jpg"}


def test_failed_items_are_untouched_and_keep_their_name_reserved(tmp_path):
    failed = make_item(tmp_path, "sunset.jpg", status=FAILED)
    failed.error = "cannot read image"
    other = make_item(tmp_path, "b.jpg", ("sunset", 90), ("pond", 50))
    targets = resolve(tmp_path, [failed, other])
    assert targets == {"sunset.jpg": None, "b.jpg": "sunset-2.jpg"}
    assert (failed.status, failed.error, failed.chosen_rank) == (FAILED, "cannot read image", None)


def test_item_without_candidates_becomes_failed(tmp_path):
    item = make_item(tmp_path, "a.jpg")
    resolve(tmp_path, [item])
    assert item.status == FAILED and item.target is None and item.error


def test_unchanged_only_when_path_is_identical(tmp_path):
    items = [
        make_item(tmp_path, "lake.jpg", ("lake", 90)),
        make_item(tmp_path, "Forest.JPG", ("forest", 90)),
    ]
    assert resolve(tmp_path, items) == {"lake.jpg": "lake.jpg", "Forest.JPG": "forest.jpg"}
    statuses = {item.source: item.status for item in items}
    assert statuses == {"lake.jpg": UNCHANGED, "Forest.JPG": PLANNED}


def test_recursive_items_stay_in_their_own_folders(tmp_path):
    items = [
        make_item(tmp_path, "sub/a.jpg", ("lake", 90)),
        make_item(tmp_path, "b.jpg", ("lake", 90)),
    ]
    assert resolve(tmp_path, items) == {"sub/a.jpg": "sub/lake.jpg", "b.jpg": "lake.jpg"}


def test_organize_uses_existing_folder_with_its_real_spelling(tmp_path):
    (tmp_path / "Nature").mkdir()
    (tmp_path / "Nature" / "lake.png").write_bytes(b"already there")
    items = [
        make_item(tmp_path, "a.jpg", ("lake", 90), category="nature"),
        make_item(tmp_path, "b.jpg", ("lake", 90)),  # no category: stays, no clash
    ]
    targets = resolve(tmp_path, items, organize=True)
    assert targets == {"a.jpg": "Nature/lake-2.jpg", "b.jpg": "lake.jpg"}


def test_organize_without_new_folders_keeps_item_in_place(tmp_path):
    item = make_item(tmp_path, "a.jpg", ("galaxy", 90), category="space")
    assert resolve(tmp_path, [item], organize=True, allow_new_folders=False) == {"a.jpg": "galaxy.jpg"}
    item = make_item(tmp_path, "a.jpg", ("galaxy", 90), category="space")
    assert resolve(tmp_path, [item], organize=True, allow_new_folders=True) == {"a.jpg": "space/galaxy.jpg"}


def test_organize_new_folder_shared_by_items_still_resolves_clashes(tmp_path):
    items = [
        make_item(tmp_path, "a.jpg", ("galaxy", 90), category="space"),
        make_item(tmp_path, "b.jpg", ("galaxy", 80), ("nebula", 75), category="space"),
    ]
    assert resolve(tmp_path, items, organize=True) == {
        "a.jpg": "space/galaxy.jpg",
        "b.jpg": "space/nebula.jpg",
    }


def test_organize_does_not_create_folder_where_a_file_is_in_the_way(tmp_path):
    (tmp_path / "Space").write_text("a file, not a folder")
    item = make_item(tmp_path, "a.jpg", ("galaxy", 90), category="space")
    assert resolve(tmp_path, [item], organize=True) == {"a.jpg": "galaxy.jpg"}


def test_organize_never_uses_a_custom_state_folder(tmp_path):
    state = tmp_path / "pictonym-state"
    state.mkdir()
    items = [
        make_item(tmp_path, "a.jpg", ("galaxy", 90), category="pictonym-state"),
        make_item(tmp_path, "b.jpg", ("nebula", 90), category=".pictonym"),
    ]
    targets = resolve(tmp_path, items, organize=True, state_dir=state)
    assert targets == {"a.jpg": "galaxy.jpg", "b.jpg": "nebula.jpg"}


def test_organize_ignored_without_flag(tmp_path):
    (tmp_path / "nature").mkdir()
    item = make_item(tmp_path, "a.jpg", ("lake", 90), category="nature")
    assert resolve(tmp_path, [item], organize=False) == {"a.jpg": "lake.jpg"}


def test_exact_ties_prefer_better_ranked_names(tmp_path):
    item = make_item(tmp_path, "a.jpg", ("lake", 80), ("pond", 80))
    resolve(tmp_path, [item])
    assert (item.target, item.chosen_rank) == ("lake.jpg", 1)


def test_result_does_not_depend_on_item_order(tmp_path):
    def build() -> list[Item]:
        return [
            make_item(tmp_path, "a.jpg", ("lake", 90), ("pond", 80)),
            make_item(tmp_path, "b.jpg", ("lake", 90), ("pond", 80)),
            make_item(tmp_path, "c.jpg", ("lake", 90), ("shore", 60)),
            make_item(tmp_path, "d.jpg", ("pond", 85), ("lake", 84)),
            make_item(tmp_path, "e.jpg", ("forest", 70)),
            make_item(tmp_path, "f.jpg", ("forest", 70)),
        ]

    expected = resolve(tmp_path, build())
    for seed in range(10):
        items = build()
        random.Random(seed).shuffle(items)
        assert resolve(tmp_path, items) == expected
    assert len({target.casefold() for target in expected.values()}) == len(expected)


def test_exact_current_name_wins_between_incumbents(tmp_path):
    # ACCEPTANCE 4: both files are called "misty-alpine-lake", equally sure of it; only
    # the first exactly. By total score alone the .PNG would get it (90 + 85 > 90 + 40).
    items = [
        make_item(tmp_path, "misty-alpine-lake.jpg", ("misty-alpine-lake", 90), ("foggy-lake", 85)),
        make_item(tmp_path, "Misty-Alpine-Lake.PNG", ("misty-alpine-lake", 90), ("calm-water", 40)),
    ]
    targets = resolve(tmp_path, items)
    assert targets == {
        "misty-alpine-lake.jpg": "misty-alpine-lake.jpg",
        "Misty-Alpine-Lake.PNG": "misty-alpine-lake-2.png",
    }
    assert by_source(items)["misty-alpine-lake.jpg"].status == UNCHANGED
