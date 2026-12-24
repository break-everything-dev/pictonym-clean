"""Settings: defaults, config file, command line precedence, validation."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

import pytest

from pictonym.config import (
    ConfigError,
    MissingModelError,
    Settings,
    build_settings,
    check_value,
    cli_type,
    default_config_path,
    load_config,
    load_config_file,
)

BASE = {"folder": Path("/home/user/Pictures"), "state_dir": Path("/home/user/Pictures/.pictonym")}


def write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_defaults_match_design():
    settings = build_settings("assess", {**BASE, "model": "m"}, {})
    assert settings.backend == "ollama"
    assert settings.url == "http://localhost:11434"
    assert settings.api_key_env is None
    assert (settings.candidates, settings.max_words, settings.style) == (3, 3, "kebab")
    assert (settings.suffix_penalty, settings.max_side, settings.workers) == (25, 1024, 1)
    assert (settings.timeout, settings.temperature) == (300.0, 0.2)
    assert not settings.recursive and not settings.organize and settings.allow_new_folders
    assert not settings.no_cache and settings.plan is None


def test_backend_defaults():
    anthropic = build_settings("assess", {**BASE, "backend": "anthropic"}, {})
    assert anthropic.model == "claude-haiku-5-5"
    assert anthropic.url == "https://api.anthropic.com"
    assert anthropic.api_key_env == "ANTHROPIC_API_KEY"
    openai = build_settings("assess", {**BASE, "backend": "openai", "model": "m"}, {})
    assert openai.url == "https://api.openai.com/v1"
    assert openai.api_key_env == "OPENAI_API_KEY"


def test_model_required_for_ollama_and_openai():
    for backend in ("ollama", "openai"):
        with pytest.raises(MissingModelError, match=f"--model is required for the {backend} backend"):
            build_settings("assess", {**BASE, "backend": backend}, {})
    # rename and undo do not need a model
    build_settings("rename", dict(BASE), {})


def test_precedence_cli_over_config_over_default(tmp_path):
    config = load_config_file(
        write(tmp_path / "c.toml", 'model = "from-config"\nstyle = "snake"\nmax_words = 2\n')
    )
    settings = build_settings("assess", {**BASE, "style": "title", "max_words": None}, config)
    assert settings.model == "from-config"  # config beats default
    assert settings.style == "title"  # command line beats config
    assert settings.max_words == 2  # None on the command line means "not given"
    assert settings.candidates == 3  # default


def test_config_url_model_and_key_belong_to_the_configured_backend():
    config = {"backend": "openai", "url": "http://server:8080/v1", "model": "local", "api_key_env": "MY_KEY"}
    config["workers"] = 2
    settings = build_settings("assess", {**BASE, "backend": "anthropic"}, config)
    assert settings.url == "https://api.anthropic.com" and settings.api_key_env == "ANTHROPIC_API_KEY"
    assert settings.model != "local" and settings.workers == 2
    # Nothing is dropped for the same backend, or when the file names none.
    same = build_settings("assess", {**BASE, "backend": "openai"}, config)
    assert same.url == "http://server:8080/v1" and same.model == "local"
    del config["backend"]
    unnamed = build_settings("assess", {**BASE, "backend": "openai"}, config)
    assert unnamed.url == "http://server:8080/v1"


def test_settings_remember_where_the_address_came_from():
    config = {"backend": "openai", "url": "http://server:8080/v1", "model": "local", "workers": 2}
    configured = build_settings("assess", BASE, config)
    assert configured.from_config == ("backend", "model", "url", "workers") and not configured.url_typed
    typed = build_settings("assess", {**BASE, "url": "http://other:1/v1", "workers": 4}, config)
    assert typed.from_config == ("backend", "model") and typed.url_typed


def test_url_must_be_http():
    with pytest.raises(ConfigError, match="url must look like") as error:
        build_settings("assess", {**BASE, "model": "m", "url": "me:hunter2@localhost:11434"}, {})
    assert "hunter2" not in str(error.value)
    upper = build_settings("assess", {**BASE, "model": "m", "url": "HTTPS://host/v1"}, {})
    assert upper.url == "HTTPS://host/v1"


def test_explicit_url_and_key_variable_are_kept():
    settings = build_settings(
        "assess",
        {**BASE, "backend": "openai", "model": "m", "url": "http://localhost:8080/v1/", "api_key_env": "K"},
        {},
    )
    assert settings.url == "http://localhost:8080/v1"
    assert settings.api_key_env == "K"


def test_unknown_key_is_a_warning(tmp_path, caplog):
    path = write(tmp_path / "c.toml", 'modle = "x"\nmodel = "y"\n')
    with caplog.at_level(logging.WARNING, logger="pictonym"):
        values = load_config_file(path)
    assert values == {"model": "y"}
    assert "unknown key 'modle'" in caplog.text


def test_per_run_options_are_not_read_from_config(tmp_path, caplog):
    path = write(tmp_path / "c.toml", 'plan = "x.json"\nyes = true\n')
    with caplog.at_level(logging.WARNING, logger="pictonym"):
        assert load_config_file(path) == {}
    assert "'plan'" in caplog.text and "'yes'" in caplog.text


@pytest.mark.parametrize(
    "text",
    [
        'max_words = "three"',
        "max_words = 9",
        "candidates = 0",
        'style = "camel"',
        "recursive = 1",
        "timeout = true",
        'backend = "nope"',
        'model = ""',
    ],
)
def test_bad_values_raise(tmp_path, text):
    path = write(tmp_path / "c.toml", text + "\n")
    with pytest.raises(ConfigError, match=str(path)):
        load_config_file(path)


def test_malformed_toml_names_file_and_line(tmp_path):
    path = write(tmp_path / "c.toml", 'model = "x"\nstyle = \n')
    with pytest.raises(ConfigError) as info:
        load_config_file(path)
    assert str(path) in str(info.value)
    assert "line 2" in str(info.value)


def test_explicit_config_must_exist(tmp_path):
    with pytest.raises(ConfigError, match="cannot read config file"):
        load_config(tmp_path / "missing.toml")


def test_default_config_may_be_missing(tmp_path):
    assert load_config(None, environ={"XDG_CONFIG_HOME": str(tmp_path)}) == {}


def test_default_config_path_uses_xdg(tmp_path):
    assert default_config_path({"XDG_CONFIG_HOME": "/home/user/.cfg"}) == Path(
        "/home/user/.cfg/pictonym/config.toml"
    )
    write_dir = tmp_path / "pictonym"
    write_dir.mkdir()
    write(write_dir / "config.toml", 'model = "m"\n')
    assert load_config(None, environ={"XDG_CONFIG_HOME": str(tmp_path)}) == {"model": "m"}


def test_prompt_dir_is_relative_to_the_config_file(tmp_path):
    path = write(tmp_path / "c.toml", 'prompt_dir = "prompts"\n')
    assert load_config_file(path)["prompt_dir"] == (tmp_path / "prompts").resolve()


def test_float_options_accept_ints():
    assert check_value("timeout", 30) == 30.0
    assert isinstance(check_value("timeout", 30), float)


def test_cli_type_converts_and_checks():
    assert cli_type("candidates")("5") == 5
    assert cli_type("temperature")("0.7") == 0.7
    for name, text in (("candidates", "9"), ("candidates", "x"), ("max_words", "0"), ("workers", "0")):
        with pytest.raises(argparse.ArgumentTypeError):
            cli_type(name)(text)


def test_for_log_holds_only_plain_values():
    settings = build_settings("assess", {**BASE, "backend": "anthropic"}, {})
    logged = settings.for_log()
    assert logged["api_key_env"] == "ANTHROPIC_API_KEY"
    assert logged["folder"] == "/home/user/Pictures"
    assert isinstance(Settings(command="undo", **BASE).for_log()["state_dir"], str)


def test_config_that_is_not_utf8(tmp_path):
    path = tmp_path / "c.toml"
    path.write_bytes(b'model = "caf\xe9"\n')
    with pytest.raises(ConfigError, match="not UTF-8"):
        load_config_file(path)


def test_unreadable_default_config_folder(tmp_path, monkeypatch):
    def refuse(path: Path) -> bool:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "is_file", refuse)
    with pytest.raises(ConfigError, match="cannot read config file .*Permission denied"):
        load_config(None, environ={"XDG_CONFIG_HOME": str(tmp_path)})
