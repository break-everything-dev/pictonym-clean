"""Small URL helpers: is it this computer, what to show, and is it safe to use.

A URL may hold a login (``http://user:password@host``). It is used for the
request and for nothing else: :func:`hide_url_login` removes it from
everything that is shown, logged or stored.
"""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

# "://user:password@": everything up to the last @ before the path.
_URL_LOGIN = re.compile(r"(?<=://)[^\s/]+@")


def check_url(url: str) -> None:
    """Raise ``ValueError`` unless ``url`` is a plain ``http(s)://host[:port][/path]`` address.

    The strictness is on purpose. Programs disagree about the host in odd URLs
    (a backslash or a stray ``@``), and the host we show must be the host we use. The
    message never repeats the URL, because it may hold a password.

    >>> check_url("http://me:secret@localhost:8080/v1")
    """
    try:
        parts = urlsplit(url)
        valid = (
            parts.scheme in ("http", "https")
            and bool(parts.hostname)
            and parts.port != 0  # reading .port also checks that it is a number
            and "@" not in parts.path
            and not re.search(r"[\s\\?#]", url)
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(
            "url must look like http://localhost:11434 or https://host/v1 "
            "(in a password, write / as %2F, ? as %3F and # as %23)"
        )


def hide_url_login(text: str) -> str:
    """Remove the login part of every URL in ``text``.

    >>> hide_url_login("cannot reach http://me:s@cret@server:8080/v1")
    'cannot reach http://server:8080/v1'
    """
    return _URL_LOGIN.sub("", text)


def address_of(url: str) -> str:
    """Scheme, host and port of ``url``: enough to recognise it, without path or login.

    >>> address_of("https://me:secret@api.example.com/v1")
    'https://api.example.com'
    """
    text = hide_url_login(url)
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    return f"{parts.scheme}://{parts.netloc}" if parts.netloc else text


def is_this_computer(url: str) -> bool:
    """True if ``url`` points at this computer itself (``localhost`` or a loopback address).

    Another machine on the local network is not this computer. When in doubt
    the answer is no.

    >>> [is_this_computer(u) for u in ("http://localhost:11434", "http://127.0.0.1/v1", "http://[::1]:80")]
    [True, True, True]
    >>> [is_this_computer(u) for u in ("https://api.example.com", "http://192.0.2.7:11434")]
    [False, False]
    """
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:  # e.g. an unclosed [ in an IPv6 address
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified  # 0.0.0.0 reaches this computer too
