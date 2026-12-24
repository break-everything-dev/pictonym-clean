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
`-v/--verbose` (debug on the console), `-q/--quiet`.

`assess` options:

| Option | Default | Meaning |
| --- | --- | --- |
| `--config PATH` | see below | Config file |
| `--backend {ollama,openai,anthropic}` | `ollama` | Which API to call |
| `--model NAME` | per backend (see below) | Model name |
| `--url URL` | per backend | Server/base URL |
| `--api-key-env VAR` | per backend | Environment variable holding the API key |
| `--recursive` / `--no-recursive` | off | Include images in subfolders |
| `--organize` / `--no-organize` | off | Also choose a theme folder per image (relocate) |
| `--no-new-folders` / `--new-folders` | new folders allowed | With `--organize`: only use folders that already exist |
| `--candidates N` | 3 | Names asked per image (1–5) |
| `--max-words N` | 3 | Words per name (1–6) |
| `--style {kebab,snake,title}` | `kebab` | `misty-mountain-lake`, `misty_mountain_lake`, `Misty Mountain Lake` |
| `--suffix-penalty N` | 25 | Points a numbered duplicate (`name-2`) loses vs. the image's top name |
| `--max-side PX` | 1024 | Longest side of the image sent to the model |
| `--workers N` | 1 | Parallel model requests (useful for hosted APIs) |
| `--timeout SEC` | 300 | Per-request timeout |
| `--temperature T` | 0.2 | Sampling temperature |
| `--prompt-dir PATH` | built-in | Folder with `system.txt` / `naming.txt` overrides |
| `--no-cache` / `--cache` | off | Ignore cached model answers (still writes new ones) |
| `--plan PATH` | `STATE/plans/plan-<timestamp>.json` | Where to write the plan |
| `--yes` | off | Do not ask before sending images to another computer |

Defaults per backend:

| Backend | URL | Model | Key variable |
| --- | --- | --- | --- |
| `ollama` | `http://localhost:11434` | none: `--model` is required | none |
| `openai` | `https://api.openai.com/v1` | none: `--model` is required | `OPENAI_API_KEY` (optional for local servers) |
| `anthropic` | `https://api.anthropic.com` | `claude-haiku-5-5` | `ANTHROPIC_API_KEY` |

`rename` options: `--plan PATH` (default: newest plan in `STATE/plans` for this folder),
`--dry-run` (validate and print, change nothing), `--yes` (no confirmation
prompt; required when stdin is not a terminal), `--skip-companions` (leave
out images that have companion files).

`undo` options: `--journal PATH` (default: newest journal for this folder not yet undone),
`--yes`.

Config file (read by `assess` only, so a broken one never blocks `rename` or
`undo`): `$XDG_CONFIG_HOME/pictonym/config.toml` (default
`~/.config/pictonym/config.toml`) or `--config PATH`. Keys are the long
option names with dashes turned into underscores (`backend = "ollama"`,
`model = "..."`, `max_words = 3`). Precedence: command line > config file >
built-in default. Unknown keys produce a warning, not an error. `url`,
`model` and `api_key_env` belong to the `backend` the file names and are ignored
with another `--backend` on the command line. Every on/off key can be set both
ways on the command line. `rename` and `undo` still accept `--config`, with a
warning that it does nothing.

Exit codes: `0` success; `1` runtime error (backend unreachable, invalid
plan...); `2` usage error (command line, config file, prompt templates);
`3` finished, but some images failed or were skipped, or an undo was only
partly possible;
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

The folder is created when a run first has something to keep: `assess` once
it has images to look at and may send them, `rename` and `undo` with their
journal. A run that ends before that (usage error, no plan, nothing to undo,
a "no" before anything was contacted) leaves nothing behind.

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
* Copy the pixels into a new image, so nothing embedded in the file (EXIF,
  GPS, comments, XMP, colour profiles) can go along; a test checks this.
* Encode JPEG, quality 90. Return `(bytes, "image/jpeg")`.
* Pillow failures raise `ImageError` with a short reason; the image gets
  status `failed` and the run continues.

### Prompts (`prompts.py`, `prompts/*.txt`)

* `prompts/system.txt` and `prompts/naming.txt` are `string.Template` files,
  so JSON in the prompt needs no brace escaping. Placeholders: `$candidates`,
  `$max_words`, `$word_range` ("2 or 3"), `$good_examples` (example names
  cut to the word limit), `$category_block` and `$category_shape`. The full
  list and the reasoning behind the wording are in `docs/prompts.md`.
* The prompt shows the answer's *shape* with placeholders, never a filled-in
  example answer: small models copy example scores and rationales verbatim.
