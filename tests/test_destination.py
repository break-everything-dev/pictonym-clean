"""Where images go: what the user is told, when they are asked, and that nothing goes elsewhere."""

from __future__ import annotations

import json
import logging

import pytest
from PIL import Image

from pictonym import cli
from pictonym.backends.anthropic import AnthropicBackend
from pictonym.backends.base import BackendError
from pictonym.config import build_settings
from pictonym.constants import EXIT_ERROR, EXIT_INTERRUPTED, EXIT_OK, EXIT_PARTIAL
from pictonym.destination import announce, must_ask

HOSTED = "https://api.openai.com"


@pytest.fixture
def folder(tmp_path):
    folder = tmp_path / "Wallpapers"
    folder.mkdir()
    for number, colour in enumerate(("red", "blue")):
        Image.new("RGB", (40, 30), colour).save(folder / f"IMG_{number}.jpg")
    return folder


def settings(tmp_path, typed=None, config=None, *, sends_key=False):
    typed = {"folder": tmp_path, "state_dir": tmp_path / "state", "model": "m", **(typed or {})}
    result = build_settings("assess", typed, config or {})
    result.sends_key = sends_key
    return result


def said(caplog, settings, count=3, cloud_host=None) -> tuple[str, list[int]]:
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="pictonym"):
        announce(settings, count, cloud_host)
    return "\n".join(r.getMessage() for r in caplog.records), [r.levelno for r in caplog.records]


def test_empty_url_option_is_not_a_typed_address(tmp_path):
    # --url "$UNSET_VARIABLE" falls back to the backend's default, here a hosted service.
    unset = settings(tmp_path, {"backend": "openai", "url": ""})
    assert unset.url == "https://api.openai.com/v1" and must_ask(unset)


def test_local_default_is_announced_quietly_and_never_asked_about(tmp_path, caplog):
    local = settings(tmp_path)
    text, levels = said(caplog, local)
    assert text == "Sending up to 3 image(s) to http://localhost:11434 (this computer)"
    assert levels == [logging.INFO]
    assert not must_ask(local)


def test_hosted_default_address_is_a_warning_with_its_origin(tmp_path, caplog):
    forgot_url = settings(tmp_path, {"backend": "openai"})
    text, levels = said(caplog, forgot_url)
    assert HOSTED in text and "not this computer" in text and "up to 3 image(s)" in text
    assert "default address of the openai backend" in text
    assert "no API key ($OPENAI_API_KEY is not set)" in text
    assert levels == [logging.WARNING]  # so -q shows it too
    assert must_ask(forgot_url)


def test_address_from_the_config_file_is_named_as_such(tmp_path, caplog):
    by_url = settings(tmp_path, config={"url": "https://models.example.com/v1", "backend": "openai"})
    assert "(url set in the config file)" in said(caplog, by_url)[0]
    by_backend = settings(tmp_path, config={"backend": "anthropic"})
    assert "(backend anthropic set in the config file)" in said(caplog, by_backend)[0]
    assert must_ask(by_url) and must_ask(by_backend)


def test_no_question_for_a_typed_address_or_with_yes(tmp_path, caplog):
    typed = settings(tmp_path, {"backend": "openai", "url": "https://models.example.com/v1"})
    text, _levels = said(caplog, typed)
    assert "https://models.example.com" in text and "config file" not in text
    assert not must_ask(typed)
    assert not must_ask(settings(tmp_path, {"backend": "anthropic", "yes": True}))


def test_key_is_mentioned_by_variable_name(tmp_path, caplog):
    text, _levels = said(caplog, settings(tmp_path, {"backend": "anthropic"}, sends_key=True))
    assert "the API key in $ANTHROPIC_API_KEY goes along" in text


def test_unencrypted_connection_to_another_computer_is_a_warning(tmp_path, caplog):
    remote = {"backend": "openai", "url": "http://192.0.2.7:8080/v1"}
    text, levels = said(caplog, settings(tmp_path, remote, sends_key=True))
    assert "http://192.0.2.7:8080 is not encrypted" in text and "images and the API key" in text
    assert levels == [logging.WARNING, logging.WARNING]
    assert "API key;" not in said(caplog, settings(tmp_path, remote))[0].splitlines()[1]
    local = {"backend": "openai", "url": "http://localhost:8080/v1"}
    assert "not encrypted" not in said(caplog, settings(tmp_path, local, sends_key=True))[0]


