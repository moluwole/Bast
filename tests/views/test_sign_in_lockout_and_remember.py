"""The cookie sign-in counts against the sign-in lockout as `Login` does (design 17tnw2buww3, 4.1): the same
subject, so wrong passwords on the page lock out `Login` too, and a locked page answers 429 with `Retry-After`. Its
`remember` box (4.3) makes a persistent cookie and a session of `REMEMBER_SESSION_MAX_AGE` (or
`SESSION_ABSOLUTE_TIMEOUT`)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from bast._context import context
from bast.views.models import BrowserSession

from tests.support import shop_actions as _shop_actions  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registers once, outside any snapshot
from tests.views.support import (
    FEATURES,
    PASSWORD,
    SYSTEM,
    browser,
    built_app,
    csrf_from,
    make_world,
    session_cookie,
    sign_in,
)

LOCKOUT: dict[str, Any] = {"login_lockout_attempts": 3, "rate_limit_store": "memory", "app_key": SecretStr("v" * 40)}


async def test_wrong_passwords_on_the_page_lock_the_page_and_login(tmp_path: Path) -> None:
    async for app in built_app(tmp_path, features=(*FEATURES, "rate_limits"), **LOCKOUT):
        await make_world()
        async with browser(app) as page:
            for _ in range(3):
                assert (await sign_in(page, "solo@x.io", "not the password")).status_code == 401
            locked = await sign_in(page, "solo@x.io")
            assert locked.status_code == 429
            assert 1 <= int(locked.headers["retry-after"]) <= 900
            assert session_cookie(page) is None
            refused = await page.post("/api/auth/login", json={"email": "solo@x.io", "password": "correct horse battery"})
            assert refused.status_code == 429 and refused.json()["error"]["code"] == "login_locked"


# --- remember-me (design 4.3) -----------------------------------------------------------------------------------


async def _sign_in_remembered(page: httpx.AsyncClient, remember: bool) -> httpx.Response:
    form = await page.get("/sign-in")
    assert 'name="remember"' in form.text
    data = {"email": "solo@x.io", "password": PASSWORD, "next": "/", "_csrf": csrf_from(form.text)}
    if remember:
        data["remember"] = "on"
    return await page.post("/sign-in", data=data)


def _session_cookie_header(response: httpx.Response) -> str:
    [header] = [value for value in response.headers.get_list("set-cookie") if value.startswith("__Host-bast_session=")]
    return header


async def _expiry() -> datetime:
    async with context(actor=SYSTEM, org=None):
        [session] = await BrowserSession.query().get()
        return session.expires_at


@pytest.mark.parametrize(
    ("remember", "remember_cap", "max_age", "lasts"),
    [(False, 86_400, None, 28_800), (True, 86_400, 86_400, 86_400), (True, None, 28_800, 28_800)],
)
async def test_remember_makes_a_persistent_cookie_and_a_longer_session(
    tmp_path: Path, remember: bool, remember_cap: int | None, max_age: int | None, lasts: int
) -> None:
    async for app in built_app(tmp_path, remember_session_max_age=remember_cap):
        await make_world()
        async with browser(app) as page:
            response = await _sign_in_remembered(page, remember)
            assert response.status_code == 303, response.text
            header = _session_cookie_header(response)
            if max_age is None:
                assert "Max-Age" not in header
            else:
                assert f"Max-Age={max_age}" in header
            expected = datetime.now(UTC) + timedelta(seconds=lasts)
            assert abs((await _expiry() - expected).total_seconds()) < 30
