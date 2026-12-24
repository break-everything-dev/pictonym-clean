# Acceptance scenarios

What a user expects from Pictonym, written as checks we run against the
finished CLI. They follow `REQUIREMENTS.md` (the brief) and `DESIGN.md` (how
it works). They test behaviour you can see from outside: commands, console
output, files on disk, the plan, the logs. They are not unit tests.

## How to run them

**Scratch folder.** The steps say `~/Pictures/Wallpapers` because it reads
easily. Always run them on a throwaway copy, never on a real collection.
Start each scenario from a fresh copy of the test kit (below). Unless the
scenario says otherwise, there must be no `~/.config/pictonym/config.toml`.

**Test kit (generated images).** Generate the images with Pillow, using a
small script kept outside the repo or under `scripts/`. No binary files go
into the repo.

* *Base set*: `IMG_0042.JPG`, `download (3).png`, `wallhaven-k7q3d1.jpg`,
  `Screenshot_20240101.png`, `unnamed.webp`. Each one has its own flat
  background colour and one big, obvious shape (a red circle on white, a
  yellow star on navy, green stripes, an orange triangle, a white crescent
  on black). The colour lets the stub recognise the image; the shape lets a
  real model name it.
* *Awkward files*: built for each scenario as its **Setup** line says.
* For checks of name quality with a real model, also use 10–20 real
  wallpapers you are allowed to use, kept outside the repo.

**Model: stub or real.** Each scenario is tagged:

* `stub`: needs the stub model server, a small local HTTP server that
  speaks both the Ollama API (`GET /api/tags`, `POST /api/chat`) and the
  OpenAI-compatible API (`GET /v1/models`, `POST /v1/chat/completions`).
  It tells test images apart by their background colour and answers from a
  per-colour script, so results don't depend on file name or format. It
  logs every request it gets: path, whether an auth header was sent (never
  its value), prompt text, image MIME type, width × height, and the colour
  in each corner. Modes, chosen when it starts:

  | Mode | Behaviour |
  | --- | --- |
  | `script` (default) | Scripted answer per colour: description, candidates with scores and rationales, category |
  | `slow N` | Waits N seconds before each answer |
  | `garbage` | Scripted bad answers per colour (see scenario 31) |
  | `flaky` | Returns 500 or 429 twice, then a normal answer |
  | `hang` | Never answers for one scripted colour |
  | `die-after N` | Stops listening after N answers |
  | `no-schema` | Returns 400 mentioning `response_format` whenever that field is sent |
  | `auth` | Returns 401 to everything |
  | `models LIST` | Model names it reports as installed |

  For stub runs, add `--url http://127.0.0.1:11435` (any free port) to the
  commands below. Use `--backend openai --url http://127.0.0.1:11435/v1`
  for the OpenAI-compatible side.
* `real`: needs a real vision model, either local (`ollama pull <model>`)
  or hosted (key in an environment variable). Used where a person judges
  the names.
* `either`: works with both.

`<model>` stands for whatever model name you use.

**Snapshot helper.** Many checks say "the snapshot is unchanged". This
helper lists every folder, file name, size, mtime and SHA-256 under the
folder, skipping Pictonym's own state folder. It needs GNU `find`:

```sh
snap() { (cd "$1" && {
  find . -mindepth 1 -path ./.pictonym -prune -o -type d -printf 'dir   %P\n'
  find . -path ./.pictonym -prune -o -type f -printf 'file  %P  %s  %T@\n'
  find . -path ./.pictonym -prune -o -type f -exec sha256sum {} +
} | LC_ALL=C sort); }

snap ~/Pictures/Wallpapers > /tmp/before.txt
# ... run something ...
snap ~/Pictures/Wallpapers > /tmp/after.txt
diff /tmp/before.txt /tmp/after.txt
```

Leftover `.pictonym-tmp-*` files are hidden but still show up in a
snapshot.

**Priorities.** **MUST**: the first release is blocked until it passes.
**SHOULD**: fix it, or file an issue and say so in the release notes.

**Recording results.** For each run, record the scenario number,
pass/fail, `pictonym --version`, and backend and model used. Leave out any
names, paths or details of the machine.

---

## 1. Purpose and name shape (Req. 1, 2)

### 1. A messy folder gets short descriptive names
**MUST** · real

* Setup: base set.
* Run: `pictonym assess ~/Pictures/Wallpapers --model <model>`
* Expect: stderr shows one progress line per image
  (`[ 1/5] IMG_0042.JPG -> red-circle-white (92)  3.1s`). stdout shows a
  table (current name, new name, score, note), then a footer with the plan
  path and the exact `pictonym rename ...` command to run next. A person
  looking at the pictures agrees that at least 4 of the 5 names say what
  the image shows. No name is generic (`image`, `wallpaper`, `untitled`,
  `photo-1`) or a sentence.

### 2. Names are file names, not sentences
**MUST** · stub

