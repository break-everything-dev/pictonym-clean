"""Assessing one image: cache -> backend -> parse and validate the answer.

The model's answer is never trusted. :func:`parse_answer` digs the first
JSON object out of whatever text came back (code fences and ``<think>``
blocks are ignored), and :func:`validate_answer` turns it into a clean,
*style-neutral* result: names are lowercase words separated by spaces,
scores are whole numbers from 0 to 100, duplicates are merged, and the list
is sorted best first. That neutral result is what the cache stores.
:func:`styled_assessment` then renders the names in the requested style
with ``naming.clean_name``.

A parse failure is retried once; a second failure, an unreadable image or a
(non-fatal) backend error marks the image as failed with a short message.
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pictonym import naming
from pictonym.backends.base import Backend, BackendError, VisionRequest
from pictonym.cache import AnswerCache, cache_key
from pictonym.imaging import ImageError, prepare_image
from pictonym.plan import Candidate
from pictonym.prompts import Prompts

log = logging.getLogger(__name__)

MAX_RATIONALE = 200
MAX_DESCRIPTION = 300
CATEGORY_WORDS = 2
# Category answers that mean "no folder".
NO_CATEGORY = frozenset({"", "none", "null", "n a"})

_FENCE = re.compile(r"```[A-Za-z0-9_-]*")
_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


class ParseError(ValueError):
    """The model's answer is not usable."""


class AssessFailed(Exception):
    """This image could not be assessed. The message is short and meant for people.

    ``from_backend`` is True when the backend failed (as opposed to the image
    or the answer), so the caller can notice a backend that keeps failing.
    """

    def __init__(self, message: str, *, from_backend: bool = False) -> None:
        super().__init__(message)
        self.from_backend = from_backend


@dataclass
class Assessment:
    """The usable part of a model answer for one image, names already styled."""

    description: str
    candidates: list[Candidate]
    category: str | None = None
    cached: bool = False
    seconds: float = 0.0
    raw: dict[str, Any] = field(default_factory=dict, repr=False)  # the neutral result


# --------------------------------------------------------------------------- parsing


def extract_json_object(text: str) -> dict[str, Any]:
    """Return the first complete JSON object in ``text``; raise :class:`ParseError` if there is none."""
    text = _THINK_BLOCK.sub("", text)
    text = _FENCE.sub("", text)
    start = text.find("{")
    if start == -1:
        raise ParseError("no JSON object in the answer")
    while start != -1:
        end = _matching_brace(text, start)
        if end is None:
            raise ParseError("the JSON object in the answer is incomplete (cut off?)")
        try:
            data = json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            log.debug("skipping invalid JSON object: %s", exc)
        else:
            if isinstance(data, dict):
                return data
        start = text.find("{", end + 1)
    raise ParseError("no valid JSON object in the answer")


def _matching_brace(text: str, start: int) -> int | None:
    """Index of the ``}`` that closes the ``{`` at ``start`` (strings are respected), or None."""
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index
    return None


def _score(value: Any) -> int | None:
    """A score as an int clamped to 0-100, or None if it is not a number."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip().rstrip("%"))
        except ValueError:
            return None
    else:
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return max(0, min(100, round(number)))


def _clean_text(value: Any, limit: int) -> str:
    text = " ".join(str(value).split()) if value is not None else ""
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def validate_answer(
    data: Any, *, candidates: int, max_words: int, with_category: bool = False
) -> dict[str, Any]:
    """Check a decoded answer and return the style-neutral result.

    Result shape: ``{"description": str, "candidates": [{"name", "score",
    "rationale"}], "category": str | None}`` with names as lowercase words
    joined by single spaces.
    """
    if not isinstance(data, dict):
        raise ParseError("the answer is not a JSON object")
    raw_candidates = data.get("candidates")
    if not isinstance(raw_candidates, list):
        raise ParseError('the answer has no "candidates" list')
    best: dict[str, dict[str, Any]] = {}  # name key -> candidate
    for entry in raw_candidates:
        if isinstance(entry, str):  # a bare name instead of an object
            entry = {"name": entry}
        if not isinstance(entry, dict):
            continue
        words = naming.normalize_words(str(entry.get("name") or ""), max_words)
        if not words:
            continue
        name = " ".join(words)
        score = _score(entry.get("score"))
        if score is None:
            log.debug("candidate %r has no usable score (%r); using 0", name, entry.get("score"))
            score = 0
        candidate = {
            "name": name,
            "score": score,
            "rationale": _clean_text(entry.get("rationale"), MAX_RATIONALE),
        }
        key = naming.name_key(name)
        if key not in best or score > best[key]["score"]:
            best[key] = candidate
    if not best:
        raise ParseError("the answer has no usable names")
    ranked = sorted(best.values(), key=lambda c: -c["score"])[:candidates]  # stable: model order on ties
    category = None
    if with_category and isinstance(data.get("category"), str):
        category = " ".join(naming.normalize_words(data["category"], CATEGORY_WORDS)) or None
        if category in NO_CATEGORY:
            category = None
    return {
        "description": _clean_text(data.get("description"), MAX_DESCRIPTION),
        "candidates": ranked,
        "category": category,
    }


def parse_answer(
    text: str, *, candidates: int, max_words: int, with_category: bool = False
) -> dict[str, Any]:
    """Parse the model's raw text into the style-neutral result (see :func:`validate_answer`)."""
    return validate_answer(
        extract_json_object(text), candidates=candidates, max_words=max_words, with_category=with_category
    )


