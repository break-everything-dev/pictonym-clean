"""Anthropic backend: Claude models through the Messages API.

Uses ``POST /v1/messages`` with an image block followed by a text block. No
structured-output feature is relied on: the prompt asks for JSON and
``analysis`` parses it defensively like any other answer. ``check()`` lists
the models once, which costs nothing and catches a missing or wrong key
before the first image.
"""

from __future__ import annotations

import logging

from pictonym.backends.base import BackendError, VisionRequest, clean_text, get_json, post_json

log = logging.getLogger(__name__)

API_VERSION = "2023-06-01"
CHECK_TIMEOUT = 15.0


class AnthropicBackend:
    """Talks to the Anthropic Messages API."""

    name = "anthropic"
    default_url = "https://api.anthropic.com"
    default_model: str | None = "claude-haiku-5-5"
    default_api_key_env: str | None = "ANTHROPIC_API_KEY"
    forwards_to: str | None = None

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

    @property
    def key_missing(self) -> bool:
        """True if :meth:`check` will stop the run before contacting the service."""
        return not self._api_key

    def _headers(self) -> dict[str, str]:
        headers = {"anthropic-version": API_VERSION}
        if self._api_key:
            headers["x-api-key"] = self._api_key
        return headers

    def check(self) -> None:
        """Check that a key is set and accepted (``GET /v1/models``, which costs nothing)."""
        variable = self.api_key_env or "ANTHROPIC_API_KEY"
        if self.key_missing:
            raise BackendError(
                f"no API key: set the environment variable {variable} "
                "(or name another variable with --api-key-env)",
                fatal=True,
            )
        url = f"{self.url}/v1/models"
        try:
            get_json(url, headers=self._headers(), timeout=CHECK_TIMEOUT, secrets=(self._api_key,))
        except BackendError as exc:
            if exc.status in (401, 403):
                raise BackendError(
                    f"the key in {variable} was rejected ({exc}); check it or set another one",
                    status=exc.status,
                    fatal=True,
                ) from None
            if exc.status is None:
                raise BackendError(f"cannot reach {self.url} ({exc}); check --url", fatal=True) from None
            # Anything else (a proxy without a model list, say) is not a reason to stop yet.
            log.warning("could not check the API key at %s: %s", url, exc)

    def generate(self, req: VisionRequest) -> str:
        """Ask the model about one image and return its raw text answer."""
        url = f"{self.url}/v1/messages"
        payload = {
            "model": self.model,
            "max_tokens": req.max_tokens,
            "temperature": req.temperature,
            "system": req.system,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {"type": "base64", "media_type": req.mime, "data": req.image_base64()},
                        },
                        {"type": "text", "text": req.prompt},
                    ],
                }
            ],
        }
        try:
            data = post_json(
                url, payload, headers=self._headers(), timeout=self.timeout, secrets=(self._api_key,)
            )
        except BackendError as exc:
            if exc.status in (401, 403):
                variable = self.api_key_env or "ANTHROPIC_API_KEY"
                raise BackendError(
                    f"the key in {variable} was rejected ({exc})", status=exc.status, fatal=True
                ) from None
            raise
        blocks = data.get("content")
        if not isinstance(blocks, list):
            raise BackendError(f"{url} answered without content")
        text = "".join(
            str(block.get("text", ""))
            for block in blocks
            if isinstance(block, dict) and block.get("type") == "text"
        )
        if data.get("stop_reason") not in (None, "end_turn"):
            log.debug("Anthropic stopped early: stop_reason=%s", clean_text(str(data.get("stop_reason"))))
        return text
