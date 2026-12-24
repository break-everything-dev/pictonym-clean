# Choosing a model

Any model that accepts images works. What matters for Pictonym is that the
model:

1. recognises subjects specifically (`golden gate bridge` rather than
   `red bridge`),
2. follows instructions about length and format, and
3. is fast enough for your folder. You pay the model's time once per image.

Bigger models do better at 1 and 2. On a graphics card even a mid-size model
takes a few seconds per image; on a CPU expect closer to a minute.

## Local models with Ollama

Sizes are Ollama's download sizes. While running, a model needs roughly its
download size plus 1–2 GB for the image and the answer. Use the
`-instruct` tags of Qwen3-VL: the plain tags point to "thinking" variants,
which reason at length before answering. Pictonym asks Ollama to switch
thinking off, but the instruct variants are faster and more predictable.

| Memory free for the model | Model | Download | Notes |
| --- | --- | --- | --- |
| 3–4 GB | `qwen3-vl:2b-instruct` | 1.9 GB | Tested on 30 free stock photos: 28 good names. But its scores are bunched (often 90/90/90), its alternatives are sometimes near-duplicates, and it reads logos too readily. Usable on a CPU. |
| 4–6 GB | `qwen3-vl:4b-instruct` | 3.3 GB | Tested on 6 of the same photos: slightly more specific names than 2B, genuinely different alternatives, well-spread scores (95/85/75) and short rationales, so clashes are settled on real differences. About twice as slow as 2B. |
| 8 GB | `qwen3-vl:8b-instruct` | 6.2 GB | Not tested by us yet. Widely recommended as the strongest vision model in this size class. |
| 8 GB | `gemma4:e4b` | 6.6 GB | Not tested by us yet. |
| 12 GB and up | `gemma4:12b` | 7.7 GB | Not tested by us yet. |
| 24 GB and up | `qwen3-vl:30b-a3b-instruct` | 20 GB | Not tested by us yet. |

"Tested" means we ran Pictonym's prompts on varied stock photos, on a CPU,
and judged the names by eye against the images. Please send results for the others (see below).
Models with a `cloud` tag (`...:cloud`, `...-cloud`) don't run on your computer:
Ollama passes your images on to its own servers, and Pictonym says so before
the first one goes.

Each model has its own licence and usage terms, shown on its page in the
Ollama library. Models come and go quickly: anything tagged `vision` in the
[Ollama library](https://ollama.com/search?c=vision) is worth a try.

## Other local servers

llama.cpp's `llama-server`, LM Studio, vLLM and others speak the OpenAI API:

```sh
pictonym assess ~/Pictures/Wallpapers --backend openai --url http://localhost:8080/v1 --model MODEL
```

No API key is needed for a local server. If `OPENAI_API_KEY` happens to be set,
it is sent along all the same; unset it for the run, or name another variable
with `--api-key-env`. Pictonym asks for JSON matching a
schema and falls back to plain JSON if the server doesn't support schemas.

## Hosted APIs

```sh
pictonym assess ~/Pictures/Wallpapers --backend anthropic --workers 4     # ANTHROPIC_API_KEY
pictonym assess ~/Pictures/Wallpapers --backend openai --model MODEL --workers 4   # OPENAI_API_KEY
```

Hosted models are the most accurate and need no local hardware, but your
images (downscaled to `--max-side`, 1024 pixels by default) leave your
machine, and each image costs a small amount. `--workers` sends several
requests at once. Pictonym asks before it sends images to an address you did
not type yourself; `--yes` skips that. The README says exactly
[what is sent](../README.md#what-leaves-your-computer).

## Compare models on your own images

Pick 20–30 varied images (copies, so nothing important is at stake) and run:

```sh
python scripts/compare_models.py ~/Pictures/test-set \
    --models qwen3-vl:4b-instruct qwen3-vl:8b-instruct gemma4:e4b \
    --out compare-out
```

It runs `assess` once per model, writes everything into `compare-out/`
(your image folder is left alone), prints the time per image and the
number of failures, and makes `compare-out/contact-sheet.html`: every
image next to each model's names, scores and rationales. Open it in a
browser and judge for yourself.