def test_cloud_model_on_a_local_server_is_announced_and_asked_about(tmp_path, caplog):
    cloud = settings(tmp_path, {"model": "gemma4:cloud", "url": "http://localhost:11434"})
    text, levels = said(caplog, cloud, cloud_host="https://ollama.com:443")
    assert "gemma4:cloud is a cloud model" in text and "https://ollama.com" in text
    assert levels == [logging.WARNING]
    assert must_ask(cloud, "https://ollama.com:443")


# --------------------------------------------------------------------------- in assess


class Stub:
    """A backend that records whether the server was contacted, and how many images it got."""

    name = "stub"
    key_missing = False

    def __init__(self, forwards_to: str | None = None, error: BackendError | None = None) -> None:
        self.forwards_to = forwards_to
        self.error = error
        self.checked = False
        self.images = 0

    def check(self) -> None:
        self.checked = True

    def generate(self, req) -> str:
        self.images += 1
        if self.error:
            raise self.error
        return json.dumps({"description": "d", "candidates": [{"name": f"name {self.images}", "score": 80}]})


def run(folder, stub, answer=None, *, terminal=True, **typed):
    values = {"folder": folder, "state_dir": folder / ".pictonym", "model": "m", **typed}
    questions = []

    def reply(question):
        questions.append(question)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    code = cli.run_assess(build_settings("assess", values, {}), stub, input_fn=reply, can_ask=terminal)
    return code, questions


def test_no_means_nothing_is_sent_and_nothing_is_left_behind(folder, capsys):
    stub = Stub()
    code, questions = run(folder, stub, "n", backend="openai")
    assert code == EXIT_ERROR and len(questions) == 1  # `assess && rename` stops here
    assert not stub.checked and not stub.images
    assert not (folder / ".pictonym").exists()
    assert "no image was sent" in capsys.readouterr().err
    code, _questions = run(folder, stub, KeyboardInterrupt(), backend="openai")
    assert code == EXIT_INTERRUPTED and not stub.checked


def test_yes_sends(folder):
    stub = Stub()
    code, questions = run(folder, stub, "y", backend="openai")
    assert code == EXIT_OK and len(questions) == 1
    assert stub.images == 2


@pytest.mark.parametrize(
    "options",
    [
        {},  # this computer
        {"backend": "openai", "url": "https://models.example.com/v1"},  # address typed
        {"backend": "openai", "yes": True},
        {"backend": "openai", "terminal": False},  # scripts and scheduled jobs keep working
    ],
)
def test_not_asked(folder, options):
    stub = Stub()
    code, questions = run(folder, stub, AssertionError("must not ask"), **options)
    assert code == EXIT_OK and not questions and stub.images == 2


def test_missing_key_is_reported_instead_of_asking(folder, capsys):
    service = AnthropicBackend(url="https://api.anthropic.com", model="m", api_key_env="ANTHROPIC_API_KEY")
    code, questions = run(folder, service, AssertionError("must not ask"), backend="anthropic")
    assert code == EXIT_ERROR and not questions


def test_cloud_model_asks_after_the_check_and_before_any_image(folder, capsys):
    stub = Stub(forwards_to="https://ollama.com:443")
    code, questions = run(folder, stub, "n", url="http://localhost:11434")
    assert code == EXIT_ERROR and len(questions) == 1
    assert stub.checked and not stub.images


def test_quiet_still_shows_the_destination(folder, monkeypatch, capsys):
    monkeypatch.setattr(cli, "create_backend", lambda *args, **kwargs: Stub())
    monkeypatch.setenv("OPENAI_API_KEY", "test-secret-value-123")
    assert cli.main(["assess", str(folder), "-q", "--backend", "openai", "--model", "m"]) == EXIT_OK
    err = capsys.readouterr().err
    assert HOSTED in err and "$OPENAI_API_KEY goes along" in err
    logs = "".join(p.read_text(encoding="utf-8") for p in (folder / ".pictonym" / "logs").iterdir())
    assert HOSTED in logs and "test-secret-value-123" not in err + logs


def test_url_login_never_reaches_screen_log_or_plan(folder, monkeypatch, capsys):
    failing = Stub(error=BackendError("http://me:hunter2@localhost:1/api answered 400"))
    monkeypatch.setattr(cli, "create_backend", lambda *args, **kwargs: failing)
    url = "http://me:hunter2@localhost:1"
    assert cli.main(["assess", str(folder), "-v", "--url", url, "--model", "m"]) == EXIT_PARTIAL
    captured = capsys.readouterr()
    written = "".join(p.read_text(encoding="utf-8") for p in (folder / ".pictonym").rglob("*") if p.is_file())
    assert "localhost:1" in written
    assert "hunter2" not in captured.out + captured.err + written
