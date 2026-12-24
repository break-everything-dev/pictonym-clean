"""Where images go: saying so before they are sent, and asking when that is needed.

``assess`` is the only command that uses the network. By default it talks to
a model on this computer; with another ``--url``, a hosted backend or an
Ollama cloud model, the images leave it. :func:`announce` says which of the
two it is before the first image (or API key) is sent, also with ``-q``.
:func:`must_ask` decides whether to ask first: yes, when the images leave this
computer and the user did not type the address on the command line.
"""

from __future__ import annotations

import logging
from urllib.parse import urlsplit

from pictonym.config import Settings
from pictonym.urls import address_of, is_this_computer

log = logging.getLogger(__name__)


def must_ask(settings: Settings, cloud_host: str | None = None) -> bool:
    """Should the user confirm before images are sent?

    Yes, if they leave this computer and the user has not typed the address
    (``--url``) on this command line: it may come from a config file, or be a
    hosted service's default when ``--url`` was forgotten. ``--yes`` skips
    the question.
    """
    if settings.yes:
        return False
    if cloud_host:
        return True
    return not is_this_computer(settings.url or "") and not settings.url_typed


def announce(settings: Settings, count: int, cloud_host: str | None = None) -> None:
    """Say where up to ``count`` images are about to be sent, and whether an API key goes along.

    A destination other than this computer is a warning, so ``-q`` shows it
    too. ``cloud_host`` is where a local Ollama forwards a cloud model's
    requests; that is announced separately, once the server has told us.
    """
    if cloud_host:
        log.warning(
            "%s is a cloud model: Ollama passes up to %d image(s) on to %s, which is not this computer",
            settings.model,
            count,
            address_of(cloud_host),
        )
        return

    url = settings.url or ""
    if settings.sends_key:
        key = f"; the API key in ${settings.api_key_env} goes along"
    elif settings.api_key_env:
        key = f"; no API key (${settings.api_key_env} is not set)"
    else:
        key = ""

    if is_this_computer(url):
        log.info("Sending up to %d image(s) to %s (this computer)%s", count, address_of(url), key)
        return
    log.warning(
        "sending up to %d image(s) to %s, which is not this computer%s%s",
        count,
        address_of(url),
        _origin(settings),
        key,
    )
    if urlsplit(url).scheme != "https":
        log.warning(
            "%s is not encrypted: others on the network can read the images%s; use an https:// address "
            "if the server has one",
            address_of(url),
            " and the API key" if settings.sends_key else "",
        )


def _origin(settings: Settings) -> str:
    """Where the address came from, when the user did not type it."""
    if settings.url_typed:
        return ""
    if "url" in settings.from_config:
        return " (url set in the config file)"
    if "backend" in settings.from_config:
        return f" (backend {settings.backend} set in the config file)"
    return f" (the default address of the {settings.backend} backend; --url sets another one)"
