"""OpenAI-compatible backend: the OpenAI API and local servers that copy it.

Works with any server that implements ``POST /chat/completions`` with image
content parts (llama.cpp's server, LM Studio, vLLM, hosted APIs). The answer
schema is sent as ``response_format`` (``json_schema``).

Servers differ in which request fields they accept. When a server answers 400
and its message names a field we sent, the request is retried once with that
field adjusted, and the adjustment is kept for the rest of the run:

* ``response_format`` / ``json_schema`` unsupported -> left out (the prompt
  still asks for JSON);
* ``max_tokens`` unsupported (newer hosted models) -> ``max_completion_tokens``;
* ``temperature`` unsupported (reasoning models) -> left out.
"""

from __future__ import annotations

import logging
import threading

from pictonym.backends.base import BackendError, VisionRequest, clean_text, get_json, post_json
from pictonym.backends.ollama import CLOUD_HOST, is_cloud_model
from pictonym.urls import is_this_computer

log = logging.getLogger(__name__)

CHECK_TIMEOUT = 15.0


class OpenAIBackend:
    """Talks to any server with an OpenAI-style chat completions API."""

    name = "openai"
    default_url = "https://api.openai.com/v1"
    default_model: str | None = None  # model names differ per server, so the user chooses
    default_api_key_env: str | None = "OPENAI_API_KEY"
    forwards_to: str | None = None
    key_missing = False  # local servers need none, so a missing key is not known to be a problem

    def __init__(
        self,
        *,
        url: str,
        model: str,
        api_key: str | None = None,
        api_key_env: str | None = None,
        timeout: float = 300.0,
    ) -> None:
        self.url = url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self._api_key = api_key or None
        self.api_key_env = api_key_env
        if is_this_computer(url) and is_cloud_model(model):  # Ollama's OpenAI-style address
            self.forwards_to = CLOUD_HOST
        # Request fields this server turned out not to accept (see module docstring).
        self._use_response_format = True
        self._use_max_completion_tokens = False
        self._use_temperature = True
        self._lock = threading.Lock()

    def _headers(self) -> dict[str, str]:
        if self._api_key:
            return {"Authorization": f"Bearer {self._api_key}"}
        return {}

    def _key_problem(self, error: BackendError) -> BackendError:
        """A fatal error for a 401/403 that says what to do about the key."""
        variable = self.api_key_env or "the key variable"
        if self._api_key:
            message = f"the key in {variable} was rejected ({error}); check it or set another one"
        else:
            message = (
                f"the server needs an API key ({error}); set {variable} "
                "(or name another variable with --api-key-env)"
            )
        return BackendError(message, status=error.status, fatal=True)

    def check(self) -> None:
        """Check that the server answers. A 404 is fine: some servers have no model list."""
        url = f"{self.url}/models"
        try:
            data = get_json(url, headers=self._headers(), timeout=CHECK_TIMEOUT, secrets=(self._api_key,))
        except BackendError as exc:
            if exc.status == 404:
                log.debug("%s has no model list (404); skipping the model check", url)
                return
            if exc.status in (401, 403):
                raise self._key_problem(exc) from None
            if exc.status is None:
                raise BackendError(f"cannot reach {self.url} ({exc}); check --url", fatal=True) from None
            raise BackendError(f"cannot use {self.url} ({exc})", status=exc.status, fatal=True) from None
        ids = {str(m.get("id")) for m in data.get("data") or [] if isinstance(m, dict)}
        if ids and self.model not in ids:
            log.warning("%s does not list model %s; trying it anyway", self.url, self.model)

    def _payload(self, req: VisionRequest) -> dict:
        data_url = f"data:{req.mime};base64,{req.image_base64()}"
        payload: dict = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": req.system},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": req.prompt},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                },
            ],
        }
        if self._use_max_completion_tokens:
            payload["max_completion_tokens"] = req.max_tokens
        else:
            payload["max_tokens"] = req.max_tokens
        if self._use_temperature:
            payload["temperature"] = req.temperature
        if req.schema is not None and self._use_response_format:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "image_names", "schema": req.schema, "strict": True},
            }
        return payload

    def _adjust_for(self, error: BackendError, payload: dict) -> bool:
        """Drop or rename the field a 400 complains about. Returns False if nothing applies."""
        message = str(error).lower()
        with self._lock:
            if "response_format" in payload and ("response_format" in message or "json_schema" in message):
                self._use_response_format = False
                log.info("%s does not accept response_format; asking for JSON in the prompt only", self.url)
                return True
            if "max_tokens" in payload and "max_tokens" in message:
                self._use_max_completion_tokens = True
                log.info("%s does not accept max_tokens; using max_completion_tokens", self.url)
                return True
            if "temperature" in payload and "temperature" in message:
                self._use_temperature = False
                log.info("%s does not accept temperature; using the model's default", self.url)
                return True
        return False

    def generate(self, req: VisionRequest) -> str:
        """Ask the model about one image and return its raw text answer."""
        url = f"{self.url}/chat/completions"
        # One retry per field we might have to adjust, plus the first try.
        for _ in range(4):
            payload = self._payload(req)
            try:
                data = post_json(
                    url, payload, headers=self._headers(), timeout=self.timeout, secrets=(self._api_key,)
                )
                break
            except BackendError as exc:
                if exc.status in (401, 403):
                    raise self._key_problem(exc) from None
                if exc.status != 400 or not self._adjust_for(exc, payload):
                    raise
        else:
            raise BackendError(f"{url} kept rejecting the request")
        return _answer_text(data, url)


def _answer_text(data: dict, url: str) -> str:
    """The text of the first choice. An empty answer is returned as "" (the parser reports it)."""
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise BackendError(f"{url} answered without choices")
    choice = choices[0]
    message = choice.get("message") or {}
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):  # some servers return content parts
        content = "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    if not isinstance(content, str) or not content.strip():
        log.debug("empty answer (finish_reason=%s)", clean_text(str(choice.get("finish_reason"))))
        return ""
    return content
