"""The ``pictonym`` command line: argument parsing, settings, dispatch, exit codes.

``assess`` is implemented here as :func:`run_assess`, which takes an
already-built backend so tests can pass a stub. ``rename`` and ``undo`` are
in ``apply``. Exit codes (see DESIGN): 0 success, 1 runtime error, 2 usage
error, 3 finished but some images failed, 130 interrupted.
"""

from __future__ import annotations

import argparse
import contextlib
import difflib
import logging
import os
import queue
import re
import shlex
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import IO, Any

from pictonym import __version__, apply, naming, table
from pictonym.analysis import AssessFailed, Assessment, Assessor, existing_folder_for
from pictonym.backends import BACKENDS, Backend, BackendError, create_backend, model_key
from pictonym.backends.base import clean_text
from pictonym.backends.ollama import OllamaBackend
from pictonym.cache import CACHE_FILE_NAME, AnswerCache
from pictonym.config import (
    ConfigError,
    MissingModelError,
    Settings,
    build_settings,
    cli_type,
    default_config_path,
    load_config,
)
from pictonym.console import ask_on_stderr, can_ask_on_stderr, confirm
from pictonym.constants import (
    EXIT_ERROR,
    EXIT_INTERRUPTED,
    EXIT_OK,
    EXIT_PARTIAL,
    EXIT_USAGE,
    STATE_DIR_NAME,
)
from pictonym.destination import announce, must_ask
from pictonym.logs import RunLog, iso_now, open_log_file, run_timestamp, setup_logging, shutdown_logging
from pictonym.plan import FAILED, PLANNED, UNCHANGED, Item, Plan, save_plan
from pictonym.prompts import PromptError, build_prompts
from pictonym.resolve import resolve_targets
from pictonym.scanner import ImageFile, fingerprint, list_subfolders, scan

log = logging.getLogger(__name__)

# This many images failing in a row with backend errors means the backend is broken: stop.
MAX_BACKEND_FAILURES_IN_A_ROW = 5

# Defaults shown in --help (the real defaults live in config.Settings).
_DEFAULTS = Settings(command="assess", folder=Path("."), state_dir=Path("."))


def _short_path(path: Path) -> str:
    """``path`` with the home folder as ``~``, so that help text can be pasted anywhere."""
    try:
        return str(Path("~") / path.relative_to(Path.home()))
    except (ValueError, RuntimeError):  # not below the home folder, or there is none
        return str(path)


_CONFIG_PATH_SHOWN = _short_path(default_config_path())

# --------------------------------------------------------------------------- argument parsing

MAIN_DESCRIPTION = """\
Give images short, descriptive file names chosen by a vision model.

workflow:
  1. pictonym assess FOLDER --model MODEL   ask the model, write a plan, print a table
  2. review the table (or edit the plan's "target" fields)
  3. pictonym rename FOLDER                 apply the newest plan (asks first)
  4. pictonym undo FOLDER                   put everything back if needed
"""

MAIN_EPILOG = f"""\
examples:
  local model (Ollama):  pictonym assess ~/Pictures/Wallpapers --model qwen3-vl:4b-instruct
  hosted model:          export ANTHROPIC_API_KEY=...      (sends the images to that service)
                         pictonym assess ~/Pictures/Wallpapers --backend anthropic

files:
  FOLDER/{STATE_DIR_NAME}/plans/     plans written by assess (move all of this with --state-dir)
  FOLDER/{STATE_DIR_NAME}/journal/   rename journals, used by undo
  FOLDER/{STATE_DIR_NAME}/logs/      one log file per run
  FOLDER/{STATE_DIR_NAME}/{CACHE_FILE_NAME}  cached model answers (reruns resume and reuse them)
  config file: {_CONFIG_PATH_SHOWN}
               keys are the long assess options, e.g. model = "qwen3-vl:4b-instruct", max_words = 3

exit codes:
  0 success, 1 error, 2 usage error, 3 finished but some images failed, 130 interrupted

Run `pictonym COMMAND --help` for the options of each command.
"""

