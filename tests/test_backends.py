"""Backends against a local ``http.server`` stub that records every request (no network)."""

from __future__ import annotations

import base64
import json
import logging
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from pictonym.backends import BACKENDS, BackendError, VisionRequest, base, create_backend, model_key
from pictonym.backends.anthropic import AnthropicBackend
from pictonym.backends.ollama import OllamaBackend, similar_models, with_tag
from pictonym.backends.openai_compat import OpenAIBackend

SECRET = "test-secret-value-123"
IMAGE = b"\xff\xd8 not really a jpeg but fine for the stub \xff\xd9" * 20
IMAGE_B64 = base64.b64encode(IMAGE).decode("ascii")
SCHEMA = {"type": "object", "properties": {"candidates": {"type": "array"}}, "required": ["candidates"]}


class Reply:
    """One scripted answer: status, JSON (or text) body, extra headers, optional delay."""

    def __init__(self, status: int = 200, body: Any = None, headers: dict | None = None, delay: float = 0.0):
        self.status = status
        self.body = {} if body is None else body
        self.headers = headers or {}
        self.delay = delay


class StubServer:
    """A tiny HTTP server in a thread. Replies are scripted per path; requests are recorded."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.scripts: dict[str, list[Reply]] = {}
        self.defaults: dict[str, Reply] = {}
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw) if raw else None
                stub.requests.append(
                    {"method": self.command, "path": self.path, "headers": dict(self.headers), "body": body}
                )
                queue = stub.scripts.get(self.path)
                reply = (
                    queue.pop(0) if queue else stub.defaults.get(self.path, Reply(404, {"error": "no route"}))
                )
                if reply.delay:
                    time.sleep(reply.delay)
                data = reply.body if isinstance(reply.body, bytes) else json.dumps(reply.body).encode()
                try:
                    self.send_response(reply.status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    for key, value in reply.headers.items():
                        self.send_header(key, value)
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # the client gave up (timeout tests)

            do_GET = _handle
            do_POST = _handle

            def log_message(self, *args: Any) -> None:  # keep test output quiet
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        self.thread.start()

    def script(self, path: str, *replies: Reply) -> None:
        self.scripts.setdefault(path, []).extend(replies)

    def default(self, path: str, reply: Reply) -> None:
        self.defaults[path] = reply

    def to(self, path: str) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["path"] == path]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch):
    # Never route the local stub through a proxy configured in the environment.
    for var in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    server = StubServer()
    yield server
    server.close()


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record backoff waits instead of sleeping."""
    recorded: list[float] = []
    monkeypatch.setattr(base, "_wait", recorded.append)
    return recorded


def request(**overrides: Any) -> VisionRequest:
    values: dict[str, Any] = {
        "system": "system text",
        "prompt": "naming text",
        "image": IMAGE,
        "mime": "image/jpeg",
        "schema": SCHEMA,
        "temperature": 0.2,
        "max_tokens": 600,
    }
    values.update(overrides)
    return VisionRequest(**values)


def ollama_reply(content: str = '{"candidates": []}') -> Reply:
    return Reply(200, {"model": "m", "message": {"role": "assistant", "content": content}, "done": True})


