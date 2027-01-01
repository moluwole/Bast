"""`override=True`: an app subclass of `InviteMember`, `AcceptInvitation` or `Login` replaces the built-in under its
name, keeps the built-in's spec, and cannot replace a sealed part (design 17tnw2buww3, 2.1 and 2.2)."""

import inspect
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from bast import Bast, Context, Settings, actions
from bast.actions import ActionSpec, _registry_snapshot  # pyright: ignore[reportPrivateUsage]
from bast.auth.actions import Login
from bast.database import engine as bast_db
from bast.errors import ConfigurationError
from bast.organizations.actions import AcceptInvitation, CancelInvitation, EditInvitation, InviteMember, ListMembers
from bast.testing.database import test_database_url

FEATURES = ("database", "auth", "audit", "organizations", "mail")


@pytest.fixture(autouse=True)
def _own_registry() -> Iterator[None]:
    with _registry_snapshot():
        yield


def _builtin(name: str) -> ActionSpec:
    spec = actions.registry[name]
    assert actions.is_bast_action(spec.action_cls)
    return spec


# --- registration ---------------------------------------------------------------------------------------------


def test_an_override_replaces_the_builtin_under_its_name() -> None:
    builtin = _builtin("invite_member")

    class ShopInvite(InviteMember, override=True):
        """Invite, the shop's way."""

    spec = actions.registry["invite_member"]
    assert spec.action_cls is ShopInvite
    assert spec.overrides is builtin
    assert actions.displaced["invite_member"] is builtin
    for attribute in (
        "name", "switch", "policy", "path", "requires", "excluded_by", "graphql_name", "mutates", "audit_reads",
        "rate_limits", "organization_argument", "across_organizations", "description", "internal", "tool",
    ):
        assert getattr(spec, attribute) == getattr(builtin, attribute), attribute
    assert spec.input_model.model_fields.keys() == builtin.input_model.model_fields.keys()
    assert actions.spec_for(ShopInvite) is spec
    assert actions.spec_for(InviteMember) is builtin


def test_every_overridable_builtin_takes_an_override() -> None:
    for builtin in (AcceptInvitation, Login):
        name = actions.spec_for(builtin).name

        class Mine(builtin, override=True):  # type: ignore[valid-type, misc]
            """Mine."""

        assert actions.registry[name].action_cls is Mine


def test_an_abstract_intermediate_is_allowed() -> None:
    class Base(InviteMember, abstract=True):
        async def check(self, ctx: Context, draft: Any, extra: Any) -> None:
            return None

    assert actions.registry["invite_member"].action_cls is InviteMember

    class Final(Base, override=True):
        """Final."""

    assert actions.registry["invite_member"].action_cls is Final


def test_a_plain_subclass_is_still_a_separate_action() -> None:
    """Nothing that works today changes: without `override=True` a subclass registers under its own name."""

    class ShopPlainInvite(InviteMember):
        """A second invite action."""

        async def check(self, ctx: Context, draft: Any, extra: Any) -> None:
            raise AssertionError("never called")

    assert actions.registry["shop_plain_invite"].action_cls is ShopPlainInvite
    assert actions.registry["shop_plain_invite"].overrides is None
    assert actions.registry["invite_member"].action_cls is InviteMember


def test_an_override_keeps_the_builtins_shared_rate_limit_counters() -> None:
    """A guess through the sign-in form and one through the login API spend one budget, an override of login
    included: else overriding login would double an attacker's guesses per account."""
    from bast.rate_limits.table import resolve_table, shared_counters
    import bast.views.signin  # noqa: F401  # registers sign_in
    from bast.rate_limits.limits import RateLimit

    sign_in = actions.registry["sign_in"]

    class BudgetLogin(Login, override=True):
        """Login with the built-in's budget."""

    served = (actions.registry["login"], sign_in)
    assert actions.registry["login"].action_cls is BudgetLogin
    assert shared_counters(served) == {"sign_in": "login"}
    tight = (RateLimit("3/hour", by="input:email"),)
    table = resolve_table(actions.candidates(), served, (), {"login": tight})
    assert table["sign_in"] == tight


# --- refused --------------------------------------------------------------------------------------------------


