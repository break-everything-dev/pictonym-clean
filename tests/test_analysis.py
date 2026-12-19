"""Parsing model answers defensively, and assessing one image (cache, retries, failures)."""

from __future__ import annotations

import io
import json
import logging
import time
from pathlib import Path

import pytest
from PIL import Image

from pictonym.analysis import (
    AssessFailed,
    Assessor,
    ParseError,
    category_words,
    existing_folder_for,
    extract_json_object,
    parse_answer,
    styled_assessment,
    styled_category,
    validate_answer,
)
from pictonym.backends.base import BackendError
from pictonym.cache import AnswerCache
from pictonym.prompts import build_prompts

GOOD = {
    "description": "A calm alpine lake at dawn with mist and pine forest.",
    "candidates": [
        {"name": "dawn mountain lake", "score": 85, "rationale": "Accurate."},
        {"name": "Misty Alpine Lake", "score": 92, "rationale": "Subject and detail."},
        {"name": "pine forest lake", "score": 70, "rationale": "Generic."},
    ],
    "category": "Nature",
}


def parse(data, **kwargs):
    options = {"candidates": 3, "max_words": 3}
    options.update(kwargs)
    return validate_answer(data, **options)


# --------------------------------------------------------------------------- extracting JSON


def test_extract_plain_fenced_and_chatty():
    assert extract_json_object('{"a": 1}') == {"a": 1}
    assert extract_json_object('Sure!\n```json\n{"a": {"b": "}"}}\n```\nHope that helps.') == {
        "a": {"b": "}"}
    }
    assert extract_json_object('<think>maybe {"a": 0}</think>{"a": 2}') == {"a": 2}
    assert extract_json_object('{"q": "say \\"{hi}\\""}') == {"q": 'say "{hi}"'}


def test_extract_skips_an_invalid_object():
    assert extract_json_object('{oops} then {"a": 3}') == {"a": 3}


def test_extract_prefers_the_object_with_candidates():
    text = 'Plan: {"step": 1}\nAnswer: {"candidates": ["red fox"]}'
    assert extract_json_object(text) == {"candidates": ["red fox"]}
    assert extract_json_object('{"step": 1} {"step": 2}') == {"step": 1}


@pytest.mark.parametrize(
    "text",
    [
        "{" * 200_000,
        '{"a":' * 40_000,
        '{"a": [' + "[" * 100_000,
        "<think>" * 50_000,
        '{"a": "' + "{x" * 100_000,
    ],
)
def test_extract_is_fast_on_garbage(text):
    started = time.perf_counter()
    with pytest.raises(ParseError):
        extract_json_object(text)
    assert time.perf_counter() - started < 1.0


def test_extract_reports_a_cut_off_answer():
    with pytest.raises(ParseError, match="cut off"):
        extract_json_object('{"candidates": [{"name": "red fox", "rationale": "Subject plus')


def test_extract_ignores_think_blocks_but_keeps_an_unclosed_one():
    assert extract_json_object('<THINK>{"candidates": 0}</think><think>x</think>{"a": 1}') == {"a": 1}
    assert extract_json_object('<think>{"a": 2}') == {"a": 2}


@pytest.mark.parametrize(
    "text",
    [
        'I see { a fox. {"candidates": ["red fox"]}',
        '{"candidates": ["red fox"]} and one more { for luck',
        'Use {braces} like this: {"candidates": ["red fox"]}',
    ],
)
def test_stray_braces_in_prose_do_no_harm(text):
    assert extract_json_object(text) == {"candidates": ["red fox"]}


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("I see a lake.", "no JSON"),
        ('{"a": [1, 2', "incomplete"),
        ("{nope}", "no JSON object"),
        ("", "no JSON"),
    ],
)
def test_extract_errors(text, message):
    with pytest.raises(ParseError, match=message):
        extract_json_object(text)


# --------------------------------------------------------------------------- validating


def test_valid_answer_is_sorted_and_neutral():
    result = parse(GOOD)
    assert [c["name"] for c in result["candidates"]] == [
        "misty alpine lake",
        "dawn mountain lake",
        "pine forest lake",
    ]
    assert [c["score"] for c in result["candidates"]] == [92, 85, 70]
    assert result["description"].startswith("A calm alpine lake")
    assert result["category"] is None  # not asked for


def test_category_only_when_asked():
    assert parse(GOOD, with_category=True)["category"] == "nature"
    assert parse({**GOOD, "category": "None"}, with_category=True)["category"] is None
    assert parse({**GOOD, "category": "Big City Lights"}, with_category=True)["category"] == "big city"
    assert parse({**GOOD, "category": 5}, with_category=True)["category"] is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("85", 85),
        (150, 100),
        (-3, 0),
        (None, 0),
        ("high", 0),
        (True, 0),
        (88.6, 89),
        ("70%", 70),
        (float("nan"), 0),
    ],
)
def test_scores_are_coerced_and_clamped(raw, expected):
    candidate = {"name": "red fox", "rationale": "r"}
    if raw is not None:
        candidate["score"] = raw
    assert parse({"candidates": [candidate]})["candidates"][0]["score"] == expected


