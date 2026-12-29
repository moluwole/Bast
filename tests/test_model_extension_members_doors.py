"""An extension's methods and properties with a database and through every door (17tnw2bwxmu), on the app and the helpers of
tests/test_model_extensions_doors.py, so CI covers all five databases.

- They work on stored records, `async` ones that query and save included, and what Bast defines still runs.
- No property is in an answer.
- Bast itself never calls an extension's `__str__`, `__repr__` or properties: not when it signs someone in, checks a
  policy, writes the audit log or logs a line.
"""

import logging
import types
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from bast import Model, Settings
from bast._context import context, system
from bast.audit import AuditEntry
from bast.auth.models import User
from bast.errors import ConfigurationError, RelationNotLoaded
from bast.models import registry
from bast.organizations.models import Invitation, Membership, Organization
from bast.testing import TestClient
from tests import test_model_extensions_doors as doors

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

SYSTEM = system("test")
FEATURES = (*doors.FEATURES, "audit")
MEMBERS = {"shown", "once", "MAX"}
SECRET = "the text of the record"

CALLS: list[str] = []
"""Every member of `Loud` that ran."""


def _loud(name: str) -> Callable[[Any], str]:
    def called(self: Any) -> str:
        CALLS.append(f"{type(self).__name__}.{name}")
        return SECRET

    return called


def _label(self: Any) -> str:
    return f"record {self.id}"


async def _rename(self: Any, nickname: str) -> int:
    """Saves the record, and reads the table through its own class."""
    self.nickname = nickname
    await self.save()
    return await cast(Any, type(self)).query().where(nickname=nickname).count()


def _extended(base: type[Model]) -> type[Model]:
    """`base`, one of the app's extensions, with members that note each call."""
    return types.new_class(
        "Loud",
        (base,),
        {"abstract": True},
        lambda body: body.update(
            __str__=_loud("__str__"), __repr__=_loud("__repr__"), shown=property(_loud("shown")), once=property(_loud("once")),
            MAX=5, rename=_rename, label=_label,
        ),
    )


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async with (
        doors.built_app(
            FEATURES, tmp_path, settings, lambda m: {model: _extended(added) for model, added in m.EXTENSIONS.items()}
        ) as built,
        TestClient(built) as running,
    ):
        CALLS.clear()
        yield running