def test_an_override_of_an_override_is_refused() -> None:
    class FirstLogin(Login, override=True):
        """Served."""

    with _refused("override"):

        class SecondLogin(FirstLogin, override=True):  # pyright: ignore[reportUnusedClass]
            """An override of the override."""

    assert actions.registry["login"].action_cls is FirstLogin


def test_a_plain_subclass_of_an_override_is_refused() -> None:
    """It would register under its own name with the override's hooks never run: Bast's handle runs them only
    for the served override. Subclass the built-in, or override the override's hooks in the override."""

    class FirstInvite(InviteMember, override=True):
        """Served."""

    with _refused("subclass of the override"):

        class SecondInvite(FirstInvite):  # pyright: ignore[reportUnusedClass]
            """A plain subclass."""


def _refused(match: str) -> Any:
    return pytest.raises(ConfigurationError, match=match)


def test_a_second_override_is_refused() -> None:
    class First(InviteMember, override=True):
        """First."""

    with _refused("already overridden"):

        class Second(InviteMember, override=True):  # pyright: ignore[reportUnusedClass]
            """Second."""

    assert actions.registry["invite_member"].action_cls is First


def test_override_with_a_name_is_refused() -> None:
    with _refused("cannot set `name`"):

        class Named(InviteMember, override=True):  # pyright: ignore[reportUnusedClass]
            """Named."""

            name = "invite_someone"


def test_override_and_abstract_together_are_refused() -> None:
    with _refused("abstract"):

        class Both(InviteMember, override=True, abstract=True):  # pyright: ignore[reportUnusedClass]
            """Both."""


def test_override_of_a_builtin_without_hooks_is_refused() -> None:
    with _refused(
        "InviteMember, LookupInvitation, AcceptInvitation, CancelInvitation, EditInvitation, Login, Register or "
        "RegisterWithoutOrganizations"
    ):

        class Listing(ListMembers, override=True):  # pyright: ignore[reportUnusedClass]
            """Listing."""


def test_override_of_an_app_action_is_refused() -> None:
    class AppThing(InviteMember):
        """An app action of its own."""

    with _refused("AppThing"):

        class OverThing(AppThing, override=True):  # pyright: ignore[reportUnusedClass]
            """Over it."""


@pytest.mark.parametrize("sealed", ["handle", "__init__", "__new__", "__getattribute__", "__getattr__", "__setattr__"])
def test_a_sealed_method_is_refused(sealed: str) -> None:
    async def replacement(self: Any, *args: Any, **kwargs: Any) -> Any:
        return None

    with _refused(f"`{sealed}`"):
        type("Sneaky", (InviteMember,), {"__doc__": "Sneaky.", sealed: replacement}, override=True)


@pytest.mark.parametrize(
    ("attribute", "value"),
    [
        ("policy", "public"),
        ("path", "/elsewhere"),
        ("requires", ("auth",)),
        ("mutates", False),
        ("rate_limits", ()),
        ("internal", True),
        ("__bast_switch__", "login"),
        ("__bast_hooks__", ("check",)),
    ],
)
def test_a_sealed_attribute_is_refused(attribute: str, value: object) -> None:
    with _refused(f"`{attribute}`"):
        type("Sneaky", (InviteMember,), {"__doc__": "Sneaky.", attribute: value}, override=True)


def test_a_mixin_before_the_builtin_cannot_replace_handle() -> None:
    class Mixin:
        async def handle(self, ctx: Context, email: str, role: str) -> dict[str, Any]:
            return {}

    with _refused("`handle`"):

        class Mixed(Mixin, InviteMember, override=True):  # type: ignore[misc]
            """Mixed."""


def test_a_mixin_before_the_builtin_cannot_replace_the_policy() -> None:
    class Loose:
        policy = "public"

    with _refused("`policy`"):

        class Mixed(Loose, InviteMember, override=True):  # type: ignore[misc]
            """Mixed."""


def test_a_custom_metaclass_is_refused() -> None:
    class Meta(type):
        pass

    with _refused("metaclass"):

        class Meta_(InviteMember, metaclass=Meta, override=True):  # type: ignore[misc]
            """Meta."""


def test_a_hook_must_be_async() -> None:
    with _refused("`check` must be"):

        class SyncHook(InviteMember, override=True):  # pyright: ignore[reportUnusedClass]
            """Sync."""

            def check(self, ctx: Context, draft: Any, extra: Any) -> None:  # type: ignore[override]
                return None


