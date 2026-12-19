"""Backend registry: maps the ``--backend`` name to its class.

Adding a backend means writing one module with one class (see
``backends/base.py`` for the interface and the class attributes
``default_url``, ``default_model`` and ``default_api_key_env``) and adding one
line to :data:`BACKENDS`.
"""

from __future__ import annotations

from pictonym.backends.anthropic import AnthropicBackend
from pictonym.backends.base import Backend, BackendError, VisionRequest
from pictonym.backends.ollama import OllamaBackend, with_tag
from pictonym.backends.openai_compat import OpenAIBackend

BACKENDS: dict[str, type] = {
    "ollama": OllamaBackend,
    "openai": OpenAIBackend,
    "anthropic": AnthropicBackend,
}

__all__ = ["BACKENDS", "Backend", "BackendError", "VisionRequest", "create_backend", "model_key"]


def create_backend(
    name: str, *, url: str, model: str, api_key: str | None, api_key_env: str | None, timeout: float
) -> Backend:
    """Build the backend called ``name``; raises ``KeyError`` for an unknown name."""
    backend_class = BACKENDS[name]
    return backend_class(url=url, model=model, api_key=api_key, api_key_env=api_key_env, timeout=timeout)


def model_key(backend_name: str, model: str) -> str:
    """The model name as it goes into cache keys, so one model always has one name.

    Ollama treats ``llava`` and ``llava:latest`` as the same model.

    >>> model_key("ollama", "llava"), model_key("ollama", "llava:7b"), model_key("openai", "gpt")
    ('llava:latest', 'llava:7b', 'gpt')
    """
    if backend_name == "ollama":
        return with_tag(model)
    return model
