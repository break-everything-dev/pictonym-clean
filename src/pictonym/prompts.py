"""Loading and rendering the prompt templates, the answer schema and ``prompt_hash``.

The prompt text lives in ``prompts/system.txt`` and ``prompts/naming.txt``
(``string.Template`` files with ``$candidates``, ``$max_words`` and
``$category_block``), separate from the backends, so prompts can be tuned
without touching code. ``--prompt-dir`` may hold replacements for either
file.

``prompt_hash`` (first 12 hex characters of SHA-256 over both rendered
prompts and the schema) goes into the cache key and the plan, so changing a
prompt never reuses answers given to a different prompt.
"""

from __future__ import annotations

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
    block = category_block(organize, existing_folders or [], allow_new_folders)
    values = {"candidates": candidates, "max_words": max_words, "category_block": block}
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
