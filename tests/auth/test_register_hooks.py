"""The hooks and `Extra` of `Register` and `RegisterWithoutOrganizations` (17tnw2bv5tj): `new_account` before the
account is saved, `created` after Bast's writes, both inside the action's transaction, so that any exception rolls
the whole sign-up back."""

from collections.abc import Iterator
from typing import Any, Literal

import pytest

from bast import run_action, settings as bast_settings
from bast._context import ANONYMOUS, Actor, Context, context, current_context, system
from bast.actions import ExtraInput, _registry_snapshot, spec_for  # pyright: ignore[reportPrivateUsage]
from bast.audit import AuditEntry
from bast.auth import User
from bast.auth.actions import Register, RegisterWithoutOrganizations
from bast.database import Database
from bast.errors import InvalidInput, PolicyDenied
from bast.organizations import Membership, Organization
from bast.settings import Settings
from tests.auth.test_auth_actions import PASSWORD, outbox
from tests.support.shop_models import Customer

SYSTEM = system("test")
calls: list[tuple[str, Any]] = []


@pytest.fixture(autouse=True)
def _own_registry() -> Iterator[None]:
    calls.clear()
    with _registry_snapshot():
        yield


class _Terms(ExtraInput):
    accept_terms: Literal[True]
    referral: str | None = None


def _register_override() -> type[Register]:
    class ShopRegister(Register, override=True):
        """Sign up, accepting the terms, and seed the new shop."""

        Extra = _Terms

        async def new_account(self, ctx: Context, user: User, extra: ExtraInput) -> None:
            assert isinstance(extra, _Terms)
            calls.append(("new_account", (ctx.organization_id, user.id, user.email, extra.referral)))
            if user.name == "Refused":
                raise PolicyDenied("Sign-up is closed")
            user.name = f"{user.name} (terms accepted)"

        async def created(
            self,
            scoped: Context | None,
            user: User,
            organization: Organization | None,
            membership: Membership | None,
            extra: ExtraInput,
        ) -> None:
            assert scoped is not None and organization is not None and membership is not None
            calls.append(("created", (user.id, organization.name, membership.role, len(outbox()))))
            calls.append(("scoped", (scoped.organization_id, scoped.actor, current_context() is scoped)))
            await Customer(name="Default", email=user.email).save()
            if user.email.startswith("late"):
                raise InvalidInput("No shops today", details={"organization_name": "No shops today"})
            if user.email.startswith("crash"):
                raise RuntimeError("seeding failed")

    return ShopRegister


def _user_only_override() -> type[RegisterWithoutOrganizations]:
    class TermsRegister(RegisterWithoutOrganizations, override=True):
        """Sign up, accepting the terms."""

        Extra = _Terms

        async def new_account(self, ctx: Context, user: User, extra: ExtraInput) -> None:
            calls.append(("new_account", (ctx.organization_id, user.id, user.email)))

        async def created(
            self,
            scoped: Context | None,
            user: User,
            organization: Organization | None,
            membership: Membership | None,
            extra: ExtraInput,
        ) -> None:
            calls.append(("created", (scoped, user.id, organization, membership)))
            if user.email.startswith("late"):
                raise PolicyDenied("Not today")

    return TermsRegister


async def _register(cls: type[Register] | type[RegisterWithoutOrganizations], **payload: Any) -> dict[str, Any]:
    values = {"email": "owner@example.com", "password": PASSWORD, "name": "Owner", **payload}
    return await run_action(spec_for(cls), values, actor=ANONYMOUS, organization_id=None, via="internal")


async def _nothing_written(email: str) -> None:
    async with context(actor=SYSTEM, org=None):
        assert await User.where(email=email).first() is None
        assert await Organization.where().get() == []
        assert await Membership.where().get() == []


def _use(settings: Settings, monkeypatch: pytest.MonkeyPatch, **update: Any) -> None:
    monkeypatch.setattr(bast_settings, "_settings", settings.model_copy(update=update))


# --- Register ----------------------------------------------------------------------------------------------------


