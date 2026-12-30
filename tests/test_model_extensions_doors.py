"""Model extensions through every door (17tnw2bu3a4), on tests/apps/extended_accounts.py and the test database, so
CI covers all five databases.

Bast's own auth and organization actions keep working with extension fields attached to User, Organization and
Membership and Invitation, and the rows they create carry the extensions' defaults. App actions that return a User or a
Membership show the extension fields (never a hidden one) through REST, GraphQL, the MCP tool door, the WebSocket
door and internal calls. The built-in outputs keep their fixed shape.
"""

import asyncio
import datetime
import importlib
import sys
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError

import bast.mcp.tokens  # noqa: F401  # McpToken registered at collection, as in the full suite (see the report)
from bast import Bast, Settings
from bast._context import context, system
from bast.auth.models import User
from bast.database import engine as bast_db
from bast.errors import InvalidInput, PolicyDenied, TransactionRolledBack
from bast.models.on_delete import EMULATED_ON_DELETE, delete_actions
from bast.organizations.actions import RemoveMember
from bast.organizations.models import Invitation, Membership, Organization
from bast.testing import TestClient, doors_for
from bast.testing.database import create_tables, drop_tables, test_database_url
from bast.testing.result import ALL_DOORS
from tests.auth.test_auth_actions import outbox, token_in

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

APP = "tests.apps.extended_accounts"
FEATURES = ("database", "auth", "organizations", "mail", "mcp", "realtime")
PLAIN_FEATURES = ("database", "auth", "mail", "mcp", "realtime")
SYSTEM = system("test")
PASSWORD = "password-for-tests"
NEW_PASSWORD = "a brand new passphrase"
MEMBER_KEYS = {"user_id", "name", "email", "role", "status", "joined_at"}
INVITED_KEYS = {"id", "email", "role", "expires_at"}


@asynccontextmanager
async def built_app(
    features: Sequence[str],
    tmp_path: Path,
    settings: Settings,
    extensions: Callable[[ModuleType], dict[Any, Any]],
) -> AsyncIterator[Bast]:
    """tests/testing/conftest.py's `built_app`, with `model_extensions` read from the freshly imported app module."""
    sys.modules.pop(APP, None)
    module = importlib.import_module(APP)
    url = test_database_url(tmp_path)
    built = Bast(
        modules=[APP],
        features=tuple(features),
        settings=settings.model_copy(update={"database_url": url}),
        model_extensions=extensions(module),
    )
    engine = built.database.engine
    try:
        await create_tables(engine)
        yield built
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async with built_app(FEATURES, tmp_path, settings, lambda m: m.EXTENSIONS) as built, TestClient(built) as c:
        yield c


@pytest.fixture
async def plain_client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    """The app without `organizations`, extending User alone."""
    async with built_app(PLAIN_FEATURES, tmp_path, settings, lambda m: {User: m.AccountFields}) as built, TestClient(
        built
    ) as c:
        yield c


def _app() -> Any:
    import tests.apps.extended_accounts as app

    return app


def _doors(client: TestClient, action: str) -> tuple[Any, ...]:
    doors = doors_for(client.app, action)
    assert "rest" in doors and "graphql" in doors and "internal" in doors, (action, doors)
    return doors


async def _stored_user(email: str) -> Any:
    async with context(actor=SYSTEM, org=None):
        return await User.where(email=email).first_or_fail()


async def _stored_membership(user_id: int, organization_id: int | None = None) -> Any:
    async with context(actor=SYSTEM, org=None):
        query = Membership.where(user_id=user_id)
        if organization_id is not None:
            query = Membership.where(user_id=user_id, organization_id=organization_id)
        return await query.first_or_fail()


def _token_mailed_to(email: str) -> str:
    [message] = [message for message in outbox() if email in str(message.to)]
    return token_in(message.text or "")


# --- Bast's own actions ----------------------------------------------------------------------------


async def test_register_fills_the_defaults(client: TestClient) -> None:
    for via in _doors(client, "register"):
        email = f"reg-{via}@example.test"
        inputs = {"email": email, "password": PASSWORD, "name": "Reg", "organization_name": f"Org {via}"}
        data = (await client.anonymous().call("register", inputs, via=via)).ok()
        # GraphQL answers the keys that do not apply (`ok`, `verification`) as null; the other doors leave them out.
        assert set(data) == {"access_token", "refresh_token", "token_type", "organization_id"} | ({"ok", "verification"} if via == "graphql" else set()), via

        user = await _stored_user(email)
        assert (user.is_test, user.nickname, user.secret_note) == (False, None, None), via
        membership = await _stored_membership(user.id)
        assert (membership.all_locations, membership.region_id, membership.role) == (True, None, "owner"), via
        async with context(actor=SYSTEM, org=None):
            organization: Any = await Organization.find_or_fail(membership.organization_id)
        assert (organization.onboarding_step, organization.created_by_id) == (0, None), via


