# Requirements

The product brief Pictonym is built against. `DESIGN.md` says how each
point is met.

1. **Purpose.** People who collect wallpapers and other downloaded images end
   up with meaningless file names (`IMG_0042.JPG`, `download (3).png`,
   `wallhaven-k7q3d1.jpg`). Pictonym looks at each image with a vision model
   and renames it to say what it shows.
2. **Name shape.** File names, not sentences: about 2–3 words, descriptive
   enough to tell what the image is.
3. **No clashes.** Two images must never end up with the same name; there
   must be a fair tie-breaker.
4. **Assess, then rename.** An *assess* mode lists current names and proposed
   names without changing anything (the slow, model-bound step). A *rename*
   mode applies the result to disk.
5. **Many formats.** JPEG, PNG, WebP, GIF, BMP, TIFF, AVIF, HEIC... If a model
   accepts fewer formats, convert before sending.
6. **Any model.** The user picks the model: a hosted API or a local model
   (for example through Ollama). Prompts are kept separately so models can be
   swapped.
7. **Several scored suggestions.** Ask for ~3 names per image, each with a
   0–100 score and a rationale. Use the scores to settle clashes in a single
   pass, preferring the best total over greedily favouring one image, so no
   image is left with a bad second choice when a better arrangement exists.
8. **CLI only.** Simple, well documented, easy for the next person to take
   over. No GUI.
9. **Input and organising.** One base folder as input. Options to only rename,
   or to also relocate images into theme folders, with or without permission
   to create new folders.
10. **Privacy.** The repository never contains personal details of the
    author or users, or details of anyone's machine.
11. **Logs.** Good, timestamped logs so the user can review later what
    happened.
