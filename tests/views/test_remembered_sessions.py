"""Remembered cookie sessions (design 17tnw2buww3, 4.3; the owner's decision on T4a): a session signed in with
"Keep me signed in" is exempt from `SESSION_IDLE_TIMEOUT` and lasts until its absolute expiry
(`REMEMBER_SESSION_MAX_AGE`, or `SESSION_ABSOLUTE_TIMEOUT` unset), in both session stores, at resolve, at the
sign-in cleanup and in `sessions:purge`. A password change or an organization switch carries "remembered" over to
the new session, which keeps the old one's absolute expiry: the cookie's `Max-Age` is the seconds left, so a switch
never extends a sign-in."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from bast._context import context
from bast.views.cookies import hash_id
from bast.views import sessions as sessions_module
from bast.views.models import BrowserSession
from tests.support import shop_actions as _shop_actions  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registers once
from tests.views.support import (
    NEW_PASSWORD,
    PASSWORD,
    SYSTEM,
    World,
    browser,
    built_app,
    csrf_from,
    make_world,
    post_form,
)

REMEMBER = 86_400
IDLE = 1800


class Clock:
    """`sessions.utcnow`, moved forward by `advance`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.offset = 0.0
        monkeypatch.setattr(sessions_module, "utcnow", lambda: datetime.now(UTC) + timedelta(seconds=self.offset))

    def advance(self, seconds: float) -> None:
        self.offset += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[Clock]:
    yield Clock(monkeypatch)


async def _sign_in(page: httpx.AsyncClient, email: str = "owner@x.io", remember: bool = True) -> httpx.Response:
    form = await page.get("/sign-in")
    if form.status_code != 200:  # signed in already: the sign-in page sends the browser on; any form has a token
        form = await page.get("/change-password")
    data = {"email": email, "password": PASSWORD, "next": "/", "_csrf": csrf_from(form.text)}
    if remember:
        data["remember"] = "on"
    response = await page.post("/sign-in", data=data)
    assert response.status_code == 303, response.text
    return response


async def _sessions() -> list[BrowserSession]:
    async with context(actor=SYSTEM, org=None):
        return await BrowserSession.query().order_by("id").get()


def _max_age(response: httpx.Response) -> int | None:
    [header] = [value for value in response.headers.get_list("set-cookie") if value.startswith("__Host-bast_session=")]
    for part in header.split("; "):
        if part.startswith("Max-Age="):
            return int(part.removeprefix("Max-Age="))
    return None


async def _age(page: httpx.AsyncClient) -> None:
    """Make the browser's session look unused for longer than the idle timeout, in either store."""
    cookie = page.cookies.get("__Host-bast_session")
    assert cookie is not None
    now = datetime.now(UTC)
    async with context(actor=SYSTEM, org=None):
        await sessions_module.store().touch(hash_id(cookie), now - timedelta(seconds=IDLE + 60), now + timedelta(days=1))


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


# --- the idle timeout ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("remember", [True, False])
async def test_a_remembered_session_outlives_the_idle_timeout(tmp_path: Path, remember: bool) -> None:
    async for app in built_app(tmp_path, remember_session_max_age=REMEMBER, session_idle_timeout=IDLE):
        await make_world()
        async with browser(app) as page:
            await _sign_in(page, remember=remember)
            [session] = await _sessions()
            assert session.remembered is remember
            await _age(page)
            home = await page.get("/")
            assert ("owner@x.io" in home.text) is remember


async def test_a_remembered_session_still_ends_at_its_absolute_expiry(tmp_path: Path, clock: Clock) -> None:
    async for app in built_app(tmp_path, remember_session_max_age=REMEMBER, session_idle_timeout=IDLE):
        await make_world()
        async with browser(app) as page:
            await _sign_in(page)
            clock.advance(REMEMBER + 5)
            assert "home anonymous" in (await page.get("/")).text


async def test_the_sign_in_cleanup_keeps_an_idle_remembered_session(tmp_path: Path) -> None:
    async for app in built_app(tmp_path, remember_session_max_age=REMEMBER, session_idle_timeout=IDLE):
        await make_world()
        async with browser(app) as laptop, browser(app) as phone, browser(app) as tablet:
            await _sign_in(laptop, remember=True)
            await _sign_in(phone, remember=False)
            await _age(laptop)
            await _age(phone)
            await _sign_in(tablet, remember=False)  # deletes the user's ended sessions
            assert [session.remembered for session in await _sessions()] == [True, False]  # the laptop's, the tablet's
            assert "owner@x.io" in (await laptop.get("/")).text


async def test_purge_keeps_an_idle_remembered_session(tmp_path: Path, clock: Clock) -> None:
    async for app in built_app(tmp_path, remember_session_max_age=REMEMBER, session_idle_timeout=IDLE):
        await make_world()
        async with browser(app) as laptop, browser(app) as phone:
            await _sign_in(laptop, remember=True)
            await _sign_in(phone, "solo@x.io", remember=False)
            await _age(laptop)
            await _age(phone)
            assert await sessions_module.purge(app.settings) == 1
            assert [session.remembered for session in await _sessions()] == [True]
            clock.advance(REMEMBER)
            assert await sessions_module.purge(app.settings) == 1
            assert await _sessions() == []