async def test_register_without_organizations_fills_the_defaults(plain_client: TestClient) -> None:
    for via in _doors(plain_client, "register_without_organizations"):  # served as "register" (path and GraphQL)
        email = f"plain-{via}@example.test"
        inputs = {"email": email, "password": PASSWORD, "name": "Plain"}
        data = (await plain_client.anonymous().call("register_without_organizations", inputs, via=via)).ok()
        # GraphQL answers the keys that do not apply (`ok`, `verification`) as null; the other doors leave them out.
        assert set(data) == {"access_token", "refresh_token", "token_type"} | ({"ok", "verification"} if via == "graphql" else set()), via
        user = await _stored_user(email)
        assert (user.is_test, user.nickname) == (False, None), via


async def test_login_refresh_logout(client: TestClient) -> None:
    anonymous = client.anonymous()
    for via in _doors(client, "login"):
        email = f"login-{via}@example.test"
        await client.users.create(email=email, password=PASSWORD, is_test=True, nickname="lo")
        tokens = (await anonymous.call("login", {"email": email, "password": PASSWORD}, via=via)).ok()
        assert set(tokens) == {"access_token", "refresh_token", "token_type"}, via
        renewed = (await anonymous.call("refresh", {"refresh_token": tokens["refresh_token"]}, via=via)).ok()
        assert set(renewed) == {"access_token", "refresh_token", "token_type"}, via
        assert (await anonymous.call("logout", {"refresh_token": renewed["refresh_token"]}, via=via)).ok() == {"ok": True}
        (await anonymous.call("refresh", {"refresh_token": renewed["refresh_token"]}, via=via)).assert_error(
            "unauthenticated"
        )
        user = await _stored_user(email)
        assert (user.is_test, user.nickname) == (True, "lo"), via


async def test_password_reset_and_change(client: TestClient) -> None:
    anonymous = client.anonymous()
    for via in _doors(client, "reset_password"):
        email = f"reset-{via}@example.test"
        await client.users.create(email=email, password=PASSWORD, is_test=True)
        assert (await anonymous.call("request_password_reset", {"email": email}, via=via)).ok() == {"ok": True}
        token = _token_mailed_to(email)
        assert (await anonymous.call("reset_password", {"token": token, "password": NEW_PASSWORD}, via=via)).ok() == {
            "ok": True
        }
        (await anonymous.call("login", {"email": email, "password": NEW_PASSWORD}, via="internal")).ok()
        assert (await _stored_user(email)).is_test is True, via

    for via in _doors(client, "change_password"):
        email = f"change-{via}@example.test"
        user = await client.users.create(email=email, password=PASSWORD, nickname="ch")
        inputs = {"current_password": PASSWORD, "new_password": NEW_PASSWORD}
        assert (await client.as_user(user).call("change_password", inputs, via=via)).ok() == {"ok": True}
        (await anonymous.call("login", {"email": email, "password": NEW_PASSWORD}, via="internal")).ok()
        assert (await _stored_user(email)).nickname == "ch", via


async def test_api_keys_create_list_revoke(client: TestClient) -> None:
    for via in _doors(client, "create_api_key"):
        owner = await client.users.create(email=f"keys-{via}@example.test", org=f"Keys {via}")
        caller = client.as_user(owner)
        created = (await caller.call("create_api_key", {"name": f"key {via}", "role": "member"}, via=via)).ok()
        listed = (await caller.call("list_api_keys", {}, via=via)).ok()
        assert [row["id"] for row in listed] == [created["id"]], via
        assert set(listed[0]) == {"id", "name", "prefix", "role", "last_used_at", "created_at", "organization_id"}, via
        assert (await caller.call("revoke_api_key", {"id": created["id"]}, via=via)).ok() == {"ok": True}
        assert (await caller.call("list_api_keys", {}, via=via)).ok() == [], via


async def test_invite_and_accept(client: TestClient) -> None:
    for via in _doors(client, "accept_invitation"):
        owner = await client.users.create(email=f"inviter-{via}@example.test", org=f"Invite {via}")
        organization_id = (await _stored_membership(owner.id)).organization_id
        email = f"invited-{via}@example.test"
        invited = (await client.as_user(owner).call("invite_member", {"email": email, "role": "member"}, via=via)).ok()
        assert invited["email"] == email, via
        assert set(invited) == INVITED_KEYS, (via, invited)  # the built-in output keeps its shape
        async with context(actor=SYSTEM, org=None):
            invitation: Any = await Invitation.where(email=email).first_or_fail()
        assert (invitation.all_locations, invitation.access_note) == (True, None), via
        inputs = {"token": _token_mailed_to(email), "password": PASSWORD, "name": "Invited"}
        accepted = (await client.anonymous().call("accept_invitation", inputs, via=via)).ok()
        assert accepted["ok"] is True, via

        user = await _stored_user(email)
        assert (user.is_test, user.nickname) == (False, None), via
        membership = await _stored_membership(user.id, organization_id)
        assert (membership.all_locations, membership.region_id, membership.role) == (True, None, "member"), via