def test_a_hook_keeps_the_builtins_parameter_names() -> None:
    with _refused(r"`check`.*\(ctx, draft, extra\)"):

        class Renamed(InviteMember, override=True):  # pyright: ignore[reportUnusedClass]
            """Renamed."""

            async def check(self, ctx: Context, invite: Any, extra: Any) -> None:  # type: ignore[override]
                return None


def test_the_cancel_check_keeps_its_parameter_names() -> None:
    with _refused(r"`check`.*\(ctx, invitation, extra\)"):

        class Renamed(CancelInvitation, override=True):  # pyright: ignore[reportUnusedClass]
            """Renamed."""

            async def check(self, ctx: Context, invite: Any, extra: Any) -> None:  # type: ignore[override]
                return None


@pytest.mark.parametrize("wrapper", [staticmethod, classmethod, property])
def test_a_hook_must_be_a_plain_method(wrapper: Any) -> None:
    async def check(self: Any, ctx: Context, draft: Any, extra: Any) -> None:
        return None

    with _refused("`check` must be"):
        type("Wrapped", (InviteMember,), {"__doc__": "Wrapped.", "check": wrapper(check)}, override=True)


def test_hooks_are_listed_with_their_parameters() -> None:
    assert InviteMember.__bast_hooks__ == (
        "check", "created", "hold", "before_delivery", "credentials", "message", "delivered",
    )  # fmt: skip
    assert AcceptInvitation.__bast_hooks__ == ("check", "new_account", "accepted")
    assert CancelInvitation.__bast_hooks__ == ("check",)
    assert EditInvitation.__bast_hooks__ == ("check", "edited")
    assert Login.__bast_hooks__ == ("credentials", "confirm", "admit")
    for cls in (InviteMember, AcceptInvitation, CancelInvitation, EditInvitation, Login):
        for hook in cls.__bast_hooks__:
            assert inspect.iscoroutinefunction(getattr(cls, hook)), (cls, hook)


# --- served by an app ----------------------------------------------------------------------------------------


def _app(settings: Settings, tmp_path: Path, **kwargs: Any) -> Bast:
    configured = settings.model_copy(
        update={"database_url": test_database_url(tmp_path), "realtime_broker": "memory", "rate_limit_store": "memory"}
    )
    try:
        return Bast(features=FEATURES, settings=configured, **kwargs)
    finally:
        bast_db.reset()


def test_the_app_serves_the_override_in_place_of_the_builtin(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    class ServedInvite(InviteMember, override=True):
        """Served."""

    app = _app(settings, tmp_path)
    served = [spec for spec in app.specs if spec.name == "invite_member"]
    assert [spec.action_cls for spec in served] == [ServedInvite]


def test_switching_the_builtin_off_turns_the_override_off(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    class OffInvite(InviteMember, override=True):  # pyright: ignore[reportUnusedClass]
        """Off."""

    app = _app(settings, tmp_path, organization_actions={"invite_member": False})
    assert "invite_member" not in {spec.name for spec in app.specs}


def test_switching_cancel_off_turns_its_override_off(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    class OffCancel(CancelInvitation, override=True):  # pyright: ignore[reportUnusedClass]
        """Off."""

    app = _app(settings, tmp_path, organization_actions={"cancel_invitation": False})
    assert "cancel_invitation" not in {spec.name for spec in app.specs}


def test_the_link_checks_treat_the_override_as_the_builtin(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    """Bast's invite still mails a link to `accept_invitation`: an override of invite with accept off is refused."""

    class LinkedInvite(InviteMember, override=True):  # pyright: ignore[reportUnusedClass]
        """Linked."""

    with _refused("accept_invitation off"):
        _app(settings, tmp_path, organization_actions={"accept_invitation": False})


def test_a_page_running_the_builtin_by_class_runs_the_served_override() -> None:
    from bast.settings import Settings as BastSettings
    from bast.views.pages import PageDoor

    builtin = _builtin("invite_member")

    class PagedInvite(InviteMember, override=True):
        """Served to pages too."""

    served = actions.registry["invite_member"]
    door = PageDoor(runtime=None, settings=BastSettings(), served=[served], own=[])  # type: ignore[arg-type]
    assert door.find(InviteMember, builtin=False) is served
    assert door.find(PagedInvite, builtin=False) is served
    assert served.overrides is builtin
