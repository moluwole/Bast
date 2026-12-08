"""A page form that cannot be read and a token cookie that is not a token keep no reference to what was sent:
`from None` inside an `except` still leaves the original (with the whole form body) in `__context__`, where an
error reporter that walks the chain (Sentry does) would find it."""

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import Request
from starlette.types import Message

from bast import Bast
from bast.errors import BastError, InvalidInput
from bast.views.cookies import _decode, token_matches  # pyright: ignore[reportPrivateUsage]
from bast.views.pages import FORM_MEDIA_TYPE, MAX_FORM_FIELDS, PageDoor, Values
from tests.support import shop_actions as _shop_actions  # noqa: F401  # registers once, outside any snapshot
from tests.views.support import browser, built_app, csrf_from

SECRET_WORD = "hunter2-secret"
NOT_UTF8_FORM = f"email=ada%40x.io&password={SECRET_WORD}\xff".encode("latin-1")
NOT_A_TOKEN = f"{SECRET_WORD}-é"  # b64decode's own error for this holds the whole string
NOT_A_COOKIE_TOKEN = f"{SECRET_WORD}!!"  # a cookie holds ASCII only


def assert_unchained(error: BaseException) -> None:
    assert [error.__cause__, error.__context__] == [None, None]


def _request(body: bytes) -> Request:
    sent = False

    async def receive() -> Message:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    scope: dict[str, Any] = {
        "type": "http",
        "method": "POST",
        "path": "/sign-in",
        "headers": [(b"content-type", FORM_MEDIA_TYPE.encode()), (b"content-length", str(len(body)).encode())],
    }
    return Request(scope, receive)


async def _read_form(body: bytes) -> Values:
    door = SimpleNamespace(_settings=SimpleNamespace(views_form_max_bytes=1024 * 1024))
    return await PageDoor._read_form(door, _request(body))  # pyright: ignore[reportArgumentType, reportPrivateUsage]


TOO_MANY_FIELDS = "&".join(f"f{n}=1" for n in range(MAX_FORM_FIELDS)).encode() + f"&password={SECRET_WORD}".encode()


@pytest.mark.parametrize("body", [NOT_UTF8_FORM, TOO_MANY_FIELDS], ids=["not-utf8", "too-many-fields"])
async def test_a_form_that_cannot_be_read_is_not_kept(body: bytes) -> None:
    with pytest.raises(InvalidInput, match="could not be read") as raised:
        await _read_form(body)
    assert_unchained(raised.value)
    assert SECRET_WORD not in str(raised.value)
    assert SECRET_WORD not in repr(raised.value.__dict__)


async def test_a_readable_form_still_reads() -> None:
    assert dict(await _read_form(b"a=1&b=&c=%C3%A9")) == {"a": "1", "b": "", "c": "é"}
    assert dict(await _read_form(b"")) == {}


# Non-ASCII text fails in b64decode with a ValueError (holding the text); a bad length with a binascii.Error.
@pytest.mark.parametrize("token", [NOT_A_TOKEN, f"{SECRET_WORD}AAA"], ids=["not-ascii", "bad-length"])
def test_a_token_that_is_not_base64_is_not_kept(token: str) -> None:
    with pytest.raises(ValueError, match="not a token") as raised:
        _decode(token)
    assert_unchained(raised.value)
    assert SECRET_WORD not in str(raised.value)


def test_a_token_that_is_base64_still_decodes() -> None:
    assert _decode("") == b""
    assert _decode("AAAA") == b"\x00\x00\x00"


def test_a_token_that_is_not_base64_does_not_match() -> None:
    assert token_matches(NOT_A_TOKEN, "A" * 43) is False
    assert token_matches("A" * 86, NOT_A_TOKEN) is False


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[Bast]:
    async for built in built_app(tmp_path):
        yield built


async def test_a_posted_form_that_is_not_utf8_reaches_the_error_page_unchained(
    app: Bast, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[BastError] = []
    original = PageDoor._error  # pyright: ignore[reportPrivateUsage]

    async def recording(self: PageDoor, exc: BastError, *args: Any) -> Any:
        seen.append(exc)
        return await original(self, exc, *args)

    monkeypatch.setattr(PageDoor, "_error", recording)
    async with browser(app) as client:
        token = csrf_from((await client.get("/sign-in")).text)
        response = await client.post(
            "/sign-in",
            content=NOT_UTF8_FORM + f"&_csrf={token}".encode(),
            headers={"content-type": FORM_MEDIA_TYPE},
        )
    assert response.status_code >= 400
    assert SECRET_WORD not in response.text
    assert [type(exc) for exc in seen] == [InvalidInput]
    assert_unchained(seen[0])


async def test_a_csrf_cookie_that_is_not_a_token_is_refused_without_echoing_it(app: Bast) -> None:
    async with browser(app) as client:
        token = csrf_from((await client.get("/sign-in")).text)
        csrf_cookie = next(cookie for cookie in client.cookies.jar if "csrf" in cookie.name)
        client.cookies.delete(csrf_cookie.name)
        client.cookies.set(csrf_cookie.name, NOT_A_COOKIE_TOKEN, domain=csrf_cookie.domain, path=csrf_cookie.path)
        response = await client.post("/sign-in", data={"email": "ada@x.io", "password": "x", "_csrf": token})
    assert response.status_code == 403
    assert SECRET_WORD not in response.text


async def test_a_form_token_that_is_not_a_token_is_refused_without_echoing_it(app: Bast) -> None:
    async with browser(app) as client:
        await client.get("/sign-in")
        response = await client.post("/sign-in", data={"email": "ada@x.io", "password": "x", "_csrf": NOT_A_TOKEN})
    assert response.status_code == 403
    assert SECRET_WORD not in response.text