* Setup: `IMG_0042.JPG`, whose top candidate is
  `"A picture of the misty mountain lake at dawn"`.
* Run: assess with defaults, then with `--max-words 2`, `--style snake`
  and `--style title`.
* Expect: filler words (`a`, `of`, `the`, `at`, `picture`...) are dropped
  first, which gives `misty-mountain-lake.jpg` by default and
  `misty-mountain.jpg` with `--max-words 2`. Snake gives
  `misty_mountain_lake.jpg` and title gives `Misty Mountain Lake.jpg`.
  Numbered names follow the style (`_2`, ` 2`). The extension is kept but
  lower-cased (`.JPG` -> `.jpg`).

### 3. Odd characters from the model are made safe
**MUST** · stub

* Setup: the stub's candidates for different images are `"Café façade, Zürich"`,
  `"../../etc/passwd"`, `"night/city:2"`, a name made only of emoji, and
  `""`.
* Run: assess, then rename with `--yes`.
* Expect: `cafe-facade-zurich`, `etc-passwd` (renamed inside the folder,
  never outside it), `night-city-2`. The emoji-only and empty names are
  dropped and the image uses its next candidate. If none is left, the image
  is `failed`. No target contains `/`, `\`, `:`, `..`, non-ASCII or (in
  kebab style) spaces.

### 4. Files that already have a good name
**SHOULD** · stub

* Setup: `misty-alpine-lake.jpg`, whose top candidate is exactly
  `misty-alpine-lake`, and `Misty-Alpine-Lake.PNG` (a different image with
  the same top candidate).
* Expect: the first is `unchanged` in the plan and the table. It is not
  counted in `Rename N files?` and its file is never touched. The second
  gets a different name (it can't take the first one's). A file with a
  good name of its own that the model would change (`my-favourite-beach.jpg`)
  is proposed like any other. The user keeps it by editing the plan
  (scenario 14).

## 2. No clashes (Req. 3)

### 5. Two images want the same name: the higher score keeps it
**MUST** · stub

* Setup: image A is `zzz.png` (`blue-ocean` 95, `sea-waves` 30). Image B
  is `aaa.png` (`blue-ocean` 90, `water-sky` 20).
* Run: assess. Then swap the two file names and assess again.
* Expect: A -> `blue-ocean.png`, B -> `blue-ocean-2.png`, with the note
  `numbered (clash)`. The weak second choices are not forced on either
  image. The result is the same after the swap and on every run: the image
  with the higher top score keeps the plain name. On equal scores, the one
  first in path order keeps it. Note for developers: both arrangements give
  the same total, so this needs an explicit tie rule.

### 6. Names of files that stay put are never given away
**MUST** · stub

* Setup: a corrupt `sunset.jpg` (it will be `failed`), an image already
  named `misty-alpine-lake.jpg` (`unchanged`), and two good images whose
  top candidates are `sunset` and `misty-alpine-lake`.
* Expect: neither good image is planned as `sunset.jpg` or
  `misty-alpine-lake.jpg`. They get their second choice or a numbered name.
  `pictonym rename ~/Pictures/Wallpapers --yes` gives no "target exists"
  warnings.

### 7. Case-only clashes
**MUST** · stub

* Setup (a): two different images named `Sunset.jpg` and `sunset.jpg`;
  the stub also returns `Sunset` for one image and `sunset` for another.
* Expect (a): all targets differ even ignoring case (`sunset.jpg`,
  `sunset-2.jpg`, ...), so the folder can be copied to a USB stick or
  another case-insensitive drive without losing files.
* Setup (b): the folder is on a case-insensitive filesystem (a FAT/exFAT
  stick or a loop-mounted vfat image) and holds `Misty-Alpine-Lake.JPG`,
  whose top candidate is `misty-alpine-lake`.
* Expect (b): the plan shows `misty-alpine-lake.jpg`, and rename turns the
  case-only change into a real rename. It is not refused as "target
  exists" and no file is lost.

### 8. Same name, different extension
**MUST** · stub

* Setup: different images `wall.jpg` and `wall.png`, both with top
  candidate `city-night`.
* Expect: the stems differ (`city-night.jpg` and `city-night-2.png`, or one
  takes its second choice). Pictonym never plans `city-night.jpg` next to
  `city-night.png`, as the design keys clashes on the stem.

### 9. Byte-identical duplicates
**SHOULD** · stub

* Setup: the same picture saved four times: `download.png`,
  `download (1).png`, `download (2).png`, `download (3).png`.
* Expect: four distinct names. The stub's request log shows one model call
  and the other three show as cache hits in the log, so duplicates don't
  cost extra model time.

## 3. Assess, then rename (Req. 4)

### 10. Assess changes nothing on disk
**MUST** · either

* Run: `snap` before; `pictonym assess ~/Pictures/Wallpapers --model <model>`;
  `snap` after; `diff`.
* Expect: no differences. The only new thing is
  `~/Pictures/Wallpapers/.pictonym/`. With `--state-dir ~/pictonym-state`,
  nothing at all appears inside the folder.
* Also (SHOULD): on a folder the user can't write to
  (`chmod a-w ~/Pictures/Wallpapers`), assess stops before calling the
  model. It says the state folder can't be created and suggests
  `--state-dir`. With `--state-dir` it then works.

### 11. Rename asks first, does what the table showed, and can dry-run
**MUST** · either

* Run: `pictonym rename ~/Pictures/Wallpapers --dry-run`, then
  `pictonym rename ~/Pictures/Wallpapers` and press Enter, then run it
  again and answer `y`.
* Expect: `--dry-run` prints the table and any warnings a real run would
  give. It asks nothing, changes nothing, and leaves no journal for `undo`
  to pick up. Enter (default No) changes nothing and says so. `y` renames
  exactly the `planned` items to the names shown. It prints a summary
  (renamed / unchanged / skipped / failed, adding up to the plan's item
  count) and the exact `pictonym undo ~/Pictures/Wallpapers` command.

### 12. Interrupted assess resumes
**MUST** · stub (`slow 2`) or real

* Setup: 20 images.
* Run: assess; press Ctrl+C after about 5 progress lines; run the same
  command again.
* Expect: the first run stops within a couple of seconds with a one-line
  message, no traceback, exit code 130. The message says answers so far are
  kept and the same command will continue. It writes no plan that `rename`
  would pick up as the newest. If it writes one, the plan is clearly marked
  incomplete and `rename` warns. In the second run, the first ~5 images are
  reported as cached, with no new requests in the stub log for them. Only
  the rest go to the model, and the final plan covers all 20.

### 13. Running assess twice
**MUST** · either

* Run: assess; assess again with the same options; then once with
  `--no-cache`; then with `--model <other-model>`; then with only
  `--style snake` changed.
* Expect: the second run is all cache hits and finishes in seconds. Its
  plan has the same `items` as the first, apart from timestamps. It is a
  new plan file with a newer timestamp, the old one is kept, and `rename`
  uses the newest. `--no-cache` asks the model again. A different model
  gets no cache hits from the first one. Changing only `--style` reuses the
  cached answers (SHOULD).

### 14. Editing the plan by hand
**MUST** · either

* Run: open the newest `~/Pictures/Wallpapers/.pictonym/plans/plan-*.json`
  in a text editor. Change one `target` to `my-favourite.jpg`. Set
  another item's `target` to its own `source`. Delete a third item from
  `items`. Save, then run `pictonym rename ~/Pictures/Wallpapers`.
* Expect: the plan is easy to read and edit (indented, one block per
  image, paths relative to the folder). The table shows the edits. The
  first file becomes `my-favourite.jpg`, the other two are left alone, and
  everything else is renamed as planned.

### 15. Mistakes in a hand-edited plan
**MUST** · either

* Setup: in the plan, (a) give two items the same target, or targets that
  differ only in case; (b) give one the target `../outside.jpg` or
  `/tmp/x.jpg`; (c) give one the name of an existing file that is not in
  the plan; (d) break the JSON (delete a comma).
* Expect: for (a)–(c), the items at fault are skipped. Each warning names
  the item and the reason. Neither file of a pair overwrites the other.
  The rest are renamed, exit 3. For (d), nothing is renamed, the error
  names the plan file and the line and column, exit 1. No traceback in any
  case.

### 16. Files added, changed or deleted between assess and rename
**MUST** · either

* Setup: after assess, (a) overwrite one image with another picture;
  (b) delete one; (c) rename one by hand; (d) add a new image; (e) `touch`
  one (same content, new mtime).
* Run: `pictonym rename ~/Pictures/Wallpapers --yes`
* Expect: (a)(b)(c)(e) are skipped, each with a clear reason ("changed
  since assess", "missing"). The rest are renamed and nothing is
  overwritten. (d) is left alone; the summary SHOULD mention images not in
  the plan and suggest re-running assess, which is cheap thanks to the
  cache. Exit 3 if anything was skipped.

### 17. Running rename twice
**MUST** · either

* Run: `pictonym rename ~/Pictures/Wallpapers --yes`, twice.
* Expect: the second run changes nothing. It says plainly that this plan
  has already been applied (or that its sources are gone), in one line,
  not one warning per file. No file is renamed a second time.

### 18. No plan, or a plan for a different folder
**MUST** (a) · **SHOULD** (b, c) · either

* (a) `pictonym rename ~/Pictures/Fresh` on a folder never assessed: the
  error says "no plan found" and gives the `pictonym assess ...` command,
  exit 1. Likewise, `pictonym undo` with nothing to undo says so and exits
  0.
* (b) `pictonym rename ~/Pictures/Other --plan ~/Pictures/Wallpapers/.pictonym/plans/plan-<ts>.json`:
  refused, and the message names both folders.
* (c) `mv ~/Pictures/Wallpapers ~/Pictures/Backgrounds` after assess, then
  `pictonym rename ~/Pictures/Backgrounds`: either it works (the plan's
  paths are relative) or it explains the mismatch and what to do. It never
  touches files anywhere else.

## 4. Formats (Req. 5)

### 19. Every listed format is accepted
**MUST** · stub

* Setup: one image each of `.jpg .jpeg .jpe .jfif .png .webp .gif .bmp
  .tif .tiff .avif`, plus upper-case `.JPG .PNG .WEBP`, plus one `.heic`.
* Expect: all get names, and extensions are kept but lower-cased. The stub
  log shows every image arrived as JPEG, longest side ≤ 1024 px (or
  `--max-side`), without EXIF, GPS or comments from the original. Without
  the optional `pillow-heif` package, the `.heic` file is `failed`, and one
  warning says how to add the package for a pipx and for a virtual
  environment install. Neither command asks the package index for `pictonym`.
  The rest of the run is fine, exit 3. With the package installed, the file
  gets a normal name.

### 20. Corrupt and fake images
**MUST** · stub

* Setup: `truncated.jpg` (first half of a JPEG), `empty.png` (0 bytes),
  `notreally.webp` (a text file).
* Expect: each is `failed` with a short reason ("cannot read image"),
  shown with `-` in the table. None is sent to the model and none is
  renamed. The other images finish normally, exit 3, no traceback.

### 21. Huge images
**MUST** · stub

* Setup: 8K wallpapers (7680×4320) as PNG and JPEG; an extreme
  30000×30000 single-colour PNG (small on disk).
* Expect: the 8K images are named normally, in roughly the same time as
  small ones, and sent at ≤ 1024 px. The extreme one is either named or
  `failed` with "image too large". There is no crash, no runaway memory
  use, and the run continues.

### 22. Animated GIF and WebP
**MUST** · stub

* Expect: named from the first frame. The extension stays `.gif`/`.webp`.
  After rename the file is byte-identical and still animated.

### 23. Transparent PNG
**MUST** · stub

* Setup: a white logo on a fully transparent background; a half-transparent
  overlay.
* Expect: the stub log shows the image it received has a grey background
  where the original was transparent. It is not black and the logo is
  visible. The images are named normally. The original files are unchanged
  and keep their alpha channel.

### 24. Rotated photos and unusual pixel formats
**SHOULD** · stub

* Setup: a portrait photo stored landscape with EXIF Orientation 6;
  16-bit greyscale PNG; CMYK JPEG; palette PNG; 1-bit BMP; multi-page TIFF;
  a 1×1 px PNG; PNG data saved as `.jpg`.
* Expect: the rotated photo arrives upright (stub log: height > width).
  All the others are named or `failed` with a clear reason, with no crash.
  The misnamed PNG keeps `.jpg`, since fixing extensions is out of scope.
  No original is modified.

## 5. Model choice (Req. 6)

### 25. Local model through Ollama or an OpenAI-compatible server
**MUST** · real (and stub `no-schema`)

* Run: `ollama pull <model>`, then
  `pictonym assess ~/Pictures/Wallpapers --model <model>`. Then, against
  a local OpenAI-compatible server with no `OPENAI_API_KEY` set:
  `pictonym assess ~/Pictures/Wallpapers --backend openai --url http://localhost:8080/v1 --model <model>`.
