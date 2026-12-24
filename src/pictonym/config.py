"""Settings for one run: built-in defaults, the config file and the command line.

Precedence is command line > config file > built-in default. The config file
is TOML; its keys are the long ``assess`` option names with dashes turned into
underscores, for example::

    backend = "ollama"
    model = "qwen3-vl:4b-instruct"
    max_words = 3
    style = "kebab"

``url``, ``model`` and ``api_key_env`` belong to the ``backend`` the file names:
with another ``--backend`` on the command line they are left out, so an address
or key meant for one service is never used for another.

Unknown keys produce a warning, not an error. Wrong types or out-of-range
values raise :class:`ConfigError`. The option table :data:`ASSESS_OPTIONS`
is used both for the config file and for the command line, so the two always
accept the same values.
"""

from __future__ import annotations

import argparse
import logging
import os
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

from pictonym.backends import BACKENDS
from pictonym.naming import STYLES
from pictonym.urls import check_url

log = logging.getLogger(__name__)

# Config-file keys that only make sense for the backend the file names.
BACKEND_KEYS = ("url", "model", "api_key_env")


class ConfigError(Exception):
    """The config file or an option value is invalid (a usage error, exit code 2)."""


class MissingModelError(ConfigError):
    """``assess`` was run without a model and the backend has no default model."""

    def __init__(self, backend: str, url: str) -> None:
        super().__init__(
            f"--model is required for the {backend} backend, for example: "
            f"pictonym assess FOLDER --model <vision model> (or set `model` in the config file)"
        )
        self.backend = backend
        self.url = url


@dataclass(frozen=True)
class Option:
    """Type and allowed range of one option."""

    kind: type  # bool, int, float, str or Path
    minimum: float | None = None
    maximum: float | None = None
    choices: tuple[str, ...] | None = None


# Options that may appear in the config file and on the `assess` command line.
# `--plan`, `--state-dir` and the rename/undo options are per-run choices and
# are deliberately not read from the config file.
ASSESS_OPTIONS: dict[str, Option] = {
    "backend": Option(str, choices=tuple(BACKENDS)),
    "model": Option(str),
    "url": Option(str),
    "api_key_env": Option(str),
    "recursive": Option(bool),
    "organize": Option(bool),
    "no_new_folders": Option(bool),
    "candidates": Option(int, 1, 5),
    "max_words": Option(int, 1, 6),
    "style": Option(str, choices=STYLES),
    "suffix_penalty": Option(int, 0, 100),
    "max_side": Option(int, 128, 8192),
    "workers": Option(int, 1, 32),
    "timeout": Option(float, 1, 3600),
    "temperature": Option(float, 0, 2),
    "prompt_dir": Option(Path),
    "no_cache": Option(bool),
}


@dataclass
class Settings:
    """Everything one run needs. Field names match the long option names."""

    command: str
    folder: Path
    state_dir: Path
    verbose: bool = False
    quiet: bool = False
    config: Path | None = None
    # assess
    backend: str = "ollama"
    model: str | None = None  # default depends on the backend
    url: str | None = None  # default depends on the backend
    api_key_env: str | None = None  # default depends on the backend
    recursive: bool = False
    organize: bool = False
    no_new_folders: bool = False
    candidates: int = 3
    max_words: int = 3
    style: str = "kebab"
    suffix_penalty: int = 25
    max_side: int = 1024
    workers: int = 1
    timeout: float = 300.0
    temperature: float = 0.2
    prompt_dir: Path | None = None
    no_cache: bool = False
    plan: Path | None = None  # assess: where to write; rename: which plan to apply
    yes: bool = False  # assess: send without asking; rename, undo: change files without asking
    # rename / undo
    dry_run: bool = False
    skip_companions: bool = False
    journal: Path | None = None
    # Not options, but where they came from: destination.py tells the user.
    url_typed: bool = False  # the address was given on the command line
    from_config: tuple[str, ...] = ()  # names of the options taken from the config file
    sends_key: bool = False  # an API key is set and goes along with every request

    @property
    def allow_new_folders(self) -> bool:
        """With ``--organize``: may new theme folders be created?"""
        return not self.no_new_folders

    def for_log(self) -> dict[str, Any]:
        """The settings as plain values for the log. Holds no secrets: only the
        *name* of the API key variable is stored, never the key."""
        return {
            key: (str(value) if isinstance(value, Path) else value) for key, value in asdict(self).items()
        }


def default_config_path(environ: Mapping[str, str] | None = None) -> Path:
    """``$XDG_CONFIG_HOME/pictonym/config.toml``, falling back to ``~/.config``."""
    environ = os.environ if environ is None else environ
    base = environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "pictonym" / "config.toml"


def check_value(name: str, value: Any) -> Any:
    """Check a config-file value against :data:`ASSESS_OPTIONS` and return it in its proper type."""
    option = ASSESS_OPTIONS[name]
    if option.kind is bool:
        if not isinstance(value, bool):
            raise ConfigError(f"{name} must be true or false, not {value!r}")
        return value
    if option.kind is int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{name} must be a whole number, not {value!r}")
    elif option.kind is float:
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ConfigError(f"{name} must be a number, not {value!r}")
        value = float(value)
    elif not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{name} must be a non-empty string, not {value!r}")
    return _check_range(name, option, value)