ASSESS_EPILOG = """\
examples:
  pictonym assess ~/Pictures/Wallpapers --model qwen3-vl:4b-instruct
  pictonym assess ~/Pictures/Wallpapers --backend openai --url http://localhost:8080/v1 --model MODEL
  pictonym assess ~/Pictures/Wallpapers --backend anthropic --workers 4
  pictonym assess ~/Pictures/Wallpapers --model MODEL --organize --no-new-folders

backend defaults:
  ollama     http://localhost:11434, no key, --model required
             (this computer: no image leaves it, unless MODEL is an Ollama cloud model)
  openai     https://api.openai.com/v1, key in $OPENAI_API_KEY (optional for local servers), --model required
             (a hosted service, unless --url names a server of your own)
  anthropic  https://api.anthropic.com, key in $ANTHROPIC_API_KEY, model claude-haiku-5-5
             (a hosted service)

Before anything is sent, assess says where it goes. If that is another
computer and you did not type --url, it asks first (skip that with --yes).
The key goes to whatever --url names; unset the variable, or name another
one with --api-key-env, to keep it from a server it was not meant for.
"""

RENAME_EPILOG = """\
examples:
  pictonym rename ~/Pictures/Wallpapers --dry-run
  pictonym rename ~/Pictures/Wallpapers
  pictonym rename ~/Pictures/Wallpapers --plan ~/Pictures/Wallpapers/.pictonym/plans/plan-20261219-101500.json
"""

UNDO_EPILOG = """\
examples:
  pictonym undo ~/Pictures/Wallpapers
  pictonym undo ~/Pictures/Wallpapers --yes
"""


class _Parser(argparse.ArgumentParser):
    """ArgumentParser that adds a "did you mean ...?" hint to typos."""

    def error(self, message: str) -> None:  # type: ignore[override]
        super().error(message + _suggestion(message, self))


def _suggestion(message: str, parser: argparse.ArgumentParser) -> str:
    """A hint for a mistyped command or option, or ``""``."""
    choice = re.search(r"invalid choice: '([^']*)' \(choose from (.*)\)", message)
    if choice:
        options = re.findall(r"[\w-]+", choice.group(2))
        match = difflib.get_close_matches(choice.group(1), options, n=1)
        return f"; did you mean {match[0]!r}?" if match else ""
    unknown = re.search(r"unrecognized arguments: (\S+)", message)
    if unknown and unknown.group(1).startswith("--"):
        match = difflib.get_close_matches(unknown.group(1), _all_long_options(parser), n=1)
        return f"; did you mean {match[0]}?" if match else ""
    return ""


def _all_long_options(parser: argparse.ArgumentParser) -> list[str]:
    """Long options of a parser and of its subcommands."""
    found: set[str] = set()
    for action in parser._actions:  # argparse has no public API for this
        found.update(s for s in action.option_strings if s.startswith("--"))
        if isinstance(action, argparse._SubParsersAction):
            for sub in action.choices.values():
                found.update(_all_long_options(sub))
    return sorted(found)


def _add_common_options(parser: argparse.ArgumentParser, *, reads_config: bool = False) -> None:
    parser.add_argument("folder", type=Path, metavar="FOLDER", help="the folder that holds the images")
    parser.add_argument(
        "--state-dir",
        type=Path,
        metavar="PATH",
        help=f"where plans, journals, logs and the cache go (default: FOLDER/{STATE_DIR_NAME})",
    )
    loudness = parser.add_mutually_exclusive_group()
    loudness.add_argument(
        "-v", "--verbose", action="store_true", default=None, help="also show debug messages"
    )
    loudness.add_argument(
        "-q", "--quiet", action="store_true", default=None, help="show only warnings and errors"
    )
    parser.add_argument(
        "--config",
        type=Path,
        metavar="PATH",
        # Still accepted by rename and undo (with a warning), but not advertised there.
        help=f"config file (default: {_CONFIG_PATH_SHOWN}, if it exists)"
        if reads_config
        else argparse.SUPPRESS,
    )