def test_names_are_normalised_and_bad_ones_dropped():
    data = {
        "candidates": [
            {"name": "A picture of the misty mountain lake at dawn", "score": 90},
            {"name": "../../etc/passwd", "score": 80},
            {"name": "🌅🌅", "score": 99},
            {"name": "", "score": 99},
            {"score": 99},
            "night/city:2",
            42,
        ]
    }
    names = [c["name"] for c in parse(data, candidates=5)["candidates"]]
    assert names == ["misty mountain lake", "etc passwd", "night city 2"]


def test_names_that_are_not_text_are_rejected():
    data = {
        "candidates": [
            {"name": {"x": 1}, "score": 99},
            {"name": 5, "score": 98},
            {"name": ["a"], "score": 97},
            {"name": "red fox", "score": 50},
        ]
    }
    assert [c["name"] for c in parse(data)["candidates"]] == ["red fox"]


def test_reordered_words_count_as_one_name():
    data = {
        "candidates": [
            {"name": "red oval", "score": 60},
            {"name": "Oval Red", "score": 80},
            {"name": "blue oval", "score": 70},
        ]
    }
    assert [(c["name"], c["score"]) for c in parse(data)["candidates"]] == [
        ("oval red", 80),
        ("blue oval", 70),
    ]


def test_category_helpers():
    assert category_words("Big City Lights") == ["big", "city"]
    assert category_words("none") == [] and category_words(None) == [] and category_words(7) == []
    assert styled_category("nature shots", "title") == "Nature Shots"
    assert styled_category("N/A", "kebab") is None
    assert existing_folder_for("nature-shots", ["City", "Nature Shots"]) == "Nature Shots"
    assert existing_folder_for("space", ["City"]) is None
    assert existing_folder_for(None, ["City"]) is None


def test_essay_name_is_cut_to_the_word_limit():
    essay = " ".join(["word"] * 400)
    assert (
        parse({"candidates": [{"name": essay, "score": 50}]}, max_words=3)["candidates"][0]["name"]
        == "word word word"
    )


def test_duplicates_keep_the_highest_score_and_list_is_cut():
    data = {
        "candidates": [
            {"name": "Red Fox", "score": 60, "rationale": "low"},
            {"name": "red-fox", "score": 90, "rationale": "high"},
            {"name": "snow fox", "score": 70},
            {"name": "winter fox", "score": 65},
        ]
    }
    result = parse(data, candidates=2)["candidates"]
    assert result == [
        {"name": "red fox", "score": 90, "rationale": "high"},
        {"name": "snow fox", "score": 70, "rationale": ""},
    ]


def test_rationale_is_trimmed():
    long = "very " * 100
    rationale = parse({"candidates": [{"name": "x", "score": 1, "rationale": long}]})["candidates"][0][
        "rationale"
    ]
    assert len(rationale) <= 200


@pytest.mark.parametrize(
    "data",
    [
        [],
        {"description": "no list"},
        {"candidates": "red fox"},
        {"candidates": []},
        {"candidates": [{"name": "!!"}]},
    ],
)
def test_unusable_answers_raise(data):
    with pytest.raises(ParseError):
        parse(data)


def test_parse_answer_from_text():
    text = "```json\n" + json.dumps(GOOD) + "\n```"
    assert parse_answer(text, candidates=1, max_words=3)["candidates"][0]["name"] == "misty alpine lake"


@pytest.mark.parametrize(
    ("style", "name", "category"),
    [
        ("kebab", "misty-alpine-lake", "nature"),
        ("snake", "misty_alpine_lake", "nature"),
        ("title", "Misty Alpine Lake", "Nature"),
    ],
)
def test_styled_assessment(style, name, category):
    assessment = styled_assessment(parse(GOOD, with_category=True), max_words=3, style=style)
    assert assessment.candidates[0].name == name
    assert assessment.candidates[0].score == 92
    assert assessment.category == category


# --------------------------------------------------------------------------- the assessor


class ScriptedBackend:
    """Returns scripted answers (str) or raises scripted exceptions, recording each call."""

    name = "stub"

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def check(self) -> None:
        pass

    def generate(self, req):
        self.requests.append(req)
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


@pytest.fixture
def image(tmp_path) -> Path:
    path = tmp_path / "IMG_0042.PNG"
    Image.new("RGBA", (2000, 1000), (10, 120, 200, 255)).save(path)
    return path


def make_assessor(tmp_path, backend, **overrides) -> Assessor:
    options = {
        "model": "m",
        "prompts": build_prompts(candidates=3, max_words=3),
        "cache": AnswerCache(tmp_path / "state" / "cache.jsonl"),
        "max_side": 512,
        "candidates": 3,
        "max_words": 3,
        "style": "kebab",
        "temperature": 0.2,
    }
    options.update(overrides)
    return Assessor(backend, **options)


