"""The hooks of `Login` (design 17tnw2buww3, 2.4): `credentials`, `confirm` and `admit`. Bast runs exactly one
argon2 verify whatever the account and the override; every failure before `admit` is the one invalid-credentials
answer; `admit` refusals come only after a correct credential."""

import hmac
import logging
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import update

import bast.auth.actions as auth_actions
from bast import run_action, settings as bast_settings
from bast._context import Context, context, system
from bast.actions import _registry_snapshot, spec_for  # pyright: ignore[reportPrivateUsage]
from bast.auth import User, hash_password
from bast.auth.actions import Login, LoginCredential, login_flow, signed_in_user
from bast.database import Database
from bast.errors import PolicyDenied, Unauthenticated
from bast.settings import Settings
from tests.auth.test_auth_actions import PASSWORD

SYSTEM = system("test")
ACCESS_CODE = "K7QMX2PZ4WNA"
calls: list[str] = []


@pytest.fixture(autouse=True)
def _own_registry() -> Iterator[None]:
    calls.clear()
    with _registry_snapshot():
        yield


@pytest.fixture
def verifies(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every argon2 verify Bast runs, by the hash it verified against."""
    seen: list[str] = []
    real = auth_actions.verify_password

    def counting(password: str, password_hash: str) -> bool:
        seen.append(password_hash)
        return real(password, password_hash)

    monkeypatch.setattr(auth_actions, "verify_password", counting)
    return seen


async def _user(email: str = "ada@example.com", *, active: bool = True) -> User:
    async with context(actor=SYSTEM, org=None):
        user = User(email=email, password_hash=hash_password(PASSWORD), name="Ada", is_active=active)
        await user.save()
        return user


def _access_code_login() -> type[Login]:
    class CodeLogin(Login, override=True):
        """Sign in with a password or the account's access code."""

        async def credentials(self, ctx: Context, user: User, password: str, password_ok: bool) -> LoginCredential | None:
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
            if user.name == "Barred":
                raise PolicyDenied("This account is barred")

    return CodeLogin


async def _login(cls: type[Login], email: str, password: str) -> dict[str, Any]:
    return await run_action(spec_for(cls), {"email": email, "password": password}, actor=_anon(), organization_id=None, via="internal")


def _anon() -> Any:
    from bast._context import ANONYMOUS

    return ANONYMOUS


# --- one argon2 verify, always ---------------------------------------------------------------------------------


@pytest.mark.parametrize("override", [False, True])
@pytest.mark.parametrize(
    ("case", "email", "password"),
    [
        ("unknown", "nobody@example.com", PASSWORD),
        ("inactive", "off@example.com", PASSWORD),
        ("wrong", "ada@example.com", "not the password at all"),
        ("right", "ada@example.com", PASSWORD),
        ("code", "ada@example.com", ACCESS_CODE),
    ],
)
async def test_exactly_one_argon2_verify(
    database: Database, verifies: list[str], override: bool, case: str, email: str, password: str
) -> None:
    await _user()
    await _user("off@example.com", active=False)
    cls = _access_code_login() if override else Login
    verifies.clear()
    succeeds = case == "right" or (case == "code" and override)
    if succeeds:
        assert "access_token" in await _login(cls, email, password)
    else:
        with pytest.raises(Unauthenticated, match="^Invalid email or password$"):
            await _login(cls, email, password)
    assert len(verifies) == 1
    if case in ("unknown", "inactive"):
        assert verifies == [auth_actions._dummy_hash()]  # pyright: ignore[reportPrivateUsage]


async def test_credentials_runs_only_for_an_existing_active_account(database: Database) -> None:
    await _user("off@example.com", active=False)
    cls = _access_code_login()
    for email in ("nobody@example.com", "off@example.com"):
        with pytest.raises(Unauthenticated):
            await _login(cls, email, ACCESS_CODE)
    assert calls == []


# --- the hooks ----------------------------------------------------------------------------------------------------


async def test_an_app_credential_signs_in_once_confirmed_and_admitted(database: Database) -> None:
    await _user()
    tokens = await _login(_access_code_login(), "ada@example.com", ACCESS_CODE)
    assert set(tokens) == {"access_token", "refresh_token", "token_type"}
    assert calls == ["credentials", "confirm:access_code", "admit:access_code"]


async def test_an_app_credential_is_refused_by_the_default_confirm(database: Database) -> None:
    class HalfLogin(Login, override=True):
        """Only credentials overridden."""

        async def credentials(self, ctx: Context, user: User, password: str, password_ok: bool) -> LoginCredential | None:
            return LoginCredential("access_code")

    await _user()
    with pytest.raises(Unauthenticated, match="^Invalid email or password$"):
        await _login(HalfLogin, "ada@example.com", ACCESS_CODE)


async def test_a_password_whose_hash_changed_is_refused_whatever_confirm_says(database: Database) -> None:
    """A reset committed during the slow verify: the locked row no longer has the verified hash."""

    class RacingLogin(Login, override=True):
        """The hash changes between the verify and the lock."""

        async def credentials(self, ctx: Context, user: User, password: str, password_ok: bool) -> LoginCredential | None:
            table = User.__table__
            await ctx.session.execute(update(table).where(table.c.id == user.id).values(password_hash="changed"))
            return LoginCredential.PASSWORD if password_ok else None

        async def confirm(self, ctx: Context, user: User, credential: LoginCredential) -> bool:
            return True

    await _user()
    with pytest.raises(Unauthenticated, match="^Invalid email or password$"):
        await _login(RacingLogin, "ada@example.com", PASSWORD)


@pytest.mark.parametrize("returned", ["password", True, 1, object()])
async def test_a_wrong_typed_credential_is_the_one_answer(
    database: Database, caplog: pytest.LogCaptureFixture, returned: object
) -> None:
    class OddLogin(Login, override=True):
        """Returns something that is not a LoginCredential."""

        async def credentials(self, ctx: Context, user: User, password: str, password_ok: bool) -> LoginCredential | None:
            return returned  # type: ignore[return-value]

    await _user()
    with caplog.at_level(logging.ERROR, logger="bast.auth"):
        with pytest.raises(Unauthenticated, match="^Invalid email or password$"):
            await _login(OddLogin, "ada@example.com", PASSWORD)
    assert "credentials" in caplog.text
    assert type(returned).__name__ in caplog.text
    if isinstance(returned, str):
        assert repr(returned) not in caplog.text  # by type only: the value may be a secret


@pytest.mark.parametrize("hook", ["credentials", "confirm"])
async def test_an_exception_in_credentials_or_confirm_is_the_one_answer(
    database: Database, caplog: pytest.LogCaptureFixture, hook: str
) -> None:
    class BoomLogin(Login, override=True):
        """Its hook fails."""

        if hook == "credentials":

            async def credentials(
                self, ctx: Context, user: User, password: str, password_ok: bool
            ) -> LoginCredential | None:
                int(password)  # an app's mistake: ValueError naming the password
                return None

        else:

            async def confirm(self, ctx: Context, user: User, credential: LoginCredential) -> bool:
                raise RuntimeError(f"the app's lookup failed for {PASSWORD}")

    cls = BoomLogin
    await _user()
    with caplog.at_level(logging.ERROR, logger="bast.auth"):
        with pytest.raises(Unauthenticated, match="^Invalid email or password$"):
            await _login(cls, "ada@example.com", PASSWORD)
    assert f"BoomLogin.{hook}" in caplog.text
    assert ("ValueError" if hook == "credentials" else "RuntimeError") in caplog.text
    assert PASSWORD not in caplog.text  # the exception's message and traceback are not logged: they may hold it


@pytest.mark.parametrize("returned", [1, None, "yes"])
async def test_a_confirm_that_is_not_a_bool_is_the_one_answer(database: Database, returned: object) -> None:
    class OddConfirm(Login, override=True):
        """Confirms with something that is not a bool."""

        async def confirm(self, ctx: Context, user: User, credential: LoginCredential) -> bool:
            return returned  # type: ignore[return-value]

    await _user()
    with pytest.raises(Unauthenticated, match="^Invalid email or password$"):
        await _login(OddConfirm, "ada@example.com", PASSWORD)


async def test_an_admit_refusal_comes_only_after_a_correct_credential(database: Database) -> None:
    cls = _access_code_login()
    barred = await _user("barred@example.com")
    async with context(actor=SYSTEM, org=None):
        stored = await User.find_or_fail(barred.id)
        stored.name = "Barred"
        await stored.save()
    with pytest.raises(PolicyDenied, match="This account is barred"):
        await _login(cls, "barred@example.com", PASSWORD)
    with pytest.raises(Unauthenticated, match="^Invalid email or password$"):
        await _login(cls, "barred@example.com", "not the password at all")


async def test_bast_email_verification_rule_runs_before_admit(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    cls = _access_code_login()
    async with context(actor=SYSTEM, org=None):
        user = User(email="new@example.com", password_hash=hash_password(PASSWORD), name="New", email_verified=False)
        await user.save()
    monkeypatch.setattr(bast_settings, "_settings", settings.model_copy(update={"email_verification": "required"}))
    with pytest.raises(PolicyDenied, match="Email address not verified"):
        await _login(cls, "new@example.com", PASSWORD)
    assert "admit:password" not in calls


# --- the cookie sign-in -----------------------------------------------------------------------------------------


async def test_the_cookie_sign_in_checks_through_the_override(database: Database) -> None:
    cls = _access_code_login()
    await _user()
    async with context(actor=SYSTEM, org=None) as ctx:
        user = await signed_in_user(ctx, "ada@example.com", ACCESS_CODE, login_flow(spec_for(cls)))
    assert user.email == "ada@example.com"
    assert calls == ["credentials", "confirm:access_code", "admit:access_code"]


def test_login_flow_is_only_a_served_override() -> None:
    assert login_flow(None) is None  # the app serves no override: switched off with the built-in, or none
    assert login_flow(spec_for(Login)) is None
    assert isinstance(login_flow(spec_for(_access_code_login())), Login)


async def test_without_an_override_the_cookie_sign_in_runs_no_hook(database: Database) -> None:
    await _user()
    async with context(actor=SYSTEM, org=None) as ctx:
        with pytest.raises(Unauthenticated):
            await signed_in_user(ctx, "ada@example.com", ACCESS_CODE)
        assert (await signed_in_user(ctx, "ada@example.com", PASSWORD)).email == "ada@example.com"


def test_a_login_credential_is_a_short_lower_case_word() -> None:
    assert LoginCredential.PASSWORD == "password"
    assert isinstance(LoginCredential("access_code"), str)
    for bad in ("", "Access", "has space", "x" * 33, "1st"):
        with pytest.raises(ValueError):
            LoginCredential(bad)


async def test_password_is_never_honoured_for_a_password_that_did_not_verify(database: Database) -> None:
    """An override answering PASSWORD for a wrong password signs no one in."""

    class EagerLogin(Login, override=True):
        """Always says password."""

        async def credentials(self, ctx: Context, user: User, password: str, password_ok: bool) -> LoginCredential | None:
            return LoginCredential.PASSWORD

        async def confirm(self, ctx: Context, user: User, credential: LoginCredential) -> bool:
            return True

    await _user()
    with pytest.raises(Unauthenticated, match="^Invalid email or password$"):
        await _login(EagerLogin, "ada@example.com", "not the password at all")
