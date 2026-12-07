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
from bast.views.pages import FORM_MEDIA_TYPE, PageDoor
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


async def test_a_form_that_is_not_utf8_is_not_kept() -> None:
    door = SimpleNamespace(_settings=SimpleNamespace(views_form_max_bytes=64 * 1024))
    with pytest.raises(InvalidInput) as raised:
        await PageDoor._read_form(door, _request(NOT_UTF8_FORM))  # pyright: ignore[reportArgumentType, reportPrivateUsage]
    assert_unchained(raised.value)
    assert SECRET_WORD not in str(raised.value)
    assert SECRET_WORD not in repr(raised.value.__dict__)


def test_a_token_that_is_not_base64_is_not_kept() -> None:
    with pytest.raises(ValueError, match="not a token") as raised:
        _decode(NOT_A_TOKEN)
    assert_unchained(raised.value)
    assert SECRET_WORD not in str(raised.value)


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
