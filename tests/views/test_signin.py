"""The cookie sign-in: the session cookie, fixation, expiry, sign-out, password changes, member removal, audit."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from bast import Bast
from bast._context import context
from bast.audit import AuditEntry
from bast.auth import User
from bast.auth.models import PasswordReset
from bast.auth.tokens import hash_token
from bast.organizations import Membership
from bast.views import pages as pages_module
from bast.views import sessions as sessions_module
from bast.views.cookies import hash_id
from bast.views.models import BrowserSession
from tests.support import shop_actions as _shop_actions  # noqa: F401  # registers once, outside any snapshot
from tests.views.support import (
    FEATURES,
    NEW_PASSWORD,
    PASSWORD,
    SYSTEM,
    World,
    browser,
    built_app,
    csrf_from,
    listed_customers,
    make_world,
    post_form,
    session_cookie,
    sign_in,
)

SESSION = "__Host-bast_session"


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[Bast]:
    async for built in built_app(tmp_path):
        yield built


@pytest.fixture
async def world(app: Bast) -> World:
    return await make_world()


async def _sessions() -> list[BrowserSession]:
    async with context(actor=SYSTEM, org=None):
        return await BrowserSession.query().get()


async def _audit(action: str) -> list[AuditEntry]:
    async with context(actor=SYSTEM, org=None):
        return await AuditEntry.where(action=action).order_by("id").get()


def _set_cookies(response: httpx.Response) -> list[str]:
    return response.headers.get_list("set-cookie")


# --- signing in --------------------------------------------------------------------------------------------------


async def test_sign_in_sets_a_host_only_http_only_secure_lax_cookie(app: Bast, world: World) -> None:
    async with browser(app) as client:
        response = await sign_in(client, "solo@x.io")
    assert response.status_code == 303
    session = next(value for value in _set_cookies(response) if value.startswith(f"{SESSION}="))
    attributes = {part.strip().lower() for part in session.split(";")[1:]}
    assert {"httponly", "secure", "samesite=lax", "path=/"} <= attributes
    assert not any(part.startswith("domain") for part in attributes)
    assert response.headers["cache-control"] == "no-store"


async def test_only_a_hash_of_the_session_id_is_stored(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        cookie = session_cookie(client)
    assert cookie is not None
    stored = await _sessions()
    assert [row.token_hash for row in stored] == [hash_id(cookie)]
    assert cookie not in {row.token_hash for row in stored}


@pytest.mark.parametrize(
    ("email", "password"), [("solo@x.io", "wrong password here"), ("nobody@x.io", PASSWORD)], ids=["wrong", "unknown"]
)
async def test_failed_sign_in_gives_logins_answer(app: Bast, world: World, email: str, password: str) -> None:
    async with browser(app) as client:
        response = await sign_in(client, email, password)
        api = await client.post("/api/auth/login", json={"email": email, "password": password})
    assert response.status_code == 401
    assert "Invalid email or password" in response.text
    assert api.json()["error"]["message"] == "Invalid email or password"
    assert session_cookie(client) is None
    assert await _sessions() == []


async def test_inactive_user_cannot_sign_in(app: Bast, world: World) -> None:
    async with context(actor=SYSTEM, org=None):
        user = await User.find_or_fail(world.solo)
        user.is_active = False
        await user.save()
    async with browser(app) as client:
        response = await sign_in(client, "solo@x.io")
    assert response.status_code == 401
    assert "Invalid email or password" in response.text


async def test_unverified_user_is_refused_when_verification_is_required(tmp_path: Path) -> None:
    async for app in built_app(
        tmp_path, email_verification="required", email_verification_url="https://example.com/verify?token={token}"
    ):
        world = await make_world()
        async with context(actor=SYSTEM, org=None):
            user = await User.find_or_fail(world.solo)
            user.email_verified = False
            await user.save()
        async with browser(app) as client:
            response = await sign_in(client, "solo@x.io")
            api = await client.post("/api/auth/login", json={"email": "solo@x.io", "password": PASSWORD})
        assert response.status_code == 403
        assert "Email address not verified" in response.text
        assert api.json()["error"]["message"] == "Email address not verified"


async def test_next_is_only_ever_a_local_path(app: Bast, world: World) -> None:
    for target, expected in [("//evil.example/", "/"), ("https://evil.example/", "/"), ("/\\evil", "/"), ("/ok?a=1", "/ok?a=1")]:
        async with browser(app) as client:
            response = await sign_in(client, "solo@x.io", next_path=target)
        assert response.headers["location"] == expected, target


async def test_sign_in_page_redirects_a_signed_in_user(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        response = await client.get("/sign-in?next=/customers")
    assert response.status_code == 303
    assert response.headers["location"] == "/customers"


async def test_sign_in_needs_the_anonymous_csrf_token(app: Bast, world: World) -> None:
    async with browser(app) as client:
        response = await client.post("/sign-in", data={"email": "solo@x.io", "password": PASSWORD})
    assert response.status_code == 403
    assert await _sessions() == []


async def test_login_csrf_token_from_another_browser_is_refused(app: Bast, world: World) -> None:
    async with browser(app) as attacker:
        token = csrf_from((await attacker.get("/sign-in")).text)
    async with browser(app) as victim:
        await victim.get("/sign-in")  # the victim's own anonymous CSRF cookie
        response = await victim.post("/sign-in", data={"email": "solo@x.io", "password": PASSWORD, "_csrf": token})
    assert response.status_code == 403


# --- fixation and rotation ---------------------------------------------------------------------------------------


async def test_a_planted_session_id_is_never_adopted(app: Bast, world: World) -> None:
    planted = "A" * 43
    async with browser(app) as client:
        client.cookies.set(SESSION, planted, domain="testserver.local")
        await sign_in(client, "solo@x.io")
        assert session_cookie(client) not in (None, planted)
    assert hash_id(planted) not in {row.token_hash for row in await _sessions()}


async def test_signing_in_again_rotates_and_deletes_the_old_session(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        first = session_cookie(client)
        source = await client.get("/change-password")
        response = await client.post(
            "/sign-in", data={"email": "owner@x.io", "password": PASSWORD, "_csrf": csrf_from(source.text)}
        )
        assert response.status_code == 303
        second = session_cookie(client)
    assert first and second and first != second
    assert [row.token_hash for row in await _sessions()] == [hash_id(second)]


async def test_garbage_cookie_is_cleared(app: Bast) -> None:
    async with browser(app) as client:
        client.cookies.set(SESSION, "not a session", domain="testserver.local")
        response = await client.get("/")
    assert "home anonymous" in response.text
    assert any(value.startswith(f"{SESSION}=;") or value.startswith(f'{SESSION}="";') for value in _set_cookies(response))


# --- expiry ------------------------------------------------------------------------------------------------------


def _shift_clock(monkeypatch: pytest.MonkeyPatch, seconds: int) -> None:
    later = datetime.now(UTC) + timedelta(seconds=seconds)
    monkeypatch.setattr(sessions_module, "utcnow", lambda: later)


async def test_idle_session_ends(app: Bast, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        assert "solo@x.io" in (await client.get("/")).text
        _shift_clock(monkeypatch, app.settings.session_idle_timeout + 5)
        response = await client.get("/")
    assert "home anonymous" in response.text
    assert await _sessions() == []  # the ended session was deleted


async def test_activity_keeps_a_session_alive(app: Bast, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    idle = app.settings.session_idle_timeout
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        _shift_clock(monkeypatch, idle - 10)
        assert "solo@x.io" in (await client.get("/")).text  # touches the session
        _shift_clock(monkeypatch, idle + 30)  # idle since sign-in, but not since the last visit
        assert "solo@x.io" in (await client.get("/")).text


async def test_absolute_timeout_ends_even_an_active_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async for app in built_app(tmp_path, session_idle_timeout=600, session_absolute_timeout=900):
        await make_world()
        async with browser(app) as client:
            await sign_in(client, "solo@x.io")
            for step in (500, 850):
                _shift_clock(monkeypatch, step)
                assert "solo@x.io" in (await client.get("/")).text
            _shift_clock(monkeypatch, 905)
            assert "home anonymous" in (await client.get("/")).text


async def test_post_with_an_ended_session_goes_to_sign_in(app: Bast, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        token = csrf_from((await client.get("/change-password")).text)
        _shift_clock(monkeypatch, app.settings.session_idle_timeout + 5)
        response = await client.post("/customers", data={"name": "Late", "email": "late@x.io", "_csrf": token})
    assert response.status_code == 303
    assert response.headers["location"] == "/sign-in"


# --- signing out -------------------------------------------------------------------------------------------------


async def test_sign_out_ends_the_session_on_the_server(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        cookie = session_cookie(client)
        response = await post_form(client, "/sign-out", {})
        assert response.status_code == 303
        assert response.headers["location"] == "/sign-in"
    assert await _sessions() == []
    async with browser(app) as replay:
        replay.cookies.set(SESSION, cookie or "", domain="testserver.local")
        assert "home anonymous" in (await replay.get("/")).text


async def test_sign_out_needs_a_csrf_token(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        response = await client.post("/sign-out")
    assert response.status_code == 403
    assert len(await _sessions()) == 1


async def test_sign_out_everywhere_ends_every_session_and_token(app: Bast, world: World) -> None:
    async with browser(app) as api:
        login = await api.post("/api/auth/login", json={"email": "solo@x.io", "password": PASSWORD})
        refresh = login.json()["refresh_token"]
    async with browser(app) as laptop, browser(app) as phone:
        await sign_in(laptop, "solo@x.io")
        await sign_in(phone, "solo@x.io")
        response = await post_form(phone, "/sign-out-everywhere", {})
        assert response.status_code == 303
        assert "home anonymous" in (await laptop.get("/")).text
        assert "home anonymous" in (await phone.get("/")).text
    async with browser(app) as api:
        refreshed = await api.post("/api/auth/refresh", json={"refresh_token": refresh})
    assert refreshed.status_code == 401


async def test_api_sign_out_everywhere_ends_browser_sessions(app: Bast, world: World) -> None:
    from tests.test_caller_queries import bearer

    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        async with browser(app) as api:
            response = await api.post("/api/auth/sign-out-everywhere", json={}, headers=bearer(world.solo))
        assert response.status_code == 200, response.text
        assert "home anonymous" in (await client.get("/")).text


# --- passwords ---------------------------------------------------------------------------------------------------


async def test_password_change_ends_other_sessions_and_renews_this_one(app: Bast, world: World) -> None:
    async with browser(app) as laptop, browser(app) as phone:
        await sign_in(laptop, "solo@x.io")
        await sign_in(phone, "solo@x.io")
        before = session_cookie(laptop)
        response = await post_form(
            laptop, "/change-password", {"current_password": PASSWORD, "new_password": NEW_PASSWORD}
        )
        assert response.status_code == 200, response.text
        assert "Your password was changed" in response.text
        after = session_cookie(laptop)
        assert after and after != before
        assert "solo@x.io" in (await laptop.get("/")).text
        assert "home anonymous" in (await phone.get("/")).text
    assert [row.token_hash for row in await _sessions()] == [hash_id(after)]
    async with browser(app) as client:
        assert (await sign_in(client, "solo@x.io", NEW_PASSWORD)).status_code == 303


async def test_password_change_with_wrong_current_password_changes_nothing(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        before = session_cookie(client)
        response = await post_form(
            client, "/change-password", {"current_password": "not my password", "new_password": NEW_PASSWORD}
        )
        assert response.status_code == 422
        assert "current password is wrong" in response.text
        assert session_cookie(client) == before
        assert "solo@x.io" in (await client.get("/")).text


async def test_password_change_refused_by_the_policy_shows_why(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        response = await post_form(client, "/change-password", {"current_password": PASSWORD, "new_password": "short"})
        assert response.status_code == 422
        assert "Must be at least 12 characters" in response.text
        assert "solo@x.io" in (await client.get("/")).text  # still signed in: nothing changed


async def test_the_change_password_form_leaves_the_minimum_to_the_policy(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        assert "minlength" not in (await client.get("/change-password")).text


async def test_password_reset_ends_every_session(app: Bast, world: World) -> None:
    token = "reset-token-for-the-views-tests"
    async with context(actor=SYSTEM, org=None):
        await PasswordReset(
            user_id=world.solo, token_hash=hash_token(token), expires_at=datetime.now(UTC) + timedelta(hours=1)
        ).save()
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        async with browser(app) as api:
            reset = await api.post("/api/auth/password-reset/confirm", json={"token": token, "password": NEW_PASSWORD})
        assert reset.status_code == 200, reset.text
        assert "home anonymous" in (await client.get("/")).text


# --- organizations -----------------------------------------------------------------------------------------------


async def test_removed_member_loses_the_organization_at_once(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        assert listed_customers((await client.get("/customers")).text) == ["Ada"]
        async with context(actor=SYSTEM, org=None):
            membership = await Membership.where(user_id=world.solo, organization_id=world.org).first()
            assert membership is not None
            await membership.delete()
        response = await client.get("/customers")
    assert response.status_code == 403
    assert "Ada" not in response.text


async def _set_status(user_id: int, org_id: int, status: str) -> None:
    async with context(actor=SYSTEM, org=None):
        membership = await Membership.where(user_id=user_id, organization_id=org_id).first()
        assert membership is not None
        membership.status = status
        await membership.save()


async def test_a_suspended_member_loses_the_organization_at_once_as_a_removed_one_does(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        assert listed_customers((await client.get("/customers")).text) == ["Ada"]
        await _set_status(world.solo, world.org, "suspended")
        suspended = await client.get("/customers")
        async with context(actor=SYSTEM, org=None):
            membership = await Membership.where(user_id=world.solo, organization_id=world.org).first()
            assert membership is not None
            await membership.delete()
        removed = await client.get("/customers")
    assert suspended.status_code == removed.status_code == 403
    assert "Ada" not in suspended.text


async def test_a_reinstated_member_gets_the_organization_back(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        await _set_status(world.solo, world.org, "suspended")
        assert (await client.get("/customers")).status_code == 403
        await _set_status(world.solo, world.org, "active")
        assert listed_customers((await client.get("/customers")).text) == ["Ada"]


async def test_signing_in_does_not_pick_a_suspended_membership(app: Bast, world: World) -> None:
    await _set_status(world.solo, world.org, "suspended")
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        response = await client.get("/customers")
    assert response.status_code == 403


async def test_signing_in_picks_the_only_active_membership(app: Bast, world: World) -> None:
    await _set_status(world.owner, world.org, "suspended")  # owner is in both: only other_org is active
    async with browser(app) as client:
        await sign_in(client, "owner@x.io")
        response = await client.get("/customers")
    assert listed_customers(response.text) == ["Grace"]


async def test_cannot_switch_to_an_organization_you_are_suspended_in(app: Bast, world: World) -> None:
    await _set_status(world.owner, world.other_org, "suspended")
    async with browser(app) as client:
        await sign_in(client, "owner@x.io")
        before = session_cookie(client)
        suspended = await post_form(client, "/organization", {"organization": str(world.other_org)})
        assert session_cookie(client) == before
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        not_member = await post_form(client, "/organization", {"organization": str(world.other_org)})
    assert suspended.status_code == not_member.status_code == 403
    assert suspended.text == not_member.text


async def test_a_member_the_apps_check_refuses_is_signed_in_in_no_organization(app: Bast, world: World) -> None:
    refused: set[int] = set()

    async def check(user_id: int, organization_id: int, role: str) -> bool:
        return user_id not in refused

    app._hooks.membership_check = check  # pyright: ignore[reportPrivateUsage]  # as Bast(membership_check=check) sets it
    async with browser(app) as client:
        await sign_in(client, "owner@x.io")
        refused.add(world.owner)
        switched = await post_form(client, "/organization", {"organization": str(world.other_org)})
        refused.clear()
        await post_form(client, "/organization", {"organization": str(world.org)})
        assert listed_customers((await client.get("/customers")).text) == ["Ada"]
        refused.add(world.owner)
        response = await client.get("/customers")
    assert switched.status_code == 403
    assert response.status_code == 403
    assert "Ada" not in response.text


async def test_signing_in_treats_a_membership_the_apps_check_refuses_as_a_removed_one(app: Bast, world: World) -> None:
    async def check(user_id: int, organization_id: int, role: str) -> bool:
        return organization_id != world.org

    app._hooks.membership_check = check  # pyright: ignore[reportPrivateUsage]  # as Bast(membership_check=check) sets it
    async with browser(app) as client:
        await sign_in(client, "owner@x.io")  # in both; the check refuses org, so other_org is their only one
        response = await client.get("/customers")
    assert listed_customers(response.text) == ["Grace"]


async def test_disabled_user_is_signed_out_at_once(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        async with context(actor=SYSTEM, org=None):
            user = await User.find_or_fail(world.solo)
            user.is_active = False
            await user.save()
        response = await client.get("/customers")
    assert response.status_code == 303
    assert response.headers["location"].startswith("/sign-in")


async def test_user_of_many_organizations_picks_one(app: Bast, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async with browser(app) as client:
        await sign_in(client, "owner@x.io")
        before = session_cookie(client)
        assert (await client.get("/customers")).status_code == 403  # in no organization yet
        response = await post_form(client, "/organization", {"organization": str(world.other_org), "next": "/customers"})
        assert response.status_code == 303
        assert session_cookie(client) != before
        monkeypatch.setattr(pages_module, "mask", lambda secret: "pgAda26zEuokDJQ")  # a token that spells a name
        shown = await client.get("/customers")
    assert csrf_from(shown.text) == "pgAda26zEuokDJQ"
    assert listed_customers(shown.text) == ["Grace"]


async def test_cannot_switch_to_an_organization_you_are_not_in(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        before = session_cookie(client)
        response = await post_form(client, "/organization", {"organization": str(world.other_org)})
        assert response.status_code == 403
        assert session_cookie(client) == before


# --- the API and the cookie --------------------------------------------------------------------------------------


async def test_api_routes_do_not_accept_the_session_cookie(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        response = await client.get("/api/customers", headers={"X-Organization": str(world.org)})
        me = await client.post("/api/me", json={})
    assert response.status_code in (401, 403)
    assert me.status_code in (401, 403)


# --- audit -------------------------------------------------------------------------------------------------------


def _flat(value: Any) -> str:
    return repr(value)


async def test_sign_in_sign_out_and_failures_are_audited_without_secrets(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io", "wrong password here")
        await sign_in(client, "solo@x.io")
        cookie = session_cookie(client) or ""
        await post_form(client, "/sign-out", {})
    signed_in = await _audit("sign_in")
    assert [(entry.outcome, entry.via) for entry in signed_in] == [("failed", "page"), ("succeeded", "page")]
    signed_out = await _audit("sign_out")
    assert [(entry.outcome, entry.via) for entry in signed_out] == [("succeeded", "page")]
    for entry in (*signed_in, *signed_out):
        text = _flat(entry.inputs)
        assert PASSWORD not in text and "wrong password here" not in text
        assert cookie not in text and hash_id(cookie) not in text


async def test_session_of_a_user_made_unverified_ends(tmp_path: Path) -> None:
    async for app in built_app(
        tmp_path, email_verification="required", email_verification_url="https://example.com/verify?token={token}"
    ):
        world = await make_world()
        async with browser(app) as client:
            await sign_in(client, "solo@x.io")
            assert "solo@x.io" in (await client.get("/")).text
            async with context(actor=SYSTEM, org=None):
                user = await User.find_or_fail(world.solo)
                user.email_verified = False
                await user.save()
            assert "home anonymous" in (await client.get("/")).text


async def test_purge_deletes_ended_sessions_of_browsers_that_never_come_back(
    app: Bast, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast.views.sessions import purge

    async with browser(app) as old, browser(app) as fresh:
        await sign_in(old, "solo@x.io")
        _shift_clock(monkeypatch, app.settings.session_idle_timeout - 30)
        await sign_in(fresh, "owner@x.io")
        assert len(await _sessions()) == 2
        _shift_clock(monkeypatch, app.settings.session_idle_timeout + 5)  # the first is idle, the second is not
        assert await purge(app.settings) == 1
        assert [session.user_id for session in await _sessions()] == [world.owner]
        assert "owner@x.io" in (await fresh.get("/")).text


async def test_signing_in_deletes_the_users_sessions_ended_by_sign_out_everywhere(app: Bast, world: World) -> None:
    async with browser(app) as laptop, browser(app) as phone, browser(app) as tablet:
        await sign_in(laptop, "solo@x.io")
        await sign_in(phone, "solo@x.io")
        await post_form(phone, "/sign-out-everywhere", {})
        await sign_in(tablet, "solo@x.io")
    assert len(await _sessions()) == 1  # the laptop's session (an old generation) went at the tablet's sign-in


async def test_a_stale_session_is_touched_once(app: Bast, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast.views.sessions import store

    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
    (session,) = await _sessions()
    seen = session.last_seen_at
    later, even_later = seen + timedelta(seconds=120), seen + timedelta(seconds=180)
    async with context(actor=SYSTEM, org=None):
        await store().touch(session.token_hash, later, seen)
        await store().touch(session.token_hash, even_later, seen)  # read the same stale value: writes nothing
    (session,) = await _sessions()
    assert session.last_seen_at.replace(tzinfo=None) == later.replace(tzinfo=None)


async def test_graphql_and_mcp_do_not_accept_the_session_cookie(tmp_path: Path) -> None:
    async for app in built_app(tmp_path, features=(*FEATURES, "mcp")):
        await make_world()
        from bast.testing.lifespan import running

        async with running(app), browser(app) as client:
            await sign_in(client, "solo@x.io")
            assert "solo@x.io" in (await client.get("/")).text  # the cookie is live
            graphql = await client.post("/graphql", json={"query": "{ me { email } }"})
            mcp = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "me",
                        "arguments": {},
                        "_meta": {
                            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                            "io.modelcontextprotocol/clientCapabilities": {},
                        },
                    },
                },
                headers={
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": "2026-07-28",
                    "Mcp-Method": "tools/call",
                    "Mcp-Name": "me",
                },
            )
        assert "solo@x.io" not in graphql.text
        assert graphql.status_code in (401, 403) or graphql.json().get("errors")
        # Anonymous to the tool door: `me` is not a tool it offers anonymous callers (a signed-in one is offered it).
        assert "solo@x.io" not in mcp.text
        assert mcp.json()["result"]["isError"] is True


def _cookie_names(response: httpx.Response) -> list[str]:
    return [value.split("=", 1)[0] for value in response.headers.get_list("set-cookie")]


async def test_each_cookie_is_set_once_per_response(app: Bast, world: World) -> None:
    async with browser(app) as client:
        form = await client.get("/sign-in")
        names = _cookie_names(form)
        assert len(names) == len(set(names)) and names, names
        await sign_in(client, "solo@x.io")
        stale = session_cookie(client)
        assert stale is not None
        await post_form(client, "/sign-out", {})
        client.cookies.set(SESSION, stale, domain="testserver.local")  # an ended session the browser still holds
        response = await sign_in(client, "solo@x.io")
        names = _cookie_names(response)
        assert names.count(SESSION) == 1, response.headers.get_list("set-cookie")
        assert "solo@x.io" in (await client.get("/")).text  # the cookie that won is the live one