async def test_assign_role(plain_client: TestClient) -> None:
    for via in _doors(plain_client, "assign_role"):
        owner = await plain_client.users.create(email=f"granter-{via}@example.test", roles=["owner"])
        target = await plain_client.users.create(email=f"granted-{via}@example.test", is_test=True)
        inputs = {"user_id": target.id, "role": "admin"}
        assert (await plain_client.as_user(owner).call("assign_role", inputs, via=via)).ok() == {
            "user_id": target.id,
            "role": "admin",
        }, via


async def _owner_and_member(client: TestClient, label: str) -> tuple[User, User, int]:
    org = await client.orgs.create(f"Team {label}", onboarding_step=2)
    owner = await client.users.create(email=f"owner-{label}@example.test", org=org, role="owner")
    member = await client.users.create(email=f"member-{label}@example.test", org=org, role="member", is_test=True)
    return owner, member, org.id


async def test_suspend_and_reinstate(client: TestClient) -> None:
    for via in _doors(client, "suspend_member"):
        owner, member, org_id = await _owner_and_member(client, f"suspend-{via}")
        caller = client.as_user(owner)
        suspended = (await caller.call("suspend_member", {"user_id": member.id}, via=via)).ok()
        assert suspended == {"ok": True, "user_id": member.id, "status": "suspended"}, via
        reinstated = (await caller.call("reinstate_member", {"user_id": member.id}, via=via)).ok()
        assert reinstated == {"ok": True, "user_id": member.id, "status": "active"}, via
        membership = await _stored_membership(member.id, org_id)
        assert (membership.status, membership.all_locations) == ("active", True), via


async def test_remove_member(client: TestClient) -> None:
    for via in _doors(client, "remove_member"):
        owner, member, org_id = await _owner_and_member(client, f"remove-{via}")
        removed = (await client.as_user(owner).call("remove_member", {"user_id": member.id}, via=via)).ok()
        assert removed == {"ok": True, "user_id": member.id}, via
        async with context(actor=SYSTEM, org=None):
            assert await Membership.where(user_id=member.id, organization_id=org_id).first() is None, via


async def test_removing_or_suspending_a_member_takes_their_links(client: TestClient) -> None:
    """Bast deletes a removed member's membership with a plain statement; the links to it (`on_delete="set_null"`)
    are emptied on every database, Bast running the action where the database does not, and the action succeeds
    (17tnw2bux86, Shadow round 1). The invitations they sent are cancelled, not deleted (17tnw2bux87), so a link to
    one keeps pointing at the cancelled row."""
    app = _app()
    for action in ("remove_member", "suspend_member"):
        owner, member, org_id = await _owner_and_member(client, f"links-{action}")
        async with context(actor=SYSTEM, org=None):
            stored: Any = await Membership.where(user_id=member.id, organization_id=org_id).first_or_fail()
            stored.role = "admin"
            await stored.save()
        sent = await _invitation_in(client, member, f"sent-{action}@example.test")
        membership = await _stored_membership(member.id, org_id)
        async with context(actor=SYSTEM, org=org_id):
            zone = app.XaZone(name="Dock")
            await zone.save()
            invitation_link = app.XaInvitationZone(invitation_id=sent.id, zone_id=zone.id)
            await invitation_link.save()
            membership_link = app.XaMembershipZone(membership_id=membership.id, zone_id=zone.id)
            await membership_link.save()

        (await client.as_user(owner).call(action, {"user_id": member.id})).ok()

        async with context(actor=SYSTEM, org=org_id):
            assert (await app.XaInvitationZone.find_or_fail(invitation_link.id)).invitation_id == sent.id, action
            assert (await Invitation.find_or_fail(sent.id)).cancelled_at is not None, action
            linked = (await app.XaMembershipZone.find_or_fail(membership_link.id)).membership_id
        assert linked == (None if action == "remove_member" else membership.id), action


async def test_removing_a_member_a_row_still_points_at_is_refused(client: TestClient) -> None:
    """Bast's own DELETE statement of the membership, refused on every database as `delete()` is (17tnw2buwg0): the
    link another row has to it is not emptied either."""
    app = _app()
    owner, member, org_id = await _owner_and_member(client, "badge")
    membership = await _stored_membership(member.id, org_id)
    async with context(actor=SYSTEM, org=org_id):
        zone = app.XaZone(name="Dock")
        await zone.save()
        link = app.XaMembershipZone(membership_id=membership.id, zone_id=zone.id)
        await link.save()
        await app.XaMembershipBadge(membership_id=membership.id).save()

    refused = await client.as_user(owner).call("remove_member", {"user_id": member.id}, via="rest")

    refused.assert_error("validation_error")
    assert refused.message == "The request conflicts with existing data or contains an invalid value"
    async with context(actor=SYSTEM, org=org_id):
        assert await Membership.where(id=membership.id).first() is not None
        assert (await app.XaMembershipZone.find_or_fail(link.id)).membership_id == membership.id


