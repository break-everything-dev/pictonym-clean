# Pictonym | Descriptive names for your wallpapers

*pictonym: from Latin* pictura *(picture) and Greek* ónyma *(name): a name
taken from a picture.*

Pictonym looks at every image in a folder with a vision model and renames
`IMG_0042.JPG`, `download (3).png` and `wallhaven-k7q3d1.jpg` to names that
say what they show: `broken-dock-reeds.jpg`, `foggy-train-station.png`,
`dunes-sun-rays.jpg`.

* **Two steps, nothing hidden.** `assess` asks the model and shows you a
  table of old → new names; `rename` applies it. You can review, and even
  edit, the plan in between. `undo` puts everything back.
* **Your choice of model.** A local model through
  [Ollama](https://ollama.com) or any OpenAI-compatible server (llama.cpp,
  LM Studio, vLLM...), or a hosted API (OpenAI-compatible, Anthropic).
* **No clashes, no tie-breaker round.** The model proposes three scored
  names per image. When images want the same name, Pictonym picks the
  combination with the best total score in one pass.
* **Any common format.** JPEG, PNG, WebP, GIF, BMP, TIFF, AVIF and, with an
  extra, HEIC. Images are converted on the fly for the model; your files
  are never modified, only renamed.
* **Optional tidying.** Sort images into theme folders, using only folders
  you already have or letting Pictonym create new ones.
* **Logged.** Every run writes a timestamped log; every rename writes a
  journal.

## Install

Pictonym needs Python 3.11 or newer.

```sh
pipx install git+https://github.com/break-everything-dev/pictonym
# or, inside a virtual environment:
pip install git+https://github.com/break-everything-dev/pictonym
```

For HEIC/HEIF images, add the `pillow-heif` package:

```sh
pipx inject pictonym pillow-heif      # if you installed with pipx
pip install pillow-heif               # in the same virtual environment otherwise
```

It is a separate project that Pictonym neither includes nor needs for other
formats. Its ready-made packages contain GPL and LGPL libraries (x265,
libheif, libde265), so its authors label them GPLv2 as a whole. That only
matters if you pass on a bundle that contains it.

## Quick start with Ollama

```sh
ollama pull qwen3-vl:4b-instruct          # pick a model: see docs/models.md
pictonym assess ~/Pictures/Wallpapers --model qwen3-vl:4b-instruct
```

`assess` prints progress, then a table. This is real output from a small
2B model on free stock photos, trimmed:

```
  #  current                         new                           score  note
  1  IMG_0042.JPG                    broken-dock-reeds.jpg            90
  2  download (3).png                foggy-train-station.png          90
  3  wallhaven-k7q3d1.jpg            dunes-sun-rays.jpg               90
  4  Screenshot_20240101_101010.png  city-lights-bokeh.png            90
  5  résumé fond d'écran.jpg         golden-gate-bridge.jpg           90
  6  unnamed.webp                    foggy-railway-forest.webp        90
  7  1366x768.gif                    lamp-snow-night.gif              88
```

Images the model can't handle are listed as `failed` and left alone.

Nothing has changed on disk yet. When you're happy:

```sh
pictonym rename ~/Pictures/Wallpapers          # asks before renaming
pictonym undo ~/Pictures/Wallpapers            # changed your mind?
```

`assess` is the slow step: a local model takes a few seconds per image on a
graphics card, and around a minute on a CPU. Answers are cached by image
content, so an interrupted run continues where it stopped, renamed images
are never asked about twice, and re-running `assess` with another `--style`
costs nothing. Run it again whenever new images arrive: only the new ones
go to the model.

## How names are chosen

For each image the model writes a one-line description, then proposes three
names of two or three words, each with a score from 0 to 100 (how easily
someone could pick this image out of a folder by that name alone) and a
short rationale. All of it is kept in the plan.

If two images want the same name, Pictonym does not simply give it to
whichever came first. It looks at every image's alternatives and picks the
arrangement with the **highest total score**: one image may get its second
choice, so that no other image is left with a poor one. If an image would
lose more than `--suffix-penalty` points (default 25) by switching to an
alternative, it keeps its best name with a number instead
(`golden-gate-bridge-2`). When everything else is equal, the image whose
score for the name is higher keeps it.

