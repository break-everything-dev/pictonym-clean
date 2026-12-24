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
* **Private by default.** With a local model nothing leaves your computer.
  With a hosted one, Pictonym tells you where your images go before it sends
  them. See [What leaves your computer](#what-leaves-your-computer).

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
pictonym rename FOLDER [--plan P] [--dry-run] [--yes] [--skip-companions]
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
| `--yes` | off | don't ask before sending images to another computer |

### Other backends

```sh
# llama.cpp, LM Studio, vLLM or any OpenAI-compatible server
pictonym assess ~/Pictures/Wallpapers --backend openai --url http://localhost:8080/v1 --model MODEL

# OpenAI (reads OPENAI_API_KEY)
pictonym assess ~/Pictures/Wallpapers --backend openai --model MODEL --workers 4

# Anthropic (reads ANTHROPIC_API_KEY)
pictonym assess ~/Pictures/Wallpapers --backend anthropic --workers 4
```

The last two are hosted services: your images are sent to them.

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
`--cache`). `url`, `model` and `api_key_env` belong to the `backend` named in the
file: with another `--backend` on the command line they are not used (so do
name one in the file if you switch between backends). Only `assess` reads the
file.

## What leaves your computer

Only `assess` uses the network, and only to talk to the model you chose.
`rename` and `undo` never do. Pictonym has no telemetry, no accounts and no
update check.

| Model | Where your images go |
| --- | --- |
| Ollama or another program on `localhost` (the default) | to that program on your computer, and nowhere else |
| an Ollama *cloud* model (`...:cloud`, `...-cloud`) | your local Ollama passes them on to Ollama's servers |
| `--backend openai` without `--url`, `--backend anthropic` | to that company's hosted service |
| any other `--url` | to the server you name |

Before any image or key is sent, `assess` prints the address, how many images
may go there, and whether an API key goes along. If the address is not your own
computer this is a warning, shown even with `-q`, and unless you typed the
address yourself with `--url`, it asks first. `--yes` skips the question. In a
script, where nobody can answer, it prints the warning and goes on.

**What is sent, per image:** a copy of the picture (JPEG, at most
`--max-side` pixels on the longest side, 1024 by default), the prompt, the
model's name and settings, and, with `--organize`, the names of the folders
that already exist in `FOLDER`.

**What is not sent:** file names and paths, and anything embedded in the file,
such as EXIF data (camera, date, GPS position), comments and captions. The
picture itself is sent as it is, so a street sign or a face in it is visible to
whoever runs the model.

**API keys.** The key in the backend's variable (`OPENAI_API_KEY`,
`ANTHROPIC_API_KEY`) goes to whatever server `--url` names. If you use
`--backend openai` with a server that key was not issued for, unset the
variable for that run or name another one with `--api-key-env`. Over
`http://` to another computer both images and key travel unencrypted, also
through a proxy if your system uses one; `assess` warns about that. Keys are
never written to logs, plans or the cache, and a server cannot redirect your
images or key to a different host.

**Hosted services** process what they receive under their own terms and may
keep it for a while. Read them first:
[OpenAI](https://developers.openai.com/api/docs/guides/your-data),
[Anthropic](https://www.anthropic.com/legal/commercial-terms),
[Ollama](https://ollama.com/privacy) (cloud models).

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

Nothing in there is deleted automatically. Old logs, plans and journals are
small and safe to delete; so is the whole folder, and then you only lose
the cache and the ability to undo. The exception: if a rename was cut short
by a crash, run `pictonym undo FOLDER` first (see [Uninstall](#uninstall)).

## Safety

* `assess` never touches your images.
* `rename` does not overwrite files. It checks that every file is still the
  one that was assessed (size and modification time, or its checksum if
  only the time changed), moves files in two phases so swaps and chains
  (`a → b`, `b → a`) are safe, and writes down what it is about to do
  before it moves anything. One limit: on drives without hard links (FAT and
  exFAT, so most USB sticks and memory cards, and some network shares) it can
  only check that a name is free right before each move. If another program
  creates a file with exactly that name in that instant, that file could be
  replaced. The log says when a run had to work that way.
* Only the image itself is renamed. Files that share its name, such as
  `IMG_0042.xmp` (edits and captions), `IMG_0042.CR2` (raw) or `IMG_0042.MOV`
  (live photo), stay as they are, and the program that made them may no longer
  find the image. `rename` lists such images before it asks;
  `--skip-companions` leaves them out.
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

## Uninstall

First, make sure no rename was cut short: a crash in the middle of one can
leave images under hidden names starting with `.pictonym-tmp-`. This lists
them (use the folder you keep your pictures in):

```sh
find ~/Pictures -name '.pictonym-tmp-*'
```

If it finds any, run `pictonym undo FOLDER` for that folder before you remove
anything. Then:

```sh
pipx uninstall pictonym        # if you installed with pipx
pip uninstall pictonym         # in the virtual environment otherwise
```

Pictonym changes nothing else on your system. These stay behind until you
remove them:

| What | Where | To remove it |
| --- | --- | --- |
| Plans, journals, logs and cached answers | `.pictonym/` in each folder you ran it on (or your `--state-dir`) | `find ~/Pictures -type d -name .pictonym` lists them; delete the ones you don't need |
| Your config file, if you made one | `~/.config/pictonym/` | delete the folder |
| Pillow, requests and what they need | the virtual environment | `pip uninstall` leaves them: delete the environment. pipx removes them |
| Models you downloaded for Ollama | Ollama's own storage, often several GB | `ollama rm MODEL` |
| `compare-out/` | where you ran `scripts/compare_models.py` | delete the folder |

Your images keep their new names.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md), the design in
[docs/dev/DESIGN.md](docs/dev/DESIGN.md), and how the prompts work in
[docs/prompts.md](docs/prompts.md).

## Licence

MIT. See [LICENSE](LICENSE).

Pictonym is an independent project. It is not affiliated with, endorsed by or
sponsored by Ollama, OpenAI, Anthropic, Alibaba, Google or any other company,
service or model mentioned here; their names belong to them and are used only
to say what Pictonym works with. Models and services come with their own
licences and terms.