async def test_a_caught_refusal_to_remove_a_member_commits_nothing(client: TestClient) -> None:
    """Code that calls the action itself and swallows the error keeps nothing of the refused removal: not the delete,
    and not the links Bast emptied before it (17tnw2buwg0)."""
    app = _app()
    _, member, org_id = await _owner_and_member(client, "caught")
    membership = await _stored_membership(member.id, org_id)
    async with context(actor=SYSTEM, org=org_id):
        zone = app.XaZone(name="Dock")
        await zone.save()
        link = app.XaMembershipZone(membership_id=membership.id, zone_id=zone.id)
        await link.save()
        await app.XaMembershipBadge(membership_id=membership.id).save()

    with pytest.raises(TransactionRolledBack):
        async with context(actor=SYSTEM, org=org_id) as ctx:
            with pytest.raises(IntegrityError):
                await RemoveMember().handle(ctx, member.id)

    async with context(actor=SYSTEM, org=org_id):
        assert await Membership.where(id=membership.id).first() is not None
        assert (await app.XaMembershipZone.find_or_fail(link.id)).membership_id == membership.id


async def test_a_cancelled_removal_of_a_member_commits_nothing(client: TestClient) -> None:
    """A timeout between the membership's DELETE and Bast's check, caught by the caller, keeps nothing either."""
    app = _app()
    _, member, org_id = await _owner_and_member(client, "cancelled")
    membership = await _stored_membership(member.id, org_id)
    async with context(actor=SYSTEM, org=org_id):
        zone = app.XaZone(name="Dock")
        await zone.save()
        link = app.XaMembershipZone(membership_id=membership.id, zone_id=zone.id)
        await link.save()

    table = Membership.__table__
    with suppress(TransactionRolledBack):  # raised where Bast runs the actions
        async with context(actor=SYSTEM, org=org_id) as ctx:
            with pytest.raises(asyncio.CancelledError):
                async with delete_actions(ctx.session, Membership, [membership.id]):
                    await ctx.session.execute(delete(table).where(table.c.id == membership.id))
                    raise asyncio.CancelledError
            if ctx.session.get_bind().dialect.name not in EMULATED_ON_DELETE:
                await ctx.session.rollback()  # there the database runs the actions with the DELETE: the caller's to undo

    async with context(actor=SYSTEM, org=org_id):
        assert await Membership.where(id=membership.id).first() is not None
        assert (await app.XaMembershipZone.find_or_fail(link.id)).membership_id == membership.id


async def test_list_members_shape_unchanged(client: TestClient) -> None:
    owner, member, _ = await _owner_and_member(client, "list")
    for via in _doors(client, "list_members"):
        rows = (await client.as_user(owner).call("list_members", {}, via=via)).ok()
        assert [row["user_id"] for row in rows] == [owner.id, member.id], via
        assert all(set(row) == MEMBER_KEYS for row in rows), (via, rows)


# --- app actions that read the extension fields ------------------------------------------------------


async def test_reading_extension_fields(client: TestClient) -> None:
    app = _app()
    async with context(actor=SYSTEM, org=None):
        region = app.XaRegion(name="North")
        await region.save()
    org = await client.orgs.create("Readers")
    ada = await client.users.create(email="ada@example.test", org=org, nickname="ada")
    bob = await client.users.create(email="bob@example.test", org=org, role="member")
    async with context(actor=SYSTEM, org=None):
        membership: Any = await Membership.where(user_id=ada.id).first_or_fail()
        membership.region_id = region.id
        membership.all_locations = False
        await membership.save()
        stored: Any = await User.find_or_fail(ada.id)
        stored.secret_note = "never shown"
        await stored.save()

    for action in ("me_user", "my_membership", "test_users"):
        assert doors_for(client.app, action) == ALL_DOORS, action

    for via in ALL_DOORS:
        me = (await client.as_user(ada).call("me_user", {}, via=via)).ok()
        assert (me["id"], me["is_test"], me["nickname"]) == (ada.id, False, "ada"), via
        assert "secret_note" not in me and "password_hash" not in me, (via, me)
        mine = (await client.as_user(ada).call("my_membership", {}, via=via)).ok()
        assert (mine["all_locations"], mine["region_id"]) == (False, region.id), (via, mine)
        assert (await client.as_user(ada).call("test_users", {}, via=via)).ok() == [], via

    elsewhere = await client.orgs.create("Elsewhere")
    await client.users.create(email="eve@example.test", org=elsewhere, is_test=True)  # a test account, not a member
    async with context(actor=SYSTEM, org=None):
        marked: Any = await User.find_or_fail(bob.id)
        marked.is_test = True
        await marked.save()

    for via in ALL_DOORS:  # User is not scoped to an organization: the action keeps to the caller's members
        found = (await client.as_user(ada).call("test_users", {}, via=via)).ok()
        assert [(row["id"], row["is_test"]) for row in found] == [(bob.id, True)], (via, found)
        assert "secret_note" not in found[0], via


