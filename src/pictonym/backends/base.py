"""What every backend shares: the request shape, the error type and HTTP retries.

A backend turns a :class:`VisionRequest` (prompts plus one prepared image)
into the model's raw text answer. Parsing that answer is not a backend's job;
``analysis`` does it the same way for every backend.

The HTTP helpers here retry connection errors, 429 and 5xx with exponential
backoff, raise :class:`BackendError` for other failures, and never log
request bodies. Every server message is redacted (API keys, base64 data)
before it is shortened, logged or stored.

Images and keys go to the configured host and nowhere else: a redirect to
another host is refused, and a server on this computer is always reached
directly, even if the environment names a proxy.
"""

from __future__ import annotations

import base64
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urljoin, urlsplit

import requests

from pictonym.urls import address_of, hide_url_login, is_this_computer

log = logging.getLogger(__name__)

# Attempts per request, and the first wait between attempts (doubled each time: 1 s, 2 s, 4 s...).
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = 1.0
# Longest wait we accept from a server's Retry-After header.
MAX_RETRY_AFTER = 30.0
# Seconds allowed to open a connection (the read timeout is configurable).
CONNECT_TIMEOUT = 10.0
# Server error messages are cut to this length (after redacting).
MAX_ERROR_LENGTH = 300
# A secret is redacted wherever its first this-many characters appear.
SECRET_PREFIX = 8

# Long runs of base64-looking characters are removed from server messages,
# in case a server echoes part of the request back.
_BASE64_RUN = re.compile(r"[A-Za-z0-9+/=]{80,}")
# "[Errno 111] Connection refused" inside requests' long connection error messages.
_ERRNO_REASON = re.compile(r"\[Errno -?\d+\] ([^'\")\]]+)")


@dataclass
class VisionRequest:
    """One question about one image, in a backend-neutral shape."""

    system: str
    prompt: str
    image: bytes = field(repr=False)  # never shown in logs or reprs
    mime: str
    schema: dict[str, Any] | None = None
    temperature: float = 0.2
    max_tokens: int = 600

    def image_base64(self) -> str:
        """The image as base64 text, as most APIs expect it."""
        return base64.b64encode(self.image).decode("ascii")


class BackendError(Exception):
    """A model request failed.

    ``status`` is the HTTP status, or ``None`` when no answer came back.
    ``fatal`` means every following request would fail the same way (server
    unreachable, key rejected, model missing), so the run should stop instead
    of marking image after image as failed.
    """

    def __init__(self, message: str, *, status: int | None = None, fatal: bool = False) -> None:
        super().__init__(hide_url_login(message))
        self.status = status
        self.fatal = fatal


class Backend(Protocol):
    """The interface every backend class implements.

    ``forwards_to`` is where the server passes requests on to, if that is
    another computer (set by :meth:`check`; only Ollama's cloud models).
    ``key_missing`` means :meth:`check` will stop the run for want of an API
    key, before contacting anything. Both let ``assess`` tell the user the
    truth before an image is sent.
    """

    name: str
    forwards_to: str | None
    key_missing: bool

    def check(self) -> None:
        """Fast reachability/model check; raises :class:`BackendError`."""
        ...

    def generate(self, req: VisionRequest) -> str:
        """Send one request and return the model's raw text answer."""
        ...


def _wait(seconds: float) -> None:
    """Sleep between attempts (a separate function so tests can skip the wait)."""
    time.sleep(seconds)


def redact(text: str, secrets: tuple[str | None, ...] = ()) -> str:
    """Remove secrets and base64 blobs from text that may end up in a log, plan or message.

    A secret is removed wherever its first characters appear, so a server
    that echoes a key back cut short (``sk-test-secr...``) does not leak the
    part it kept either. Always redact *before* shortening text.
    """
    for secret in secrets:
        if not secret:
            continue
        if len(secret) >= SECRET_PREFIX:
            text = re.sub(re.escape(secret[:SECRET_PREFIX]) + r"\S*", "<redacted>", text)
        else:
            text = text.replace(secret, "<redacted>")
    return _BASE64_RUN.sub("<data>", text)


def clean_text(text: str, secrets: tuple[str | None, ...] = ()) -> str:
    """Redact, then put on one line, then shorten: safe to log or store."""
    text = " ".join(redact(text, secrets).split())
    if len(text) > MAX_ERROR_LENGTH:
        text = text[: MAX_ERROR_LENGTH - 3] + "..."
    return text


def error_message(response: requests.Response, secrets: tuple[str | None, ...] = ()) -> str:
    """Pull a short, human-readable, redacted message out of an error response.

    Understands the usual shapes: ``{"error": "..."}`` (Ollama),
    ``{"error": {"message": "..."}}`` (OpenAI, Anthropic), and plain text.
    """
    message = ""
    try:
        data = response.json()
    except ValueError:
        data = None
    if isinstance(data, dict):
        error = data.get("error", data.get("message"))
        if isinstance(error, dict):
            error = error.get("message", error)
        if error:
            message = str(error)
    if not message.strip():
        message = response.text.strip() or response.reason or "no details"
    return clean_text(message, secrets) or "no details"


def _connection_reason(exc: requests.ConnectionError) -> str:
    """The useful part of a connection error ("Connection refused"), not urllib3's whole story."""
    text = str(exc)
    match = _ERRNO_REASON.search(text)
    if match:
        return match.group(1).strip()
    if "RemoteDisconnected" in text or "Connection aborted" in text:
        return "the server closed the connection"
    return text


