# Pictonym design

Pictonym renames image files (wallpapers, downloads, screenshots) to short,
descriptive names chosen by a vision model. It is a small Python CLI. This
document is the contract that every module is built against: read it before
changing code.

## Goals and non-goals

Goals:

* Take one base folder, look at every image in it, and give each one a
  2–3 word descriptive file name (`misty-mountain-lake.jpg`).
* Two steps. **assess** asks the model and writes a reviewable plan; it
  changes nothing on disk except Pictonym's own state folder. **rename**
  applies a plan and never talks to a model.
* The model proposes several names per image with a 0–100 score and a
  one-line rationale. Name clashes are solved once, globally, by maximising
  the total score, so there is no second "tie-breaker" round.
* Any vision model: local (Ollama, or any OpenAI-compatible server such as
  llama.cpp, LM Studio or vLLM) or hosted (OpenAI-compatible APIs,
  Anthropic). Prompts live in plain text files, separate from backends.
* Optional organising: move images into theme folders, with or without
  permission to create new folders.
* Timestamped logs and a rename journal, so every change can be reviewed
  and undone.

Non-goals (keep it simple):

* No GUI, no daemon, no database. Plain files only.
* No writing of tags/EXIF/XMP metadata (possible later; see "Future").
* No image editing. Images are read, never modified.

Why not a plugin for an existing batch renamer: such plugins usually work
file by file inside an interactive preview. Pictonym needs a slow,
resumable batch step (minutes per folder on a local model) and a global
decision across all files (clash resolution), which fits a two-step CLI
better. The plan file is plain JSON, so other tools can consume it.

## Command line

```
pictonym assess FOLDER [options]     # ask the model, write a plan, print a table
pictonym rename FOLDER [options]     # apply the latest (or a given) plan
pictonym undo   FOLDER [options]     # reverse the latest rename
pictonym --version
```

Common options: `--state-dir PATH` (default `FOLDER/.pictonym`),
`-v/--verbose` (debug on the console), `-q/--quiet`, `--config PATH`.

`assess` options:

| Option | Default | Meaning |
| --- | --- | --- |
| `--backend {ollama,openai,anthropic}` | `ollama` | Which API to call |
| `--model NAME` | per backend (see below) | Model name |
| `--url URL` | per backend | Server/base URL |
| `--api-key-env VAR` | per backend | Environment variable holding the API key |
| `--recursive` | off | Include images in subfolders |
| `--organize` | off | Also choose a theme folder per image (relocate) |
| `--no-new-folders` | off | With `--organize`: only use folders that already exist |
| `--candidates N` | 3 | Names asked per image (1–5) |
| `--max-words N` | 3 | Words per name (1–6) |
| `--style {kebab,snake,title}` | `kebab` | `misty-mountain-lake`, `misty_mountain_lake`, `Misty Mountain Lake` |
| `--suffix-penalty N` | 25 | Points a numbered duplicate (`name-2`) loses vs. the image's top name |
| `--max-side PX` | 1024 | Longest side of the image sent to the model |
| `--workers N` | 1 | Parallel model requests (useful for hosted APIs) |
| `--timeout SEC` | 300 | Per-request timeout |
| `--temperature T` | 0.2 | Sampling temperature |
| `--prompt-dir PATH` | built-in | Folder with `system.txt` / `naming.txt` overrides |
| `--no-cache` | off | Ignore cached model answers (still writes new ones) |
| `--plan PATH` | `STATE/plans/plan-<timestamp>.json` | Where to write the plan |

Defaults per backend:

| Backend | URL | Model | Key variable |
| --- | --- | --- | --- |
| `ollama` | `http://localhost:11434` | none: `--model` is required | none |
| `openai` | `https://api.openai.com/v1` | none: `--model` is required | `OPENAI_API_KEY` (optional for local servers) |
| `anthropic` | `https://api.anthropic.com` | `claude-haiku-5-5` | `ANTHROPIC_API_KEY` |

`rename` options: `--plan PATH` (default: newest plan in `STATE/plans`),
`--dry-run` (validate and print, change nothing), `--yes` (no confirmation
prompt; required when stdin is not a terminal).

