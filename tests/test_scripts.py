"""Smoke tests for the helper scripts in ``scripts/`` (no model, no network)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

from PIL import Image

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def load_script(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_contact_sheet_shows_each_plan_next_to_the_image(tmp_path: Path) -> None:
    contact_sheet = load_script("contact_sheet")
    Image.new("RGB", (64, 40), "teal").save(tmp_path / "a.jpg")
    plan = {
        "base_dir": str(tmp_path),
        "settings": {"backend": "ollama", "model": "m", "prompt_hash": "abc"},
        "items": [
            {
                "source": "a.jpg",
                "status": "planned",
                "target": "teal-square.jpg",
                "candidates": [{"name": "teal-square", "score": 90, "rationale": "<b>clear</b>"}],
                "chosen_rank": 1,
                "description": "A teal square.",
            }
        ],
    }
    out = tmp_path / "sheet.html"
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    assert contact_sheet.main([str(plan_path), "-o", str(out)]) == 0
    page = out.read_text(encoding="utf-8")
    assert "teal-square.jpg" in page
    assert "data:image/jpeg;base64," in page
    assert "&lt;b&gt;clear&lt;/b&gt;" in page  # model text is escaped


def test_compare_models_passes_options_after_double_dash(tmp_path: Path, monkeypatch) -> None:
    compare = load_script("compare_models")
    calls: list[list[str]] = []

    class Result:
        returncode = 1

    def fake_run(command, **kwargs):
        calls.append(command)
        return Result()

    monkeypatch.setattr(compare.subprocess, "run", fake_run)
    argv = [str(tmp_path), "--models", "a", "b:1", "--out", str(tmp_path / "out"), "--", "--timeout", "9"]
    assert compare.main(argv) == 0
    assert len(calls) == 2
    first = calls[0]
    assert first[:4] == [sys.executable, "-m", "pictonym", "assess"]
    assert first[first.index("--model") + 1] == "a"
    assert first[-2:] == ["--timeout", "9"]
    assert "plan-b_1.json" in calls[1][calls[1].index("--plan") + 1]