def openai_reply(content: str = '{"candidates": []}') -> Reply:
    return Reply(
        200, {"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}]}
    )


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# --------------------------------------------------------------------------- registry and request


def test_registry_and_factory():
    assert set(BACKENDS) == {"ollama", "openai", "anthropic"}
    backend = create_backend(
        "openai", url="http://x/v1/", model="m", api_key=None, api_key_env=None, timeout=5
    )
    assert isinstance(backend, OpenAIBackend)
    assert backend.url == "http://x/v1"


def test_vision_request_repr_hides_image():
    assert IMAGE_B64[:20] not in repr(request())
    assert "image=" not in repr(request())


# --------------------------------------------------------------------------- shared retries


def test_retries_on_500_then_succeeds(stub, waits):
    stub.script("/api/chat", Reply(500, {"error": "boom"}), Reply(500, {"error": "boom"}), ollama_reply("ok"))
    backend = OllamaBackend(url=stub.url, model="m")
    assert backend.generate(request()) == "ok"
    assert len(stub.to("/api/chat")) == 3
    assert waits == [1.0, 2.0]


def test_retries_on_429_and_honours_retry_after(stub, waits):
    stub.script(
        "/api/chat", Reply(429, {"error": "slow down"}, headers={"Retry-After": "5"}), ollama_reply("ok")
    )
    assert OllamaBackend(url=stub.url, model="m").generate(request()) == "ok"
    assert waits == [5.0]


def test_gives_up_after_three_attempts(stub, waits):
    stub.default("/api/chat", Reply(503, {"error": "overloaded"}))
    with pytest.raises(BackendError) as info:
        OllamaBackend(url=stub.url, model="m").generate(request())
    assert len(stub.to("/api/chat")) == 3
    assert info.value.status == 503
    assert not info.value.fatal
    assert "overloaded" in str(info.value)


def test_no_retry_on_400(stub, waits):
    stub.script("/api/chat", Reply(400, {"error": "image too large for this model"}))
    with pytest.raises(BackendError) as info:
        OllamaBackend(url=stub.url, model="m").generate(request())
    assert len(stub.to("/api/chat")) == 1
    assert waits == []
    assert info.value.status == 400 and not info.value.fatal
    assert "image too large for this model" in str(info.value)


def test_read_timeout_is_not_retried(stub, waits):
    stub.default("/api/chat", Reply(200, {}, delay=1.0))
    backend = OllamaBackend(url=stub.url, model="m", timeout=0.2)
    with pytest.raises(BackendError) as info:
        backend.generate(request())
    assert "timed out after 0.2 s" in str(info.value) and "--timeout" in str(info.value)
    assert not info.value.fatal
    assert len(stub.to("/api/chat")) == 1 and waits == []


def test_unreachable_server_is_fatal(waits):
    backend = OllamaBackend(url=f"http://127.0.0.1:{free_port()}", model="m")
    with pytest.raises(BackendError) as info:
        backend.generate(request())
    assert info.value.fatal
    assert info.value.status is None


def test_error_messages_are_trimmed_and_redacted():
    text = f"key {SECRET} and data {IMAGE_B64}"
    cleaned = base.redact(text, (SECRET,))
    assert SECRET not in cleaned and IMAGE_B64[:40] not in cleaned
    assert "<redacted>" in cleaned and "<data>" in cleaned


def test_a_key_echoed_cut_short_is_redacted_too():
    assert SECRET[:8] not in base.redact(f"bad key: {SECRET[:13]}...", (SECRET,))


def test_key_at_the_trimming_point_does_not_leak(stub, waits):
    # The key straddles the 300-character cut: redacting after trimming would leave its start.
    message = "x" * (base.MAX_ERROR_LENGTH - 10) + " " + SECRET
    stub.script("/v1/chat/completions", Reply(400, {"error": {"message": message}}))
    with pytest.raises(BackendError) as info:
        OpenAIBackend(url=stub.url + "/v1", model="m", api_key=SECRET).generate(request())
    assert SECRET[:6] not in str(info.value)
    assert len(str(info.value)) < base.MAX_ERROR_LENGTH + 100


# --------------------------------------------------------------------------- ollama


def test_ollama_request_shape(stub):
    stub.script("/api/chat", ollama_reply('{"x": 1}'))
    answer = OllamaBackend(url=stub.url + "/", model="llava:7b").generate(request())
    assert answer == '{"x": 1}'
    sent = stub.to("/api/chat")[0]
    body = sent["body"]
    assert body["model"] == "llava:7b"
    assert body["stream"] is False
    assert body["think"] is False
    assert body["format"] == SCHEMA
    assert body["options"] == {"temperature": 0.2, "num_predict": 600}
    system, user = body["messages"]
    assert system == {"role": "system", "content": "system text"}
    assert user["role"] == "user" and user["content"] == "naming text"
    assert user["images"] == [IMAGE_B64]
    assert "Authorization" not in sent["headers"]


def test_ollama_think_fallback_is_remembered(stub, caplog):
    stub.script(
        "/api/chat",
        Reply(400, {"error": 'json: unknown field "think"'}),
        ollama_reply("first"),
        ollama_reply("second"),
    )
    backend = OllamaBackend(url=stub.url, model="m")
    with caplog.at_level(logging.INFO, logger="pictonym"):
        assert backend.generate(request()) == "first"
        assert backend.generate(request()) == "second"
    bodies = [r["body"] for r in stub.to("/api/chat")]
    assert "think" in bodies[0]
    assert "think" not in bodies[1] and "think" not in bodies[2]
    assert "without it" in caplog.text


def test_ollama_think_fallback_ignores_model_name(stub):
    stub.script("/api/chat", Reply(400, {"error": '"deep-think" does not support chat'}))
    with pytest.raises(BackendError):
        OllamaBackend(url=stub.url, model="deep-think").generate(request())
    assert len(stub.to("/api/chat")) == 1


def test_ollama_unknown_model_in_chat_is_fatal(stub):
    stub.script("/api/chat", Reply(404, {"error": "model 'nope' not found"}))
    with pytest.raises(BackendError) as info:
        OllamaBackend(url=stub.url, model="nope").generate(request())
    assert info.value.fatal
    assert "ollama pull nope" in str(info.value)


@pytest.mark.parametrize(
    ("listed", "wanted"),
    [
        ("llava:latest", "llava"),
        ("llava", "llava:latest"),
        ("llava:latest", "llava:latest"),
        ("q:7b", "q:7b"),
    ],
)
def test_ollama_check_accepts_latest_tag(stub, listed, wanted):
    stub.default("/api/tags", Reply(200, {"models": [{"name": listed, "model": listed}]}))
    stub.default("/api/show", Reply(200, {"capabilities": ["completion", "vision"]}))
    OllamaBackend(url=stub.url, model=wanted).check()


def test_with_tag_keeps_registry_ports():
    assert with_tag("host:5000/llava") == "host:5000/llava:latest"
    assert with_tag("host:5000/llava:13b") == "host:5000/llava:13b"


def test_ollama_check_model_not_pulled(stub):
    stub.default("/api/tags", Reply(200, {"models": [{"name": "other:latest", "model": "other:latest"}]}))
    with pytest.raises(BackendError) as info:
        OllamaBackend(url=stub.url, model="llava:7b").check()
    assert info.value.fatal
    assert "is not pulled; run `ollama pull llava:7b`" in str(info.value)


def test_ollama_check_suggests_an_installed_model(stub):
    installed = [{"name": "qwen3-vl:2b-instruct"}, {"name": "llava:latest"}]
    stub.default("/api/tags", Reply(200, {"models": installed}))
    with pytest.raises(BackendError) as info:
        OllamaBackend(url=stub.url, model="qwen3-vl:2b").check()
    assert "did you mean qwen3-vl:2b-instruct?" in str(info.value)
    assert similar_models("lava", ["llava:latest"]) == ["llava:latest"]
    assert similar_models("something-else", ["llava:latest"]) == []


def test_model_key_merges_ollama_tags():
    assert model_key("ollama", "m") == model_key("ollama", "m:latest") == "m:latest"
    assert model_key("openai", "m") == "m"


def test_ollama_check_rejects_text_only_model(stub):
    stub.default("/api/tags", Reply(200, {"models": [{"name": "textonly:latest"}]}))
    stub.default("/api/show", Reply(200, {"capabilities": ["completion"]}))
    with pytest.raises(BackendError, match="does not accept images"):
        OllamaBackend(url=stub.url, model="textonly").check()


def test_ollama_check_without_show_endpoint_still_passes(stub):
    stub.default("/api/tags", Reply(200, {"models": [{"name": "m:latest"}]}))
    OllamaBackend(url=stub.url, model="m").check()  # /api/show answers 404 here


def test_ollama_check_unreachable(waits):
    url = f"http://127.0.0.1:{free_port()}"
    with pytest.raises(BackendError) as info:
        OllamaBackend(url=url, model="m").check()
    assert info.value.fatal
    assert f"cannot reach Ollama at {url}: is it running? Use --url" in str(info.value)


# --------------------------------------------------------------------------- openai


def test_openai_request_shape_without_key(stub):
    stub.script("/v1/chat/completions", openai_reply("answer"))
    backend = OpenAIBackend(url=stub.url + "/v1", model="gpt-x", api_key_env="OPENAI_API_KEY")
    assert backend.generate(request()) == "answer"
    sent = stub.to("/v1/chat/completions")[0]
    assert "Authorization" not in sent["headers"]
    body = sent["body"]
    assert body["model"] == "gpt-x"
    assert body["max_tokens"] == 600 and body["temperature"] == 0.2
    assert body["messages"][0] == {"role": "system", "content": "system text"}
    text_part, image_part = body["messages"][1]["content"]
    assert text_part == {"type": "text", "text": "naming text"}
    assert image_part == {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{IMAGE_B64}"}}
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["schema"] == SCHEMA


def test_openai_sends_bearer_only_with_key(stub):
    stub.script("/v1/chat/completions", openai_reply())
    OpenAIBackend(url=stub.url + "/v1", model="m", api_key=SECRET).generate(request())
    assert stub.to("/v1/chat/completions")[0]["headers"]["Authorization"] == f"Bearer {SECRET}"


def test_openai_response_format_fallback_is_remembered(stub):
    stub.script(
        "/v1/chat/completions",
        Reply(400, {"error": {"message": "response_format json_schema is not supported"}}),
        openai_reply("one"),
        openai_reply("two"),
    )
    backend = OpenAIBackend(url=stub.url + "/v1", model="m")
    assert backend.generate(request()) == "one"
    assert backend.generate(request()) == "two"
    bodies = [r["body"] for r in stub.to("/v1/chat/completions")]
    assert len(bodies) == 3  # exactly one rejected request in the run
    assert "response_format" in bodies[0]
    assert "response_format" not in bodies[1] and "response_format" not in bodies[2]


def test_openai_max_tokens_and_temperature_fallbacks(stub):
    stub.script(
        "/v1/chat/completions",
        Reply(
            400, {"error": {"message": "Unsupported parameter: 'max_tokens'. Use 'max_completion_tokens'."}}
        ),
        Reply(400, {"error": {"message": "Unsupported value: 'temperature' does not support 0.2"}}),
        openai_reply("ok"),
    )
    assert OpenAIBackend(url=stub.url + "/v1", model="m").generate(request()) == "ok"
    last = stub.to("/v1/chat/completions")[-1]["body"]
    assert last["max_completion_tokens"] == 600
    assert "max_tokens" not in last and "temperature" not in last


def test_openai_other_400_is_not_retried(stub):
    stub.script("/v1/chat/completions", Reply(400, {"error": {"message": "bad image"}}))
    with pytest.raises(BackendError, match="bad image"):
        OpenAIBackend(url=stub.url + "/v1", model="m").generate(request())
    assert len(stub.to("/v1/chat/completions")) == 1


def test_openai_empty_answer_returns_empty_text(stub):
    stub.script("/v1/chat/completions", Reply(200, {"choices": [{"message": {"content": None}}]}))
    assert OpenAIBackend(url=stub.url + "/v1", model="m").generate(request()) == ""


def test_openai_check_404_is_not_fatal(stub):
    OpenAIBackend(url=stub.url + "/v1", model="m").check()  # no /v1/models route: 404
    assert len(stub.to("/v1/models")) == 1


def test_openai_check_sends_key_and_catches_rejection(stub):
    stub.default("/v1/models", Reply(401, {"error": {"message": "Incorrect API key"}}))
    backend = OpenAIBackend(url=stub.url + "/v1", model="m", api_key=SECRET, api_key_env="OPENAI_API_KEY")
    with pytest.raises(BackendError) as info:
        backend.check()
    assert stub.to("/v1/models")[0]["headers"]["Authorization"] == f"Bearer {SECRET}"
    assert info.value.fatal
    assert "the key in OPENAI_API_KEY was rejected" in str(info.value)
    assert SECRET not in str(info.value)


def test_openai_check_without_key_says_which_variable(stub):
    stub.default("/v1/models", Reply(401, {"error": {"message": "missing key"}}))
    with pytest.raises(BackendError) as info:
        OpenAIBackend(url=stub.url + "/v1", model="m", api_key_env="MY_KEY").check()
    assert "set MY_KEY" in str(info.value) and "--api-key-env" in str(info.value)


def test_openai_generate_401_is_fatal(stub):
    stub.default("/v1/chat/completions", Reply(401, {"error": {"message": "nope"}}))
    with pytest.raises(BackendError) as info:
        OpenAIBackend(url=stub.url + "/v1", model="m", api_key=SECRET).generate(request())
    assert info.value.fatal
    assert len(stub.to("/v1/chat/completions")) == 1


# --------------------------------------------------------------------------- anthropic


def anthropic_backend(stub: StubServer, key: str | None = SECRET) -> AnthropicBackend:
    return AnthropicBackend(url=stub.url, model="claude-x", api_key=key, api_key_env="ANTHROPIC_API_KEY")


def test_anthropic_request_shape(stub):
    stub.script(
        "/v1/messages",
        Reply(200, {"content": [{"type": "text", "text": '{"a":'}, {"type": "text", "text": " 1}"}]}),
    )
    assert anthropic_backend(stub).generate(request()) == '{"a": 1}'
    sent = stub.to("/v1/messages")[0]
    assert sent["headers"]["x-api-key"] == SECRET
    assert sent["headers"]["anthropic-version"] == "2023-06-01"
    body = sent["body"]
    assert body["model"] == "claude-x" and body["system"] == "system text"
    assert body["max_tokens"] == 600 and body["temperature"] == 0.2
    image_block, text_block = body["messages"][0]["content"]
    assert image_block == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/jpeg", "data": IMAGE_B64},
    }
    assert text_block == {"type": "text", "text": "naming text"}
    assert "response_format" not in body and "format" not in body


def test_anthropic_check_needs_a_key(stub):
    with pytest.raises(BackendError) as info:
        anthropic_backend(stub, key=None).check()
    assert info.value.fatal
    assert "ANTHROPIC_API_KEY" in str(info.value) and "--api-key-env" in str(info.value)
    assert stub.requests == []


def test_anthropic_check_rejected_key(stub):
    stub.default("/v1/models", Reply(401, {"type": "error", "error": {"message": "invalid x-api-key"}}))
    with pytest.raises(BackendError) as info:
        anthropic_backend(stub).check()
    assert info.value.fatal
    assert "the key in ANTHROPIC_API_KEY was rejected" in str(info.value)
    assert stub.to("/v1/models")[0]["headers"]["x-api-key"] == SECRET


def test_anthropic_check_accepts_good_key(stub):
    stub.default("/v1/models", Reply(200, {"data": [{"id": "claude-x"}]}))
    anthropic_backend(stub).check()


# --------------------------------------------------------------------------- secrets


def test_no_key_or_image_data_in_logs(stub, waits, caplog):
    echo = {"error": {"message": f"bad key {SECRET} for image {IMAGE_B64}"}}
    stub.default("/v1/models", Reply(401, echo))
    stub.script("/v1/chat/completions", Reply(500, echo), openai_reply("fine"))
    stub.script("/v1/messages", Reply(400, echo))
    with caplog.at_level(logging.DEBUG):
        openai = OpenAIBackend(url=stub.url + "/v1", model="m", api_key=SECRET, api_key_env="OPENAI_API_KEY")
        with pytest.raises(BackendError) as check_error:
            openai.check()
        assert openai.generate(request()) == "fine"
        with pytest.raises(BackendError) as messages_error:
            anthropic_backend(stub).generate(request())
    everything = caplog.text + str(check_error.value) + str(messages_error.value)
    assert SECRET not in everything
    assert IMAGE_B64[:40] not in everything
    assert "POST" in caplog.text  # requests are logged, just without their bodies


# --------------------------------------------------------------------------- where requests may go


def test_redirect_to_another_host_is_refused(stub):
    elsewhere = StubServer()
    try:
        target = elsewhere.url.replace("127.0.0.1", "localhost") + "/v1/messages"
        stub.default("/v1/messages", Reply(307, {}, headers={"Location": target}))
        backend = AnthropicBackend(url=stub.url, model="m", api_key=SECRET)
        with pytest.raises(BackendError, match="redirects to http://localhost:") as error:
            backend.generate(request())
        assert error.value.fatal and "--url" in str(error.value)
        assert not elsewhere.requests  # neither the key nor the image got there
    finally:
        elsewhere.close()


def test_redirect_on_the_same_host_is_followed(stub):
    stub.default("/v1/messages", Reply(307, {}, headers={"Location": "/v2/messages"}))
    stub.default("/v2/messages", Reply(200, {"content": [{"type": "text", "text": "hello"}]}))
    backend = AnthropicBackend(url=stub.url, model="m", api_key=SECRET)
    assert backend.generate(request()) == "hello"
    assert stub.to("/v2/messages")[0]["body"]["messages"]  # the POST and its body survive


def test_server_on_this_computer_is_never_reached_through_a_proxy(stub, monkeypatch):
    proxy = StubServer()
    try:
        monkeypatch.delenv("NO_PROXY")
        monkeypatch.delenv("no_proxy", raising=False)
        for variable in ("HTTP_PROXY", "http_proxy", "ALL_PROXY"):
            monkeypatch.setenv(variable, proxy.url)
        stub.default("/api/chat", Reply(200, {"message": {"content": "hello"}}))
        for url in (stub.url, stub.url.replace("127.0.0.1", "localhost")):
            assert OllamaBackend(url=url, model="m").generate(request()) == "hello"
        assert not proxy.requests
    finally:
        proxy.close()


def test_url_login_is_not_in_error_messages():
    backend = OllamaBackend(url="http://me:hunter2@127.0.0.1:9", model="m")
    with pytest.raises(BackendError) as error:
        backend.list_models(attempts=1)
    assert "127.0.0.1:9" in str(error.value) and "hunter2" not in str(error.value)


@pytest.mark.parametrize(
    ("model", "details", "expected"),
    [
        ("m", {"capabilities": ["vision"]}, None),
        (
            "m",
            {"capabilities": ["vision"], "remote_host": "https://ollama.com:443"},
            "https://ollama.com:443",
        ),
        ("m:31b-cloud", {}, "https://ollama.com"),
    ],
)
def test_ollama_check_notices_cloud_models(stub, model, details, expected):
    stub.default("/api/tags", Reply(200, {"models": [{"name": with_tag(model)}]}))
    stub.default("/api/show", Reply(200, details))
    backend = OllamaBackend(url=stub.url, model=model)
    backend.check()
    assert backend.forwards_to == expected


def test_openai_style_address_of_a_local_ollama_with_a_cloud_model():
    local, remote = "http://localhost:11434/v1", "https://models.example.com/v1"
    assert OpenAIBackend(url=local, model="x:235b-cloud").forwards_to == "https://ollama.com"
    assert OpenAIBackend(url=local, model="x:235b").forwards_to is None
    assert OpenAIBackend(url=remote, model="x:235b-cloud").forwards_to is None  # announced as remote anyway


def test_ollama_that_cannot_describe_a_model_gets_a_warning(stub, caplog):
    stub.default("/api/tags", Reply(200, {"models": [{"name": "m:latest"}]}))
    stub.default("/api/show", Reply(400, {"error": "no"}))
    OllamaBackend(url=stub.url, model="m").check()
    assert "cannot tell whether m runs on this server" in caplog.text
