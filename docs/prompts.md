# Prompts

Pictonym's prompts are plain text files, kept apart from the code that talks
to models, so you can tune them, or swap in your own, without touching
Python.

* `src/pictonym/prompts/system.txt`: the model's role, in one paragraph.
* `src/pictonym/prompts/naming.txt`: the actual request.

Both are [`string.Template`](https://docs.python.org/3/library/string.html#template-strings)
files: `$name` is a placeholder, `$$` is a literal dollar sign. JSON braces
need no escaping.

## Placeholders

| Placeholder | Example value | Meaning |
| --- | --- | --- |
| `$candidates` | `3` | How many names to ask for (`--candidates`) |
| `$max_words` | `3` | Word limit (`--max-words`) |
| `$word_range` | `2 or 3` | The word limit as a human phrase |
| `$good_examples` | `"red fox snow", ...` | Example names, cut to the word limit |
| `$category_block` | (text) | The theme-folder request; empty unless `--organize` |
| `$category_shape` | `, "category": "<folder>"` | The folder's part of the answer shape; empty unless `--organize` |

## Using your own prompts

Copy one or both files into a folder, edit them, and point Pictonym at it:

```sh
mkdir my-prompts
cp "$(python -c 'import pictonym, pathlib; print(pathlib.Path(pictonym.__file__).parent / "prompts")')"/naming.txt my-prompts/
$EDITOR my-prompts/naming.txt
pictonym assess ~/Pictures/Wallpapers --model MODEL --prompt-dir my-prompts
```

A file missing from the folder falls back to the built-in one. Every
rendered prompt is hashed (`prompt_hash` in the plan and logs). Cached
answers are reused only for the same hash, so after editing a prompt the
images are asked again.

## The answer

Whatever the prompt says, the model must return JSON with `description`,
`candidates` (each with `name`, `score`, `rationale`) and, when organising,
`category`. Backends with structured output (Ollama, OpenAI-compatible
servers) are also given a JSON schema, so small models can't break the
format. Pictonym never trusts the answer: names are normalised (lowercase
ASCII words, at most `--max-words`, filler words dropped first), scores are
clamped to 0–100, duplicates are merged, and a bad answer is retried once.

## What we learned tuning them

These notes come from testing small local models (2–4B parameters) on a
varied set of stock photos. Larger models are more forgiving, but the same
habits help them too.

* **Never show a filled-in example answer.** With an example like
  `{"name": "red fox snow", "score": 92, "rationale": "..."}`, a 2B model
  copied the scores (92/84/45) and rationales word for word for every
  image. The scores settle name clashes, so they have to be the model's own.
  The prompt therefore shows the *shape* of the answer with `<placeholders>`
  and gives example names separately.
* **Say "2 or 3 words, never more".** "At most 3 words" was read loosely;
  4-word names were common. Pictonym trims extra words anyway, but trimming
  can cut the most distinctive one.
* **Ask for different key words.** Without it, models offer the same words
  reordered (`vintage car interior` / `car interior vintage`), which gives
  the clash solver nothing to work with.
* **Ask for the description first.** Describing before naming gives more
  specific names, and the description is kept in the plan for you to
  review.
* **Rationales cost time.** On a CPU, generated tokens dominate run time.
  Small models ignore length limits on rationales, and a 60-word rationale
  per name slowed every image noticeably. Keep the instruction short and
  explicit.
* **Scores from small models are bunched.** Even with a rubric, a 2B model
  gave most names 85–92, often 90 for all three. A 4B model spread them
  (typically 95/85/75) and kept to the rationale length. Small models still
  rank a top name sensibly, but their alternatives are worth less in a
  clash.

## Changing the built-in prompts

Prompt changes affect every user, so compare before and after on the same
images with at least two models. `scripts/compare_models.py` runs several
models over one folder, and `scripts/contact_sheet.py` shows plans side by
side next to thumbnails. Don't commit the test images.