@pytest.fixture
def quiet(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """No member of the extension ran, and no log line holds a record's text."""
    caplog.set_level(logging.DEBUG)
    yield
    assert CALLS == []
    assert not [line for line in caplog.messages if SECRET in line]


FLOWS: list[Callable[[TestClient], Any]] = [
    doors.test_register_fills_the_defaults,
    doors.test_login_refresh_logout,
    doors.test_password_reset_and_change,
    doors.test_api_keys_create_list_revoke,
    doors.test_invite_and_accept,
]


@pytest.mark.parametrize("flow", FLOWS, ids=lambda flow: flow.__name__.removeprefix("test_"))
async def test_bast_never_calls_a_member_of_an_extension(client: TestClient, quiet: None, flow: Callable[[TestClient], Any]) -> None:
    await flow(client)
    async with context(actor=SYSTEM, org=None):
        assert await AuditEntry.query().count() > 0  # the audit log was written meanwhile


async def test_a_refused_sign_in_and_a_policy_check_call_none(client: TestClient, quiet: None) -> None:
    user = await client.users.create(email="ada@example.test", password=doors.PASSWORD, org="Acme")
    wrong = {"email": "ada@example.test", "password": "not the password at all"}
    (await client.anonymous().call("login", wrong)).assert_error("unauthenticated")
    (await client.anonymous().call("me_user", {})).assert_error("forbidden")
    (await client.as_user(user).call("me_user", {})).ok()


async def test_no_member_is_in_an_answer(client: TestClient, quiet: None) -> None:
    user = await client.users.create(email="ada@example.test", org="Acme")
    for action in ("me_user", "my_membership"):
        for via in doors._doors(client, action):  # pyright: ignore[reportPrivateUsage]
            shown = (await client.as_user(user).call(action, {}, via=via)).ok()
            assert not MEMBERS & set(shown), (action, via)


async def test_members_work_on_stored_records(client: TestClient) -> None:
    created = await client.users.create(email="ada@example.test", org="Acme")
    async with context(actor=SYSTEM, org=None):
        user: Any = await User.find_or_fail(created.id)
        assert (user.label(), user.MAX, user.shown, str(user)) == (f"record {created.id}", 5, SECRET, SECRET)
        assert await user.rename("ada") == 1
        assert cast(Any, await User.find_or_fail(created.id)).nickname == "ada"
        for model in (Organization, Membership):
            record: Any = await cast(Any, model).query().first()
            assert record.label() == f"record {record.id}"


async def test_a_loaded_link_follows_its_id_on_an_extended_model(client: TestClient) -> None:
    """The extension's own link and one of Bast's: another id forgets the loaded record, None over one clears the id."""
    app = doors._app()  # pyright: ignore[reportPrivateUsage]
    created = await client.users.create(email="ada@example.test", org="Acme")
    async with context(actor=SYSTEM, org=None):
        north, south = app.XaRegion(name="North"), app.XaRegion(name="South")
        await north.save()
        await south.save()
        membership: Any = await Membership.where(user_id=created.id).with_related("user").first_or_fail()
        assert membership.user.email == "ada@example.test"
        membership.region_id = north.id
        await membership.save()

        membership = await Membership.where(user_id=created.id).with_related("region").first_or_fail()
        assert membership.region.name == "North"
        membership.region_id = south.id
        with pytest.raises(RelationNotLoaded):
            membership.region  # noqa: B018
        await membership.save()

        membership = await Membership.where(user_id=created.id).with_related("region").first_or_fail()
        assert membership.region.name == "South"
        membership.region = None
        await membership.save()
        assert cast(Any, await Membership.find_or_fail(membership.id)).region_id is None


async def test_an_app_still_answers_after_another_one_is_refused(client: TestClient) -> None:
    created = await client.users.create(email="ada@example.test", password=doors.PASSWORD, org="Acme")
    refused = types.new_class("Bad", (Model,), {"abstract": True}, lambda body: body.update(save=_label))
    with pytest.raises(ConfigurationError, match="Bad.save: User already has save"):
        registry.configure(features=frozenset(FEATURES), extensions={User: (refused,)})
    (await client.anonymous().call("login", {"email": created.email, "password": doors.PASSWORD})).ok()
    for via in doors._doors(client, "me_user"):  # pyright: ignore[reportPrivateUsage]
        (await client.as_user(created).call("me_user", {}, via=via)).ok()
    async with context(actor=SYSTEM, org=None):
        user: Any = await User.find_or_fail(created.id)
        assert await user.rename("still here") == 1
        assert user.label() == f"record {created.id}"


async def test_what_bast_guards_still_runs(client: TestClient) -> None:
    """Membership's own `save` refuses to leave an organization with no owner, and a soft delete runs its hooks."""
    created = await client.users.create(email="ada@example.test", password=doors.PASSWORD, org="Acme")
    tokens = (await client.anonymous().call("login", {"email": created.email, "password": doors.PASSWORD})).ok()
    async with context(actor=SYSTEM, org=None):
        user = await User.find_or_fail(created.id)
        await user.soft_delete()
        assert await User.find(created.id) is None
        assert await User.with_deleted().where(id=created.id).count() == 1
    refused = await client.anonymous().call("refresh", {"refresh_token": tokens["refresh_token"]})
    refused.assert_error("unauthenticated")  # `_bast_soft_deleted` revoked it
    async with context(actor=SYSTEM, org=None):
        restored = await User.with_deleted().where(id=created.id).first_or_fail()
        await restored.restore()
        assert await User.find(created.id) is not None


def test_the_models_guards_are_the_ones_found(client: TestClient) -> None:
    assert Membership.save is vars(Membership)["save"]
    assert User.save is vars(Model)["save"] and Invitation.save is vars(Model)["save"]

