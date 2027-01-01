"""The cross-site guard (`bast.csrf`): its settings, which origins it trusts and what it refuses."""

import logging
from dataclasses import replace
from typing import Any

import pytest
from starlette.types import Message, Receive, Scope, Send

from bast import _json
from bast.cors import cors_config, url_origin
from bast.csrf import (
    LOGGED_CHARS,
    MAX_ORIGIN_BYTES,
    MAX_SEC_FETCH_SITE_BYTES,
    REFUSED_MESSAGE,
    TRUNCATED,
    CrossSiteGuard,
    CsrfConfig,
    csrf_config,
)
from bast.errors import ConfigurationError
from bast.settings import Settings

APP_URL = "https://shop.example"
SPA = "https://spa.example"
TRUSTED = "https://*.partner.example"
EVIL = "https://evil.example"

REFUSED_BODY = {"error": {"code": "forbidden", "message": "Cross-site request refused", "details": None}}


def _csrf(settings: Settings) -> CsrfConfig | None:
    """The CSRF config built as the app builds it: from the CORS config built once before it."""
    return csrf_config(settings, cors_config(settings))


class _Inner:
    """An ASGI app that records each scope it saw and answers 200."""

    def __init__(self) -> None:
        self.ran: list[str] = []

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.ran.append(scope["type"])
        if scope["type"] == "http":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})


def _guard(inner: _Inner, **overrides: Any) -> CrossSiteGuard:
    values: dict[str, Any] = {
        "app_url": APP_URL,
        "cors_allowed_origins": [SPA],
        "csrf_trusted_origins": [TRUSTED],
    }
    values.update(overrides)
    config = _csrf(Settings(**values))
    assert config is not None
    return CrossSiteGuard(inner, config=config)


async def _call(
    guard: CrossSiteGuard,
    method: str,
    headers: list[tuple[str, str]],
    path: str = "/api/things",
    *,
    raw_case: bool = False,
) -> tuple[int, bytes]:
    """Drive the guard with one HTTP request whose raw headers are exactly `headers` (duplicates kept); names
    lower-cased as ASGI servers send them, unless `raw_case` keeps them as given."""
    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [
            ((name if raw_case else name.lower()).encode("latin-1"), value.encode("latin-1")) for name, value in headers
        ],
        "client": ("127.0.0.1", 1234),
        "server": ("shop.example", 443),
    }
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    await guard(scope, receive, send)
    status = next(message["status"] for message in sent if message["type"] == "http.response.start")
    body = b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")
    return status, body


CROSS_SITE_FROM_EVIL = [("Origin", EVIL), ("Sec-Fetch-Site", "cross-site")]


def _assert_refused(status: int, body: bytes, inner: _Inner) -> None:
    assert status == 403
    assert _json.loads(body) == REFUSED_BODY
    assert inner.ran == []


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
async def test_safe_methods_pass(method: str) -> None:
    inner = _Inner()
    status, _ = await _call(_guard(inner), method, CROSS_SITE_FROM_EVIL)
    assert status == 200 and inner.ran == ["http"]


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_cross_site_post_refused(method: str) -> None:
    inner = _Inner()
    status, body = await _call(_guard(inner), method, CROSS_SITE_FROM_EVIL)
    _assert_refused(status, body, inner)


def test_refused_message() -> None:
    assert REFUSED_MESSAGE == "Cross-site request refused"


async def test_same_site_refused() -> None:
    inner = _Inner()
    status, body = await _call(
        _guard(inner), "POST", [("Origin", "https://sub.shop.example"), ("Sec-Fetch-Site", "same-site")]
    )
    _assert_refused(status, body, inner)


@pytest.mark.parametrize(
    "credential",
    [
        ("Authorization", "Bearer x"),
        ("authorization", "Bearer junk"),
        ("Authorization", "bearer x"),
        ("Authorization", "BEARER x"),
        ("X-API-Key", "k"),
        ("X-API-Key", ""),
    ],
)
async def test_credential_headers_exempt(credential: tuple[str, str]) -> None:
    inner = _Inner()
    status, _ = await _call(_guard(inner), "POST", [*CROSS_SITE_FROM_EVIL, credential])
    assert status == 200 and inner.ran == ["http"]


