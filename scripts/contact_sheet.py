#!/usr/bin/env python3
"""Make an HTML contact sheet from one or more Pictonym plans.

Each row shows a thumbnail of an image next to what every plan proposed for
it (chosen name, all candidates with scores and rationales, the model's
description). Use it to judge names by eye and to compare models or prompt
versions side by side:

    pictonym assess ~/Pictures/test-set --model model-a --plan /tmp/a.json
    pictonym assess ~/Pictures/test-set --model model-b --plan /tmp/b.json
    python scripts/contact_sheet.py /tmp/a.json /tmp/b.json -o /tmp/compare.html

The page is self-contained (thumbnails are embedded), so it can be opened
offline. It contains small copies of your images: don't publish it unless
the images are yours to share. Plans are matched by the source path of each
item, so all plans should come from the same folder.
"""

from __future__ import annotations

import argparse
import base64
import html
import io
import json
import sys
from pathlib import Path

from PIL import Image, ImageOps

THUMB_SIDE = 320


def thumbnail_data_uri(path: Path) -> str:
    """Return a small JPEG of ``path`` as a data URI, or "" if it can't be read."""
    try:
        with Image.open(path) as img:
            img = ImageOps.exif_transpose(img)
            img.thumbnail((THUMB_SIDE, THUMB_SIDE))
            buffer = io.BytesIO()
            img.convert("RGB").save(buffer, "JPEG", quality=80)
    except (OSError, ValueError):
        return ""
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def plan_label(plan: dict) -> str:
    settings = plan.get("settings", {})
    parts = (settings.get("backend", "?"), settings.get("model", "?"), settings.get("prompt_hash", "?"))
    return "{} / {} / prompt {}".format(*parts)


def item_cell(item: dict | None) -> str:
    if item is None:
        return "<td><em>not in this plan</em></td>"
    if item.get("status") == "failed":
        return f"<td class='failed'>failed: {html.escape(str(item.get('error')))}</td>"
    target = html.escape(str(item.get("target")))
    rows = []
    for rank, cand in enumerate(item.get("candidates", []), start=1):
        chosen = " class='chosen'" if rank == item.get("chosen_rank") else ""
        rows.append(
            f"<li{chosen}><b>{html.escape(cand['name'])}</b> {cand['score']}"
            f" <span class='why'>{html.escape(cand.get('rationale', ''))}</span></li>"
        )
    note = " (numbered)" if item.get("fallback") else ""
    category = ""
    if item.get("category"):
        category = f"<div class='cat'>folder: {html.escape(item['category'])}</div>"
    description = html.escape(item.get("description", ""))
    return (
        f"<td><div class='target'>{target}{note}</div>{category}"
        f"<ol>{''.join(rows)}</ol><div class='desc'>{description}</div></td>"
    )


def build_page(plans: list[dict]) -> str:
    base = Path(plans[0]["base_dir"])
    by_plan = [{item["source"]: item for item in plan["items"]} for plan in plans]
    sources = sorted({source for items in by_plan for source in items})
    header = "".join(f"<th>{html.escape(plan_label(p))}</th>" for p in plans)
    body = []
    for source in sources:
        uri = thumbnail_data_uri(base / source)
        image = f"<img src='{uri}' alt=''>" if uri else "<em>missing</em>"
        cells = "".join(item_cell(items.get(source)) for items in by_plan)
        label = f"<div class='src'>{html.escape(source)}</div>"
        body.append(f"<tr><td class='img'>{image}{label}</td>{cells}</tr>")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Pictonym contact sheet</title>
<style>
body {{ font: 14px/1.4 system-ui, sans-serif; margin: 1rem; }}
table {{ border-collapse: collapse; }}
td, th {{ border: 1px solid #ccc; padding: .5rem; vertical-align: top; text-align: left; }}
th {{ position: sticky; top: 0; background: #f4f4f4; }}
td.img img {{ max-width: {THUMB_SIDE}px; display: block; }}
.src, .why, .desc {{ color: #666; font-size: 12px; }}
.target {{ font-weight: bold; font-size: 15px; }}
li.chosen b {{ text-decoration: underline; }}
.failed {{ color: #a00; }}
ol {{ margin: .3rem 0; padding-left: 1.2rem; }}
</style></head><body>
<h1>Pictonym contact sheet</h1>
<table><thead><tr><th>image</th>{header}</tr></thead><tbody>
{"".join(body)}
</tbody></table></body></html>
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("plans", nargs="+", type=Path, help="plan files written by `pictonym assess`")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("contact-sheet.html"),
        metavar="PATH",
        help="the HTML page to write (default: contact-sheet.html in the current folder)",
    )
    args = parser.parse_args(argv)
    plans = [json.loads(path.read_text(encoding="utf-8")) for path in args.plans]
    args.output.write_text(build_page(plans), encoding="utf-8")
    print(f"wrote {args.output}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