def _add_assess_options(parser: argparse.ArgumentParser) -> None:
    # Defaults are None so that values from the config file can fill the gaps;
    # the real defaults are shown in the help text.
    d = _DEFAULTS
    add = parser.add_argument
    add(
        "--backend",
        choices=tuple(BACKENDS),
        help=f"which API to call (default: {d.backend}, on this computer); openai and anthropic send "
        "your images to a hosted service unless --url names another server",
    )
    add("--model", metavar="NAME", help="model name (required for ollama and openai)")
    add("--url", metavar="URL", help="server or base URL (default: depends on the backend)")
    add(
        "--api-key-env",
        metavar="VAR",
        help="environment variable holding the API key, which is sent to the server (default: per backend)",
    )
    # The --no-... forms let the command line switch off something the config file turned on.
    add(
        "--recursive",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="include images in subfolders (default: no)",
    )
    add(
        "--organize",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="also move images into theme folders (default: no)",
    )
    add(
        "--no-new-folders",
        action="store_true",
        default=None,
        help="with --organize: only use folders that already exist",
    )
    add(
        "--new-folders",
        dest="no_new_folders",
        action="store_false",
        help="with --organize: allow new theme folders (the default; overrides the config file)",
    )
    add(
        "--candidates",
        type=cli_type("candidates"),
        metavar="N",
        help=f"names asked per image, 1-5 (default: {d.candidates})",
    )
    add(
        "--max-words",
        type=cli_type("max_words"),
        metavar="N",
        help=f"words per name, 1-6 (default: {d.max_words})",
    )
    add(
        "--style",
        choices=naming.STYLES,
        help=f"misty-mountain-lake, misty_mountain_lake or Misty Mountain Lake (default: {d.style})",
    )
    add(
        "--suffix-penalty",
        type=cli_type("suffix_penalty"),
        metavar="N",
        help="points of score an image may lose to avoid a numbered name such as lake-2, 0-100 (default: "
        f"{d.suffix_penalty}); higher: fewer numbered names but more second choices, lower: the opposite",
    )
    add(
        "--max-side",
        type=cli_type("max_side"),
        metavar="PX",
        help=f"longest side of the image sent to the model (default: {d.max_side})",
    )
    add(
        "--workers",
        type=cli_type("workers"),
        metavar="N",
        help=f"parallel model requests, useful for hosted APIs (default: {d.workers})",
    )
    add(
        "--timeout",
        type=cli_type("timeout"),
        metavar="SEC",
        help=f"per-request timeout in seconds (default: {d.timeout:g})",
    )
    add(
        "--temperature",
        type=cli_type("temperature"),
        metavar="T",
        help=f"how freely the model words its answers, 0-2 (default: {d.temperature:g}); near 0: the most "
        "likely names, much the same every time, higher: more varied but less reliable names",
    )
    add(
        "--prompt-dir",
        type=cli_type("prompt_dir"),
        metavar="PATH",
        help="folder with system.txt and/or naming.txt replacing the built-in prompts",
    )
    add(
        "--no-cache",
        action="store_true",
        default=None,
        help="ask the model again even for cached images (new answers are still cached)",
    )
    add(
        "--cache",
        dest="no_cache",
        action="store_false",
        help="reuse cached answers (the default; overrides the config file)",
    )
    add(
        "--plan",
        type=Path,
        metavar="PATH",
        help="where to write the plan (default: STATE/plans/plan-<timestamp>.json)",
    )
    add(
        "--yes",
        action="store_true",
        default=None,
        help="do not ask before sending images to another computer",
    )