def _read_timeout(url: str, timeout: float) -> BackendError:
    """The (not retried, not fatal) error for a model that answered too slowly."""
    return BackendError(
        f"timed out after {timeout:g} s waiting for {url}; a slow model may need a longer --timeout"
    )


class _SameHostSession(requests.Session):
    """A session that never follows a redirect to another host, or from https to http.

    The user was told which address the images and the API key go to; a
    redirect must not quietly send them somewhere else.
    """

    def get_redirect_target(self, resp: requests.Response) -> str | None:
        target = super().get_redirect_target(resp)
        if target is None:
            return None
        old, new = urlsplit(resp.url), urlsplit(urljoin(resp.url, target))
        if new.hostname != old.hostname or (old.scheme == "https" and new.scheme != "https"):
            raise BackendError(
                f"{address_of(resp.url)} redirects to {address_of(new.geturl())}; nothing was sent there. "
                "If that is the right server, give its address with --url",
                status=resp.status_code,
                fatal=True,
            )
        return target


def _request(method: str, url: str, **options: Any) -> requests.Response:
    """One HTTP request. A server on this computer is reached directly, never through a proxy."""
    proxies = {"no_proxy": urlsplit(url).hostname} if is_this_computer(url) else None
    with _SameHostSession() as session:
        return session.request(method, url, proxies=proxies, **options)


def _is_retryable(status: int) -> bool:
    return status == 429 or status >= 500


def _retry_after(response: requests.Response) -> float:
    """Seconds the server asked us to wait (0 if it did not say)."""
    value = response.headers.get("Retry-After", "")
    try:
        return min(max(float(value), 0.0), MAX_RETRY_AFTER)
    except ValueError:
        return 0.0


def send(
    method: str,
    url: str,
    *,
    json_body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float,
    secrets: tuple[str | None, ...] = (),
    attempts: int = MAX_ATTEMPTS,
) -> requests.Response:
    """Send one HTTP request with retries and return the successful response.

    Connection errors, 429 and 5xx are retried (up to ``attempts`` tries,
    waiting 1 s, 2 s, ... or longer if the server sends ``Retry-After``).
    A read timeout is *not* retried: the model is just slow, and asking again
    would only pile more work on the server. Any other status of 400 or more
    raises :class:`BackendError` straight away with the server's message.
    401, 403 and 404 are marked fatal, as is a server that cannot be reached
    at all. ``secrets`` are removed from every message.
    """
    last_error: BackendError | None = None
    for attempt in range(1, attempts + 1):
        started = time.monotonic()
        try:
            response = _request(
                method, url, json=json_body, headers=headers, timeout=(CONNECT_TIMEOUT, timeout)
            )
        except requests.ReadTimeout:
            raise _read_timeout(url, timeout) from None
        except requests.ConnectionError as exc:  # includes failing to connect in time
            if "Read timed out" in str(exc):  # a timeout while reading the body comes this way
                raise _read_timeout(url, timeout) from None
            reason = clean_text(_connection_reason(exc), secrets)
            last_error = BackendError(f"cannot reach {url}: {reason}", fatal=True)
            wait = 0.0
        except requests.RequestException as exc:
            raise BackendError(f"request to {url} failed: {clean_text(str(exc), secrets)}") from None
        else:
            elapsed = time.monotonic() - started
            log.debug(
                "%s %s -> %d in %.1f s (attempt %d/%d)",
                method,
                url,
                response.status_code,
                elapsed,
                attempt,
                attempts,
            )
            if response.status_code < 400:
                return response
            message = error_message(response, secrets)
            status = response.status_code
            if not _is_retryable(status):
                fatal = status in (401, 403, 404)
                raise BackendError(f"{url} answered {status}: {message}", status=status, fatal=fatal)
            last_error = BackendError(f"{url} answered {status}: {message}", status=status)
            wait = _retry_after(response)
        if attempt < attempts:
            delay = max(BACKOFF_SECONDS * 2 ** (attempt - 1), wait)
            log.warning("%s; retrying in %g s (attempt %d/%d)", last_error, delay, attempt + 1, attempts)
            _wait(delay)
    assert last_error is not None  # the loop always sets it before falling through
    raise last_error


def post_json(
    url: str,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
    timeout: float,
    secrets: tuple[str | None, ...] = (),
    attempts: int = MAX_ATTEMPTS,
) -> dict[str, Any]:
    """POST a JSON body (with retries, see :func:`send`) and return the JSON answer as a dict."""
    response = send(
        "POST", url, json_body=payload, headers=headers, timeout=timeout, secrets=secrets, attempts=attempts
    )
    return _json_object(response, url)


def get_json(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float,
    secrets: tuple[str | None, ...] = (),
    attempts: int = MAX_ATTEMPTS,
) -> dict[str, Any]:
    """GET a URL (with retries, see :func:`send`) and return the JSON answer as a dict."""
    response = send("GET", url, headers=headers, timeout=timeout, secrets=secrets, attempts=attempts)
    return _json_object(response, url)


def _json_object(response: requests.Response, url: str) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        raise BackendError(f"{url} did not answer with JSON") from None
    if not isinstance(data, dict):
        raise BackendError(f"{url} answered with unexpected JSON (not an object)")
    return data