@pytest.mark.parametrize(
    "authorization",
    ["Basic YWRhOnNlY3JldA==", "Digest username=\"ada\", nonce=\"n\"", "Negotiate YIIB", "NTLM TlRMTVNTUAAB"],
)
async def test_browser_http_auth_not_exempt(authorization: str) -> None:
    """HTTP authentication a browser attaches by itself to a cross-site simple request (a form post, a `no-cors`
    fetch with a `text/plain` body) is ambient trust, not a credential the page had to know."""
    inner = _Inner()
    headers = [*CROSS_SITE_FROM_EVIL, ("Content-Type", "text/plain"), ("Authorization", authorization)]
    status, body = await _call(_guard(inner), "POST", headers)
    _assert_refused(status, body, inner)


@pytest.mark.parametrize("authorization", ["Bearer", "Bearer ", "bearer   ", "", "Bearerx", "junk"])
async def test_authorization_without_bearer_token_not_exempt(authorization: str) -> None:
    inner = _Inner()
    status, body = await _call(_guard(inner), "POST", [*CROSS_SITE_FROM_EVIL, ("Authorization", authorization)])
    _assert_refused(status, body, inner)


@pytest.mark.parametrize("credential", [("Authorization", "Bearer x"), ("X-API-Key", "k")])
async def test_no_credential_exemption_without_caller_steps(credential: tuple[str, str]) -> None:
    """An app with no caller step checks no credential, so a credential header proves nothing: with
    `CORS_ALLOWED_ORIGINS=*` a page on any origin could send a junk one after an approved preflight."""
    inner = _Inner()
    guard = _guard(inner, cors_allowed_origins=["*"], csrf_trusted_origins=[])
    guard.config = replace(guard.config, exempt_credentials=False)
    status, body = await _call(guard, "POST", [*CROSS_SITE_FROM_EVIL, credential])
    _assert_refused(status, body, inner)
    status, _ = await _call(guard, "POST", [credential])  # a server's call, no browser headers: still passes
    assert status == 200


def test_config_exempts_credentials_by_default() -> None:
    config = _csrf(Settings())
    assert config is not None and config.exempt_credentials is True


@pytest.mark.parametrize(
    "origin", ["https://shop.example", "https://SHOP.example:443", "https://spa.example", "https://a.partner.example"]
)
async def test_trusted_origins_pass(origin: str) -> None:
    inner = _Inner()
    status, _ = await _call(_guard(inner), "POST", [("Origin", origin), ("Sec-Fetch-Site", "cross-site")])
    assert status == 200 and inner.ran == ["http"]


@pytest.mark.parametrize(
    "origin", ["https://a.b.partner.example", "https://partner.example", "http://a.partner.example", "https://shop.example:8443"]
)
async def test_near_misses_of_trusted_origins_refused(origin: str) -> None:
    inner = _Inner()
    status, body = await _call(_guard(inner), "POST", [("Origin", origin), ("Sec-Fetch-Site", "cross-site")])
    _assert_refused(status, body, inner)


async def test_same_origin_fetch_metadata_passes_even_if_app_url_differs() -> None:
    inner = _Inner()
    status, _ = await _call(
        _guard(inner), "POST", [("Origin", "http://localhost:9999"), ("Sec-Fetch-Site", "same-origin")]
    )
    assert status == 200 and inner.ran == ["http"]


async def test_sec_fetch_site_none_passes() -> None:
    inner = _Inner()
    status, _ = await _call(_guard(inner), "POST", [("Sec-Fetch-Site", "none")])
    assert status == 200 and inner.ran == ["http"]


@pytest.mark.parametrize("origin", [EVIL, "null", "not a url"])
async def test_untrusted_origin_without_fetch_metadata_refused(origin: str) -> None:
    inner = _Inner()
    status, body = await _call(_guard(inner), "POST", [("Origin", origin)])
    _assert_refused(status, body, inner)


@pytest.mark.parametrize("origin", [APP_URL, SPA, "https://b.partner.example"])
async def test_trusted_origin_without_fetch_metadata_passes(origin: str) -> None:
    inner = _Inner()
    status, _ = await _call(_guard(inner), "POST", [("Origin", origin)])
    assert status == 200 and inner.ran == ["http"]