def build_parser() -> argparse.ArgumentParser:
    """The full argument parser with the assess, rename and undo subcommands."""
    formatter = argparse.RawDescriptionHelpFormatter
    parser = _Parser(
        prog="pictonym", description=MAIN_DESCRIPTION, epilog=MAIN_EPILOG, formatter_class=formatter
    )
    parser.add_argument("--version", action="version", version=f"pictonym {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", title="commands")

    assess = commands.add_parser(
        "assess",
        help="ask the model for names and write a plan (renames nothing)",
        description="Look at every image with a vision model, write a plan and print the proposed names.\n"
        "Nothing is renamed; only the state folder is written to.",
        epilog=ASSESS_EPILOG,
        formatter_class=formatter,
    )
    _add_common_options(assess, reads_config=True)
    _add_assess_options(assess)

    rename = commands.add_parser(
        "rename",
        help="apply the newest (or a given) plan",
        description="Rename the images as the plan says. Asks first unless --yes. Never overwrites a file.",
        epilog=RENAME_EPILOG,
        formatter_class=formatter,
    )
    _add_common_options(rename)
    rename.add_argument(
        "--plan", type=Path, metavar="PATH", help="plan to apply (default: newest in STATE/plans)"
    )
    rename.add_argument(
        "--dry-run", action="store_true", default=None, help="check and print, change nothing"
    )
    rename.add_argument(
        "--skip-companions",
        action="store_true",
        default=None,
        help="leave out images that have a companion file with the same name, such as IMG_0042.xmp "
        "next to IMG_0042.JPG (only the image itself is ever renamed)",
    )
    rename.add_argument(
        "--yes", action="store_true", default=None, help="do not ask (required when input is not a terminal)"
    )

    undo = commands.add_parser(
        "undo",
        help="reverse the newest rename",
        description="Put files back where the newest rename (or --journal) found them.",
        epilog=UNDO_EPILOG,
        formatter_class=formatter,
    )
    _add_common_options(undo)
    undo.add_argument(
        "--journal", type=Path, metavar="PATH", help="journal to undo (default: newest one not yet undone)"
    )
    undo.add_argument(
        "--yes", action="store_true", default=None, help="do not ask (required when input is not a terminal)"
    )
    return parser


# --------------------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    """Run the command line and return the exit code."""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # --help, --version and usage errors
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE
    if args.command is None:
        sys.stderr.write(parser.format_usage())
        sys.stderr.write("pictonym: choose a command; run `pictonym --help` for the workflow and examples\n")
        return EXIT_USAGE

    folder = args.folder.expanduser()
    if not folder.exists():
        return _usage_error(args.command, f"folder not found: {folder}")
    if not folder.is_dir():
        return _usage_error(args.command, f"{folder} is a file; give the folder that holds the images")
    folder = folder.resolve()
    state_dir = args.state_dir.expanduser().resolve() if args.state_dir else folder / STATE_DIR_NAME

    timestamp = run_timestamp()
    try:
        run_log = setup_logging(
            state_dir, args.command, verbose=bool(args.verbose), quiet=bool(args.quiet), timestamp=timestamp
        )
    except OSError as exc:
        print(f"pictonym {args.command}: error: {_state_dir_problem(state_dir, exc)}", file=sys.stderr)
        return EXIT_ERROR
    try:
        return _run_command(args, folder, state_dir, timestamp, run_log)
    finally:
        shutdown_logging()


def _usage_error(command: str, message: str) -> int:
    print(f"pictonym {command}: error: {message}", file=sys.stderr)
    return EXIT_USAGE


def _state_dir_problem(state_dir: Path, exc: OSError) -> str:
    return (
        f"cannot create the state folder {state_dir} ({exc.strerror or exc}); "
        "choose another place with --state-dir PATH"
    )