* Expect: Ollama works with no other options. A model that can "think"
  doesn't spend minutes per image. The OpenAI-compatible run works without
  a key and sends no auth header (stub log). Against `no-schema`, it
  retries once without `response_format` and remembers this: only one
  rejected request in the whole run. The plan's `settings` show the backend
  and model actually used.

### 26. Hosted API
**MUST** · real

* Run: with `ANTHROPIC_API_KEY` set,
  `pictonym assess ~/Pictures/Wallpapers --backend anthropic` (no
  `--model`, so the default model is used). With `OPENAI_API_KEY` set,
  `--backend openai --model <model>`. Then with the key in a variable of
  your choice, `--api-key-env MY_VISION_KEY`. Then once more with
  `--workers 4`.
* Expect: sensible names each time. `--workers 4` is clearly faster and
  gives the same plan as `--workers 1`. Every line of `cache.jsonl` is
  still valid JSON.

### 27. Missing or wrong API key
**MUST** · stub `auth` / real

* Run: `pictonym assess ~/Pictures/Wallpapers --backend anthropic` with
  `ANTHROPIC_API_KEY` unset (no server needed). Then use a wrong key:
  `--backend openai` against the stub in `auth` mode, or a real hosted API.
* Expect: with no key, Pictonym stops before looking at any image. The
  message names the variable to set and mentions `--api-key-env`, exit 1.
  With a wrong key (401/403), it stops after the first refusal and shows
  the server's message. It does not go on failing every image one by one.
  Exit 1, and the key is not echoed.

