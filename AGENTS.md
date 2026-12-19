# Instructions for AI coding agents

You are working on **Pictonym**, a small Python CLI that renames images to
short descriptive names chosen by a vision model. Read
`docs/dev/DESIGN.md` before changing code; it is the contract between
modules. `CONTRIBUTING.md` has the workflow.

## Hard rules

1. **Nothing personal, ever.** No names, user names, home paths, host names,
   e-mail addresses, employers, locations, or hardware/OS details of any
   real person or machine may appear in code, comments, docs, tests, test
   data, commit messages or PR text. Use neutral examples
   (`~/Pictures/Wallpapers`, `/home/user`, "a mid-range graphics card"). Model
   recommendations are written for hardware tiers in general, never for
   one machine. If you notice a violation, stop and report it
   privately before doing anything else.
2. **Keep it simple.** Two runtime dependencies (`Pillow`, `requests`).
   Adding one needs a reason in `pyproject.toml`. No GUI, no daemon, no
   database, no async.
3. **assess never touches the user's images.** It may only write inside the
   state folder. Only `rename` and `undo` move files, and they never
   overwrite an existing file.
4. **Never trust the model.** Everything it returns is parsed defensively
   and normalised through `naming.py`.
5. **No network in tests.** Backends are tested against a local
   `http.server` stub; images are generated with Pillow inside tests. No
   binary fixtures in the repo.
6. **Secrets stay out of logs.** API keys and base64 image data are never
   logged, printed or written to plans or caches.
7. **Readable over clever.** Every module starts with a docstring saying
   what it is for; public functions have docstrings; names say what things
   are. Someone new should be able to follow the code without asking.

## Commands

```sh
python -m pip install -e '.[dev]'
ruff check . && ruff format --check .
pytest
```

## Commits

Conventional commits (`feat(resolve): ...`, `fix(apply): ...`,
`docs: ...`, `test: ...`). One logical change per commit.