def _run_command(
    args: argparse.Namespace, folder: Path, state_dir: Path, timestamp: str, run_log: RunLog
) -> int:
    """Load settings and run one command, turning errors into exit codes."""
    command = args.command
    api_key: str | None = None
    log.debug("pictonym %s: %s %s", __version__, command, folder)
    try:
        try:
            # Only assess has options a config file can set; rename and undo never read it,
            # so a broken config file cannot block them.
            config_values = load_config(args.config) if command == "assess" else {}
            if command != "assess" and args.config is not None:
                log.warning("--config has no effect on %s: only assess reads a config file", command)
            cli_values = {key: value for key, value in vars(args).items() if key != "command"}
            cli_values.update(folder=folder, state_dir=state_dir)
            settings = build_settings(command, cli_values, config_values)
        except MissingModelError as exc:
            log.error("%s%s", exc, _model_hint(exc))
            return EXIT_USAGE
        except ConfigError as exc:
            log.error("%s", exc)
            return EXIT_USAGE
        if command == "assess":
            api_key = os.environ.get(settings.api_key_env or "") or None
            settings.sends_key = api_key is not None
        log.debug("settings: %s", settings.for_log())

        if command == "assess":
            backend = create_backend(
                settings.backend,
                url=settings.url or "",
                model=settings.model or "",
                api_key=api_key,
                api_key_env=settings.api_key_env,
                timeout=settings.timeout,
            )
            return run_assess(settings, backend, timestamp=timestamp)
        if command == "rename":
            code = apply.run_rename(
                settings.plan,
                folder,
                state_dir,
                yes=settings.yes,
                dry_run=settings.dry_run,
                skip_companions=settings.skip_companions,
            )
        else:
            code = apply.run_undo(settings.journal, folder, state_dir, yes=settings.yes)
        if run_log.path is not None:
            log.info("Log: %s", run_log.path)
        return code
    except KeyboardInterrupt:
        log.warning("%s", _interrupted_message(command, folder))
        return EXIT_INTERRUPTED
    except Exception as exc:  # last resort: a short message instead of a traceback
        # The traceback goes to the log file only; the key is removed from the message just in case.
        log.debug("unexpected error", exc_info=True)
        with contextlib.suppress(OSError):
            run_log.open()
        details = f" (details in {run_log.path})" if run_log.path else ""
        log.error("unexpected error: %s%s", clean_text(str(exc), (api_key,)), details)
        return EXIT_ERROR


def _model_hint(exc: MissingModelError) -> str:
    """For Ollama, list the models the server has (best effort, one quick try)."""
    if exc.backend != "ollama":
        return ""
    try:
        entries = OllamaBackend(url=exc.url, model="").list_models(attempts=1)
    except BackendError:
        return ""
    names = sorted({str(entry.get("name")) for entry in entries if entry.get("name")})
    return f"\nmodels on {exc.url}: {', '.join(names)}" if names else ""


def _interrupted_message(command: str, folder: Path) -> str:
    if command == "assess":
        return "Interrupted. Answers received so far are cached; run the same command again to continue."
    if command == "rename":
        # Ctrl+C during the moves is handled in apply.py, which puts everything
        # back itself. An interrupt that reaches this point came earlier.
        return "Interrupted before anything was renamed."
    return "Interrupted. Run the same command again to finish undoing."


# --------------------------------------------------------------------------- assess