### 28. Model server not running
**MUST** · either (nothing listening)

* Setup: 1000 images. Stop Ollama, or point `--url` at an unused port.
* Expect: fails within about 10 seconds, after one check up front, not
  1000 time-outs. The message reads like "cannot reach Ollama at
  http://localhost:11434: is it running? Use --url for another address."
  Exit 1. No plan is written and nothing changes in the folder besides the
  log.

### 29. Model not downloaded, or not a vision model
**MUST** (a, b) · **SHOULD** (c) · stub `models` / real

* (a) `pictonym assess ~/Pictures/Wallpapers --model some-model:7b` when it
  isn't pulled: before any image, the message reads like "model
  some-model:7b is not pulled; run `ollama pull some-model:7b`". Exit 1.
* (b) The server lists `<model>:latest` and the user types `--model <model>`:
  this is accepted, not reported as missing.
* (c) A text-only model: a clear early error ("this model does not accept
  images"), not made-up names.

### 30. Forgetting `--model`
**MUST** · either

* Run: `pictonym assess ~/Pictures/Wallpapers` (no config file).
* Expect: a short usage error saying `--model` is required for the ollama
  backend, with an example command. It SHOULD list the models the server
  has. Exit 2, no traceback.

### 31. The model returns garbage
**MUST** · stub `garbage`

* Setup: per image, the stub sends (a) prose with no JSON; (b) JSON in a
  Markdown code fence (```` ```json ````), with chatter before and after;
  (c) scores as
  `"85"`, `150`, `-3`, or missing; (d) `"candidates": []`; (e) a 400-word
  essay as a name; (f) garbage first, then a valid answer on the retry.
* Expect: (b)(c)(e)(f) get usable names, with scores clamped to 0–100 and
  essays cut to the word limit. (a) and (d) are retried once, then marked
  `failed: <reason>`. The run continues, exit 3. The raw answers are in the
  log file.

### 32. A flaky, slow or vanishing server
**SHOULD** · stub `flaky`, `hang`, `die-after 10`

* Expect: `flaky`: the image succeeds after retries, and the log shows
  them. `hang` with `--timeout 5`: that image fails with "timed out after
  5 s" and the others are fine. `die-after 10` on 40 images: the run stops
  with a clear "server went away" message rather than slowly failing the
  other 30 one by one. Answers so far are cached, and re-running resumes.

### 33. Swapping prompts
**SHOULD** · stub

* Run: copy the built-in prompts (help or README says where they are) to
  `~/pictonym-prompts`, edit `naming.txt`, then assess with
  `--prompt-dir ~/pictonym-prompts`.
* Expect: the stub log shows the new prompt text. Answers cached under the
  old prompt are not reused, and `prompt_hash` in the plan changes. A
  misspelt placeholder (`$max_word`) gives an error before any model call,
  naming the file and the placeholder.

## 6. Scores and one-pass tie-breaking (Req. 7)

### 34. Every image keeps several scored suggestions
**MUST** · either

* Expect: each plan item has a `description` and 1–3 candidates, best
  first. Each candidate has `name`, `score` (0–100) and `rationale` (≤ 200
  characters). Each item also has `chosen_rank` and `fallback`.
  `--candidates 5` gives up to 5. `--candidates 0` or `9` is a usage
  error, exit 2.

### 35. The best total beats first-come-first-served
**MUST** · stub

* Setup: image A (`red-sunset` 90, `red-sky` 85), image B (`red-sunset` 88,
  `crimson-dusk` 40). Name the files so that A comes first, then swap them.
* Expect: A -> `red-sky` (note `2nd choice (clash)`), B -> `red-sunset`,
  total 173. Not A `red-sunset` with B `crimson-dusk` (130) or B
  `red-sunset-2` (152.5). The result is the same in both file orders. There
  is one model call per image and no second round.

### 36. A bigger clash group, and the suffix penalty
**SHOULD** · stub

* Setup (a): 6 images, all with top candidate `neon-city-street` (scores
  80–95) and second and third choices of mixed quality.
* Expect (a): 6 distinct names whose total score is the best possible
  (check by hand against the stub's script). Numbered names appear only
  where no decent alternative exists. The plan is identical on every run.
* (b) Scenario 35's images with `--suffix-penalty 0`: `red-sunset` and
  `red-sunset-2`, numbering preferred. With `--suffix-penalty 100`: the
  default result, and numbered names appear only when no alternative is
  left.

### 37. Many images wanting the same few names
**MUST** · stub

* Setup: 1000 images (say, near-identical dark screenshots) whose answers
  use only 5 different names.
* Expect: name resolution takes seconds, not minutes or hours (under 30 s
  in total). Every name is distinct and the plan is written.

## 7. CLI usability (Req. 8)

### 38. Help and version
**MUST**

* Run: `pictonym`, `pictonym --help`, `pictonym assess --help`,
  `pictonym rename --help`, `pictonym undo --help`, `pictonym --version`.
* Expect: the help gives the commands with a one-line purpose each, the
  normal workflow (assess -> review plan -> rename -> undo if needed),
  every option with its default, and one example each for a local and a
  hosted model. It says where the plan, logs and config live, and lists
  the exit codes. `pictonym` alone prints short usage plus a hint, exit 2.
  `--version` prints the version, exit 0.

### 39. Typos and bad input
**MUST**

* Run: `pictonym asess ~/Pictures/Wallpapers`, `--modle x`,
  `--style camel`, `--max-words 0`, a folder that doesn't exist, a file
  given instead of a folder, an empty folder, and a folder whose images are
  all in subfolders.
* Expect: each gives a one-line error saying what is wrong and the valid
  choices, exit 2 for bad options. No traceback. Typos SHOULD get a "did
  you mean" suggestion. An empty folder gives "no images found", exit 0,
  no plan. If subfolders hold images, the message suggests `--recursive`.
  `--no-new-folders` without `--organize` gives a warning.

### 40. Paths with spaces, `~`, `.` and trailing slashes
**MUST** · either

* Run: `pictonym assess "$HOME/Pictures/My Wallpapers/" --model <model>`.
  Then `cd` into the folder and run `pictonym assess . --model <model>`,
  followed by `pictonym rename .` there and
  `pictonym rename "$HOME/Pictures/My Wallpapers"` from elsewhere.
* Expect: all of these work. Rename finds the same plan whichever way the
  folder is written, and the plan's `base_dir` is an absolute path.

### 41. Piping, scripts and running without a terminal
**MUST** · either

* Run: (a) `pictonym assess ~/Pictures/Wallpapers --model <model> > table.txt`;
  (b) `... | grep numbered`; (c) `pictonym rename ~/Pictures/Wallpapers < /dev/null`
  and the same from a cron or systemd job; (d) the same with `--yes`;
  (e) `pictonym assess ... && pictonym rename ... --yes`.
* Expect: (a) `table.txt` holds only the table and footer, with no
  progress lines and no colour or escape codes, while progress still shows
  on screen. (b) works. (c) refuses with "not a terminal: add --yes to
  apply without asking". Nothing is renamed, non-zero exit. (d) runs
  unattended. (e) runs rename only if assess fully succeeded. Exit codes
  are 0 / 1 / 2 / 3 / 130 as documented.

### 42. Config file
**SHOULD** · either

* Setup: `~/.config/pictonym/config.toml` with `backend`, `url`, `model`
  and `style = "snake"`.
* Expect: `pictonym assess ~/Pictures/Wallpapers` uses them with no flags,
  and command-line flags override them. An unknown key (`modle = ...`)
  gives a warning naming it. Malformed TOML gives an error naming the file
  and line. `--config PATH` uses another file.

## 8. Folder input and organising (Req. 9)

### 43. Only the top folder unless `--recursive`
**MUST** · stub

* Setup: images in `~/Pictures/Wallpapers` and in `~/Pictures/Wallpapers/old/`.
* Expect: by default only the top-level images are assessed and renamed,
  and `old/` is untouched. With `--recursive`, images in `old/` are renamed
  inside `old/`, never moved up. The same name may appear in two different
  folders.

### 44. Hidden files, system clutter and symlinks
**MUST** · stub

* Setup: `.hidden.jpg`, `.thumbnails/x.png`, `.directory`, `Thumbs.db`,
  `desktop.ini`, a symlink `fav.jpg -> IMG_0042.JPG`, a symlinked folder.
* Expect: none of these is assessed, renamed or followed. With
  `--recursive`, symlinked folders are still not followed. The summary or
  log says how many were skipped and why. It SHOULD warn that renaming
  `IMG_0042.JPG` will break `fav.jpg`.

### 45. Non-image files are left alone
**MUST** · stub

* Setup: `notes.txt`, `pack.zip`, `clip.mp4`, `README`,
  `download.jpg.part`, and a sidecar `IMG_0042.xmp`.
* Expect: none is renamed and none counts as a failure. Sidecars are not
  renamed along with their image; this limit is written in the docs. Before
  it asks, `rename` names the images that have a companion file with the same
  name; with `--skip-companions` it leaves them out, exit 0.

### 46. File names with spaces, Unicode and emoji
**MUST** · stub

* Setup: `download (3).png`, `Ünïcödé façade.jpg`, `$'\U0001F305 sunrise.png'`,
  `名前.webp`, `-starts-with-dash.jpg`, `100% done.jpg`, a 240-byte name, and
  a name in decomposed (NFD) Unicode.
* Expect: all are assessed and renamed. The table stays readable, with
  columns lined up or long names cut neatly. `undo` restores the original
  names byte for byte (`snap` matches). SHOULD: a name that isn't valid
  UTF-8 (`$'bad\xff.jpg'`) is renamed or skipped with a warning, and
  writing the plan or log does not crash.

### 47. Organise into existing folders only
**MUST** · stub (real for judgement)

* Setup: subfolders `Nature/`, `City/`, `Space/`, each already holding a
  few images, and 20 loose images.
* Run: `pictonym assess ~/Pictures/Wallpapers --model <model> --organize --no-new-folders`,
  review, then `pictonym rename ~/Pictures/Wallpapers`.
* Expect: every loose image goes into one of the three folders or stays at
  the top level, and no folder is created. A model answer of `nature`
  goes into `Nature/` with its real spelling. New names don't clash with
  images already in those folders. The table shows paths like
  `Nature/misty-alpine-lake.jpg`.

### 48. Organise with new folders allowed
**MUST** · stub (real for judgement)

* Run: same as scenario 47, without `--no-new-folders`.
* Expect: new folders (1–2 words, same style as names) are created only at
  rename, and only those actually used. Existing folders are still used
  where they fit. `undo` moves the images back and removes the folders it
  created if they are empty. It keeps any folder the user has put other
  files in since.

### 49. Organising stays tidy
**SHOULD** · real

* Setup: 200 varied real wallpapers, `--organize`.
* Expect: a manageable number of folders (a rough guide: 15 or fewer). No
  near-duplicates (`city`, `cities`, `cityscape`, `urban`) and few
  one-image folders. If a plan edit moves an image into a new folder while
  the plan forbids new folders, that item is skipped with a message.

### 50. A folder with about 1000 images
**MUST** · stub (SHOULD with real)

* Setup: 1000 generated images in mixed formats and sizes.
* Expect: assess shows steady progress (`[ 437/1000]`) and SHOULD show an
  estimate of time left. Memory use stays modest. The plan is written in
  seconds after the last answer. The table is usable through `less`.
  Rename and undo of 1000 files each take seconds, and `snap` after undo
  equals `snap` before.

## 9. Logs (Req. 11)

### 51. Where the logs are
**MUST** · either

* Run: assess, rename, undo; then `ls ~/Pictures/Wallpapers/.pictonym/logs/ ~/Pictures/Wallpapers/.pictonym/journal/`.
* Expect: one log per run, `<YYYYMMDD-HHMMSS>-assess.log`, `-rename.log`
  and `-undo.log`, sorting in time order. There is one journal per rename,
  and undone ones end in `.undone`. Each run's last console line (or the
  footer) gives its log path. With `--state-dir`, everything goes there.
  `-q` shows only warnings, errors and the table, and `-v` adds debug
  lines on screen. The log file is equally detailed either way.

### 52. Logs are readable and say what happened to a file
**MUST** · either

* Run: open a log in `less`; `grep IMG_0042 ~/Pictures/Wallpapers/.pictonym/logs/*`.
* Expect: plain UTF-8 text, one event per line. Each line starts with an
  ISO timestamp with UTC offset, then the level and module. The settings
  are at the top (without secrets). For each file the log gives the
  decision, the model call time and whether the cache was used. Every
  rename step is logged (from -> to), and the final summary matches the
  console. The grep shows what `IMG_0042.JPG` became and when. Raw model
  answers appear at DEBUG level in the file even without `-v`.

### 53. No secrets or image data anywhere
**MUST** · stub

* Run: set `OPENAI_API_KEY=test-secret-value-123` and run
  `pictonym assess ~/Pictures/Wallpapers --backend openai --url http://127.0.0.1:11435/v1 --model <model> -v`,
  once normally and once with the stub in `auth` mode to force an error.
  Then run `grep -r test-secret-value-123 ~/Pictures/Wallpapers/.pictonym`
  and search the console output for it.
* Expect: no matches. There is no base64 image data in logs, cache or
  plans: no line is longer than a few KB.

## 10. Safety and undo

### 54. Never overwrite; swaps and chains are safe
**MUST** · stub

* Setup (a): plan `a.jpg -> b.jpg` and `b.jpg -> a.jpg` (a swap), and
  `c.jpg -> d.jpg`, `d.jpg -> e.jpg` (a chain), by editing the plan if
  needed. (b) While rename waits at `Rename N files? [y/N]`, create a file
  in another terminal with one item's target name, then answer `y`.
* Expect: (a) all are done correctly in one run, with no file lost or
  overwritten. (b) That one item fails ("target appeared"). Its file is
  back under its original name, not stuck as `.pictonym-tmp-*`. The new
  file is untouched and the others are renamed. Exit 3.

### 55. Undo puts everything back
**MUST** · either

* Run: `snap` before; rename; `pictonym undo ~/Pictures/Wallpapers` and
  answer `y`; `snap` after.
* Expect: the snapshots are identical: names, contents, mtimes and
  folders. Folders created by rename are gone if empty. The journal now
  ends in `.undone`. Undo has its own log and confirmation; `--yes` skips
  the question and is required without a terminal.

### 56. Several renames, several undos
**MUST** · either

* Run: rename plan 1; assess again with `--style snake`; rename plan 2;
  then undo three times; then `pictonym rename ~/Pictures/Wallpapers --plan <plan 1>`.
* Expect: the first undo reverts plan 2 and the second reverts plan 1. The
  third says "nothing to undo", exit 0. Re-applying plan 1 afterwards
  works, which acts as a redo.

### 57. Permissions, and undo after a partial failure
**MUST** · stub

* Setup: `chmod a-w IMG_0042.JPG` (a read-only file in a writable folder);
  `chmod 000 locked.png`; with `--recursive`, a read-only subfolder
  `chmod a-w ~/Pictures/Wallpapers/old`.
* Expect: the read-only file is renamed normally and stays read-only.
  `locked.png` is `failed` at assess ("permission denied") and the run
  continues. At rename, images in `old/` fail with "permission denied" and
  the others are renamed, exit 3.
  `find ~/Pictures/Wallpapers -name '.pictonym-tmp-*'` finds nothing.
  `undo` restores exactly the files that were renamed.

### 58. Interrupted or crashed rename
**MUST** · stub

* Run: rename 1000 files and `kill -9` the process partway through. Repeat
  with Ctrl+C.
* Expect: no file is lost. Every file is under its original name, its new
  name, or a `.pictonym-tmp-*` name. `pictonym undo ~/Pictures/Wallpapers`
  brings them all back (`snap` equals before). SHOULD: the next `assess`
  or `rename` warns about leftover temporary files and points to `undo`.
  Those files are hidden, so the scanner would otherwise skip them and the
  images would quietly disappear from later runs.

### 59. Undo after the user changed things
**MUST** · either

* Setup: after rename, rename one file by hand, delete another, and create
  a new file named `IMG_0042.JPG` (an original name).
* Expect: undo restores everything else. It skips those three, with a
  warning each, and never overwrites the new `IMG_0042.JPG`. Exit 3.

---

### 60. The user knows where the images go
**MUST** · stub / real

* Run in a terminal: (a) `--model <model>` with a local Ollama; (b) the same
  with `-q` and `url` in the config file pointing at another computer;
  (c) `--backend openai --model <model>` with `--url` forgotten; (d) (c) again
  with `--yes`; (e) (c) again with input from `/dev/null`; (f) a cloud model on
  the local Ollama.
* Expect: every run names the address and the number of images before
  anything is sent, and says whether an API key goes along. (a) says "this
  computer" and does not ask. (b) and (c) warn, say where the address comes
  from and ask; answering `n` sends nothing, not even the key, leaves no
  state folder and ends with exit 1. With stderr sent to a file, or in the
  background, nothing waits for an answer. (d) and (e) warn and go on. (f) says that Ollama passes the
  images on, and asks. `http://` to another computer gets an extra warning.

### 61. Only the picture is sent
**MUST** · stub

* Setup: a JPEG with EXIF (including a GPS position), a comment and XMP; a
  PNG with a text comment. Run with `--organize` and some existing folders.
* Expect: the stub received none of that data and no file name or path. It
  did receive the names of the existing folders, as the README says.

### 62. A drive without hard links
**SHOULD** · either

* Run: assess, rename and undo on a FAT or exFAT drive.
* Expect: all work. The log says once that new names are only checked right
  before each move, and the README explains what that means.

### 63. A command that does nothing leaves nothing behind
**MUST** · either

* Run, in a folder Pictonym never worked in: assess without `--model`,
  `rename`, `rename --dry-run`, `undo`.
* Expect: a clear message each time, and no `.pictonym` folder.

### 64. Uninstalling
**SHOULD** · either

* Run: follow the README's "Uninstall" section for a pipx and for a virtual
  environment install.
* Expect: the package is gone, and everything the section lists as staying
  behind, and nothing else, is still there.

## Usability expectations

* **Help that teaches.** Each command's `--help` shows defaults and a worked
  example. The README has a short quick start for a local model and for a
  hosted one, and says where the plan, logs, journals and config live.
* **Errors say what to do next.** One or two lines: what went wrong, what
  it concerns (the file, URL, option or variable), and the exact command or
  option that fixes it. No Python traceback unless `-v`.
* **Sensible defaults.** Not recursive, no organising, kebab-case, 3 words,
  3 candidates, state in `FOLDER/.pictonym`, a question before any
  rename or undo and before images go to a computer the user didn't name. The only thing a first-time local user must supply is
  `--model`.
* **Each step points to the next.** assess ends with the exact rename
  command, rename ends with the exact undo command, and a failed check
  ends with the command that fixes it (`ollama pull ...`,
  `export ...`).
* **Visible progress.** Count, file, result and time per image; long runs
  show time left. Ctrl+C is always quick and safe.
* **Pipe-friendly.** The table goes to stdout and everything else to
  stderr. No colour or escape codes when output isn't a terminal. Nothing
  waits for input that can't come.
* **Numbers add up.** In every summary, renamed + unchanged + skipped +
  failed = items in the plan.
* **Predictable.** Same images, settings and answers give the same plan.
  Nothing changes on disk without a confirmation or `--yes`.
* **The plan is a document for people.** Indented, stable key order,
  relative paths, editable in any text editor, and rename checks every
  edit, naming the item at fault.