async def test_reading_invitation_extension_fields(client: TestClient) -> None:
    org = await client.orgs.create("Inviters")
    other = await client.orgs.create("Others")
    ada = await client.users.create(email="ada@example.test", org=org, role="owner")
    eve = await client.users.create(email="eve@example.test", org=other, role="owner")
    (await client.as_user(ada).call("invite_member", {"email": "new@example.test", "role": "member"})).ok()
    (await client.as_user(eve).call("invite_member", {"email": "theirs@example.test", "role": "member"})).ok()
    async with context(actor=SYSTEM, org=None):
        invitation: Any = await Invitation.where(email="new@example.test").first_or_fail()
        invitation.all_locations = False
        invitation.access_note = "never shown"
        await invitation.save()

    assert doors_for(client.app, "org_invitations") == ALL_DOORS
    for via in ALL_DOORS:
        rows = (await client.as_user(ada).call("org_invitations", {}, via=via)).ok()
        assert [(row["email"], row["all_locations"]) for row in rows] == [("new@example.test", False)], (via, rows)
        assert "access_note" not in rows[0] and "token_hash" not in rows[0], (via, rows)


async def test_graphql_types_carry_extension_fields(client: TestClient) -> None:
    schema = await client.graphql("{ __schema { queryType { fields { name type { name kind ofType { name } } } } } }")
    [me_user] = [entry for entry in schema["data"]["__schema"]["queryType"]["fields"] if entry["name"] == "meUser"]
    type_name = me_user["type"]["name"] or me_user["type"]["ofType"]["name"]
    found = await client.graphql(
        "query ($name: String!) { __type(name: $name) { fields { name type { name kind ofType { name } } } } }",
        {"name": type_name},
    )
    fields = {entry["name"]: entry["type"] for entry in found["data"]["__type"]["fields"]}
    is_test = fields["isTest"]
    assert "Boolean" in (is_test["name"], (is_test["ofType"] or {}).get("name")), is_test
    assert "nickname" in fields
    assert "secretNote" not in fields and "passwordHash" not in fields


async def test_check_enforced(client: TestClient) -> None:
    with pytest.raises(InvalidInput):
        async with context(actor=SYSTEM, org=None):
            await Organization(name="Bad", slug="bad", onboarding_step=-1).save()  # pyright: ignore[reportCallIssue]
    async with context(actor=SYSTEM, org=None):
        assert await Organization.where(slug="bad").first() is None


async def test_sibling_table_pattern(client: TestClient) -> None:
    app = _app()
    acme = await client.orgs.create("Acme")
    other = await client.orgs.create("Other")
    ada = await client.users.create(email="ada@example.test", org=acme)
    membership = await _stored_membership(ada.id, acme.id)
    async with context(actor=SYSTEM, org=acme.id):
        zone = app.XaZone(name="Dock")
        await zone.save()
        link = app.XaMembershipZone(membership_id=membership.id, zone_id=zone.id)
        await link.save()
        found = await app.XaMembershipZone.where(membership_id=membership.id).get()
    assert [(row.membership_id, row.zone_id) for row in found] == [(membership.id, zone.id)]
    async with context(actor=SYSTEM, org=other.id):
        assert await app.XaMembershipZone.query().get() == []
        assert await app.XaMembershipZone.find(link.id) is None


async def test_sibling_table_refuses_a_duplicate_pair(client: TestClient) -> None:
    """The sibling's unique (membership_id, zone_id) index is the database's: a second link of the same pair is
    refused, and the first stays the only one."""
    app = _app()
    acme = await client.orgs.create("Acme")
    ada = await client.users.create(email="ada@example.test", org=acme)
    membership = await _stored_membership(ada.id, acme.id)
    async with context(actor=SYSTEM, org=acme.id):
        zone = app.XaZone(name="Dock")
        await zone.save()
        await app.XaMembershipZone(membership_id=membership.id, zone_id=zone.id).save()
    with pytest.raises(InvalidInput):
        async with context(actor=SYSTEM, org=acme.id):
            await app.XaMembershipZone(membership_id=membership.id, zone_id=zone.id).save()
    async with context(actor=SYSTEM, org=acme.id):
        assert len(await app.XaMembershipZone.query().get()) == 1


