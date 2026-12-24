"""Ollama backend: a local model served by ``ollama serve``.

Uses ``POST /api/chat`` with the image in the user message's ``images``
list, the answer schema as ``format`` (structured output) and ``think: false``
so thinking models answer straight away. Older servers that reject ``think``
are retried once without it, and the field is then left out for the rest of
the run.

Ollama can also run *cloud* models: the local server then passes every
request on to Ollama's own service. :meth:`OllamaBackend.check` notices that
and sets ``forwards_to``, so ``assess`` can say so before sending an image.
"""

from __future__ import annotations

import difflib
import logging

from pictonym.backends.base import BackendError, VisionRequest, clean_text, get_json, post_json

log = logging.getLogger(__name__)

CHECK_TIMEOUT = 10.0
# Where Ollama runs cloud models, if the server does not say.
CLOUD_HOST = "https://ollama.com"


def with_tag(name: str) -> str:
    """``llava`` -> ``llava:latest``; names that already have a tag are kept.

    The tag is after the last ``/``, so a registry port (``host:5000/llava``)
    is not mistaken for a tag.
    """
    last_part = name.rsplit("/", 1)[-1]
    return name if ":" in last_part else f"{name}:latest"


def is_cloud_model(name: str) -> bool:
    """True for names whose tag marks a model that runs on Ollama's servers.

    >>> [is_cloud_model(n) for n in ("gemma4:cloud", "gemma4:31b-cloud", "gemma4:31b", "my-cloud-model")]
    [True, True, False, False]
    """
    tag = with_tag(name).rsplit(":", 1)[-1].lower()
    return tag == "cloud" or tag.endswith("-cloud")


def similar_models(wanted: str, installed: list[str]) -> list[str]:
    """Installed models the user probably meant: names that start with ``wanted``, else close spellings.

    >>> similar_models("qwen3-vl:2b", ["llava:latest", "qwen3-vl:2b-instruct"])
    ['qwen3-vl:2b-instruct']
    >>> similar_models("lava", ["llava:latest", "qwen3-vl:2b-instruct"])
    ['llava:latest']
    """
    starting = [name for name in installed if name.startswith(wanted)]
    if starting:
        return starting[:3]
    by_full_name = difflib.get_close_matches(wanted, installed, n=3, cutoff=0.6)
    if by_full_name:
        return by_full_name
    # Compare without tags too: "lava" vs "llava:latest".
    bare = {name.split(":")[0]: name for name in installed}
    close = difflib.get_close_matches(wanted.split(":")[0], list(bare), n=3, cutoff=0.6)
    return [bare[name] for name in close]


class OllamaBackend:
    """Talks to an Ollama server's native API."""

    name = "ollama"
    default_url = "http://localhost:11434"
    default_model: str | None = None  # the user must choose a model they have pulled
    default_api_key_env: str | None = None
    key_missing = False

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
        self._send_think = True
        self.forwards_to: str | None = None  # set by check() for cloud models

    def _headers(self) -> dict[str, str]:
        # Plain Ollama needs no key; one is sent only if configured (e.g. behind a proxy).
        if self._api_key:
            return {"Authorization": f"Bearer {self._api_key}"}
        return {}

    def list_models(self, *, attempts: int = 3) -> list[dict]:
        """The models the server has pulled (entries of ``GET /api/tags``)."""
        try:
            data = get_json(
                f"{self.url}/api/tags",
                headers=self._headers(),
                timeout=CHECK_TIMEOUT,
                secrets=(self._api_key,),
                attempts=attempts,
            )
        except BackendError as exc:
            if exc.status is None:
                message = f"cannot reach Ollama at {self.url}: is it running? Use --url for another address"
            else:
                message = f"Ollama at {self.url} did not list its models ({exc})"
            raise BackendError(message, status=exc.status, fatal=True) from None
        return [entry for entry in data.get("models") or [] if isinstance(entry, dict)]

    def check(self) -> None:
        """Check that the server answers, the model is pulled and (if the server says) sees images."""
        installed = sorted({str(entry.get("name") or entry.get("model")) for entry in self.list_models()})
        if with_tag(self.model) not in {with_tag(name) for name in installed}:
            hint = similar_models(self.model, installed)
            did_you_mean = f"did you mean {' or '.join(hint)}? Otherwise " if hint else ""
            raise BackendError(
                f"model {self.model} is not pulled; {did_you_mean}run `ollama pull {self.model}`", fatal=True
            )
        details = self._show()
        remote_host = details.get("remote_host")
        if remote_host or is_cloud_model(self.model):
            self.forwards_to = str(remote_host or CLOUD_HOST)
        listed = details.get("capabilities")
        capabilities = [str(c) for c in listed] if isinstance(listed, list) else []
        if capabilities and "vision" not in capabilities:
            raise BackendError(
                f"model {self.model} does not accept images; choose a vision model", fatal=True
            )
        log.debug("Ollama at %s has %s (capabilities: %s)", self.url, self.model, capabilities or "unknown")

    def _show(self) -> dict:
        """What the server knows about the model (``POST /api/show``); empty if it does not say."""
        try:
            return post_json(
                f"{self.url}/api/show",
                {"model": self.model},
                headers=self._headers(),
                timeout=CHECK_TIMEOUT,
                secrets=(self._api_key,),
                attempts=1,
            )
        except BackendError as exc:
            log.warning("cannot tell whether %s runs on this server or elsewhere: %s", self.model, exc)
            return {}

    def _payload(self, req: VisionRequest) -> dict:
        payload: dict = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": req.system},
                {"role": "user", "content": req.prompt, "images": [req.image_base64()]},
            ],
            "stream": False,
            "options": {"temperature": req.temperature, "num_predict": req.max_tokens},
        }
        if req.schema is not None:
            payload["format"] = req.schema
        if self._send_think:
            payload["think"] = False
        return payload

    def generate(self, req: VisionRequest) -> str:
        """Ask the model about one image and return its raw text answer."""
        url = f"{self.url}/api/chat"
        try:
            data = post_json(
                url,
                self._payload(req),
                headers=self._headers(),
                timeout=self.timeout,
                secrets=(self._api_key,),
            )
        except BackendError as exc:
            if exc.status == 404:
                raise BackendError(
                    f"model {self.model} not found at {self.url}; run `ollama pull {self.model}`",
                    status=404,
                    fatal=True,
                ) from None
            # The model's own name may contain "think"; only the rest of the message counts.
            about_think = "think" in str(exc).replace(self.model, "").lower()
            if not (self._send_think and exc.status == 400 and about_think):
                raise
            log.info("Ollama rejected the 'think' option; retrying without it for the rest of the run")
            self._send_think = False
            data = post_json(
                url,
                self._payload(req),
                headers=self._headers(),
                timeout=self.timeout,
                secrets=(self._api_key,),
            )
        message = data.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("content"), str):
            raise BackendError(f"{url} answered without a message")
        if data.get("done_reason") not in (None, "stop"):
            log.debug("Ollama stopped early: done_reason=%s", clean_text(str(data.get("done_reason"))))
        return message["content"]