def run_assess(
    settings: Settings,
    backend: Backend,
    out: IO[str] | None = None,
    *,
    timestamp: str | None = None,
    input_fn: Callable[[str], str] = ask_on_stderr,
    can_ask: bool | None = None,
) -> int:
    """Assess every image in ``settings.folder`` with ``backend`` and write a plan.

    Says where the images go before anything is sent; if they leave this
    computer it may ask first (:func:`pictonym.destination.must_ask`).

    Progress goes to stderr (through logging); the result table and a footer
    with the plan path and the rename command go to ``out`` (default stdout).
    Returns the exit code. Only the state folder is written to.
    """
    out = out or sys.stdout
    started = time.monotonic()
    timestamp = timestamp or run_timestamp()
    base_dir = settings.folder.resolve()
    state_dir = settings.state_dir
    if settings.no_new_folders and not settings.organize:
        log.warning("--no-new-folders only matters with --organize; ignoring it")
    _warn_about_leftovers(base_dir)

    # Prompts first: a broken --prompt-dir is a usage error, whatever the folder holds.
    existing = list_subfolders(base_dir, state_dir) if settings.organize else []
    try:
        prompts = build_prompts(
            candidates=settings.candidates,
            max_words=settings.max_words,
            organize=settings.organize,
            existing_folders=existing,
            allow_new_folders=settings.allow_new_folders,
            prompt_dir=settings.prompt_dir,
        )
    except PromptError as exc:
        log.error("%s", exc)
        return EXIT_USAGE
    if settings.organize and not prompts.with_category:
        log.warning("--no-new-folders: %s has no subfolders to sort into, so no image will move", base_dir)

    files = scan(base_dir, recursive=settings.recursive, state_dir=state_dir)
    if not files:
        return _no_images(base_dir, settings)

    # Nothing, not even an API key, is sent before the user was told where it goes.
    # (Without the key a service insists on, check() stops before contacting it: nothing to ask.)
    if not backend.key_missing:
        stop = _announce_and_ask(settings, len(files), None, input_fn, can_ask)
        if stop is not None:
            return stop
    try:
        log_path = open_log_file()
    except OSError as exc:
        log.error("%s", _state_dir_problem(state_dir, exc))
        return EXIT_ERROR
    try:
        backend.check()
    except BackendError as exc:
        log.error("%s", exc)
        return EXIT_ERROR
    # Only the server knows whether a model runs elsewhere (Ollama's cloud models).
    if backend.forwards_to:
        stop = _announce_and_ask(settings, len(files), backend.forwards_to, input_fn, can_ask)
        if stop is not None:
            return stop

    log.info(
        "Assessing %d image(s) with %s/%s (prompt %s, %d worker(s))",
        len(files),
        backend.name,
        settings.model,
        prompts.prompt_hash,
        settings.workers,
    )
    with AnswerCache(state_dir / CACHE_FILE_NAME) as cache:
        assessor = Assessor(
            backend,
            model=model_key(backend.name, settings.model or ""),  # Ollama: "m" and "m:latest" share answers
            prompts=prompts,
            cache=cache,
            max_side=settings.max_side,
            candidates=settings.candidates,
            max_words=settings.max_words,
            style=settings.style,
            temperature=settings.temperature,
            use_cache=not settings.no_cache,
        )
        try:
            items, cache_hits = _assess_all(files, assessor, settings.workers)
        except BackendError as exc:  # only fatal errors get here
            log.error("%s", exc)
            log.error("Stopped. Answers received so far are cached; run the same command again to continue.")
            return EXIT_ERROR

    for item in items:
        if settings.organize:
            # The model's "nature-shots" means an existing "Nature Shots": use its real name.
            item.category = existing_folder_for(item.category, existing) or item.category
        else:
            item.category = None
    resolve_targets(
        items,
        base_dir,
        style=settings.style,
        suffix_penalty=settings.suffix_penalty,
        organize=settings.organize,
        allow_new_folders=settings.allow_new_folders,
        state_dir=state_dir,
    )
    plan_path = (
        settings.plan.expanduser().resolve() if settings.plan else _new_plan_path(state_dir, timestamp)
    )
    plan = Plan(
        base_dir=str(base_dir),
        created=iso_now(),
        settings=_plan_settings(settings, backend, prompts.prompt_hash),
        items=items,
    )
    save_plan(plan, plan_path)
    log.info("Plan written to %s", plan_path)

    print(table.render_table(items), file=out)
    print(_footer(items, plan_path, settings), file=out)
    out.flush()

    counts = {
        status: sum(1 for item in items if item.status == status) for status in (PLANNED, UNCHANGED, FAILED)
    }
    log.info(
        "Done in %s: %d image(s), %d to rename, %d unchanged, %d failed (%d from cache). Log: %s",
        _duration(time.monotonic() - started),
        len(items),
        counts[PLANNED],
        counts[UNCHANGED],
        counts[FAILED],
        cache_hits,
        log_path or state_dir / "logs",
    )
    return EXIT_PARTIAL if counts[FAILED] else EXIT_OK


def _announce_and_ask(
    settings: Settings,
    count: int,
    cloud_host: str | None,
    input_fn: Callable[[str], str],
    can_ask: bool | None,
) -> int | None:
    """Say where the images go and ask if need be. Returns ``None`` to go on, or the exit code.

    If there is nobody to answer, the run goes on after the announcement, so
    scripts and scheduled jobs keep working. A "no" is exit code 1, not 0:
    ``assess ... && rename ... --yes`` must not go on with an older plan.
    ``can_ask`` overrides the terminal check, for tests.
    """
    announce(settings, count, cloud_host)
    if can_ask is None:
        can_ask = can_ask_on_stderr()
    if not can_ask or not must_ask(settings, cloud_host):
        return None
    return confirm(
        "Send them?",
        yes=False,
        out=sys.stderr,
        input_fn=input_fn,
        stdin_isatty=True,
        cancelled="no image was sent",
        declined=EXIT_ERROR,
    )