async def _invitation_in(client: TestClient, owner: Any, email: str) -> Any:
    (await client.as_user(owner).call("invite_member", {"email": email, "role": "member"})).ok()
    async with context(actor=SYSTEM, org=None):
        return await Invitation.where(email=email).first_or_fail()


async def test_invitation_sibling_table_pattern(client: TestClient) -> None:
    """A tenant sibling of Invitation (17tnw2bux86) is scoped like any tenant model."""
    app = _app()
    acme = await client.orgs.create("Acme")
    other = await client.orgs.create("Other")
    ada = await client.users.create(email="ada@example.test", org=acme, role="owner")
    invitation = await _invitation_in(client, ada, "new@example.test")
    async with context(actor=SYSTEM, org=acme.id):
        zone = app.XaZone(name="Dock")
        await zone.save()
        link = app.XaInvitationZone(invitation_id=invitation.id, zone_id=zone.id)
        await link.save()
        found = await app.XaInvitationZone.where(invitation_id=invitation.id).get()
    assert [(row.invitation_id, row.zone_id) for row in found] == [(invitation.id, zone.id)]
    async with context(actor=SYSTEM, org=other.id):
        assert await app.XaInvitationZone.query().get() == []


async def test_a_sibling_row_cannot_point_at_another_organizations_record(client: TestClient) -> None:
    """The same-organization check (17tnw2bux86): a tenant row's belongs-to a global model with its own
    organization_id (Invitation, Membership) must point at a row of the tenant row's organization, on create
    and when the reference changes. Nothing is written when it is refused."""
    app = _app()
    acme = await client.orgs.create("Acme")
    other = await client.orgs.create("Other")
    ada = await client.users.create(email="ada@example.test", org=acme, role="owner")
    eve = await client.users.create(email="eve@example.test", org=other, role="owner")
    ours = await _invitation_in(client, ada, "ours@example.test")
    theirs = await _invitation_in(client, eve, "theirs@example.test")
    their_membership = await _stored_membership(eve.id, other.id)
    our_membership = await _stored_membership(ada.id, acme.id)
    async with context(actor=SYSTEM, org=acme.id):
        zone = app.XaZone(name="Dock")
        await zone.save()

    refused = [
        (app.XaInvitationZone(invitation_id=theirs.id, zone_id=zone.id), "invitation_id", "Invitation"),
        (app.XaMembershipZone(membership_id=their_membership.id, zone_id=zone.id), "membership_id", "Membership"),
    ]
    for row, column, model in refused:
        with pytest.raises(InvalidInput) as raised:
            async with context(actor=SYSTEM, org=acme.id):
                await row.save()
        assert raised.value.details == {column: [{"code": "not_found", "message": f"No {model} with this id"}]}, raised.value.details
    async with context(actor=SYSTEM, org=acme.id):
        assert await app.XaInvitationZone.query().get() == []
        assert await app.XaMembershipZone.query().get() == []

    async with context(actor=SYSTEM, org=acme.id):  # a changed reference is checked too
        invitation_link = app.XaInvitationZone(invitation_id=ours.id, zone_id=zone.id)
        await invitation_link.save()
        membership_link = app.XaMembershipZone(membership_id=our_membership.id, zone_id=zone.id)
        await membership_link.save()
    for row, column, foreign in (
        (invitation_link, "invitation_id", theirs.id),
        (membership_link, "membership_id", their_membership.id),
    ):
        with pytest.raises(InvalidInput):
            async with context(actor=SYSTEM, org=acme.id):
                stored = await type(row).find_or_fail(row.id)
                setattr(stored, column, foreign)
                await stored.save()
    async with context(actor=SYSTEM, org=acme.id):
        assert (await app.XaInvitationZone.find_or_fail(invitation_link.id)).invitation_id == ours.id
        assert (await app.XaMembershipZone.find_or_fail(membership_link.id)).membership_id == our_membership.id


async def test_a_sibling_row_cannot_bring_a_new_record_of_another_organization(client: TestClient) -> None:
    """A Membership or Invitation built in the same save (held in the relation, not yet stored) is checked too:
    one of another organization is refused, and neither row is written."""
    app = _app()
    acme = await client.orgs.create("Acme")
    other = await client.orgs.create("Other")
    async with context(actor=SYSTEM, org=acme.id):
        zone = app.XaZone(name="Dock")
        await zone.save()
    foreign = Invitation(
        organization_id=other.id,
        email="pending@example.test",
        role="member",
        token_hash="f" * 64,
        expires_at=datetime.datetime(2030, 1, 1, tzinfo=datetime.UTC),
    )
    with pytest.raises(InvalidInput) as raised:
        async with context(actor=SYSTEM, org=acme.id):
            await app.XaInvitationZone(invitation=foreign, zone=zone).save()
    assert raised.value.details == {"invitation_id": [{"code": "not_found", "message": "No Invitation with this id"}]}
    async with context(actor=SYSTEM, org=None):
        assert await Invitation.where(email="pending@example.test").first() is None
    async with context(actor=SYSTEM, org=acme.id):
        assert await app.XaInvitationZone.query().get() == []
        ours = Invitation(  # one of the row's own organization is fine
            organization_id=acme.id,
            email="ours@example.test",
            role="member",
            token_hash="a" * 64,
            expires_at=datetime.datetime(2030, 1, 1, tzinfo=datetime.UTC),
        )
        await app.XaInvitationZone(invitation=ours, zone=zone).save()
        assert len(await app.XaInvitationZone.query().get()) == 1