async def test_no_browser_headers_pass() -> None:
    inner = _Inner()
    status, _ = await _call(_guard(inner), "POST", [("Content-Type", "application/json")])
    assert status == 200 and inner.ran == ["http"]


async def test_unknown_sec_fetch_site_refused() -> None:
    inner = _Inner()
    status, body = await _call(_guard(inner), "POST", [("Sec-Fetch-Site", "bogus")])
    _assert_refused(status, body, inner)


@pytest.mark.parametrize(
    "headers",
    [
        [("Origin", APP_URL), ("Origin", SPA)],
        [("Origin", APP_URL), ("origin", APP_URL)],
        [("Sec-Fetch-Site", "same-origin"), ("Sec-Fetch-Site", "same-origin")],
        [("Origin", APP_URL), ("Origin", APP_URL), ("Authorization", "Bearer x")],
    ],
)
async def test_duplicate_headers_refused(headers: list[tuple[str, str]]) -> None:
    inner = _Inner()
    status, body = await _call(_guard(inner), "POST", headers)
    _assert_refused(status, body, inner)


async def test_duplicate_headers_on_safe_method_pass() -> None:
    inner = _Inner()
    status, _ = await _call(_guard(inner), "GET", [("Origin", EVIL), ("Origin", EVIL)])
    assert status == 200 and inner.ran == ["http"]


async def test_cors_star_does_not_extend_trust() -> None:
    inner = _Inner()
    guard = _guard(inner, cors_allowed_origins=["*"], csrf_trusted_origins=[])
    status, body = await _call(guard, "POST", CROSS_SITE_FROM_EVIL)
    _assert_refused(status, body, inner)
    status, body = await _call(guard, "POST", [("Origin", EVIL)])
    _assert_refused(status, body, inner)


async def test_cors_explicit_entries_kept_beside_star() -> None:
    inner = _Inner()
    guard = _guard(inner, cors_allowed_origins=["*", SPA], csrf_trusted_origins=[])
    status, _ = await _call(guard, "POST", [("Origin", SPA), ("Sec-Fetch-Site", "cross-site")])
    assert status == 200


@pytest.mark.parametrize("scope_type", ["lifespan", "websocket"])
async def test_non_http_scope_passes(scope_type: str) -> None:
    inner = _Inner()
    guard = _guard(inner)

    async def receive() -> Message:
        return {"type": f"{scope_type}.startup" if scope_type == "lifespan" else "websocket.connect"}

    async def send(message: Message) -> None:
        raise AssertionError("the guard must not answer a non-HTTP scope")

    scope: Scope = {"type": scope_type, "path": "/api/things", "headers": [(b"origin", EVIL.encode())]}
    await guard(scope, receive, send)
    assert inner.ran == [scope_type]


async def test_refusal_logged(caplog: pytest.LogCaptureFixture) -> None:
    inner = _Inner()
    with caplog.at_level(logging.INFO, logger="bast"):
        await _call(
            _guard(inner),
            "PATCH",
            [*CROSS_SITE_FROM_EVIL, ("Cookie", "session=s3cret")],
            path="/api/orders/7",
        )
    records = [record for record in caplog.records if record.name == "bast"]
    assert len(records) == 1
    message = records[0].getMessage()
    assert records[0].levelno == logging.INFO
    assert "PATCH" in message and "/api/orders/7" in message and EVIL in message
    assert "s3cret" not in message


HUGE_PATTERN_ORIGIN = "https://" + "a" * 65_000 + ".partner.example"  # one label: the TRUSTED pattern matches it


@pytest.mark.parametrize("sites", [[("Sec-Fetch-Site", "cross-site")], []])
async def test_overlong_origin_never_trusted(sites: list[tuple[str, str]]) -> None:
    """Real origins are at most about 270 bytes; a longer one is not parsed (each byte costs Python time)."""
    inner = _Inner()
    status, body = await _call(_guard(inner), "POST", [("Origin", HUGE_PATTERN_ORIGIN), *sites])
    _assert_refused(status, body, inner)


async def test_origin_at_the_cap_still_trusted() -> None:
    origin = "https://" + "a" * (MAX_ORIGIN_BYTES - len("https://.partner.example")) + ".partner.example"
    assert len(origin) == MAX_ORIGIN_BYTES
    inner = _Inner()
    status, _ = await _call(_guard(inner), "POST", [("Origin", origin), ("Sec-Fetch-Site", "cross-site")])
    assert status == 200 and inner.ran == ["http"]