* `category_block` is empty unless `--organize`. With `--organize` it lists
  the existing subfolders of FOLDER (and, if new folders are allowed, a
  short list of suggested broad themes), and says whether new folders may be
  invented.
* The rendered prompts plus the JSON schema are hashed (`prompt_hash`, first
  12 hex chars of SHA-256). The hash goes into the cache key and the plan.
* `--prompt-dir` replaces either file if present there. A missing folder is
  a usage error; other `.txt` files in it get a warning (likely typos).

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

* Strip `<think>` blocks and code fences; use the first balanced `{...}`
  object that parses and has `candidates` (stray braces in prose are
  skipped).
* `candidates` missing or not a list -> parse error. Candidates given as
  bare strings are accepted (score 0); names that are not strings are
  rejected.
* Each name goes through `naming.normalize_words` (see below); empty names
  are dropped. Scores are coerced to int and clamped to 0–100 (missing or
  non-numeric -> 0, logged). Rationale is trimmed to 200 characters.
* Duplicate names (after normalising), including the same words reordered,
  keep the highest score.
* Candidates are sorted by score, best first, and cut to `--candidates`.
* Zero valid candidates -> parse error.
* On a parse error the request is retried once; a second failure marks the
  image `failed` with the error message.

### Where images go (`destination.py`)

The user must know where images go before the first one leaves.

* `announce` prints the address (scheme, host, port), the number of images and
  whether an API key goes along. For this computer (`localhost`, loopback
  addresses) that is an INFO line; for any other address a warning, which `-q`
  shows too and which says when the address comes from the config file or is
  the backend's default. `http://` to another computer gets a second
  warning.
* `must_ask` decides whether to ask `Send them? [y/N]`: yes, if the address is
  not this computer and `--url` was not typed on this command line, unless
  `--yes`. The question goes to stderr. If nobody can answer (stdin or stderr
  is not a terminal, or a background job), the run goes on after the warning,
  so scripts keep working. "No" is exit code 1, so that
  `assess ... && rename ... --yes` does not go on with an older plan.
* This happens before `check()`, which already sends the key. Only a missing
  key that the service insists on is reported first, without a question.
* Ollama's cloud models run elsewhere although the address is local. Only the
  server knows for sure, so `check()` sets the backend's `forwards_to` (from
  the server's `remote_host`, or a `cloud` tag), and `assess` announces and
  asks once more before the first image.
* What was announced must hold: the HTTP helpers refuse a redirect to another
  host (or from https to http), and never use a proxy from the environment
  for a server on this computer.
* `urls.py` accepts only plain `http(s)://host[:port][/path]` addresses, because
  programs disagree about the host in odd ones. A login in a URL
  (`http://user:password@host`) is removed from everything shown, logged or
  stored.

### Backends (`backends/`)

Each backend is one small module with one class:

```python
class Backend(Protocol):
    name: str  # "ollama", "openai", "anthropic"
    forwards_to: str | None  # where the server passes images on to, if elsewhere (set by check)
    key_missing: bool  # check() will stop the run without contacting anything

    def check(self) -> None: ...  # fast reachability/model check; raises BackendError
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
  with "model X is not pulled; run `ollama pull X`" when it is missing
  (suggesting close matches that are installed), then `POST /api/show` to
  refuse a model without the vision capability and to notice cloud models
  (`remote_host`, or a `cloud` tag).
* **openai**: `POST {url}/chat/completions` with content parts
  `[{"type":"text"}, {"type":"image_url","image_url":{"url":"data:...;base64,..."}}]`,
  `response_format: {"type":"json_schema", ...}`. If the server answers 400
  and mentions `response_format`/`json_schema`, retry once without it and
  remember that for the rest of the run. The same goes for `max_tokens`
  (switch to `max_completion_tokens`) and `temperature` (drop it), which
  some hosted models reject. `Authorization: Bearer` only when the key
  variable is set. `check()` calls `GET {url}/models` with the key; 401/403
  are fatal, a 404 is not (some local servers lack the endpoint).
* **anthropic**: `POST {url}/v1/messages`, headers `x-api-key`,
  `anthropic-version: 2023-06-01`; image block then text block; no
  structured-output feature is relied on (the prompt asks for JSON).
  `check()` calls `GET {url}/v1/models` to catch a missing or rejected key
  before the first image.

Fatal errors stop the whole run instead of failing every image in turn:
a rejected key (401/403), an unknown model, or an unreachable URL raise
`BackendError(fatal=True)`; assess exits with 1 and says what to fix. Cached
answers are kept, so the rerun resumes. Five backend failures in a row also
stop the run. Problems with one image (unreadable file, unparsable answer)
only fail that image. Ollama model names without a tag mean `:latest`.

All backends: `requests`, explicit timeouts, up to 3 attempts (waiting 1 s,
then 2 s, or the server's `Retry-After` up to 30 s) on connection errors, 429
and 5xx. A read timeout is not retried: on a slow local server the request
is still running, and asking again only piles up work. That image fails with
a hint to raise `--timeout`. Other 4xx raise `BackendError` immediately with
the server's message, which is redacted (API key removed) *before* it is
trimmed. API keys and image data are never logged.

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
* Each word is cut to 24 characters, so a runaway "word" from a model can't
  push a name past the 255-byte file-name limit.
* Folder names (categories) use the same rules, max 2 words; an existing
  folder that matches case-insensitively is used with its real spelling.

### Name resolution (`resolve.py`)

Input: the assessed items. Output: one target path per item.

1. Each item has a destination folder: its own folder, or with `--organize`
   `FOLDER/<category>` (no category, or `--no-new-folders` and the category
   is not an existing folder -> stays where it is).
2. Reserved names, per destination folder: the stems of images that are
   not moving (images outside the batch, and batch members whose assessment
   failed: they keep their names), and the exact full names of other files
   (`notes.txt` blocks only `notes.txt`, not `notes.jpg`). Current names of
   images that will move are free. Candidates matching a reserved name are
   unavailable.
   **Incumbents keep their names:** an image whose current stem is one of
   its own candidates keeps that name, even if a newcomer scores higher, so
   re-running assess on a folder that is already tidy changes nothing. If
   two existing files claim the same name (`misty-lake.jpg` and
   `Misty-Lake.PNG`), the one whose current name matches exactly keeps it;
   the other goes through the normal rules.
3. Build a bipartite problem per destination folder. Each item may take one
   of its available candidate names, or fall back to a numbered copy of its
   top name. Values:
   * real name: `score + score / 1000`, plus a small constant. The tiny
     bonus decides otherwise equal totals in favour of the image that is
     more confident about the name; the constant makes a real name beat a
     numbered copy of exactly equal value (even at score 0);
   * numbered fallback: `f = max(top_score - suffix_penalty, 0)`.
   Subtracting each item's `f` turns this into a maximum-weight matching
   between items and names in which any item may stay unmatched (unmatched
   = numbered fallback); only cells with a positive gain are allowed.
4. Prune: an item whose best-valued available name is wanted by no other
   item gets it at once (it reaches its maximum and nobody loses anything);
   repeat until nothing changes. This leaves only real contests.
   Split the rest into connected components (items linked by sharing a name)
   and solve each with the Hungarian algorithm (pure Python), on whichever side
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

### Rename (`rename.py`, `validate.py`, `moves.py`, `journal.py`)

1. Find the plan: `--plan`, or else the newest plan in the state folder for
   this folder. A plan stored in `FOLDER/.pictonym` belongs to FOLDER even if
   the folder has since been renamed or moved (a log line notes the old
   path). With a shared `--state-dir`, the newest plan whose `base_dir` is
   FOLDER is used. A plan whose recorded folder still exists and is a
   different folder is refused; one whose folder has vanished is used only
   when given with `--plan`, with a warning.
2. "Already applied" means every planned item already reached its target:
   that is reported in one line, exit 0. If an earlier run did only part of
   the plan (say one file was read-only), the rest is applied now, and the
   items done earlier are shown as "renamed earlier".
3. For each `planned` item: the source exists and `size`/`mtime_ns` still
   match, or the size matches and the SHA-256 is unchanged (a `touch` or a
   sync tool is not a change); otherwise skip with "changed since assess:
   run assess again to include it". Images in the folder that the plan
   doesn't know are counted and mentioned. Targets must be inside the base
   folder (no `..`, absolute paths, hidden names or symlinked folders). Image
   stems must be unique per folder, case-insensitively; other files only
   block their exact full name. A target that exists on disk must be another
   batch member's source, or the source itself (a case-only rename such as
   `Foo.JPG` -> `foo.jpg` on a case-insensitive file system; checked by
   inode, not by following symlinks). Problems skip that item with a
   warning; they never abort the whole run.
4. Folders that must be created are created only if the plan's
   `allow_new_folders` is true (otherwise the item is skipped).
5. Print the table. Name the images about to be renamed that have companion
   files (`companions.py`: a non-image file in the same folder with the same
   stem, or the image's full name plus something, ignoring case), because
   those keep their old names. With `--skip-companions` such images were left
   out before step 3; that does not count as a problem (exit code 0), but
   an image that wanted the name of one left out does.
   Then ask `Rename N files? [y/N]` unless `--yes`/`--dry-run`.
6. Journal first: `STATE/journal/rename-<timestamp>.jsonl` is written whole
   (temp file, fsync, rename) under the Ctrl+C guard **before** anything
   moves. It has a header line (plan path, base folder, run id, command,
   created) and one intent line per file: source, temporary name, target,
   size, mtime, SHA-256, device and inode.
7. Two-phase move so swaps and chains (`a->b`, `b->a`) are safe: every source
   is first renamed to a temporary name in its own folder
   (`.pictonym-tmp-<runid>-<index><ext>`), then each temporary file to its
   target. Never overwrites: the final move is a hard link plus unlink where
   the file system supports it (a link fails if the target exists), with an
   existence check plus `os.rename` as the fallback (the log says so once per
   run, and the README states what that means). A target that appeared
   meanwhile fails that one item, and its file goes back to its original name.
   Each completed step is appended to the journal (`mkdir`, `tmp`, `final`,
   `back`, `rmdir`) and fsynced. Ctrl+C is held off for the moment of each
   move and its journal line; when it arrives, everything moved so far is put
   back, then exit 130.

### Undo (`undo.py`, `locate.py`)

1. Find the journal: `--journal`, or else the newest one for this folder
   that isn't marked `.undone`, following the same folder rules as plans.
   Undo journals are refused (undoing an undo is not a redo). Empty journals,
   or ones without intents (a crash before the header was written), are
   skipped with a warning.
2. Locate each file from its intent line. It may be under its target,
   temporary or original name. It is recognised by device and inode first,
   then by size and mtime, then by SHA-256 when those are ambiguous. Only
   temporary names are ever unlinked: a duplicate hard link left by a crash
   always involves one, so a hard link the user made is never removed.
3. A file that was changed or replaced by the user since the rename is
   skipped with a warning, never moved. If its original name is taken, the
   file is left under its visible new name (`park`), never hidden.
4. Move everything back with the same two-phase method as rename; remove
   folders the rename created if they are empty. Undo writes its own journal
   (`unlink` and `park` steps included).
5. When every file is back, or skipped because the user changed it, the
   journal is renamed to `*.jsonl.undone` (a partly done undo exits 3). If
   something could not be restored, it stays active and `undo` can be run
   again. Nothing left to undo is reported in one line, exit 0.

### Logging (`logs.py`)

* One log file per run: `STATE/logs/<timestamp>-<command>.log`, level DEBUG,
  format `2026-12-19T10:15:00.123+00:00 LEVEL module: message`. The file is
  created together with the state folder; until then its lines wait in memory.
* Console: INFO to stderr (DEBUG with `-v`, WARNING with `-q`); the result
  table goes to stdout.
* Logged: settings (without secrets), every file decision, each model call
  (file, backend, model, duration, cache hit/miss), the raw model answer at
  DEBUG, parse problems, every rename step, and a summary.

### Console output

assess first says where the images go, then prints progress lines to stderr:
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
  constants.py     state folder name, exit codes
  cli.py           argparse, config merge, command dispatch, and the assess
                   run itself (worker threads, progress, plan writing)
  config.py        Settings dataclass, defaults, TOML config loading
  logs.py          logging setup (file + console)
  scanner.py       find images, fingerprints
  imaging.py       load/convert/downscale -> JPEG bytes, pixels only
  urls.py          check a URL, tell this computer from others, hide logins
  destination.py   where images go: what to say, when to ask
  prompts.py       load + render templates, schema, prompt_hash
  prompts/system.txt, prompts/naming.txt
  analysis.py      assess one image: cache -> backend -> parse/validate
  cache.py         JSONL answer cache
  naming.py        normalise/render names, keys, suffixes
  resolve.py       destinations, reserved names, Hungarian assignment
  plan.py          Plan/Item dataclasses, JSON load/save, validation
  apply.py         rename and undo entry point: the safety rules, what the CLI imports
  rename.py        rename: find the plan, check it, ask, journal, move; roll back on Ctrl+C
  undo.py          undo: find each file by its journal intent and put it back
  plan_lookup.py   which plan to apply, and which of its items earlier runs already renamed
  companions.py    files that share an image's name (sidecars, raw files, videos)
  validate.py      check a plan's items against the disk before anything moves
  moves.py         two-phase never-overwrite moves, the Ctrl+C guard, leftover temp files
  journal.py       journal format (intents, steps), fsynced writing, reading, finding
  locate.py        recognise a renamed file on disk (inode, size and time, content)
  paths.py         safe relative paths, symlink and same-file checks, small file helpers
  console.py       the confirmation prompt and the copy-paste next-step commands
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
