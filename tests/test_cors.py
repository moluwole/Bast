"""CORS settings and origin rules."""

import logging

import pytest
from pydantic import ValidationError

from bast.cors import cors_config, parse_origin
from bast.errors import ConfigurationError
from bast.settings import Settings


def test_closed_by_default() -> None:
    assert cors_config(Settings()) is None


@pytest.mark.parametrize(
    "origin,expected",
    [
        ("https://app.example.com", True),
        ("HTTPS://App.Example.com:443", True),
        ("https://app.example.com:8443", False),
        ("http://app.example.com", False),
        ("https://pr-1.preview.example.com", True),
        ("https://a.b.preview.example.com", False),
        ("https://preview.example.com", False),
        ("http://localhost:5173", True),
        ("null", False),
        ("https://app.example.com/", False),
        ("https://app.example.com:", False),
    ],
)
def test_allows(origin: str, expected: bool) -> None:
    config = cors_config(
        Settings(cors_allowed_origins=["https://app.example.com", "https://*.preview.example.com", "http://localhost:5173"])
    )
    assert config is not None and config.allows(origin) is expected


@pytest.mark.parametrize(
    "entry",
    [
        "app.example.com",
        "ftp://a.example.com",
        "https://a.example.com/",
        "https://a.example.com/x",
        "https://a.example.com?q=1",
        "https://u@a.example.com",
        "https://a.*.example.com",
        "https://*example.com",
        "https://*.com",
        "*.example.com",
        "https://*",
        "https://a.example.com:",
    ],
)
def test_bad_origin_entries_refused(entry: str) -> None:
    with pytest.raises(ConfigurationError, match="CORS_ALLOWED_ORIGINS") as caught:
        cors_config(Settings(cors_allowed_origins=[entry]))
    assert entry in str(caught.value)


def test_star_allows_any_http_origin_and_warns(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="bast"):
        config = cors_config(Settings(cors_allowed_origins=["*"]))
    assert config is not None and config.allows("https://anything.example") and not config.allows("null")
    assert "every origin" in caplog.text


def test_organization_header_always_allowed() -> None:
    config = cors_config(
        Settings(cors_allowed_origins=["*"], cors_allowed_headers=["Authorization"], organization_header="X-Tenant")
    )
    assert config is not None
    assert config.headers == {"authorization", "x-tenant"}
    assert config.allow_headers == "Authorization, X-Tenant"


def test_defaults() -> None:
    config = cors_config(Settings(cors_allowed_origins=["*"]))
    assert config is not None
    assert config.allow_methods == "GET, POST, PUT, PATCH, DELETE"
    assert config.allow_headers == "Authorization, Content-Type, X-Organization"
    assert config.expose_headers == "Retry-After" and config.max_age == "600"


def test_lists_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://a.example.com, https://*.b.example.com,")
    monkeypatch.setenv("CORS_ALLOWED_METHODS", "get,post")
    settings = Settings(_env_file=None)
    assert settings.cors_allowed_origins == ["https://a.example.com", "https://*.b.example.com"]
    config = cors_config(settings)
    assert config is not None and config.methods == {"GET", "POST"} and config.allow_methods == "GET, POST"
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "")
    assert cors_config(Settings(_env_file=None)) is None


def test_json_list_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", ' ["https://a.example.com","https://b.example.com"]')
    assert Settings(_env_file=None).cors_allowed_origins == ["https://a.example.com", "https://b.example.com"]


@pytest.mark.parametrize("value", ['["https://a.example.com",', '["a", 1]', '[["a"]]', "[null]"])
def test_bad_json_list_refused(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_max_age_cannot_be_negative() -> None:
    with pytest.raises(ValidationError):
        Settings(cors_max_age=-1)


@pytest.mark.parametrize(
    "value,expected",
    [
        ("https://a.example.com", ("https", "a.example.com", 443)),
        ("HTTP://A.Example.com", ("http", "a.example.com", 80)),
        ("http://localhost:5173", ("http", "localhost", 5173)),
        ("null", None),
        ("", None),
        ("ftp://a.example.com", None),
        ("https://a.example.com/x", None),
        ("https://u@a.example.com", None),
        ("https://a.example.com#f", None),
        ("https://a.example.com:notaport", None),
    ],
)
def test_parse_origin(value: str, expected: tuple[str, str, int] | None) -> None:
    assert parse_origin(value) == expected