def test_assess_sends_prepared_image_and_caches(tmp_path, image):
    backend = ScriptedBackend(json.dumps(GOOD))
    assessor = make_assessor(tmp_path, backend)
    result = assessor.assess(image, "sha-1")
    assert [c.name for c in result.candidates] == [
        "misty-alpine-lake",
        "dawn-mountain-lake",
        "pine-forest-lake",
    ]
    assert not result.cached
    req = backend.requests[0]
    assert req.mime == "image/jpeg" and req.image[:2] == b"\xff\xd8"
    assert req.schema == assessor.prompts.schema and req.system == assessor.prompts.system
    assert max(Image.open(io.BytesIO(req.image)).size) == 512

    again = assessor.assess(image, "sha-1")
    assert again.cached and len(backend.requests) == 1
    assert [c.name for c in again.candidates] == [c.name for c in result.candidates]


def test_cache_is_reused_with_another_style(tmp_path, image):
    make_assessor(tmp_path, ScriptedBackend(json.dumps(GOOD))).assess(image, "sha-1")
    backend = ScriptedBackend()
    titled = make_assessor(tmp_path, backend, style="title").assess(image, "sha-1")
    assert titled.cached and titled.candidates[0].name == "Misty Alpine Lake"
    assert backend.requests == []


def test_no_cache_asks_again_but_still_writes(tmp_path, image):
    make_assessor(tmp_path, ScriptedBackend(json.dumps(GOOD))).assess(image, "sha-1")
    backend = ScriptedBackend(json.dumps({**GOOD, "description": "fresh"}))
    result = make_assessor(tmp_path, backend, use_cache=False).assess(image, "sha-1")
    assert not result.cached and result.description == "fresh"
    assert len((tmp_path / "state" / "cache.jsonl").read_text().splitlines()) == 2


def test_parse_failure_is_retried_once(tmp_path, image):
    backend = ScriptedBackend("I think it is a lake.", json.dumps(GOOD))
    assert make_assessor(tmp_path, backend).assess(image, "sha").candidates[0].score == 92
    assert len(backend.requests) == 2


def test_second_parse_failure_fails_the_image(tmp_path, image):
    backend = ScriptedBackend("nope", '{"candidates": []}')
    with pytest.raises(AssessFailed, match="unusable answer") as info:
        make_assessor(tmp_path, backend).assess(image, "sha")
    assert not info.value.from_backend
    assert not (tmp_path / "state" / "cache.jsonl").exists()


def test_backend_errors(tmp_path, image):
    backend = ScriptedBackend(BackendError("server answered 500", status=500))
    with pytest.raises(AssessFailed) as info:
        make_assessor(tmp_path, backend).assess(image, "sha")
    assert info.value.from_backend
    fatal = ScriptedBackend(BackendError("key rejected", status=401, fatal=True))
    with pytest.raises(BackendError, match="key rejected"):
        make_assessor(tmp_path, fatal).assess(image, "sha")


def test_unreadable_image_never_reaches_the_backend(tmp_path):
    broken = tmp_path / "broken.jpg"
    broken.write_bytes(b"not an image")
    backend = ScriptedBackend()
    with pytest.raises(AssessFailed, match="cannot read image"):
        make_assessor(tmp_path, backend).assess(broken, "sha")
    assert backend.requests == []


def test_damaged_cache_entry_is_a_miss(tmp_path, image):
    cache = AnswerCache(tmp_path / "state" / "cache.jsonl")
    prompts = build_prompts(candidates=3, max_words=3)
    cache.put(
        file_sha256="sha",
        backend="stub",
        model="m",
        prompt_hash=prompts.prompt_hash,
        max_side=512,
        result={"candidates": []},
    )
    backend = ScriptedBackend(json.dumps(GOOD))
    result = make_assessor(tmp_path, backend, cache=cache, prompts=prompts).assess(image, "sha")
    assert not result.cached and len(backend.requests) == 1


def test_raw_answer_is_logged_on_one_line(tmp_path, image, caplog):
    answer = "Here you go:\n" + json.dumps(GOOD, indent=2)
    with caplog.at_level(logging.DEBUG, logger="pictonym"):
        make_assessor(tmp_path, ScriptedBackend(answer)).assess(image, "sha")
    [raw] = [r.getMessage() for r in caplog.records if "raw answer" in r.getMessage()]
    assert "\n" not in raw and "Here you go:\\n" in raw


def test_waiting_message_once_and_only_before_a_real_model_call(tmp_path, image, caplog):
    assessor = make_assessor(tmp_path, ScriptedBackend(json.dumps(GOOD), json.dumps(GOOD)))
    with caplog.at_level(logging.INFO, logger="pictonym"):
        assessor.assess(image, "sha-1")
        assessor.assess(image, "sha-1")  # cached
        assessor.assess(image, "sha-2")
    assert sum("Waiting for stub/m" in r.getMessage() for r in caplog.records) == 1
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="pictonym"):
        make_assessor(tmp_path, ScriptedBackend()).assess(image, "sha-1")  # all from the cache
    assert "Waiting" not in caplog.text