`undo` options: `--journal PATH` (default: newest journal not yet undone),
`--yes`.

Config file: `$XDG_CONFIG_HOME/pictonym/config.toml` (default
`~/.config/pictonym/config.toml`) or `--config PATH`. Keys are the long
option names with dashes turned into underscores (`backend = "ollama"`,
`model = "..."`, `max_words = 3`). Precedence: command line > config file >
built-in default. Unknown keys produce a warning, not an error.

Exit codes: `0` success; `1` runtime error (backend unreachable, invalid
plan...); `2` usage error (argparse); `3` finished but some images failed;
`130` interrupted.

## State folder

```
FOLDER/.pictonym/
  cache.jsonl                       # one model answer per line (resume + reuse)
  plans/plan-20261219-101500.json   # written by assess
  journal/rename-20261219-102000.jsonl  # written by rename, read by undo
  logs/20261219-101500-assess.log   # one log per run
```

Timestamps in file names are local time `YYYYMMDD-HHMMSS`; timestamps inside
files are ISO 8601 with UTC offset. The scanner always skips the state
folder (and any folder named `.pictonym`). If the state folder is outside
`FOLDER` (via `--state-dir`), nothing changes.

## Pipeline

```
scan -> fingerprint -> prepare image -> model (or cache) -> parse/validate
     -> resolve names (global) -> plan.json -> [user reviews] -> rename -> journal
```

### Scanning (`scanner.py`)

* Extensions (case-insensitive): `.jpg .jpeg .jpe .jfif .png .webp .gif .bmp
  .tif .tiff .avif .heic .heif`. HEIC/HEIF need the optional `pillow-heif`
  package; without it those files are reported as unreadable, not crashes.
* Non-recursive by default. Hidden files and folders (leading `.`) are
  skipped. Symlinks are skipped (logged at debug level).
* Results are sorted by relative POSIX path so runs are deterministic.
* File names that are not valid UTF-8 are skipped with a warning (they
  could not be written to the plan or log).
* Leftover `.pictonym-tmp-*` files from an interrupted rename trigger a
  warning that `pictonym undo` will restore them.
* Each file gets a fingerprint: size, `mtime_ns`, and SHA-256 of its bytes.

### Image preparation (`imaging.py`)

Every image is re-encoded before it is sent, whatever the backend: this is
the conversion step that lets any model see any format.

* Open with Pillow; apply EXIF orientation (`ImageOps.exif_transpose`).
* Animated images: first frame.
* Downscale so the longest side is at most `--max-side` (never upscale).
* Flatten transparency onto a mid-grey background; convert to RGB.
* Encode JPEG, quality 90. Return `(bytes, "image/jpeg")`.
* Pillow failures raise `ImageError` with a short reason; the image gets
  status `failed` and the run continues.

### Prompts (`prompts.py`, `prompts/*.txt`)

* `prompts/system.txt` and `prompts/naming.txt` are `string.Template` files
  (`$max_words`, `$candidates`, `$category_block`), so JSON examples in the
  prompt need no brace escaping.
* `category_block` is empty unless `--organize`. With `--organize` it lists
  the existing subfolders of FOLDER (and, if new folders are allowed, a
  short list of suggested broad themes), and says whether new folders may be
  invented.
* The rendered prompts plus the JSON schema are hashed (`prompt_hash`, first
  12 hex chars of SHA-256). The hash goes into the cache key and the plan.
* `--prompt-dir` replaces either file if present there.

### Model answer format

The model must return one JSON object:

```json
{
  "description": "A calm alpine lake at dawn with mist and pine forest.",
  "candidates": [
    {"name": "misty alpine lake", "score": 92, "rationale": "Names the subject and the most distinctive detail."},
    {"name": "dawn mountain lake", "score": 85, "rationale": "Accurate; time of day is less distinctive than the mist."},
    {"name": "pine forest lake", "score": 70, "rationale": "True but could describe many images."}
  ],
  "category": "nature"
}
```