An image that already has one of its proposed names keeps it, so a tidy
folder stays put when you run Pictonym again. For example, when a
second copy of a stock photo of the Golden Gate Bridge arrived later, it got
`foggy-bridge-red.jpg`, its second choice, rather than taking the first one's
name.

Image names are unique per folder and compared without regard to case
(`Sunset.jpg` and `sunset.png` clash). Images that are not being renamed,
including those the model failed on, keep their names, and those names are
never given away. Other files only block their exact name: `notes.txt`
doesn't stop an image from becoming `notes.jpg`.

## Commands

```sh
pictonym assess FOLDER [options]   # ask the model, write a plan, show the table
pictonym rename FOLDER [--plan P] [--dry-run] [--yes]
pictonym undo   FOLDER [--journal J] [--yes]
```

Useful `assess` options (see `pictonym assess --help` for all):

| Option | Default | |
| --- | --- | --- |
| `--model NAME` | | required for Ollama and OpenAI-compatible servers |
| `--backend` | `ollama` | `ollama`, `openai` or `anthropic` |
| `--url URL` | per backend | e.g. `http://localhost:8080/v1` for llama.cpp |
| `--recursive` | off | include subfolders |
| `--organize` | off | also move images into theme folders |
| `--no-new-folders` | off | with `--organize`: only use folders that exist |
| `--suffix-penalty` | 25 | higher: fewer numbered names, more second choices |
| `--style` | `kebab` | `misty-lake`, `misty_lake` or `Misty Lake` |
| `--max-words` | 3 | words per name |
| `--candidates` | 3 | names proposed per image |
| `--workers` | 1 | parallel requests (for hosted APIs) |

### Other backends

```sh
# llama.cpp, LM Studio, vLLM or any OpenAI-compatible server
pictonym assess ~/Pictures/Wallpapers --backend openai --url http://localhost:8080/v1 --model MODEL

# OpenAI (reads OPENAI_API_KEY)
pictonym assess ~/Pictures/Wallpapers --backend openai --model MODEL --workers 4

# Anthropic (reads ANTHROPIC_API_KEY)
pictonym assess ~/Pictures/Wallpapers --backend anthropic --workers 4
```

With a hosted API your images (downscaled to `--max-side`, default 1024
pixels) are sent to that provider. Use a local model if that matters to
you.

### Config file

Options you always use can go in `~/.config/pictonym/config.toml`, with the
same names as the long options (underscores for dashes):

```toml
backend = "ollama"
model = "qwen3-vl:4b-instruct"
style = "kebab"
```

The command line wins over the config file; every on/off option has a form
for each direction (`--organize` and `--no-organize`, `--no-cache` and
`--cache`).

## Where things are kept

Pictonym writes only inside `FOLDER/.pictonym/` (or `--state-dir`). The
folder is created when `assess` starts looking at images; a command that does
nothing, such as a mistyped one, leaves no trace.

| Path | What |
| --- | --- |
| `plans/plan-<time>.json` | each `assess` result: every candidate, score, rationale and the chosen target. Plain JSON: edit a `target` by hand if you like; `rename` checks it again. |
| `journal/rename-<time>.jsonl` | every move made by `rename`, written as it happens; `undo` reads it |
| `logs/<time>-<command>.log` | timestamped log of each run, including the model's raw answers |
| `cache.jsonl` | model answers, so reruns and interrupted runs don't ask twice |

Delete the folder whenever you like; you only lose the cache and the
ability to undo.

## Safety

* `assess` never touches your images.
* `rename` never overwrites a file. It checks that every file is still the
  one that was assessed (size and modification time, or its checksum if
  only the time changed), moves files in two phases so swaps and chains
  (`a → b`, `b → a`) are safe, and writes down what it is about to do
  before it moves anything.
* Ctrl+C during `rename` puts back everything moved so far. Even after a
  crash or power cut, `undo` can restore every file.
* `undo` reverses the latest rename for that folder. It won't move a file
  you have since changed or replaced.
* Plans and journals belong to one folder; Pictonym refuses to apply them to
  another. Running `rename` twice is harmless.

## Choosing a model

See [docs/models.md](docs/models.md). In short: any vision model works.
Bigger models give more specific names; small ones are fast and fine for
obvious subjects.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md), the design in
[docs/dev/DESIGN.md](docs/dev/DESIGN.md), and how the prompts work in
[docs/prompts.md](docs/prompts.md).

## Licence

MIT. See [LICENSE](LICENSE).
