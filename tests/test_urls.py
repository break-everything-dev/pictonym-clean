"""URL helpers: this computer or not, logins hidden, odd addresses refused."""

from __future__ import annotations

import pytest

from pictonym.urls import address_of, check_url, hide_url_login, is_this_computer


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://localhost:11434", True),
        ("http://LOCALHOST:11434", True),
        ("http://127.0.0.1:8080/v1", True),
        ("http://127.3.2.1", True),
        ("http://[::1]:11434", True),
        ("http://0.0.0.0:11434", True),
        ("http://me:pw@localhost:11434", True),
        ("http://192.0.2.7:11434", False),
        ("http://server:11434", False),
        ("https://localhost.example.com", False),
        ("https://localhost@example.com", False),
        ("https://api.openai.com/v1", False),
        ("http://[::1", False),
    ],
)
def test_is_this_computer(url, expected):
    assert is_this_computer(url) is expected


def test_logins_in_urls_are_hidden():
    assert hide_url_login("GET https://me:secret@host:1/v1 -> 200") == "GET https://host:1/v1 -> 200"
    assert address_of("https://me:secret@host:1/v1?key=x") == "https://host:1"
    assert hide_url_login("photo@home.jpg -> lake.jpg") == "photo@home.jpg -> lake.jpg"


def test_whole_login_is_hidden_even_with_an_at_sign_in_the_password():
    assert address_of("http://me:hunter2@tail99@host:1/v1") == "http://host:1"


@pytest.mark.parametrize(
    "url",
    [
        "localhost:11434",
        "ftp://localhost",
        "http://",
        "http://[::1",
        "http://localhost:port",
        "http://other.example:80\\@localhost",  # programs disagree about the host here
        "http://other.example#@localhost",
        "http://other.example?@localhost",
        "http://me:hun/ter2@localhost",  # / in a password must be written %2F
        "http://local host",
    ],
)
def test_odd_urls_are_refused_without_repeating_them(url):
    with pytest.raises(ValueError, match="url must look like") as error:
        check_url(url)
    assert "example" not in str(error.value) and "hun" not in str(error.value)
