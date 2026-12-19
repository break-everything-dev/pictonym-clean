"""Prompt templates: rendering, the category block, the schema and prompt_hash."""

from __future__ import annotations

import logging

import pytest

from pictonym.prompts import (
    PromptError,
    answer_schema,
    build_prompts,
    category_block,
    check_prompt_dir,
    load_template,
)


def test_built_in_prompts_render_without_leftover_placeholders():
    prompts = build_prompts(candidates=4, max_words=2)
    assert "$" not in prompts.system + prompts.naming
    assert "Suggest 4 different file names" in prompts.naming
    assert "1 or 2 words, never more" in prompts.naming
    # Example names are cut to the word limit so they never contradict it.
    assert '"red fox"' in prompts.naming and '"red fox snow"' not in prompts.naming
    assert "JSON" in prompts.system
    assert "category" not in prompts.naming
    assert not prompts.with_category
    assert len(prompts.prompt_hash) == 12


def test_built_in_prompt_asks_for_the_essentials():
    text = build_prompts(candidates=3, max_words=3).naming
    for phrase in (
        '"description"',
        '"candidates"',
        '"score"',
        '"rationale"',
        "0-100",
        "wallpaper",
        "4k",
        "Only what you can see",
        "under 12 words",
    ):
        assert phrase in text, phrase


def test_category_block_variants():
    assert category_block(False, ["Nature"], True) == ""
    assert category_block(True, [], False) == ""  # nothing to choose from and nothing may be created
    with_new = category_block(True, ["City", "Nature"], True)
    assert "City, Nature" in with_new and "broad theme" in with_new
    only_existing = category_block(True, ["City", "Nature"], False)
    assert "exactly one of these folders: City, Nature" in only_existing and "none" in only_existing
    assert "theme" in category_block(True, [], True)


def test_organize_adds_category_to_prompt_and_schema():
    prompts = build_prompts(candidates=3, max_words=3, organize=True, existing_folders=["Space"])
    assert prompts.with_category
    assert '"category"' in prompts.naming and "Space" in prompts.naming
    assert "category" in prompts.schema["required"]


def test_schema_shape():
    schema = answer_schema(3, with_category=False)
    assert schema["required"] == ["description", "candidates"]
    assert schema["additionalProperties"] is False
    array = schema["properties"]["candidates"]
    assert array["minItems"] == 3 and array["maxItems"] == 3
    assert array["items"]["required"] == ["name", "score", "rationale"]
    assert "category" not in schema["properties"]
    assert "category" in answer_schema(2, with_category=True)["properties"]


def test_prompt_hash_changes_with_inputs():
    hashes = {
        build_prompts(candidates=3, max_words=3).prompt_hash,
        build_prompts(candidates=2, max_words=3).prompt_hash,
        build_prompts(candidates=3, max_words=4).prompt_hash,
        build_prompts(candidates=3, max_words=3, organize=True).prompt_hash,
    }
    assert len(hashes) == 4
    assert (
        build_prompts(candidates=3, max_words=3).prompt_hash
        == build_prompts(candidates=3, max_words=3).prompt_hash
    )


def test_prompt_dir_overrides_one_file(tmp_path):
    (tmp_path / "naming.txt").write_text(
        "Give $candidates names of $max_words words. $$5 tip.$category_block"
    )
    prompts = build_prompts(candidates=3, max_words=2, prompt_dir=tmp_path)
    assert prompts.naming == "Give 3 names of 2 words. $5 tip."
    assert prompts.system == build_prompts(candidates=3, max_words=2).system  # built-in still used
    assert prompts.prompt_hash != build_prompts(candidates=3, max_words=2).prompt_hash
    assert load_template("system.txt", tmp_path)[1] == "built-in system.txt"


def test_misspelt_placeholder_names_file_and_placeholder(tmp_path):
    (tmp_path / "naming.txt").write_text("At most $max_word words.")
    with pytest.raises(PromptError) as info:
        build_prompts(candidates=3, max_words=3, prompt_dir=tmp_path)
    assert str(tmp_path / "naming.txt") in str(info.value)
    assert "$max_word" in str(info.value)


def test_stray_dollar_sign_is_explained(tmp_path):
    (tmp_path / "system.txt").write_text("Costs $5.")
    with pytest.raises(PromptError, match=r"\$\$"):
        build_prompts(candidates=3, max_words=3, prompt_dir=tmp_path)


def test_check_prompt_dir(tmp_path, caplog):
    with pytest.raises(PromptError, match="prompt folder not found"):
        check_prompt_dir(tmp_path / "missing")
    (tmp_path / "naming.txt").write_text("x")
    (tmp_path / "sytem.txt").write_text("x")
    (tmp_path / "notes.md").write_text("x")
    with caplog.at_level(logging.INFO, logger="pictonym"):
        check_prompt_dir(tmp_path)
    assert "sytem.txt is not used" in caplog.text and "did you mean system.txt?" in caplog.text
    assert "notes.md" not in caplog.text
    assert f"Using naming.txt from {tmp_path}" in caplog.text


def test_empty_prompt_dir_warns(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger="pictonym"):
        prompts = build_prompts(candidates=3, max_words=3, prompt_dir=tmp_path)
    assert "neither system.txt nor naming.txt" in caplog.text
    assert prompts.prompt_hash == build_prompts(candidates=3, max_words=3).prompt_hash