def _warn_about_leftovers(base_dir: Path) -> None:
    """Warn about temporary files from an interrupted rename (the scanner skips them)."""
    leftovers = apply.find_leftover_temp_files(base_dir)
    if leftovers:
        log.warning(
            "%d temporary file(s) left by an interrupted rename are in %s and will not be assessed; "
            "`pictonym undo %s` restores them",
            len(leftovers),
            base_dir,
            shlex.quote(str(base_dir)),
        )


def _no_images(base_dir: Path, settings: Settings) -> int:
    """Explain an empty result (exit 0, no plan) and suggest --recursive if it would help."""
    if not settings.recursive:
        deeper = scan(base_dir, recursive=True, state_dir=settings.state_dir, quiet=True)
        if deeper:
            log.warning(
                "No images in %s itself, but %d in its subfolders: add --recursive", base_dir, len(deeper)
            )
            return EXIT_OK
    log.warning("No images found in %s; nothing to do", base_dir)
    return EXIT_OK


def _assess_one(assessor: Assessor, file: ImageFile) -> tuple[Item, Assessment | None, AssessFailed | None]:
    """Fingerprint and assess one file. Failures become a ``failed`` item plus the error."""
    item = Item(source=file.relpath, size=0, mtime_ns=0, sha256="")
    try:
        prints = fingerprint(file.path)
    except OSError as exc:
        failure = AssessFailed(f"cannot read file: {(exc.strerror or str(exc)).lower()}")
        item.status, item.error = FAILED, str(failure)
        return item, None, failure
    item.size, item.mtime_ns, item.sha256 = prints.size, prints.mtime_ns, prints.sha256
    try:
        assessment = assessor.assess(file.path, prints.sha256, label=file.relpath)
    except AssessFailed as failure:
        item.status, item.error = FAILED, str(failure)
        return item, None, failure
    item.description = assessment.description
    item.candidates = assessment.candidates
    item.category = assessment.category
    return item, assessment, None


def _assess_all(files: list[ImageFile], assessor: Assessor, workers: int) -> tuple[list[Item], int]:
    """Assess all files (in parallel if ``workers`` > 1), logging one progress line each.

    Returns the items in path order and the number of cache hits. A fatal
    :class:`BackendError`, or too many backend failures in a row, stops the
    run with a :class:`BackendError`.
    """
    total = len(files)
    items: list[Item | None] = [None] * total
    cache_hits = 0
    backend_failures_in_a_row = 0
    started = time.monotonic()
    results = _map_in_threads(lambda i: _assess_one(assessor, files[i]), total, workers)
    for done, (index, (item, assessment, failure)) in enumerate(results, start=1):
        items[index] = item
        log.info("%s", _progress_line(done, total, item, assessment, started))
        if assessment is not None and assessment.cached:
            cache_hits += 1
        if failure is not None and failure.from_backend:
            backend_failures_in_a_row += 1
            if backend_failures_in_a_row >= MAX_BACKEND_FAILURES_IN_A_ROW:
                raise BackendError(
                    f"{backend_failures_in_a_row} images in a row failed with backend errors "
                    f"(last: {failure}); check the server and its log",
                    fatal=True,
                )
        elif assessment is not None:
            backend_failures_in_a_row = 0
    return [item for item in items if item is not None], cache_hits