`category` is only requested with `--organize`. `description` is asked first
on purpose: describing before naming improves the names.

Parsing (`analysis.py`) is forgiving and never trusts the model:

* Strip code fences; take the first balanced `{...}` object; `json.loads`.
* `candidates` missing or not a list -> parse error.
* Each name goes through `naming.normalize_words` (see below); empty names
  are dropped. Scores are coerced to int and clamped to 0–100 (missing or
  non-numeric -> 0, logged). Rationale is trimmed to 200 characters.
* Duplicate names (after normalising) keep the highest score.
* Candidates are sorted by score, best first, and cut to `--candidates`.
* Zero valid candidates -> parse error.
* On a parse error the request is retried once; a second failure marks the
  image `failed` with the error message.

### Backends (`backends/`)

Each backend is one small module with one class:

```python
class Backend(Protocol):
    name: str                       # "ollama", "openai", "anthropic"
    def check(self) -> None: ...    # fast reachability/model check; raises BackendError
    def generate(self, req: VisionRequest) -> str: ...  # raw text answer
```

`VisionRequest` (in `backends/base.py`): `system: str`, `prompt: str`,
`image: bytes`, `mime: str`, `schema: dict | None`, `temperature: float`,
`max_tokens: int` (default 600).

* **ollama**: `POST {url}/api/chat`, `stream: false`, the image in the user
  message's `images` list (base64), `format: <schema>` (structured output),
  `options: {temperature, num_predict}`, `think: false` (thinking models
  would otherwise spend minutes reasoning; if the server rejects the field,
  retry once without it). `check()` calls `GET {url}/api/tags` and fails
  with "model X is not pulled; run `ollama pull X`" when it is missing.
* **openai**: `POST {url}/chat/completions` with content parts
  `[{"type":"text"}, {"type":"image_url","image_url":{"url":"data:...;base64,..."}}]`,
  `response_format: {"type":"json_schema", ...}`. If the server answers 400
  and mentions `response_format`/`json_schema`, retry once without it and
  remember that for the rest of the run. `Authorization: Bearer` only when
  the key variable is set. `check()` calls `GET {url}/models`; a 404 there is
  not fatal (some servers lack it).
* **anthropic**: `POST {url}/v1/messages`, headers `x-api-key`,
  `anthropic-version: 2023-06-01`; image block then text block; no
  structured-output feature is relied on (the prompt asks for JSON).
  `check()` only verifies the key variable is set.

Fatal errors stop the whole run instead of failing every image in turn:
a rejected key (401/403), an unknown model, or an unreachable URL raise
`BackendError(fatal=True)`; assess exits with 1 and says what to fix. Cached
answers are kept, so the rerun resumes. Five backend failures in a row also
stop the run. Problems with one image (unreadable file, unparsable answer)
only fail that image. Ollama model names without a tag mean `:latest`.

All backends: `requests`, explicit timeouts, up to 3 attempts with
exponential backoff (1 s, 2 s, 4 s) on connection errors, timeouts, 429 and
5xx. Other 4xx raise `BackendError` immediately with the server's message
(trimmed). API keys and image data are never logged.

Adding a backend = one module + one line in `backends/__init__.py`
(`BACKENDS = {"ollama": OllamaBackend, ...}`).

### Cache (`cache.py`)

`STATE/cache.jsonl`, append-only, one JSON object per line:
`{"key", "file_sha256", "backend", "model", "prompt_hash", "max_side", "created", "result"}`
where `result` is the parsed answer (`description`, `candidates`,
`category`). Key = SHA-256 of `file_sha256|backend|model|prompt_hash|max_side`.
Loaded into a dict at start (last line wins; corrupt lines are skipped with a
warning). Every successful answer is appended and flushed immediately, so an
interrupted assess resumes where it stopped. `--no-cache` skips lookups but
still appends.

### Names (`naming.py`)

* `normalize_words(text, max_words) -> list[str]`: NFKD + ASCII fold,
  lowercase, split on anything not `[a-z0-9]`, drop empty tokens. If more
  than `max_words` words, first drop filler words (`a an the of with and in
  on at by for to from image picture photo wallpaper background`), then keep
  the first `max_words`.