def _check_range(name: str, option: Option, value: Any) -> Any:
    if option.choices is not None and value not in option.choices:
        raise ConfigError(f"{name} must be one of {', '.join(option.choices)}, not {value!r}")
    if option.minimum is not None and value < option.minimum:
        raise ConfigError(f"{name} must be at least {option.minimum:g}, not {value}")
    if option.maximum is not None and value > option.maximum:
        raise ConfigError(f"{name} must be at most {option.maximum:g}, not {value}")
    return value


def cli_type(name: str) -> Callable[[str], Any]:
    """An argparse ``type=`` function that converts and checks a command-line value."""
    option = ASSESS_OPTIONS[name]

    def convert(text: str) -> Any:
        try:
            if option.kind is int:
                value: Any = int(text)
            elif option.kind is float:
                value = float(text)
            elif option.kind is Path:
                return Path(text).expanduser()
            else:
                value = text
            return _check_range(name, option, value)
        except (ValueError, ConfigError) as exc:
            raise argparse.ArgumentTypeError(str(exc)) from None

    convert.__name__ = option.kind.__name__  # argparse shows this name in error messages
    return convert


def load_config_file(path: Path) -> dict[str, Any]:
    """Read and check a TOML config file. Unknown keys are logged as warnings and ignored."""
    try:
        with path.open("rb") as fh:
            raw = tomllib.load(fh)
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc.strerror or exc}") from None
    except UnicodeDecodeError:
        raise ConfigError(f"config file {path} is not UTF-8 text") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"config file {path} is not valid TOML: {exc}") from None
    values: dict[str, Any] = {}
    for key, value in raw.items():
        if key not in ASSESS_OPTIONS:
            log.warning("config file %s: unknown key %r ignored", path, key)
            continue
        try:
            checked = check_value(key, value)
        except ConfigError as exc:
            raise ConfigError(f"config file {path}: {exc}") from None
        if ASSESS_OPTIONS[key].kind is Path:
            # Relative paths in a config file are relative to the file itself.
            checked = (path.parent / Path(checked).expanduser()).resolve()
        values[key] = checked
    log.debug("loaded config file %s: %s", path, sorted(values))
    return values


def load_config(explicit_path: Path | None, environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Load ``--config PATH`` (must exist) or the default config file (may be missing).

    Only ``assess`` reads a config file. Raises :class:`ConfigError` for any
    problem, including a config folder that cannot be read.
    """
    if explicit_path is not None:
        return load_config_file(explicit_path)
    path = default_config_path(environ)
    try:
        exists = path.is_file()
    except OSError as exc:  # e.g. a config folder without read permission
        raise ConfigError(
            f"cannot read config file {path}: {exc.strerror or exc} (use --config PATH for another file)"
        ) from None
    if exists:
        return load_config_file(path)
    log.debug("no config file at %s", path)
    return {}


def build_settings(command: str, cli_values: Mapping[str, Any], config_values: Mapping[str, Any]) -> Settings:
    """Merge config values and command-line values (``None`` = not given) into Settings.

    Fills in the backend's default URL, model and API key variable, and
    raises :class:`ConfigError` when ``assess`` has no model to use or the
    address is not a plain ``http(s)://`` one.
    """
    known = {f.name for f in fields(Settings)}
    typed = {k: v for k, v in cli_values.items() if k in known and v is not None}
    configured = {k: v for k, v in _for_backend(config_values, typed).items() if k in known}
    settings = Settings(command=command, **{**configured, **typed})
    settings.url_typed = bool(typed.get("url"))  # --url "" means the default address
    settings.from_config = tuple(sorted(configured.keys() - typed.keys()))
    apply_backend_defaults(settings)
    if command == "assess":
        try:
            check_url(settings.url)
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
        if not settings.model:
            raise MissingModelError(settings.backend, settings.url)
    return settings


def _for_backend(config_values: Mapping[str, Any], typed: Mapping[str, Any]) -> dict[str, Any]:
    """The config values without those that belong to a backend other than the one typed."""
    values = dict(config_values)
    configured, chosen = values.get("backend"), typed.get("backend")
    if configured is None or chosen in (None, configured):
        return values
    ignored = [key for key in BACKEND_KEYS if values.pop(key, None) is not None and key not in typed]
    if ignored:
        names = ", ".join(ignored)
        log.info("Not using %s from the config file: set for %s, not %s", names, configured, chosen)
    return values


def apply_backend_defaults(settings: Settings) -> None:
    """Fill ``url``, ``model`` and ``api_key_env`` from the chosen backend when not set."""
    backend_class = BACKENDS[settings.backend]
    if not settings.url:
        settings.url = backend_class.default_url
    settings.url = settings.url.rstrip("/")
    if not settings.model:
        settings.model = backend_class.default_model
    if not settings.api_key_env:
        settings.api_key_env = backend_class.default_api_key_env
