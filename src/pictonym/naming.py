"""Turning free text from a model into safe, consistent file and folder names.

Everything that decides what a name looks like lives here, so the parser
(``analysis``) and the clash solver (``resolve``) always agree.
"""

from __future__ import annotations

import re
import unicodedata

STYLES = ("kebab", "snake", "title")

# Words that add length but little meaning. They are dropped only when a name
# is longer than allowed, so "lake in the mist" can still become a 3-word name.
FILLER_WORDS = frozenset(
    {
        # grammar words
        "a", "an", "the", "of", "with", "and", "in", "on", "at", "by", "for", "to", "from",
        # words that describe every file in a wallpaper folder
        "image", "picture", "photo", "wallpaper", "background",
    }
)  # fmt: skip

# Longest word kept. Real words are shorter; this stops one runaway "word" from
# a model (or a long run of letters) from pushing a file name past the usual
# 255-byte limit: 6 words x 24 characters plus separators, a numeric suffix and
# an extension still fit with plenty of room.
MAX_WORD_CHARS = 24

_NON_WORD = re.compile(r"[^a-z0-9]+")


def normalize_words(text: str, max_words: int) -> list[str]:
    """Split ``text`` into at most ``max_words`` lowercase ASCII words.

    Accents are folded (``café`` -> ``cafe``), punctuation and separators
    become word breaks. If there are too many words, filler words are removed
    first and then the list is cut from the end. Each word is cut to
    ``MAX_WORD_CHARS`` characters.

    >>> normalize_words("Misty  Alpine-Lake!", 3)
    ['misty', 'alpine', 'lake']
    >>> normalize_words("a view of the misty lake at dawn", 3)
    ['view', 'misty', 'lake']
    >>> normalize_words("x" * 300, 3) == ["x" * MAX_WORD_CHARS]
    True
    """
    if max_words < 1:
        raise ValueError("max_words must be at least 1")
    folded = unicodedata.normalize("NFKD", str(text))
    folded = folded.encode("ascii", "ignore").decode("ascii").lower()
    words = [w[:MAX_WORD_CHARS] for w in _NON_WORD.split(folded) if w]
    if len(words) > max_words:
        kept = [w for w in words if w not in FILLER_WORDS]
        # Never let filler removal empty a name entirely.
        words = kept or words
    return words[:max_words]


def render(words: list[str], style: str) -> str:
    """Join words in the requested style.

    >>> render(["misty", "alpine", "lake"], "kebab")
    'misty-alpine-lake'
    >>> render(["misty", "alpine", "lake"], "title")
    'Misty Alpine Lake'
    """
    if style == "kebab":
        return "-".join(words)
    if style == "snake":
        return "_".join(words)
    if style == "title":
        return " ".join(w.capitalize() for w in words)
    raise ValueError(f"unknown style {style!r}; expected one of {', '.join(STYLES)}")


def clean_name(text: str, max_words: int, style: str) -> str:
    """Normalise free text and render it; returns ``""`` if nothing usable is left."""
    return render(normalize_words(text, max_words), style)


def with_suffix(stem: str, number: int, style: str) -> str:
    """Add a numeric tie-breaker: ``misty-lake-2``, ``misty_lake_2``, ``Misty Lake 2``."""
    separator = {"kebab": "-", "snake": "_", "title": " "}[style]
    return f"{stem}{separator}{number}"


def name_key(stem: str) -> str:
    """Key used for clash checks. Case-insensitive, so ``Lake`` and ``lake`` clash
    (they would on macOS and Windows file systems, and confuse people elsewhere)."""
    return stem.casefold()


def normalize_extension(suffix: str) -> str:
    """Keep the original extension, lower-cased (``.JPG`` -> ``.jpg``)."""
    return suffix.lower()