* `render(words, style) -> str`: kebab `misty-alpine-lake`, snake
  `misty_alpine_lake`, title `Misty Alpine Lake`.
* `with_suffix(stem, n, style)`: kebab `stem-2`, snake `stem_2`, title
  `Stem 2`.
* Name keys for clash checks are case-insensitive: `key = stem.casefold()`.
* Extensions are kept but lower-cased (`.JPG` -> `.jpg`).
* Folder names (categories) use the same rules, max 2 words; an existing
  folder that matches case-insensitively is used with its real spelling.

### Name resolution (`resolve.py`)

Input: the assessed items. Output: one target path per item.

1. Each item has a destination folder: its own folder, or with `--organize`
   `FOLDER/<category>` (no category, or `--no-new-folders` and the category
   is not an existing folder -> stays where it is).
2. Reserved names: stems of every existing entry in each destination folder
   that is not moving: files that are not images, images outside the batch,
   and batch members whose assessment failed (they keep their names).
   Current names of images that will move are free. Candidates matching a
   reserved name are unavailable.
3. Build a bipartite problem per destination folder. Each item may take one
   of its available candidate names, or fall back to a numbered copy of its
   top name. Values:
   * real name: `score + score / 1000`. The tiny bonus decides otherwise
     equal totals in favour of the image that is more confident about the
     name, and makes a real name beat a numbered copy of exactly equal value;
   * numbered fallback: `f = max(top_score - suffix_penalty, 0)`.
   Subtracting each item's `f` turns this into a maximum-weight matching
   between items and names in which any item may stay unmatched (unmatched
   = numbered fallback); only cells with a positive gain are allowed.
4. Split into connected components (items linked by sharing a name) and
   solve each with the Hungarian algorithm (pure Python), on whichever side
   is smaller: when 1000 images share 5 names, the 5 names are the rows, so
   the cost is `O(5^2 × 1000)`, not `O(1000^3)`. Remaining exact ties are
   settled by path order.
5. Items assigned their fallback get their top candidate plus the lowest
   free numeric suffix (`-2`, `-3`, ...), processed in path order.
6. Items whose current name already equals their result are `unchanged`.

Determinism: same inputs -> same plan (rows and columns are sorted).

### Plan file (`plan.py`)

JSON, UTF-8, indented, human-editable. Paths are relative to the base
folder, POSIX separators.

```json
{
  "format": "pictonym-plan",
  "version": 1,
  "created": "2026-12-19T10:15:00+00:00",
  "base_dir": "/abs/path/of/FOLDER",
  "settings": {"backend": "ollama", "model": "...", "prompt_hash": "...",
                "style": "kebab", "max_words": 3, "candidates": 3,
                "organize": false, "allow_new_folders": true,
                "recursive": false, "suffix_penalty": 25, "max_side": 1024},
  "items": [
    {"source": "IMG_0042.JPG", "size": 123, "mtime_ns": 1, "sha256": "...",
     "status": "planned", "error": null,
     "description": "...",
     "candidates": [{"name": "misty-alpine-lake", "score": 92, "rationale": "..."}],
     "category": null,
     "chosen_rank": 1, "fallback": false,
     "target": "misty-alpine-lake.jpg"}
  ]
}
```

`status`: `planned` (will be renamed), `unchanged` (already has that name),
`failed` (no usable answer; kept as is). Users may edit `target` by hand
before `rename`; `rename` re-validates everything.

### Rename (`apply.py`)

1. Load and validate the plan (format, version, base_dir exists).
2. For each `planned` item: source exists and `size`/`mtime_ns` still match
   (otherwise skip: "changed since assess"); target is inside base folder
   (reject `..`, absolute paths); targets are unique case-insensitively; a
   target that exists on disk must be another batch member's source, or
   the source itself (a case-only rename such as `Foo.JPG` -> `foo.jpg` on
   a case-insensitive file system).
   Problems skip that item with a warning; they never abort the whole run.
3. Folders that must be created are created only if the plan's
   `allow_new_folders` is true (otherwise the item is skipped).