async def test_a_new_record_whose_organization_column_and_relation_disagree_is_refused(client: TestClient) -> None:
    """The flush writes a held relation's key over the column, so a new Invitation with this organization's id but
    another organization held in `organization` is refused (Shadow round 2), and nothing is written."""
    app = _app()
    acme = await client.orgs.create("Acme")
    other = await client.orgs.create("Other")
    async with context(actor=SYSTEM, org=None):
        theirs = await Organization.find_or_fail(other.id)
    async with context(actor=SYSTEM, org=acme.id):
        zone = app.XaZone(name="Dock")
        await zone.save()
    foreign = Invitation(
        organization_id=acme.id,
        organization=theirs,
        email="mixed@example.test",
        role="member",
        token_hash="e" * 64,
        expires_at=datetime.datetime(2030, 1, 1, tzinfo=datetime.UTC),
    )
    with pytest.raises(InvalidInput):
        async with context(actor=SYSTEM, org=acme.id):
            await app.XaInvitationZone(invitation=foreign, zone=zone).save()
    async with context(actor=SYSTEM, org=None):
        assert await Invitation.where(email="mixed@example.test").first() is None


async def test_the_same_organization_check_through_the_relation(client: TestClient) -> None:
    """Assigning a stored record of another organization to the relation (not the id) is refused too, on create and
    on a change, and nothing is written."""
    app = _app()
    acme = await client.orgs.create("Acme")
    other = await client.orgs.create("Other")
    ada = await client.users.create(email="ada@example.test", org=acme, role="owner")
    eve = await client.users.create(email="eve@example.test", org=other, role="owner")
    ours = await _invitation_in(client, ada, "ours@example.test")
    theirs = await _invitation_in(client, eve, "theirs@example.test")
    async with context(actor=SYSTEM, org=acme.id):
        zone = app.XaZone(name="Dock")
        await zone.save()
    with pytest.raises(InvalidInput):
        async with context(actor=SYSTEM, org=acme.id):
            await app.XaInvitationZone(invitation=theirs, zone=zone).save()
    async with context(actor=SYSTEM, org=acme.id):
        link = app.XaInvitationZone(invitation=ours, zone=zone)
        await link.save()
    with pytest.raises(InvalidInput):
        async with context(actor=SYSTEM, org=acme.id):
            stored = await app.XaInvitationZone.find_or_fail(link.id)
            stored.invitation = theirs
            await stored.save()
    async with context(actor=SYSTEM, org=acme.id):
        assert [row.invitation_id for row in await app.XaInvitationZone.query().get()] == [ours.id]


async def test_the_same_organization_check_reads_a_belongs_to_organization(client: TestClient) -> None:
    """An app's global model tied to one organization through a belongs-to `Organization` of another name is
    checked by that column."""
    app = _app()
    acme = await client.orgs.create("Acme")
    other = await client.orgs.create("Other")
    async with context(actor=SYSTEM, org=None):
        ours = app.XaBranch(name="Ours", home_id=acme.id)
        await ours.save()
        theirs = app.XaBranch(name="Theirs", home_id=other.id)
        await theirs.save()
    async with context(actor=SYSTEM, org=acme.id):
        zone = app.XaZone(name="Dock")
        await zone.save()
        await app.XaBranchZone(branch_id=ours.id, zone_id=zone.id).save()
    with pytest.raises(InvalidInput) as raised:
        async with context(actor=SYSTEM, org=acme.id):
            await app.XaBranchZone(branch_id=theirs.id, zone_id=zone.id).save()
    assert raised.value.details == {"branch_id": [{"code": "not_found", "message": "No XaBranch with this id"}]}
    async with context(actor=SYSTEM, org=acme.id):
        assert [row.branch_id for row in await app.XaBranchZone.query().get()] == [ours.id]


