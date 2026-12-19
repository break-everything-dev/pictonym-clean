#!/usr/bin/env python3
"""Run `pictonym assess` with several models on one folder and compare them.

For each model this writes a plan, then builds one contact sheet with all
plans side by side and prints a timing/failure summary. The image folder is
never changed: plans, cache and logs go to the output folder.

    python scripts/compare_models.py ~/Pictures/test-set \\
        --models qwen3-vl:4b-instruct gemma4:e4b --out compare-out

Arguments after `--` are passed to every `pictonym assess` call, for
example `-- --backend openai --url http://localhost:8080/v1`.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def safe_name(model: str) -> str:
    """Turn a model name like ``qwen3-vl:4b`` into a file-name-safe label."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", model)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path, help="folder of test images (left unchanged)")
    parser.add_argument("--models", nargs="+", required=True, help="model names to compare")
    parser.add_argument("--out", type=Path, default=Path("compare-out"), help="where results go")
    # Everything after "--" goes to `pictonym assess` untouched. Split it off by
    # hand: an argparse REMAINDER positional would swallow --models as well.
    argv = sys.argv[1:] if argv is None else argv
    extra: list[str] = []
    if "--" in argv:
        cut = argv.index("--")
        argv, extra = argv[:cut], argv[cut + 1 :]
    args = parser.parse_args(argv)

    args.out.mkdir(parents=True, exist_ok=True)
    plans: list[Path] = []
    summary = []
    for model in args.models:
        label = safe_name(model)
        plan_path = args.out / f"plan-{label}.json"
        command = [
            sys.executable, "-m", "pictonym", "assess", str(args.folder),
            "--model", model,
            "--plan", str(plan_path),
            "--state-dir", str(args.out / f"state-{label}"),
            *extra,
        ]  # fmt: skip
        print(f"\n=== {model} ===", file=sys.stderr)
        started = time.monotonic()
        result = subprocess.run(command, stdout=subprocess.DEVNULL)
        elapsed = time.monotonic() - started
        if not plan_path.exists():
            summary.append((model, elapsed, None, None, f"no plan (exit {result.returncode})"))
            continue
        plans.append(plan_path)
        items = json.loads(plan_path.read_text(encoding="utf-8"))["items"]
        failed = sum(1 for item in items if item["status"] == "failed")
        summary.append((model, elapsed, len(items), failed, f"exit {result.returncode}"))

    if plans:
        sheet = args.out / "contact-sheet.html"
        subprocess.run([sys.executable, str(HERE / "contact_sheet.py"), *map(str, plans), "-o", str(sheet)])

    print("\nmodel                           total s   images  failed  s/image  note")
    for model, elapsed, count, failed, note in summary:
        per_image = f"{elapsed / count:7.1f}" if count else "      -"
        print(f"{model:30} {elapsed:8.0f} {count or 0:8} {failed or 0:7} {per_image}  {note}")
    print("(times include loading each model; a rerun reuses cached answers and is much faster)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
