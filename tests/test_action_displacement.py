"""An app action may take the name of a built-in auth action; the built-in is displaced, not lost."""

from typing import ClassVar

import pytest

import bast.auth.actions as auth_actions
from bast import Action, Context, actions
from bast.actions import spec_for
from bast.auth.actions import Login, RegisterWithoutOrganizations
from bast.auth.verification import ConfirmEmail
from bast.errors import ConfigurationError

SWITCH_NAMES = {
    "register", "login", "refresh", "logout", "request_password_reset", "reset_password", "change_password",
    "sign_out_everywhere", "create_api_key", "list_api_keys", "revoke_api_key", "rotate_api_key", "assign_role",
    "confirm_email", "request_email_verification", "change_email",
}  # fmt: skip
ORGANIZATION_SWITCH_NAMES = {
    "invite_member", "accept_invitation", "list_members", "remove_member", "suspend_member", "reinstate_member",
    "list_invitations", "resend_invitation", "cancel_invitation", "edit_invitation", "lookup_invitation",
}  # fmt: skip


def test_builtins_carry_their_switch() -> None:
    assert spec_for(Login).switch == "login"
    assert spec_for(RegisterWithoutOrganizations).switch == "register"
    assert spec_for(ConfirmEmail).switch == "confirm_email"
    switched = [s for s in actions.registry.values() if s.switch is not None]
    assert all(s.action_cls.__module__.startswith(("bast.auth", "bast.organizations")) for s in switched)
    assert {s.switch for s in switched} == SWITCH_NAMES | ORGANIZATION_SWITCH_NAMES


def test_app_action_takes_a_builtin_name() -> None:
    class AppLogin(Action):
        """The app's own login."""

        name = "login"
        policy = "public"

        async def handle(self, ctx: Context, email: str) -> dict[str, bool]:
            return {"ok": True}

    assert actions.registry["login"].action_cls is AppLogin
    assert actions.displaced["login"].action_cls is auth_actions.Login
    assert spec_for(auth_actions.Login).name == "login"
    assert spec_for(AppLogin).switch is None


def test_builtin_declared_after_the_app_action() -> None:
    actions.registry.pop("login")

    class AppLogin(Action):
        """The app's own login."""

        name = "login"
        policy = "public"

        async def handle(self, ctx: Context, email: str) -> dict[str, bool]:
            return {"ok": True}

    class Fake(Action):
        """Stands in for Bast's login."""

        __module__ = "bast.auth.fake"
        __bast_switch__ = "login"
        name = "login"
        policy = "public"

        async def handle(self, ctx: Context) -> dict[str, bool]:
            return {"ok": True}

    assert actions.registry["login"].action_cls is AppLogin
    assert actions.displaced["login"].action_cls is Fake


def test_two_app_actions_with_one_name_still_clash() -> None:
    class Ping(Action):  # pyright: ignore[reportUnusedClass]
        """Ping."""

        policy = "public"

        async def handle(self, ctx: Context) -> None: ...

    with pytest.raises(ConfigurationError, match="already registered"):

        class PingAgain(Action):  # pyright: ignore[reportUnusedClass]
            """Ping again."""

            name = "ping"
            policy = "public"

            async def handle(self, ctx: Context) -> None: ...

    class AppLogin(Action):  # pyright: ignore[reportUnusedClass]
        """The app's own login."""

        name = "login"
        policy = "public"

        async def handle(self, ctx: Context) -> None: ...

    with pytest.raises(ConfigurationError, match="already registered"):

        class SecondLogin(Action):  # pyright: ignore[reportUnusedClass]
            """A second one."""

            name = "login"
            policy = "public"

            async def handle(self, ctx: Context) -> None: ...


def test_app_cannot_mark_itself_switchable() -> None:
    class Ping(Action):  # pyright: ignore[reportUnusedClass]
        """Ping."""

        __bast_switch__: ClassVar[str] = "login"
        policy = "public"

        async def handle(self, ctx: Context) -> None: ...

    assert spec_for(Ping).switch is None


def test_snapshot_restores_displaced() -> None:
    with actions._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class AppLogin(Action):  # pyright: ignore[reportUnusedClass]
            """The app's own login."""

            name = "login"
            policy = "public"

            async def handle(self, ctx: Context) -> None: ...

        assert "login" in actions.displaced
    assert "login" not in actions.displaced
    assert actions.registry["login"].action_cls is auth_actions.Login


def test_candidates_has_both() -> None:
    class AppLogin(Action):  # pyright: ignore[reportUnusedClass]
        """The app's own login."""

        name = "login"
        policy = "public"

        async def handle(self, ctx: Context) -> None: ...

    classes = {s.action_cls for s in actions.candidates()}
    assert {AppLogin, auth_actions.Login} <= classes


def test_is_bast_action() -> None:
    from bast.actions import is_bast_action

    assert is_bast_action(Login)
    assert is_bast_action(ConfirmEmail)
    assert not is_bast_action(type("Mine", (), {"__module__": "myapp.auth"}))
    assert not is_bast_action(type("Lookalike", (), {"__module__": "bastion.auth"}))
    assert is_bast_action(type("Top", (), {"__module__": "bast"}))


def test_search_suite_isolation_puts_a_displaced_built_in_back() -> None:
    """The search suite's isolation leaves only Bast's own actions: a built-in an app action displaced is in the
    registry inside, and the app's action is back on top afterwards."""
    from bast.testing.search import _isolated  # pyright: ignore[reportPrivateUsage]

    class AppLogin(Action):
        """The app's own login."""

        name = "login"
        policy = "public"

        async def handle(self, ctx: Context, email: str) -> dict[str, bool]:
            return {"ok": True}

    with _isolated():
        assert actions.registry["login"].action_cls is Login
        assert "login" not in actions.displaced
    assert actions.registry["login"].action_cls is AppLogin
    assert actions.displaced["login"].action_cls is Login
