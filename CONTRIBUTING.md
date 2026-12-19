# Contributing

Thanks for helping. Pictonym is meant to stay small and easy to take over, so
the bar is "a newcomer can read it", not "it does everything".

## Set up

```sh
git clone https://github.com/break-everything-dev/pictonym
cd pictonym
python -m venv .venv && . .venv/bin/activate
python -m pip install -e '.[dev]'
pytest
```

## Before you open a pull request

```sh
ruff check . && ruff format --check .
pytest
```

* Read `docs/dev/DESIGN.md` first. If your change alters behaviour that the
  design describes, update the design in the same pull request.
* Tests must not use the network. Backends are tested against a local HTTP
  stub; images are generated with Pillow inside the tests.
* Keep runtime dependencies to `Pillow` and `requests`.
* Conventional commit messages: `feat(scope): ...`, `fix(scope): ...`,
  `docs: ...`, `test: ...`.
* Never include personal details (names, user names, home paths, host
  names, machine specs) in code, docs, tests, logs you paste, issues or
  commits. Use neutral examples such as `~/Pictures/Wallpapers`.

## Changing the prompts

Prompt changes affect every user, so back them with evidence:

1. Run `pictonym assess` on a varied folder of images with at least two
   models, before and after the change.
2. Make a contact sheet of each plan with `scripts/contact_sheet.py` and
   compare the names side by side.
3. Describe what improved and what got worse in the pull request. Don't
   commit the images; most wallpapers are someone else's work.

See `docs/prompts.md` for how the prompts are put together.