def _map_in_threads(function: Callable[[int], Any], count: int, workers: int) -> Iterator[tuple[int, Any]]:
    """Yield ``(index, function(index))`` for ``range(count)``, in completion order.

    With one worker everything runs in the calling thread, so Ctrl+C stops it
    at once. With more, daemon threads do the work; they never hold up the
    exit, so Ctrl+C is quick there too (answers already cached stay cached).
    An exception in a worker is re-raised here and the others stop picking
    up new work.
    """
    if workers <= 1 or count <= 1:
        for index in range(count):
            yield index, function(index)
        return
    todo: queue.Queue[int] = queue.Queue()
    for index in range(count):
        todo.put(index)
    results: queue.Queue[tuple[int, Any, Exception | None]] = queue.Queue()
    stop = threading.Event()

    def worker() -> None:
        while not stop.is_set():
            try:
                index = todo.get_nowait()
            except queue.Empty:
                return
            try:
                results.put((index, function(index), None))
            except Exception as exc:  # handed to the main thread
                results.put((index, None, exc))

    for number in range(min(workers, count)):
        threading.Thread(target=worker, name=f"pictonym-worker-{number + 1}", daemon=True).start()
    try:
        for _ in range(count):
            index, result, error = results.get()
            if error is not None:
                raise error
            yield index, result
    finally:
        stop.set()


def _progress_line(done: int, total: int, item: Item, assessment: Assessment | None, started: float) -> str:
    """``[ 3/40] IMG_0042.JPG -> misty-alpine-lake (92)  12.4s`` (or ``cached``, or ``failed: ...``)."""
    head = f"[{done:>{len(str(total))}}/{total}] {item.source}"
    if assessment is None or not assessment.candidates:
        return f"{head} -> failed: {item.error}"
    top = assessment.candidates[0]
    timing = "cached" if assessment.cached else f"{assessment.seconds:.1f}s"
    return f"{head} -> {top.name} ({top.score})  {timing}{_time_left(done, total, started)}"


def _time_left(done: int, total: int, started: float) -> str:
    """A rough estimate of the time left, once there is enough to go on and it is worth showing."""
    remaining = total - done
    if remaining <= 0 or done < 3:
        return ""
    seconds = (time.monotonic() - started) / done * remaining
    return f"  (about {_duration(seconds)} left)" if seconds >= 30 else ""


def _duration(seconds: float) -> str:
    """``12.4s``, ``3m 05s`` or ``1h 02m``."""
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, secs = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def _new_plan_path(state_dir: Path, timestamp: str) -> Path:
    """``STATE/plans/plan-<timestamp>.json``, with ``-2``, ``-3``... if that name is taken."""
    plans = state_dir / "plans"
    path = plans / f"plan-{timestamp}.json"
    number = 2
    while path.exists():
        path = plans / f"plan-{timestamp}-{number}.json"
        number += 1
    return path


def _plan_settings(settings: Settings, backend: Backend, prompt_hash: str) -> dict[str, Any]:
    """The settings recorded in the plan (DESIGN "Plan file")."""
    return {
        "backend": backend.name,
        "model": settings.model,
        "prompt_hash": prompt_hash,
        "style": settings.style,
        "max_words": settings.max_words,
        "candidates": settings.candidates,
        "organize": settings.organize,
        "allow_new_folders": settings.allow_new_folders,
        "recursive": settings.recursive,
        "suffix_penalty": settings.suffix_penalty,
        "max_side": settings.max_side,
    }


def _footer(items: list[Item], plan_path: Path, settings: Settings) -> str:
    """The plan path and the exact command that applies this plan, ready to copy and paste.

    ``--state-dir`` is added when it is not the default, and ``--plan`` when
    the plan was written somewhere ``rename`` would not look by itself.
    """
    folder = settings.folder.resolve()
    state_dir = settings.state_dir.expanduser().resolve()
    command = ["pictonym", "rename", str(folder)]
    if state_dir != folder / STATE_DIR_NAME:
        command += ["--state-dir", str(state_dir)]
    if settings.plan is not None:
        command += ["--plan", str(plan_path)]
    to_rename = sum(1 for item in items if item.status == PLANNED)
    lines = ["", f"Plan: {plan_path}"]
    if to_rename:
        lines.append(
            f"{to_rename} file(s) to rename. Review the table (or edit the plan), then apply it with:"
        )
        lines.append("  " + shlex.join(command))
    else:
        lines.append("Nothing to rename.")
    return "\n".join(lines)