4. Print the table and ask `Rename N files? [y/N]` unless `--yes`/`--dry-run`.
5. Two-phase move so swaps and chains (`a->b`, `b->a`) are safe: every source
   is first renamed to a temporary name in its own folder
   (`.pictonym-tmp-<runid>-<index><ext>`), then each temporary file to its
   target. Uses `os.rename` (same filesystem). Never overwrites: a target
   that appeared meanwhile fails that one item and its file goes back to
   its original name.
6. Journal: `STATE/journal/rename-<timestamp>.jsonl`. First line is a
   header (`plan` path, run id, created). Then one line per completed step
   (`{"step": "tmp"|"final", "from", "to"}`), flushed and fsynced as it
   happens, plus created folders. A crash leaves a journal that `undo` can
   use.

### Undo (`apply.py`)

Reads the newest journal without an `.undone` marker (or `--journal`),
replays it backwards (final -> tmp -> original), skipping files that are no
longer where the journal says (warning). Removes folders it created if they
are empty. Writes its own journal, then renames the original to
`*.jsonl.undone`.

### Logging (`logs.py`)

* One log file per run: `STATE/logs/<timestamp>-<command>.log`, level DEBUG,
  format `2026-12-19T10:15:00.123+00:00 LEVEL module: message`.
* Console: INFO to stderr (DEBUG with `-v`, WARNING with `-q`); the result
  table goes to stdout.
* Logged: settings (without secrets), every file decision, each model call
  (file, backend, model, duration, cache hit/miss), the raw model answer at
  DEBUG, parse problems, every rename step, and a summary.

### Console output

assess prints progress lines to stderr:
`[ 3/40] IMG_0042.JPG -> misty-alpine-lake (92)  12.4s`
then the result table on stdout:

```
 #  current                 new                         score  note
 1  IMG_0042.JPG            misty-alpine-lake.jpg          92
 2  download (3).png        neon-city-street.png           81  2nd choice (clash)
 3  wallpaper.jpg           misty-alpine-lake-2.jpg        90  numbered (clash)
 4  broken.webp             -                               -  failed: cannot read image
```

and a footer with the plan path and the command to apply it.

## Module map

```
src/pictonym/
  __init__.py      version
  __main__.py      python -m pictonym
  cli.py           argparse, config merge, command dispatch, exit codes
  config.py        Settings dataclass, defaults, TOML config loading
  logs.py          logging setup (file + console)
  scanner.py       find images, fingerprints
  imaging.py       load/convert/downscale -> JPEG bytes
  prompts.py       load + render templates, schema, prompt_hash
  prompts/system.txt, prompts/naming.txt
  analysis.py      assess one image: cache -> backend -> parse/validate
  cache.py         JSONL answer cache
  naming.py        normalise/render names, keys, suffixes
  resolve.py       destinations, reserved names, Hungarian assignment
  plan.py          Plan/Item dataclasses, JSON load/save, validation
  apply.py         rename (two-phase + journal), undo
  table.py         plain-text result table
  backends/__init__.py  registry
  backends/base.py      VisionRequest, BackendError, HTTP helpers (retries)
  backends/ollama.py, openai_compat.py, anthropic.py
```

Dependencies: Python 3.11+, `Pillow`, `requests`. Optional extra `heif`:
`pillow-heif`. Dev: `pytest`, `ruff`.

## Testing

* Unit tests per module; no network. Backends are tested against a tiny
  local HTTP server (`http.server` in a thread) that records requests.
* A `fake` backend is **not** shipped in the CLI; tests inject a stub
  backend object instead.
* Synthetic test images are generated with Pillow inside tests (no binary
  fixtures in the repo).
* `rename` tests use `tmp_path`: swaps, chains, case-only clashes, stale
  plan, edited plan with a duplicate target, target appearing mid-run,
  crash recovery via undo.

## Future (not now)

* Write the description/names as XMP keywords or `user.xdg.tags` xattrs.
* Fix wrong extensions (PNG data named `.jpg`).
* Near-duplicate image detection.
