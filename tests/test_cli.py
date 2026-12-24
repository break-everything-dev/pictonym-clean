"""The command line and the assess flow, end to end with a stub backend (no network).

The stub recognises each generated image by its colour (sampled from the
JPEG it is sent), so answers do not depend on file names, formats or order.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import logging
import re
from pathlib import Path

import pytest
from PIL import Image

from pictonym import __version__, apply, cli
from pictonym.backends.base import BackendError
from pictonym.config import ASSESS_OPTIONS, Settings
from pictonym.constants import EXIT_ERROR, EXIT_OK, EXIT_PARTIAL, EXIT_USAGE
from pictonym.plan import FAILED, PLANNED, load_plan

PALETTE = {
    "red": (220, 30, 30),
    "blue": (30, 60, 220),
    "yellow": (240, 220, 20),
    "green": (20, 170, 60),
    "magenta": (200, 0, 200),
}
ANSWERS = {
    "red": [("red sunset", 90), ("crimson sky", 80), ("evening glow", 60)],
    "blue": [("blue ocean", 95), ("deep sea", 70), ("water", 40)],
    "yellow": [("yellow field", 88), ("golden meadow", 75), ("summer", 30)],
    "green": [("green forest", 91), ("pine woods", 72), ("trees", 35)],
    "magenta": [("magenta glow", 80), ("pink haze", 60), ("colour", 20)],
}


class StubBackend:
    """Answers from ANSWERS by the colour at the centre of the image it receives."""

    def __init__(
        self,
        fail: dict[int, BaseException] | None = None,
        check_error: BackendError | None = None,
        name: str = "stub",
    ):
        self.name = name
        self.forwards_to = None
        self.key_missing = False
        self.fail = fail or {}  # call number (1-based) -> exception to raise
        self.check_error = check_error
        self.seen: list[dict] = []

    def check(self) -> None:
        if self.check_error:
            raise self.check_error

    def generate(self, req) -> str:
        number = len(self.seen) + 1
        image = Image.open(io.BytesIO(req.image))
        centre = image.convert("RGB").getpixel((image.width // 2, image.height // 2))
        colour = min(
            PALETTE, key=lambda name: sum((a - b) ** 2 for a, b in zip(PALETTE[name], centre, strict=True))
        )
        self.seen.append(
            {"colour": colour, "format": image.format, "size": image.size, "corner": image.getpixel((0, 0))}
        )
        if number in self.fail:
            raise self.fail[number]
        candidates = [{"name": n, "score": s, "rationale": "stub"} for n, s in ANSWERS[colour]]
        return (
            "```json\n"
            + json.dumps(
                {"description": f"A {colour} image.", "candidates": candidates, "category": "nature shots"}
            )
            + "\n```"
        )


def make_folder(root: Path) -> Path:
    """A messy folder: several formats, an RGBA PNG, an animated GIF, a corrupt file and clutter."""
    root.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (1600, 900), PALETTE["red"]).save(root / "IMG_0042.JPG")
    rgba = Image.new("RGBA", (800, 600), (0, 0, 0, 0))
    rgba.paste((*PALETTE["blue"], 255), (100, 100, 700, 500))
    rgba.save(root / "download (3).png")
    Image.new("RGB", (640, 480), PALETTE["yellow"]).save(root / "wallhaven-k7q3d1.webp")
    frames = [Image.new("RGB", (200, 200), PALETTE[c]) for c in ("green", "magenta")]
    frames[0].save(root / "anim.gif", save_all=True, append_images=frames[1:], duration=100, loop=0)
    (root / "broken.jpg").write_bytes(b"\xff\xd8\xff\xe0 this is not really a jpeg")
    (root / "notes.txt").write_text("not an image")
    Image.new("RGB", (16, 16), PALETTE["red"]).save(root / ".hidden.jpg")
    return root


def snapshot(root: Path) -> dict[str, tuple[int, int, str]]:
    """Every file outside the state folder with size, mtime and hash."""
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and ".pictonym" not in path.relative_to(root).parts:
            stat = path.stat()
            result[path.relative_to(root).as_posix()] = (
                stat.st_size,
                stat.st_mtime_ns,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
    return result


def settings_for(folder: Path, **overrides) -> Settings:
    values = {"command": "assess", "folder": folder, "state_dir": folder / ".pictonym", "model": "test-model"}
    values.update(overrides)
    return Settings(**values)


def plans(folder: Path) -> list[Path]:
    return sorted((folder / ".pictonym" / "plans").glob("plan-*.json"))


def newest_plan(folder: Path) -> Path:
    newest = apply.latest_plan(folder / ".pictonym")
    assert newest is not None
    return newest


@pytest.fixture
def folder(tmp_path) -> Path:
    return make_folder(tmp_path / "Wallpapers")


@pytest.fixture
def use_stub(monkeypatch):
    """Make `main` use a given stub instead of a real backend."""

    def install(stub: StubBackend) -> StubBackend:
        monkeypatch.setattr(cli, "create_backend", lambda *args, **kwargs: stub)
        return stub

    return install


# --------------------------------------------------------------------------- run_assess


def test_assess_end_to_end(folder, caplog):
    before = snapshot(folder)
    stub = StubBackend()
    out = io.StringIO()
    with caplog.at_level(logging.INFO, logger="pictonym"):
        code = cli.run_assess(settings_for(folder), stub, out=out)

    assert code == EXIT_PARTIAL  # broken.jpg failed
    assert snapshot(folder) == before  # assess never touches the images

    # what the model saw: JPEGs, downscaled, transparency on grey, first GIF frame
    assert len(stub.seen) == 4
    assert {s["format"] for s in stub.seen} == {"JPEG"}
    assert all(max(s["size"]) <= 1024 for s in stub.seen)
    by_colour = {s["colour"]: s for s in stub.seen}
    assert set(by_colour) == {"red", "blue", "yellow", "green"}
    assert all(abs(v - 128) < 10 for v in by_colour["blue"]["corner"])

    [plan_path] = plans(folder)
    plan = load_plan(plan_path)
    assert plan.base_dir == str(folder.resolve())
    assert plan.settings["backend"] == "stub" and plan.settings["model"] == "test-model"
    assert len(plan.settings["prompt_hash"]) == 12
    by_source = {item.source: item for item in plan.items}
    assert list(by_source) == sorted(by_source)
    assert set(by_source) == {
        "IMG_0042.JPG",
        "anim.gif",
        "broken.jpg",
        "download (3).png",
        "wallhaven-k7q3d1.webp",
    }
    assert by_source["IMG_0042.JPG"].target == "red-sunset.jpg"
    assert by_source["anim.gif"].target == "green-forest.gif"
    assert by_source["download (3).png"].target == "blue-ocean.png"
    assert by_source["wallhaven-k7q3d1.webp"].target == "yellow-field.webp"
    assert [c.name for c in by_source["IMG_0042.JPG"].candidates] == [
        "red-sunset",
        "crimson-sky",
        "evening-glow",
    ]
    assert by_source["IMG_0042.JPG"].description == "A red image."
    assert by_source["IMG_0042.JPG"].category is None  # not organising
    assert (
        by_source["IMG_0042.JPG"].sha256 == hashlib.sha256((folder / "IMG_0042.JPG").read_bytes()).hexdigest()
    )
    broken = by_source["broken.jpg"]
    assert broken.status == FAILED and "cannot read image" in broken.error and broken.target is None

    printed = out.getvalue()
    assert "red-sunset.jpg" in printed and "failed" in printed
    assert f"Plan: {plan_path}" in printed
    assert f"pictonym rename {folder.resolve()}" in printed

    progress = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[")]
    assert len(progress) == 5
    assert progress[0] == f"[1/5] IMG_0042.JPG -> red-sunset (90)  {progress[0].split()[-1]}"
    assert re.fullmatch(r"\[\d/5\] broken\.jpg -> failed: cannot read image.*", progress[2])


def test_second_run_is_all_cache_hits(folder, caplog):
    cli.run_assess(settings_for(folder), StubBackend(), out=io.StringIO())
    first = load_plan(plans(folder)[0])
    stub = StubBackend()
    with caplog.at_level(logging.INFO, logger="pictonym"):
        cli.run_assess(settings_for(folder, style="snake"), stub, out=io.StringIO())
    assert stub.seen == []  # everything came from the cache, even with another style
    assert sum("cached" in r.getMessage() for r in caplog.records) == 4
    assert len(plans(folder)) == 2
    second = load_plan(newest_plan(folder))
    assert [i.target for i in second.items if i.status == PLANNED] == [
        t.replace("-", "_") for t in (i.target for i in first.items if i.status == PLANNED)
    ]


def test_no_cache_asks_again(folder):
    cli.run_assess(settings_for(folder), StubBackend(), out=io.StringIO())
    stub = StubBackend()
    cli.run_assess(settings_for(folder, no_cache=True), stub, out=io.StringIO())
    assert len(stub.seen) == 4


def test_identical_files_cost_one_model_call_and_get_distinct_names(tmp_path):
    folder = tmp_path / "dupes"
    folder.mkdir()
    Image.new("RGB", (100, 100), PALETTE["red"]).save(folder / "download.png")
    for copy in ("download (1).png", "download (2).png"):
        (folder / copy).write_bytes((folder / "download.png").read_bytes())
    stub = StubBackend()
    assert cli.run_assess(settings_for(folder), stub, out=io.StringIO()) == EXIT_OK
    assert len(stub.seen) == 1
    targets = [item.target for item in load_plan(plans(folder)[0]).items]
    assert len(set(targets)) == 3


def test_workers_give_the_same_plan(tmp_path):
    results = []
    for workers in (1, 3):
        folder = make_folder(tmp_path / f"w{workers}")
        assert cli.run_assess(settings_for(folder, workers=workers), StubBackend(), out=io.StringIO()) == 3
        items = load_plan(plans(folder)[0]).items
        results.append([(i.source, i.status, i.target, [c.name for c in i.candidates]) for i in items])
    assert results[0] == results[1]


def test_check_failure_stops_before_any_image(folder):
    stub = StubBackend(check_error=BackendError("cannot reach Ollama", fatal=True))
    assert cli.run_assess(settings_for(folder), stub, out=io.StringIO()) == EXIT_ERROR
    assert stub.seen == [] and plans(folder) == []


def test_fatal_error_mid_run_keeps_cache_and_writes_no_plan(folder, caplog):
    stub = StubBackend(fail={2: BackendError("key rejected", status=401, fatal=True)})
    with caplog.at_level(logging.INFO, logger="pictonym"):
        assert cli.run_assess(settings_for(folder), stub, out=io.StringIO()) == EXIT_ERROR
    assert plans(folder) == []
    assert len((folder / ".pictonym" / "cache.jsonl").read_text().splitlines()) == 1
    assert "run the same command again" in caplog.text


def test_too_many_backend_failures_in_a_row_stop_the_run(tmp_path, caplog):
    folder = tmp_path / "many"
    folder.mkdir()
    for number in range(7):
        Image.new("RGB", (20, 20), (number * 30, 10, 10)).save(folder / f"img{number}.png")
    stub = StubBackend(fail={n: BackendError("answered 500", status=500) for n in range(1, 8)})
    with caplog.at_level(logging.INFO, logger="pictonym"):
        assert cli.run_assess(settings_for(folder), stub, out=io.StringIO()) == EXIT_ERROR
    assert len(stub.seen) == 5
    assert "5 images in a row failed" in caplog.text
    assert plans(folder) == []


def test_empty_folder_and_images_only_in_subfolders(tmp_path, caplog):
    empty = tmp_path / "empty"
    empty.mkdir()
    with caplog.at_level(logging.INFO, logger="pictonym"):
        assert cli.run_assess(settings_for(empty), StubBackend(), out=io.StringIO()) == EXIT_OK
    messages = [r.getMessage() for r in caplog.records]
    assert sum("No images found" in m for m in messages) == 1
    assert not any(m.startswith("Found") for m in messages)
    make_folder(tmp_path / "nested" / "old")
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="pictonym"):
        assert cli.run_assess(settings_for(tmp_path / "nested"), StubBackend(), out=io.StringIO()) == 0
    messages = [r.getMessage() for r in caplog.records]
    assert [m for m in messages if "image" in m] == [
        f"No images in {(tmp_path / 'nested').resolve()} itself, but 5 in its subfolders: add --recursive"
    ]
    assert plans(empty) == [] and plans(tmp_path / "nested") == []


def test_recursive_keeps_images_in_their_folders(tmp_path):
    root = tmp_path / "root"
    make_folder(root / "old")
    Image.new("RGB", (50, 50), PALETTE["blue"]).save(root / "top.png")
    cli.run_assess(settings_for(root, recursive=True), StubBackend(), out=io.StringIO())
    targets = {i.source: i.target for i in load_plan(plans(root)[0]).items}
    assert targets["old/IMG_0042.JPG"] == "old/red-sunset.jpg"
    assert targets["top.png"] == "blue-ocean.png"


def test_organize_uses_an_existing_folder_with_its_real_spelling(folder):
    (folder / "Nature Shots").mkdir()
    settings = settings_for(folder, organize=True, no_new_folders=True)
    cli.run_assess(settings, StubBackend(), out=io.StringIO())
    items = {i.source: i for i in load_plan(plans(folder)[0]).items}
    assert items["IMG_0042.JPG"].category == "Nature Shots"
    assert items["IMG_0042.JPG"].target == "Nature Shots/red-sunset.jpg"


def test_warnings_for_leftovers_and_pointless_options(folder, caplog):
    (folder / ".pictonym-tmp-20261219-1-0.jpg").write_bytes(b"x")
    with caplog.at_level(logging.WARNING, logger="pictonym"):
        cli.run_assess(settings_for(folder, no_new_folders=True), StubBackend(), out=io.StringIO())
    assert "interrupted rename" in caplog.text and "pictonym undo" in caplog.text
    assert "--no-new-folders only matters with --organize" in caplog.text


def test_bad_prompt_template_stops_before_the_backend(folder, tmp_path):
    prompt_dir = tmp_path / "prompts"
    prompt_dir.mkdir()
    (prompt_dir / "naming.txt").write_text("at most $max_word words")
    stub = StubBackend(check_error=AssertionError("check must not be called"))
    assert cli.run_assess(settings_for(folder, prompt_dir=prompt_dir), stub, out=io.StringIO()) == EXIT_USAGE


def test_custom_plan_path_is_in_the_rename_command(folder, tmp_path):
    out = io.StringIO()
    plan_path = tmp_path / "my plan.json"
    cli.run_assess(settings_for(folder, plan=plan_path), StubBackend(), out=out)
    assert plan_path.exists()
    assert f"--plan '{plan_path}'" in out.getvalue()


def test_rename_command_in_footer_is_copy_paste_correct(folder, tmp_path):
    state = tmp_path / "state dir"
    plan_path = state / "plans" / "mine.json"  # in the plans folder, but not a name rename looks for
    out = io.StringIO()
    cli.run_assess(settings_for(folder, state_dir=state, plan=plan_path), StubBackend(), out=out)
    command = [
        line.strip() for line in out.getvalue().splitlines() if line.strip().startswith("pictonym rename")
    ]
    assert command == [f"pictonym rename {folder} --state-dir '{state}' --plan '{plan_path}'"]
    out = io.StringIO()
    cli.run_assess(settings_for(folder), StubBackend(), out=out)
    assert f"  pictonym rename {folder}\n" in out.getvalue() + "\n"


def test_ollama_model_names_share_cached_answers(folder):
    cli.run_assess(settings_for(folder, model="m"), StubBackend(name="ollama"), out=io.StringIO())
    stub = StubBackend(name="ollama")
    cli.run_assess(settings_for(folder, model="m:latest"), stub, out=io.StringIO())
    assert stub.seen == []


def test_missing_prompt_dir_is_a_usage_error_even_for_an_empty_folder(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    settings = settings_for(empty, prompt_dir=tmp_path / "no-such-prompts")
    assert cli.run_assess(settings, StubBackend(), out=io.StringIO()) == EXIT_USAGE


# --------------------------------------------------------------------------- main


def test_main_assess_writes_log_and_table(folder, use_stub, capsys):
    use_stub(StubBackend())
    code = cli.main(["assess", str(folder), "--model", "test-model", "--max-words", "2"])
    captured = capsys.readouterr()
    assert code == 3
    assert "red-sunset.jpg" in captured.out and "Plan:" in captured.out
    assert "[1/5] IMG_0042.JPG -> red-sunset (90)" in captured.err
    assert "[" not in captured.out.splitlines()[0]  # progress stays off stdout
    [log_file] = (folder / ".pictonym" / "logs").iterdir()
    assert re.fullmatch(r"\d{8}-\d{6}-assess\.log", log_file.name)
    assert str(log_file) in captured.err
    lines = log_file.read_text(encoding="utf-8").splitlines()
    line_format = (
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}[+-]\d\d:\d\d (DEBUG|INFO|WARNING|ERROR) pictonym[.\w]*: .*"
    )
    assert all(re.fullmatch(line_format, line) for line in lines if line[:2] == "20")
    text = "\n".join(lines)
    assert "settings:" in text and "raw answer" in text  # settings and raw answers are logged at DEBUG


def test_main_tells_the_user_it_is_waiting_for_the_model(folder, use_stub, capsys):
    use_stub(StubBackend())
    cli.main(["assess", str(folder), "--model", "m"])
    err = capsys.readouterr().err
    assert err.index("Waiting for stub/m") < err.index("[1/5]")


def test_runs_in_the_same_second_get_their_own_logs(folder, use_stub, monkeypatch):
    use_stub(StubBackend())
    monkeypatch.setattr(cli, "run_timestamp", lambda: "20261219-101500")
    cli.main(["assess", str(folder), "--model", "m", "-q"])
    cli.main(["assess", str(folder), "--model", "m", "-q"])
    logs = sorted(p.name for p in (folder / ".pictonym" / "logs").iterdir())
    assert logs == ["20261219-101500-assess-2.log", "20261219-101500-assess.log"]


def test_broken_config_does_not_block_rename_or_undo(folder, monkeypatch, capsys):
    config_home = folder / "cfg"
    (config_home / "pictonym").mkdir(parents=True)
    (config_home / "pictonym" / "config.toml").write_text("model = \n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.setattr(cli.apply, "run_rename", lambda *a, **k: 0)
    monkeypatch.setattr(cli.apply, "run_undo", lambda *a, **k: 0)
    assert cli.main(["rename", str(folder), "--yes"]) == 0
    assert cli.main(["undo", str(folder), "--yes", "--config", str(folder / "missing.toml")]) == 0
    assert cli.main(["assess", str(folder), "--model", "m"]) == EXIT_USAGE
    assert "not valid TOML" in capsys.readouterr().err


def test_unreadable_config_folder_is_a_clear_error(folder, monkeypatch, capsys):
    real_is_file = Path.is_file

    def is_file(path: Path) -> bool:
        if path.name == "config.toml":
            raise PermissionError(13, "Permission denied")
        return real_is_file(path)

    monkeypatch.setattr(Path, "is_file", is_file)
    assert cli.main(["assess", str(folder), "--model", "m"]) == EXIT_USAGE
    err = capsys.readouterr().err
    assert "cannot read config file" in err and "Permission denied" in err and "unexpected" not in err


def test_prompt_dir_typos_are_reported(folder, use_stub, tmp_path, capsys):
    use_stub(StubBackend())
    prompt_dir = tmp_path / "prompts"
    prompt_dir.mkdir()
    (prompt_dir / "namming.txt").write_text("unused")
    (prompt_dir / "system.txt").write_text("Name image files. Answer with JSON only.")
    cli.main(["assess", str(folder), "--model", "m", "--prompt-dir", str(prompt_dir)])
    err = capsys.readouterr().err
    assert "namming.txt is not used" in err and "did you mean naming.txt?" in err
    assert f"Using system.txt from {prompt_dir}" in err
    assert (
        cli.main(["assess", str(folder), "--model", "m", "--prompt-dir", str(tmp_path / "nope")])
        == EXIT_USAGE
    )
    assert "prompt folder not found" in capsys.readouterr().err


def test_main_quiet_hides_progress(folder, use_stub, capsys):
    use_stub(StubBackend())
    cli.main(["assess", str(folder), "--model", "m", "-q"])
    captured = capsys.readouterr()
    assert "[1/5]" not in captured.err
    assert "red-sunset.jpg" in captured.out


def test_main_interrupt_exits_130_and_resumes(folder, use_stub, capsys):
    use_stub(StubBackend(fail={2: KeyboardInterrupt()}))
    assert cli.main(["assess", str(folder), "--model", "m"]) == 130
    err = capsys.readouterr().err
    assert "Interrupted" in err and "cached" in err and "Traceback" not in err
    assert plans(folder) == []
    stub = use_stub(StubBackend())
    assert cli.main(["assess", str(folder), "--model", "m"]) == 3
    assert len(stub.seen) == 3  # the first answer came from the cache
    assert "cached" in capsys.readouterr().err


def test_main_config_file_and_precedence(folder, use_stub, tmp_path, capsys):
    use_stub(StubBackend())
    config = tmp_path / "config.toml"
    config.write_text('model = "from-config"\nstyle = "snake"\nmodle = "typo"\n')
    assert cli.main(["assess", str(folder), "--config", str(config)]) == 3
    plan = load_plan(newest_plan(folder))
    assert plan.settings["model"] == "from-config" and plan.settings["style"] == "snake"
    assert "unknown key 'modle'" in capsys.readouterr().err
    assert cli.main(["assess", str(folder), "--config", str(config), "--style", "title"]) == 3
    assert load_plan(newest_plan(folder)).settings["style"] == "title"


def test_main_version_and_help(capsys):
    assert cli.main(["--version"]) == 0
    assert __version__ in capsys.readouterr().out
    assert cli.main(["--help"]) == 0
    text = capsys.readouterr().out
    for phrase in ("assess", "rename", "undo", "exit codes", "config file", "--backend anthropic", "--model"):
        assert phrase in text
    assert cli.main(["assess", "--help"]) == 0
    assert "(default: 3)" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        ([], "choose a command"),
        (["asess", "x"], "did you mean 'assess'"),
        (["assess", "{folder}", "--modle", "x"], "did you mean --model"),
        (["assess", "{folder}", "--style", "camel"], "invalid choice"),
        (["assess", "{folder}", "--candidates", "9"], "at most 5"),
        (["assess", "{folder}", "--max-words", "0"], "at least 1"),
        (["assess", "{folder}"], "--model is required for the ollama backend"),
        (["assess", "{folder}/missing", "--model", "m"], "folder not found"),
        (["assess", "{folder}/notes.txt", "--model", "m"], "is a file"),
        (["assess", "{folder}", "--model", "m", "--config", "{folder}/none.toml"], "cannot read config file"),
    ],
)
def test_main_usage_errors(folder, argv, message, capsys, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(folder / "no-config-here"))
    # no Ollama is running: the model hint must fail quietly and fast
    monkeypatch.setattr(cli.OllamaBackend, "list_models", lambda self, attempts=3: [])
    code = cli.main([arg.format(folder=folder) for arg in argv])
    err = capsys.readouterr().err
    assert code == 2
    assert message in err
    assert "Traceback" not in err


def test_main_unwritable_state_folder(folder, capsys):
    blocker = folder / "notes.txt"  # a file where the state folder's parent should be
    assert cli.main(["assess", str(folder), "--model", "m", "--state-dir", str(blocker / "state")]) == 1
    assert "--state-dir" in capsys.readouterr().err


def test_main_rename_and_undo_dispatch(folder, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(cli.apply, "run_rename", lambda *a, **k: calls.append(("rename", a, k)) or 0)
    monkeypatch.setattr(cli.apply, "run_undo", lambda *a, **k: calls.append(("undo", a, k)) or 3)
    assert cli.main(["rename", str(folder), "--dry-run"]) == 0
    assert cli.main(["undo", str(folder), "--yes"]) == 3
    (_, rename_args, rename_kwargs), (_, undo_args, undo_kwargs) = calls
    assert rename_args == (None, folder.resolve(), folder.resolve() / ".pictonym")
    assert rename_kwargs == {"yes": False, "dry_run": True, "skip_companions": False}
    assert undo_kwargs == {"yes": True}


@pytest.mark.parametrize(
    ("argv", "code"),
    [
        (["assess"], EXIT_USAGE),  # no --model
        (["assess", "--model", "m", "--url", "localhost:11434"], EXIT_USAGE),  # no http://
        (["rename"], EXIT_ERROR),  # no plan
        (["rename", "--dry-run"], EXIT_ERROR),
        (["undo"], EXIT_OK),  # nothing to undo
    ],
)
def test_a_run_that_does_nothing_leaves_nothing_behind(folder, argv, code, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(folder / "no-config-here"))
    monkeypatch.setattr(cli.OllamaBackend, "list_models", lambda self, attempts=3: [])
    before = sorted(folder.rglob("*"))
    assert cli.main([argv[0], str(folder), *argv[1:]]) == code
    assert sorted(folder.rglob("*")) == before
    assert "Log:" not in capsys.readouterr().err


def test_every_run_is_logged_once_there_is_a_state_folder(folder, use_stub):
    use_stub(StubBackend())
    logs = folder / ".pictonym" / "logs"
    assert cli.main(["assess", str(folder), "--model", "m"]) == EXIT_PARTIAL
    [assess_log] = logs.iterdir()
    assert "Found 5 image(s)" in assess_log.read_text(encoding="utf-8")  # said before the file existed
    assert cli.main(["rename", str(folder), "--dry-run"]) == EXIT_OK
    assert cli.main(["undo", str(folder)]) == EXIT_OK
    assert len(list(logs.glob("*-rename.log"))) == len(list(logs.glob("*-undo.log"))) == 1


def test_unexpected_error_details_are_kept(folder, monkeypatch, capsys):
    def explode(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(cli.apply, "run_undo", explode)
    assert cli.main(["undo", str(folder)]) == EXIT_ERROR
    [log_file] = (folder / ".pictonym" / "logs").iterdir()
    assert str(log_file) in capsys.readouterr().err
    assert "Traceback" in log_file.read_text(encoding="utf-8")


@pytest.mark.parametrize("command", ["rename", "undo"])
def test_config_on_rename_and_undo_is_reported_as_useless(folder, command, capsys):
    cli.main([command, str(folder), "--config", "whatever.toml"])
    assert f"--config has no effect on {command}" in capsys.readouterr().err
    cli.main([command, "--help"])
    assert "--config" not in capsys.readouterr().out


def test_every_config_switch_can_be_turned_on_and_off_on_the_command_line():
    parser = cli.build_parser()
    switches = {name for name, option in ASSESS_OPTIONS.items() if option.kind is bool}
    seen: dict[str, set[bool]] = {name: set() for name in switches}
    for option in (
        "--recursive", "--no-recursive", "--organize", "--no-organize",
        "--no-new-folders", "--new-folders", "--no-cache", "--cache",
    ):  # fmt: skip
        args = vars(parser.parse_args(["assess", "x", option]))
        for name in switches:
            if args[name] is not None:
                seen[name].add(args[name])
    assert all(values == {True, False} for values in seen.values()), seen


def test_cache_option_overrides_the_config_file(folder, use_stub, tmp_path):
    stub = use_stub(StubBackend())
    config = tmp_path / "config.toml"
    config.write_text('model = "m"\nno_cache = true\n')
    command = ["assess", str(folder), "--config", str(config)]
    cli.main(command)
    asked = len(stub.seen)
    cli.main([*command, "--cache"])
    assert len(stub.seen) == asked
    cli.main(command)
    assert len(stub.seen) == 2 * asked


def test_help_does_not_spell_out_the_home_folder():
    assert cli._short_path(Path.home() / ".config" / "pictonym") == "~/.config/pictonym"
    assert cli._short_path(Path("/etc/pictonym")) == "/etc/pictonym"


def test_help_describes_every_option():
    def options(parser):
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for sub in action.choices.values():
                    yield from options(sub)
            elif action.option_strings:
                yield action

    missing = [a.option_strings for a in options(cli.build_parser()) if not a.help]
    assert not missing
    text = " ".join(a.help for a in options(cli.build_parser()))
    assert "hosted service" in text and "higher:" in text