async def test_overlong_sec_fetch_site_refused() -> None:
    """Real values are at most 11 bytes; a longer one is unknown (refused) and never stripped or lower-cased."""
    inner = _Inner()
    padded = " " * 65_000 + "same-origin" + " " * 65_000
    status, body = await _call(_guard(inner), "POST", [("Sec-Fetch-Site", padded)])
    _assert_refused(status, body, inner)


async def test_sec_fetch_site_at_the_cap_still_read() -> None:
    value = " " * (MAX_SEC_FETCH_SITE_BYTES - len("same-origin")) + "same-origin"
    assert len(value) == MAX_SEC_FETCH_SITE_BYTES
    inner = _Inner()
    status, _ = await _call(_guard(inner), "POST", [("Origin", EVIL), ("Sec-Fetch-Site", value)])
    assert status == 200 and inner.ran == ["http"]


async def test_refusal_log_line_bounded(caplog: pytest.LogCaptureFixture) -> None:
    inner = _Inner()
    huge_path = "/api/" + "p" * 65_000
    with caplog.at_level(logging.INFO, logger="bast"):
        await _call(_guard(inner), "DELETE", [("Origin", "https://" + "\x01" * 4_000_000 + ".evil")], path=huge_path)
    (record,) = [record for record in caplog.records if record.name == "bast"]
    message = record.getMessage()
    assert len(message.encode()) < 1024
    assert "DELETE" in message and "/api/ppp" in message and "…(truncated)" in message
    assert "\x01" not in message  # still escaped


async def test_refusal_log_never_ends_in_half_an_escape(caplog: pytest.LogCaptureFixture) -> None:
    inner = _Inner()
    origin = "h" * (LOGGED_CHARS - 1) + "\x01" * 10
    with caplog.at_level(logging.INFO, logger="bast"):
        await _call(_guard(inner), "POST", [("Origin", origin)])
    (record,) = [record for record in caplog.records if record.name == "bast"]
    message = record.getMessage()
    assert message.endswith("h" + TRUNCATED + ")"), message[-40:]
    assert "\\" + TRUNCATED not in message


async def test_refusal_log_cuts_long_plain_values_to_their_head(caplog: pytest.LogCaptureFixture) -> None:
    inner = _Inner()
    origin = "https://" + "o" * 5_000 + ".example"
    path = "/api/" + "p" * 5_000
    with caplog.at_level(logging.INFO, logger="bast"):
        await _call(_guard(inner), "PUT", [("Origin", origin)], path=path)
    (record,) = [record for record in caplog.records if record.name == "bast"]
    assert record.getMessage() == (
        f"Cross-site request refused: PUT {path[:LOGGED_CHARS]}{TRUNCATED} (Origin: {origin[:LOGGED_CHARS]}{TRUNCATED})"
    )


async def test_refusal_log_joins_every_origin(caplog: pytest.LogCaptureFixture) -> None:
    inner = _Inner()
    with caplog.at_level(logging.INFO, logger="bast"):
        await _call(_guard(inner), "POST", [("Origin", EVIL), ("Origin", "https://b.example\n")])
    (record,) = [record for record in caplog.records if record.name == "bast"]
    assert record.getMessage().endswith("(Origin: https://evil.example, https://b.example\\n)")


def test_csrf_config_off() -> None:
    assert _csrf(Settings(csrf_protection=False)) is None
    assert _csrf(Settings()) is not None


def test_config_trusts() -> None:
    config = _csrf(
        Settings(app_url="http://localhost:8000/app/", cors_allowed_origins=[SPA], csrf_trusted_origins=[TRUSTED])
    )
    assert config is not None
    assert config.app_origin == ("http", "localhost", 8000)
    assert config.trusts("http://LOCALHOST:8000")
    assert config.trusts(SPA) and config.trusts("https://x.partner.example")
    assert not config.trusts(EVIL) and not config.trusts("null") and not config.trusts("http://localhost:8000/")


