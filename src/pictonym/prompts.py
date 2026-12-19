"""Loading and rendering the prompt templates, the answer schema and ``prompt_hash``.

The prompt text lives in ``prompts/system.txt`` and ``prompts/naming.txt``
(``string.Template`` files), separate from the backends, so prompts can be
tuned without touching code. ``--prompt-dir`` may hold replacements for
either file. Placeholders:

* ``$candidates``: how many names to ask for;
* ``$max_words`` and ``$word_range`` (``"2 or 3"`` for a limit of 3);
* ``$good_examples``: example names cut to the word limit, so the examples
  never contradict the limit;
* ``$category_block`` and ``$category_shape``: the theme-folder request and
  its part of the answer shape, both empty unless organising.

The prompt shows the answer's shape with placeholders rather than a filled-in
example: small models copy example scores and rationales word for word, which
would make the scores useless for settling name clashes.

``prompt_hash`` (first 12 hex characters of SHA-256 over both rendered
prompts and the schema) goes into the cache key and the plan, so changing a
prompt never reuses answers given to a different prompt.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import string
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

SYSTEM_FILE = "system.txt"
NAMING_FILE = "naming.txt"
# Example names shown to the model, cut to --max-words when rendering.
EXAMPLE_NAMES = ("red fox snow", "foggy harbour dawn", "neon city street")

# Broad themes suggested when --organize may create new folders.
SUGGESTED_THEMES = (
    "nature",
    "landscape",
    "city",
    "space",
    "abstract",
    "animals",
    "art",
    "people",
    "vehicles",
    "games",
    "anime",
    "minimal",
)


class PromptError(Exception):
    """A prompt template is missing or has a bad placeholder."""


@dataclass(frozen=True)
class Prompts:
    """The rendered prompts for one run."""

    system: str
    naming: str
    schema: dict[str, Any]
    prompt_hash: str
    with_category: bool


def check_prompt_dir(prompt_dir: Path) -> None:
    """Check a ``--prompt-dir`` folder and say which built-in prompts it replaces.

    Raises :class:`PromptError` if the folder does not exist. Warns about
    other ``.txt`` files in it, which are probably misspelt.
    """
    known = (SYSTEM_FILE, NAMING_FILE)
    try:
        if not prompt_dir.is_dir():
            raise PromptError(f"prompt folder not found: {prompt_dir}")
        replaced = [name for name in known if (prompt_dir / name).is_file()]
        others = sorted(path.name for path in prompt_dir.glob("*.txt") if path.name not in known)
    except OSError as exc:
        raise PromptError(f"cannot read prompt folder {prompt_dir}: {exc.strerror or exc}") from None
    for name in others:
        close = difflib.get_close_matches(name, known, n=1)
        hint = f"; did you mean {close[0]}?" if close else ""
        log.warning("prompt folder %s: %s is not used (only %s and %s are)%s", prompt_dir, name, *known, hint)
    if replaced:
        log.info("Using %s from %s instead of the built-in prompt", " and ".join(replaced), prompt_dir)
    else:
        log.warning("prompt folder %s has neither %s nor %s; using the built-in prompts", prompt_dir, *known)


def load_template(filename: str, prompt_dir: Path | None = None) -> tuple[str, str]:
    """Return ``(text, source)`` for a template: from ``prompt_dir`` if present there, else built in."""
    if prompt_dir is not None:
        override = prompt_dir / filename
        if override.is_file():
            try:
                return override.read_text(encoding="utf-8"), str(override)
            except (OSError, UnicodeDecodeError) as exc:
                raise PromptError(f"cannot read prompt file {override}: {exc}") from None
    text = resources.files("pictonym").joinpath("prompts", filename).read_text(encoding="utf-8")
    return text, f"built-in {filename}"


def category_block(organize: bool, existing_folders: list[str], allow_new_folders: bool) -> str:
    """The text that asks for a theme folder; empty when not organising.

    Also empty when new folders are not allowed and there are no folders to
    choose from, because then no image can be moved anyway.
    """
    if not organize or (not allow_new_folders and not existing_folders):
        return ""
    lines = ['Also add "category": the theme folder this image belongs in, one or two words.']
    folders = ", ".join(existing_folders)
    if allow_new_folders:
        if existing_folders:
            lines.append(f"Existing folders: {folders}. Use one of them if it fits.")
        lines.append(f"Otherwise give a broad theme, for example: {', '.join(SUGGESTED_THEMES)}.")
    else:
        lines.append(f'Choose exactly one of these folders: {folders}. If none fits, use "none".')
    return "\n" + "\n".join(lines) + "\n"


def word_range(max_words: int) -> str:
    """How the word limit is phrased: ``"1"``, ``"1 or 2"``, ``"2 or 3"``, ``"2 to 5"``.

    >>> [word_range(n) for n in (1, 2, 3, 5)]
    ['1', '1 or 2', '2 or 3', '2 to 5']
    """
    if max_words <= 1:
        return "1"
    if max_words == 2:
        return "1 or 2"
    if max_words == 3:
        return "2 or 3"
    return f"2 to {max_words}"


def good_examples(max_words: int) -> str:
    """The example names, each cut to ``max_words`` words, quoted and comma-separated.

    >>> good_examples(2)
    '"red fox", "foggy harbour", "neon city"'
    """
    return ", ".join('"' + " ".join(name.split()[:max_words]) + '"' for name in EXAMPLE_NAMES)


def answer_schema(candidates: int, with_category: bool) -> dict[str, Any]:
    """JSON schema of the answer, for backends with structured output."""
    candidate = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "score": {"type": "integer", "minimum": 0, "maximum": 100},
            "rationale": {"type": "string"},
        },
        "required": ["name", "score", "rationale"],
        "additionalProperties": False,
    }
    properties: dict[str, Any] = {
        "description": {"type": "string"},
        "candidates": {"type": "array", "items": candidate, "minItems": candidates, "maxItems": candidates},
    }
    required = ["description", "candidates"]
    if with_category:
        properties["category"] = {"type": "string"}
        required.append("category")
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def _render(template_text: str, source: str, values: dict[str, Any]) -> str:
    try:
        return string.Template(template_text).substitute(values)
    except KeyError as exc:
        raise PromptError(
            f"{source}: unknown placeholder ${exc.args[0]} (known: "
            f"{', '.join('$' + k for k in values)}; write $$ for a literal dollar sign)"
        ) from None
    except ValueError as exc:
        raise PromptError(f"{source}: {exc} (write $$ for a literal dollar sign)") from None


def build_prompts(
    *,
    candidates: int,
    max_words: int,
    organize: bool = False,
    existing_folders: list[str] | None = None,
    allow_new_folders: bool = True,
    prompt_dir: Path | None = None,
) -> Prompts:
    """Render both templates and compute the schema and ``prompt_hash``."""
    if prompt_dir is not None:
        check_prompt_dir(prompt_dir)
    block = category_block(organize, existing_folders or [], allow_new_folders)
    values = {
        "candidates": candidates,
        "max_words": max_words,
        "word_range": word_range(max_words),
        "good_examples": good_examples(max_words),
        "category_block": block,
        "category_shape": ', "category": "<folder>"' if block else "",
    }
    system_text, system_source = load_template(SYSTEM_FILE, prompt_dir)
    naming_text, naming_source = load_template(NAMING_FILE, prompt_dir)
    system = _render(system_text, system_source, values).strip()
    naming = _render(naming_text, naming_source, values).strip()
    schema = answer_schema(candidates, with_category=bool(block))
    log.debug("prompts from %s and %s", system_source, naming_source)
    return Prompts(
        system=system,
        naming=naming,
        schema=schema,
        prompt_hash=prompt_hash(system, naming, schema),
        with_category=bool(block),
    )


def prompt_hash(system: str, naming: str, schema: dict[str, Any]) -> str:
    """First 12 hex characters of SHA-256 over the rendered prompts and the schema."""
    material = "\n\x00\n".join([system, naming, json.dumps(schema, sort_keys=True)])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:12]