def styled_assessment(result: dict[str, Any], *, max_words: int, style: str) -> Assessment:
    """Render a neutral result's names in ``style`` (``naming.clean_name``)."""
    candidates = [
        Candidate(
            name=naming.clean_name(c["name"], max_words, style), score=c["score"], rationale=c["rationale"]
        )
        for c in result["candidates"]
    ]
    category = result.get("category")
    styled_category = naming.clean_name(category, CATEGORY_WORDS, style) if category else None
    return Assessment(
        description=result["description"],
        candidates=candidates,
        category=styled_category or None,
        raw=result,
    )


# --------------------------------------------------------------------------- assessing


class Assessor:
    """Assesses images one at a time; safe to call from several threads."""

    def __init__(
        self,
        backend: Backend,
        *,
        model: str,
        prompts: Prompts,
        cache: AnswerCache,
        max_side: int,
        candidates: int,
        max_words: int,
        style: str,
        temperature: float,
        use_cache: bool = True,
        max_tokens: int = 600,
    ) -> None:
        self.backend = backend
        self.model = model
        self.prompts = prompts
        self.cache = cache
        self.max_side = max_side
        self.candidates = candidates
        self.max_words = max_words
        self.style = style
        self.temperature = temperature
        self.use_cache = use_cache
        self.max_tokens = max_tokens

    def _parse(self, text: str) -> dict[str, Any]:
        return parse_answer(
            text,
            candidates=self.candidates,
            max_words=self.max_words,
            with_category=self.prompts.with_category,
        )

    def _style(self, result: dict[str, Any]) -> Assessment:
        return styled_assessment(result, max_words=self.max_words, style=self.style)

    def cached(self, sha256: str) -> Assessment | None:
        """The cached assessment for a file's content, or None (also when the entry is unusable)."""
        if not self.use_cache:
            return None
        key = cache_key(sha256, self.backend.name, self.model, self.prompts.prompt_hash, self.max_side)
        result = self.cache.get(key)
        if result is None:
            return None
        try:
            # Cache files can be edited by hand: check them like a model answer.
            checked = validate_answer(
                result,
                candidates=self.candidates,
                max_words=self.max_words,
                with_category=self.prompts.with_category,
            )
        except ParseError as exc:
            log.warning("ignoring unusable cache entry %s: %s", key[:12], exc)
            return None
        assessment = self._style(checked)
        assessment.cached = True
        return assessment

    def assess(self, path: Path, sha256: str, label: str | None = None) -> Assessment:
        """Assess one image (from cache if possible). Raises :class:`AssessFailed`.

        A fatal :class:`BackendError` (server gone, key rejected) is re-raised
        so the caller can stop the run.
        """
        label = label or path.name
        started = time.monotonic()
        hit = self.cached(sha256)
        if hit is not None:
            log.debug("%s: cache hit", label)
            hit.seconds = time.monotonic() - started
            return hit
        try:
            image, mime = prepare_image(path, self.max_side)
        except ImageError as exc:
            raise AssessFailed(str(exc)) from None
        request = VisionRequest(
            system=self.prompts.system,
            prompt=self.prompts.naming,
            image=image,
            mime=mime,
            schema=self.prompts.schema,
            temperature=self.temperature,
            max_tokens=self.max_tokens,
        )
        result = self._ask(request, label)
        self.cache.put(
            file_sha256=sha256,
            backend=self.backend.name,
            model=self.model,
            prompt_hash=self.prompts.prompt_hash,
            max_side=self.max_side,
            result=result,
        )
        assessment = self._style(result)
        assessment.seconds = time.monotonic() - started
        return assessment

    def _ask(self, request: VisionRequest, label: str) -> dict[str, Any]:
        """Call the backend and parse the answer, asking a second time if it is unusable."""
        try:
            return self._parse(self._generate(request, label))
        except ParseError as exc:
            log.warning("%s: unusable answer (%s); asking again", label, exc)
        try:
            return self._parse(self._generate(request, label))
        except ParseError as exc:
            log.warning("%s: unusable answer again (%s); giving up", label, exc)
            raise AssessFailed(f"unusable answer: {exc}") from None

    def _generate(self, request: VisionRequest, label: str) -> str:
        """One backend call. Non-fatal backend errors become :class:`AssessFailed`."""
        started = time.monotonic()
        try:
            text = self.backend.generate(request)
        except BackendError as exc:
            if exc.fatal:
                raise
            raise AssessFailed(str(exc), from_backend=True) from None
        log.debug(
            "%s: %s/%s answered in %.1f s (cache miss)",
            label,
            self.backend.name,
            self.model,
            time.monotonic() - started,
        )
        log.debug("%s: raw answer: %s", label, text)
        return text