async def test_a_link_to_a_row_of_no_organization_is_refused(client: TestClient) -> None:
    """A global row of a model tied to one organization but whose organization_id is NULL is no row of the
    caller's organization, so a tenant row cannot link to it: the check is exact (17tnw2bux86)."""
    app = _app()
    acme = await client.orgs.create("Acme")
    async with context(actor=SYSTEM, org=None):
        shared = app.XaTemplate(name="Shared")
        await shared.save()
        ours = app.XaTemplate(name="Ours", organization_id=acme.id)
        await ours.save()
    with pytest.raises(InvalidInput) as raised:
        async with context(actor=SYSTEM, org=acme.id):
            await app.XaTemplateUse(template_id=shared.id).save()
    assert raised.value.details == {"template_id": [{"code": "not_found", "message": "No XaTemplate with this id"}]}
    async with context(actor=SYSTEM, org=acme.id):
        await app.XaTemplateUse(template_id=ours.id).save()
        assert [row.template_id for row in await app.XaTemplateUse.query().get()] == [ours.id]


async def test_a_global_row_links_to_the_contexts_organization(client: TestClient) -> None:
    """A global row that belongs to no organization links to an invitation of the context's only (17tnw2bwgmt)."""
    app = _app()
    acme = await client.orgs.create("Acme")
    other = await client.orgs.create("Other")
    eve = await client.users.create(email="eve@example.test", org=other, role="owner")
    theirs = await _invitation_in(client, eve, "theirs@example.test")
    async with context(actor=SYSTEM, org=acme.id):
        with pytest.raises(InvalidInput):
            await app.XaInvitationLog(invitation_id=theirs.id).save()
    async with context(actor=SYSTEM, org=other.id):
        log = app.XaInvitationLog(invitation_id=theirs.id)
        await log.save()
    async with context(actor=SYSTEM, org=None):
        assert (await app.XaInvitationLog.find_or_fail(log.id)).invitation_id == theirs.id


async def test_a_sibling_link_needs_an_organization_context(client: TestClient) -> None:
    app = _app()
    acme = await client.orgs.create("Acme")
    ada = await client.users.create(email="ada@example.test", org=acme, role="owner")
    ours = await _invitation_in(client, ada, "ours@example.test")
    with pytest.raises(PolicyDenied):
        async with context(actor=SYSTEM, org=None):
            await app.XaInvitationZone(invitation_id=ours.id, zone_id=1).save()


async def test_extension_relations_load_and_set_null(client: TestClient) -> None:
    """An extension's belongs-to loads through `related()` like a declared one, and `on_delete="set_null"` clears
    it when the row it points at goes: the membership and the organization stay."""
    app = _app()
    org = await client.orgs.create("Linked")
    ada = await client.users.create(email="ada@example.test", org=org)
    founder = await client.users.create(email="founder@example.test")
    async with context(actor=SYSTEM, org=None):
        region = app.XaRegion(name="North")
        await region.save()
        membership: Any = await Membership.where(user_id=ada.id).first_or_fail()
        membership.region_id = region.id
        await membership.save()
        stored_org: Any = await Organization.find_or_fail(org.id)
        stored_org.created_by_id = founder.id
        await stored_org.save()

        loaded: Any = await membership.related("region")
        assert (loaded.id, loaded.name) == (region.id, "North")
        creator: Any = await stored_org.related("created_by")
        assert (creator.id, creator.email) == (founder.id, "founder@example.test")

        await region.delete()
        for own in await Membership.where(user_id=founder.id).get():  # their own organization's: it would refuse
            await own.delete()
        await (await User.find_or_fail(founder.id)).delete()
        after_membership: Any = await Membership.find_or_fail(membership.id)
        after_org: Any = await Organization.find_or_fail(org.id)
    assert after_membership.region_id is None
    assert after_org.created_by_id is None


async def test_users_grant_with_extensions(client: TestClient) -> None:
    """`panther users:grant --organization` (its `_grant`) makes the membership with the extensions' defaults and
    leaves the user's extension fields as they were."""
    from bast.cli import _grant  # pyright: ignore[reportPrivateUsage]

    org = await client.orgs.create("Granted", onboarding_step=1)
    ada = await client.users.create(email="ada@example.test", is_test=True, nickname="ada")
    message = await _grant(client.app, "ada@example.test", "admin", org.slug)
    assert message == f"Granted admin to ada@example.test in {org.slug}"
    membership = await _stored_membership(ada.id, org.id)
    assert (membership.role, membership.all_locations, membership.region_id) == ("admin", True, None)
    user = await _stored_user("ada@example.test")
    assert (user.is_test, user.nickname) == (True, "ada")


async def test_users_grant_app_wide_with_a_user_extension(plain_client: TestClient) -> None:
    from bast.auth.models import UserRole
    from bast.cli import _grant  # pyright: ignore[reportPrivateUsage]

    ada = await plain_client.users.create(email="ada@example.test", is_test=True)
    assert await _grant(plain_client.app, "ada@example.test", "editor", None) == "Granted editor to ada@example.test"
    async with context(actor=SYSTEM, org=None):
        assert [row.role for row in await UserRole.where(user_id=ada.id).get()] == ["editor"]
    assert (await _stored_user("ada@example.test")).is_test is True