async def test_the_redis_store_keeps_remembered_and_skips_its_idle_timeout(tmp_path: Path, redis_url: str) -> None:
    async for app in built_app(
        tmp_path, session_store="redis", redis_url=redis_url, remember_session_max_age=REMEMBER, session_idle_timeout=IDLE
    ):
        await make_world()
        async with browser(app) as laptop, browser(app) as phone, browser(app) as tablet:
            await _sign_in(laptop, remember=True)
            await _sign_in(phone, remember=False)
            await _age(laptop)
            await _age(phone)
            assert "owner@x.io" in (await laptop.get("/")).text  # touched again by this visit
            await _age(laptop)
            await _sign_in(tablet, remember=False)  # the cleanup leaves the idle remembered session
            assert "owner@x.io" in (await laptop.get("/")).text
            assert "home anonymous" in (await phone.get("/")).text


# --- carried over by a password change and an organization switch -------------------------------------------------


async def _switch(page: httpx.AsyncClient, organization: int) -> httpx.Response:
    return await post_form(page, "/organization", {"organization": str(organization), "next": "/"})


async def test_an_organization_switch_keeps_remembered_and_the_expiry(tmp_path: Path, clock: Clock) -> None:
    async for app in built_app(tmp_path, remember_session_max_age=REMEMBER, session_idle_timeout=IDLE):
        world: World = await make_world()
        async with browser(app) as page:
            await _sign_in(page)
            [before] = await _sessions()
            clock.advance(3600)
            switched = await _switch(page, world.other_org)
            assert switched.status_code == 303, switched.text
            [after] = await _sessions()
            assert after.remembered and after.selected_organization_id == world.other_org
            assert _aware(after.expires_at) == _aware(before.expires_at)
            left = (_aware(before.expires_at) - (datetime.now(UTC) + timedelta(seconds=clock.offset))).total_seconds()
            max_age = _max_age(switched)
            assert max_age is not None and abs(max_age - left) <= 2


async def test_a_switch_one_second_before_expiry_never_extends_the_sign_in(tmp_path: Path, clock: Clock) -> None:
    async for app in built_app(tmp_path, remember_session_max_age=REMEMBER, session_idle_timeout=IDLE):
        world = await make_world()
        async with browser(app) as page:
            await _sign_in(page)
            [before] = await _sessions()
            left = (_aware(before.expires_at) - datetime.now(UTC)).total_seconds()
            clock.advance(left - 1)
            switched = await _switch(page, world.other_org)
            assert switched.status_code == 303, switched.text
            [after] = await _sessions()
            assert _aware(after.expires_at) == _aware(before.expires_at)
            max_age = _max_age(switched)
            assert max_age is not None and 0 <= max_age <= 1
            clock.advance(2)
            assert "home anonymous" in (await page.get("/")).text


async def test_a_switch_of_a_session_not_remembered_stays_not_remembered(tmp_path: Path) -> None:
    async for app in built_app(tmp_path, remember_session_max_age=REMEMBER):
        world = await make_world()
        async with browser(app) as page:
            await _sign_in(page, remember=False)
            switched = await _switch(page, world.other_org)
            [after] = await _sessions()
            assert not after.remembered and _max_age(switched) is None


async def test_a_password_change_keeps_remembered_and_the_expiry(tmp_path: Path, clock: Clock) -> None:
    async for app in built_app(tmp_path, remember_session_max_age=REMEMBER, session_idle_timeout=IDLE):
        await make_world()
        async with browser(app) as page:
            await _sign_in(page)
            [before] = await _sessions()
            clock.advance(600)
            changed = await post_form(
                page, "/change-password", {"current_password": PASSWORD, "new_password": NEW_PASSWORD}
            )
            assert changed.status_code == 200, changed.text
            [after] = await _sessions()
            assert after.remembered and _aware(after.expires_at) == _aware(before.expires_at)
            max_age = _max_age(changed)
            assert max_age is not None and max_age <= REMEMBER - 600 + 2



# --- a fresh sign-in starts afresh, whatever cookie the browser still holds ---------------------------------------


async def test_an_unticked_sign_in_over_a_remembered_cookie_is_not_remembered(tmp_path: Path) -> None:
    async for app in built_app(tmp_path, remember_session_max_age=REMEMBER, session_idle_timeout=IDLE):
        await make_world()
        async with browser(app) as page:
            await _sign_in(page, remember=True)
            again = await _sign_in(page, remember=False)
            [session] = await _sessions()
            assert not session.remembered and _max_age(again) is None


async def test_a_ticked_sign_in_over_a_remembered_cookie_gets_a_fresh_lifetime(tmp_path: Path, clock: Clock) -> None:
    async for app in built_app(tmp_path, remember_session_max_age=REMEMBER, session_idle_timeout=IDLE):
        await make_world()
        async with browser(app) as page:
            await _sign_in(page, remember=True)
            clock.advance(3600)
            again = await _sign_in(page, remember=True)
            [session] = await _sessions()
            assert session.remembered and _max_age(again) == REMEMBER


async def test_a_sign_in_over_an_expired_remembered_cookie_signs_in(tmp_path: Path, clock: Clock) -> None:
    async for app in built_app(tmp_path, remember_session_max_age=REMEMBER, session_idle_timeout=IDLE):
        await make_world()
        async with browser(app) as page:
            await _sign_in(page, remember=True)
            clock.advance(REMEMBER + 5)
            await _sign_in(page, remember=False)  # a correct password is never refused for an old cookie
            assert "owner@x.io" in (await page.get("/")).text
