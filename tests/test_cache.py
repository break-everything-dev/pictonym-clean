"""The JSONL answer cache: keys, reload, damaged lines, appending, threads."""

from __future__ import annotations

import hashlib
import json
import logging
import threading

from pictonym.cache import AnswerCache, cache_key

RESULT = {
    "description": "d",
    "candidates": [{"name": "misty lake", "score": 90, "rationale": "r"}],
    "category": None,
}


def put(cache: AnswerCache, sha: str = "abc", **overrides) -> str:
    values = {
        "file_sha256": sha,
        "backend": "ollama",
        "model": "m",
        "prompt_hash": "p" * 12,
        "max_side": 1024,
    }
    values.update(overrides)
    return cache.put(
        result=overrides.pop("result", RESULT), **{k: v for k, v in values.items() if k != "result"}
    )


def test_key_is_sha256_of_all_parts():
    expected = hashlib.sha256(b"abc|ollama|m|pppppppppppp|1024").hexdigest()
    assert cache_key("abc", "ollama", "m", "p" * 12, 1024) == expected
    assert cache_key("abc", "ollama", "m", "p" * 12, 512) != expected
    assert cache_key("abc", "openai", "m", "p" * 12, 1024) != expected


def test_put_then_reload(tmp_path):
    path = tmp_path / "state" / "cache.jsonl"
    with AnswerCache(path) as cache:
        key = put(cache)
        assert cache.get(key) == RESULT
    line = json.loads(path.read_text().strip())
    assert set(line) == {
        "key",
        "file_sha256",
        "backend",
        "model",
        "prompt_hash",
        "max_side",
        "created",
        "result",
    }
    assert line["created"][4] == "-" and ("+" in line["created"][19:] or "-" in line["created"][19:])
    reloaded = AnswerCache(path)
    assert reloaded.get(key) == RESULT and len(reloaded) == 1


def test_entries_are_flushed_immediately(tmp_path):
    path = tmp_path / "cache.jsonl"
    cache = AnswerCache(path)
    put(cache)
    assert len(path.read_text().splitlines()) == 1  # visible before close
    cache.close()


def test_last_line_wins(tmp_path):
    path = tmp_path / "cache.jsonl"
    with AnswerCache(path) as cache:
        put(cache)
        key = put(cache, result={**RESULT, "description": "newer"})
    assert AnswerCache(path).get(key)["description"] == "newer"


def test_damaged_lines_are_skipped_with_a_warning(tmp_path, caplog):
    path = tmp_path / "cache.jsonl"
    with AnswerCache(path) as cache:
        key = put(cache)
    with path.open("a") as fh:
        fh.write("not json\n")
        fh.write('{"key": "k"}\n')
        fh.write('{"key": "k2", "result": [1]}\n')
        fh.write("\n")
    with caplog.at_level(logging.WARNING, logger="pictonym"):
        cache = AnswerCache(path)
    assert len(cache) == 1 and cache.get(key) == RESULT
    assert sum("is damaged" in r.getMessage() for r in caplog.records) == 3


def test_cut_off_last_line_does_not_swallow_the_next_entry(tmp_path):
    path = tmp_path / "cache.jsonl"
    path.write_text('{"key": "half", "res')  # a run that was killed mid-write
    with AnswerCache(path) as cache:
        key = put(cache)
    assert AnswerCache(path).get(key) == RESULT


def test_many_threads_write_valid_lines(tmp_path):
    path = tmp_path / "cache.jsonl"
    with AnswerCache(path) as cache:
        threads = [
            threading.Thread(target=lambda n=n: [put(cache, sha=f"{n}-{i}") for i in range(25)])
            for n in range(8)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    lines = path.read_text().splitlines()
    assert len(lines) == 200
    assert all(json.loads(line)["result"] == RESULT for line in lines)
    assert len(AnswerCache(path)) == 200