async def test_register_hooks_run_in_order_with_the_user_the_organization_and_the_extra(database: Database) -> None:
    cls = _register_override()

    result = await _register(cls, organization_name="Acme", accept_terms=True, referral="friend")

    assert "access_token" in result and "organization_id" in result
    assert [name for name, _ in calls] == ["new_account", "created", "scoped"]
    # new_account: no organization yet, the account unsaved
    assert calls[0][1] == (None, None, "owner@example.com", "friend")
    async with context(actor=SYSTEM, org=None):
        user = await User.where(email="owner@example.com").first_or_fail()
        organization = await Organization.where().first_or_fail()
    assert calls[1][1] == (user.id, "Acme", "owner", 0)  # saved; nothing mailed yet
    assert user.name == "Owner (terms accepted)"  # set in new_account, saved with the account
    assert calls[2][1] == (organization.id, Actor(type="user", id=str(user.id), roles=frozenset({"owner"})), True)


async def test_created_writes_tenant_rows_in_the_new_organization(database: Database) -> None:
    cls = _register_override()

    await _register(cls, organization_name="Acme", accept_terms=True)

    async with context(actor=SYSTEM, org=None):
        organization = await Organization.where().first_or_fail()
    async with context(actor=SYSTEM, org=organization.id):
        [customer] = await Customer.where().get()
    assert (customer.email, customer.organization_id) == ("owner@example.com", organization.id)


async def test_extra_is_validated_before_anything_is_written(database: Database) -> None:
    cls = _register_override()

    with pytest.raises(InvalidInput) as refused:
        await _register(cls, organization_name="Acme", accept_terms=False)

    assert "accept_terms" in str(refused.value.details)
    assert calls == []
    await _nothing_written("owner@example.com")


async def test_a_refusal_in_new_account_writes_nothing(database: Database) -> None:
    cls = _register_override()

    with pytest.raises(PolicyDenied):
        await _register(cls, name="Refused", organization_name="Acme", accept_terms=True)

    await _nothing_written("owner@example.com")


@pytest.mark.parametrize("verification", ["optional", "required"])
@pytest.mark.parametrize(("email", "error"), [("late@example.com", InvalidInput), ("crash@example.com", RuntimeError)])
async def test_any_exception_in_created_rolls_the_whole_sign_up_back(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    email: str,
    error: type[Exception],
    verification: str,
) -> None:
    _use(settings, monkeypatch, email_verification=verification)
    cls = _register_override()

    with pytest.raises(error):
        await _register(cls, email=email, organization_name="Acme", accept_terms=True)

    await _nothing_written(email)
    async with context(actor=SYSTEM, org=None):
        assert await Customer.where().get() == []
    assert outbox() == []  # the verification mail was never queued


async def test_the_audit_entry_records_the_new_organization(database: Database) -> None:
    cls = _register_override()

    await _register(cls, organization_name="Acme", accept_terms=True)

    async with context(actor=SYSTEM, org=None):
        organization = await Organization.where().first_or_fail()
        [entry] = await AuditEntry.where(action="register").get()
    assert (entry.outcome, entry.organization_id) == ("succeeded", organization.id)


async def test_without_an_override_no_hook_runs_and_the_audit_is_unchanged(database: Database) -> None:
    await _register(Register, organization_name="Acme")

    async with context(actor=SYSTEM, org=None):
        [entry] = await AuditEntry.where(action="register").get()
    assert entry.organization_id is None
    assert calls == []


# --- RegisterWithoutOrganizations -------------------------------------------------------------------------------


@pytest.fixture
def user_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """As an app built with `REGISTER_ORGANIZATION=off`: the user-only register is served with organizations on."""
    from bast.hooks import get_hooks

    monkeypatch.setattr(get_hooks(), "register_user_only", True)


async def test_user_only_register_hooks_get_no_organization(database: Database, user_only: None) -> None:
    cls = _user_only_override()

    result = await _register(cls, accept_terms=True)

    assert "access_token" in result
    async with context(actor=SYSTEM, org=None):
        user = await User.where(email="owner@example.com").first_or_fail()
    assert calls == [
        ("new_account", (None, None, "owner@example.com")),
        ("created", (None, user.id, None, None)),
    ]


async def test_a_refusal_in_user_only_created_rolls_the_account_back(database: Database, user_only: None) -> None:
    cls = _user_only_override()

    with pytest.raises(PolicyDenied):
        await _register(cls, email="late@example.com", accept_terms=True)

    await _nothing_written("late@example.com")


def test_an_extra_field_cannot_take_organization_name() -> None:
    from bast.errors import ConfigurationError

    class Clash(ExtraInput):
        organization_name: str

    with pytest.raises(ConfigurationError, match="organization_name"):

        class ClashingRegister(Register, override=True):  # pyright: ignore[reportUnusedClass]
            """Sign up."""

            Extra = Clash