def test_config_without_app_origin_trusts_no_app_url() -> None:
    config = _csrf(Settings(app_url="not a url"))
    assert config is not None and config.app_origin is None and config.rules == ()
    assert not config.trusts("http://localhost:8000")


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
        "https://*.github.io",
    ],
)
def test_trusted_origin_entries_refused(entry: str) -> None:
    with pytest.raises(ConfigurationError, match="CSRF_TRUSTED_ORIGINS") as caught:
        _csrf(Settings(csrf_trusted_origins=[entry]))
    assert entry in str(caught.value)
    assert "CORS_ALLOWED_ORIGINS" not in str(caught.value)
    assert "use '*'" not in str(caught.value)  # never suggests the entry the setting refuses


def test_trusted_star_refused() -> None:
    with pytest.raises(ConfigurationError, match="CSRF_PROTECTION=false") as caught:
        _csrf(Settings(csrf_trusted_origins=["https://a.example", "*"]))
    assert "CSRF_TRUSTED_ORIGINS" in str(caught.value)


def test_bad_trusted_entry_ignored_when_off() -> None:
    assert _csrf(Settings(csrf_protection=False, csrf_trusted_origins=["*"])) is None


def test_settings_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CSRF_PROTECTION", "false")
    monkeypatch.setenv("CSRF_TRUSTED_ORIGINS", "https://a.example,https://b.example")
    settings = Settings()
    assert settings.csrf_protection is False
    assert settings.csrf_trusted_origins == ["https://a.example", "https://b.example"]


def test_settings_defaults() -> None:
    settings = Settings()
    assert settings.csrf_protection is True and settings.csrf_trusted_origins == []


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://shop.example", ("https", "shop.example", 443)),
        ("HTTP://Shop.Example:8080/path?q=1", ("http", "shop.example", 8080)),
        (" http://localhost:8000/ ", ("http", "localhost", 8000)),
        ("null", None),
        ("ftp://a.example", None),
        ("https://", None),
        ("https://a.example:99999", None),
    ],
)
def test_url_origin(url: str, expected: tuple[str, str, int] | None) -> None:
    assert url_origin(url) == expected


@pytest.mark.parametrize(
    "headers,passes",
    [
        ([("Authorization", "Bearer x"), ("Origin", EVIL), ("Sec-Fetch-Site", "cross-site")], True),
        ([("X-API-Key", "k"), ("Origin", EVIL)], True),
        ([("Origin", SPA), ("Sec-Fetch-Site", "cross-site")], True),
        ([("Origin", EVIL), ("Sec-Fetch-Site", "cross-site")], False),
        ([("Origin", APP_URL), ("ORIGIN", APP_URL)], False),
        ([("Sec-Fetch-Site", "same-origin"), ("SEC-FETCH-SITE", "same-origin")], False),
    ],
)
async def test_mixed_case_raw_header_names(headers: list[tuple[str, str]], passes: bool) -> None:
    inner = _Inner()
    status, body = await _call(_guard(inner), "POST", headers, raw_case=True)
    if passes:
        assert status == 200 and inner.ran == ["http"]
    else:
        _assert_refused(status, body, inner)


async def test_sec_fetch_site_compared_trimmed_and_case_blind() -> None:
    inner = _Inner()
    status, _ = await _call(_guard(inner), "POST", [("Origin", EVIL), ("Sec-Fetch-Site", " Same-Origin ")])
    assert status == 200 and inner.ran == ["http"]


async def test_empty_origin_without_fetch_metadata_refused() -> None:
    inner = _Inner()
    status, body = await _call(_guard(inner), "POST", [("Origin", "")])
    _assert_refused(status, body, inner)


def test_shared_hosting_trusted_entry_names_the_csrf_risk() -> None:
    with pytest.raises(ConfigurationError) as caught:
        _csrf(Settings(csrf_trusted_origins=["https://*.github.io"]))
    message = str(caught.value)
    assert "send state-changing requests" in message and "read responses" not in message


def test_cors_star_warning_logged_once(caplog: pytest.LogCaptureFixture) -> None:
    settings = Settings(cors_allowed_origins=["*", SPA])
    with caplog.at_level(logging.WARNING, logger="bast"):
        cors = cors_config(settings)
        config = csrf_config(settings, cors)
    assert config is not None and len(config.rules) == 1
    warnings = [record for record in caplog.records if "CORS_ALLOWED_ORIGINS contains '*'" in record.getMessage()]
    assert len(warnings) == 1
