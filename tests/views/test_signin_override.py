"""The cookie sign-in and Bast's login API with an app's `Login` override (design 17tnw2buww3, 2.5): both run its
hooks, with the one answer for a credential it does not confirm; with the login switch off, neither does."""

import hmac
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest

from bast import Bast, Context
from bast.actions import _registry_snapshot  # pyright: ignore[reportPrivateUsage]
from bast.auth import User
from bast.auth.actions import Login, LoginCredential
from bast.errors import PolicyDenied
from tests.support import shop_actions as _shop_actions  # noqa: F401  # registers once, outside any snapshot
from tests.views.support import World, browser, built_app, make_world, session_cookie, sign_in

ACCESS_CODE = "K7QMX2PZ4WNA"
calls: list[str] = []


@pytest.fixture(autouse=True)
def _code_login() -> Iterator[None]:
    calls.clear()
    with _registry_snapshot():

        class CodeLogin(Login, override=True):  # pyright: ignore[reportUnusedClass]
            """Sign in with a password or an access code; the code is refused for one address."""

            async def credentials(
                self, ctx: Context, user: User, password: str, password_ok: bool
            ) -> LoginCredential | None:
                calls.append("credentials")
                if password_ok:
                    return LoginCredential.PASSWORD
                if hmac.compare_digest(password.encode(), ACCESS_CODE.encode()):
                    return LoginCredential("access_code")
                return None

            async def confirm(self, ctx: Context, user: User, credential: LoginCredential) -> bool:
                calls.append(f"confirm:{credential}")
                return credential in (LoginCredential.PASSWORD, LoginCredential("access_code"))

            async def admit(self, ctx: Context, user: User, credential: LoginCredential) -> None:
                calls.append(f"admit:{credential}")
                if user.email == "owner@x.io" and credential == LoginCredential("access_code"):
                    raise PolicyDenied("Owners sign in with their password")

        yield


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[Bast]:
    async for built in built_app(tmp_path):
        yield built


@pytest.fixture
async def world(app: Bast) -> World:
    return await make_world()


async def test_the_sign_in_form_takes_the_overrides_credential(app: Bast, world: World) -> None:
    async with browser(app) as client:
        response = await sign_in(client, "solo@x.io", ACCESS_CODE)
        assert response.status_code == 303
        assert session_cookie(client) is not None
    assert calls == ["credentials", "confirm:access_code", "admit:access_code"]


async def test_a_credential_the_override_does_not_know_is_the_one_answer(app: Bast, world: World) -> None:
    async with browser(app) as client:
        response = await sign_in(client, "solo@x.io", "not the code nor the password")
        api = await client.post("/api/auth/login", json={"email": "solo@x.io", "password": "not the code either"})
    assert response.status_code == 401
    assert "Invalid email or password" in response.text
    assert api.status_code == 401
    assert api.json()["error"]["message"] == "Invalid email or password"
    assert session_cookie(client) is None


async def test_admit_refuses_with_its_own_answer_on_both_doors(app: Bast, world: World) -> None:
    async with browser(app) as client:
        response = await sign_in(client, "owner@x.io", ACCESS_CODE)
        api = await client.post("/api/auth/login", json={"email": "owner@x.io", "password": ACCESS_CODE})
    assert response.status_code == 403
    assert "Owners sign in with their password" in response.text
    assert api.status_code == 403
    assert session_cookie(client) is None


async def test_the_login_api_takes_the_overrides_credential(app: Bast, world: World) -> None:
    async with browser(app) as client:
        api = await client.post("/api/auth/login", json={"email": "solo@x.io", "password": ACCESS_CODE})
    assert api.status_code == 200, api.text
    assert "access_token" in api.json()


async def test_with_the_login_switch_off_the_sign_in_form_runs_no_hook(tmp_path: Path) -> None:
    async for app in built_app(tmp_path, options={"auth_actions": {"login": False}}):
        await make_world()
        async with browser(app) as client:
            refused = await sign_in(client, "solo@x.io", ACCESS_CODE)
            assert refused.status_code == 401
            assert (await sign_in(client, "solo@x.io")).status_code == 303
            assert (await client.post("/api/auth/login", json={"email": "solo@x.io", "password": "x"})).status_code == 404
        assert calls == []
