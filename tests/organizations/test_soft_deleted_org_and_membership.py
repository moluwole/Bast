"""A soft-deleted organization or membership loses access at once, and a soft-deleted user's memberships count
nowhere (ClickUp 17tnw2bu95x, G38 part 2, Task 9).

- The organization step's one query requires a live organization and a live membership: a caller acting in a
  soft-deleted organization, or with a soft-deleted membership, is refused exactly as a non-member is (the
  configured `ORGANIZATION_REFUSAL`), on every door, cookie sessions and personal MCP tokens included.
- An API key of a soft-deleted organization is refused in the same way; restoring the organization brings its
  memberships and keys back as they were (an organization's soft delete revokes nothing).
- `RemoveMember` follows `DELETE_MODE`; `Membership._bast_soft_deleted` deletes the member's MCP tokens in that
  organization and emits `member.removed`, so realtime closes their connections there at once.
- The owner counts, ListMembers and notifications leave out deleted memberships and deleted users' memberships.
- Re-adding a member (accepting an invitation, `users:grant`) restores the soft-deleted row as a fresh add sets it:
  the new role, `active`, and joined now.

The API doors are tested on tests/apps/testing_auth_app.py, the cookie sessions on the views test app
(tests/views/support.py).
"""

import sys
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import pytest
from sqlalchemy import select, update

from bast import Bast
from bast._context import Context, context, system
from bast.auth import User, issue_access_token, new_opaque_token
from bast.auth.request import resolve_stored_api_key
from bast.database import engine as bast_db
from bast.errors import InvalidInput
from bast.hooks import CallerDenied
from bast.mcp.tokens import McpToken
from bast.notifications import InAppContent, Notification, notify
from bast.notifications.models import InAppNotification
from bast.organizations import Invitation, Membership, Organization
from bast.organizations.request import resolve_stored_member
from bast.realtime import CloseCode
from bast.settings import DEFAULT_DELETE_MODE, Settings
from bast.testing import TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url
from bast.testing.doors import doors_for
from bast.testing.result import ALL_DOORS, Result
from tests.support.mcp_tokens import make_token
from tests.views.support import browser, built_app, listed_customers, make_world, sign_in

APP: Final = "tests.apps.testing_auth_app"
FEATURES: Final = ("database", "auth", "organizations", "audit", "mail", "mcp", "realtime", "notifications")
SEED: Final = system("seed")
PASSWORD: Final = "password-for-tests"  # `client.users.create`'s
NOT_A_MEMBER: Final = "You are not a member of this organization"

type AppFactory = Callable[..., AbstractAsyncContextManager[TestClient]]


@pytest.fixture
def auth_app(tmp_path: Path, settings: Settings, fresh_process: None) -> AppFactory:
    """Build and run the app: `async with auth_app(**settings) as client`."""

    @asynccontextmanager
    async def build(**overrides: Any) -> AsyncIterator[TestClient]:
        sys.modules.pop(APP, None)
        configured = settings.model_copy(update={"database_url": test_database_url(tmp_path), **overrides})
        app = Bast(modules=[APP], features=FEATURES, settings=configured)
        engine = app.database.engine
        try:
            await create_tables(engine)
            async with TestClient(app) as client:
                yield client
        finally:
            try:
                await drop_tables(engine)
            finally:
                await engine.dispose()
                bast_db.reset()

    return build


@pytest.fixture
async def client(auth_app: AppFactory) -> AsyncIterator[TestClient]:
    async with auth_app() as running:
        yield running


# --- helpers -------------------------------------------------------------------------------------------


async def soft_delete_org(org_id: int) -> None:
    async with context(actor=SEED, org=None):
        await (await Organization.find_or_fail(org_id)).soft_delete()


async def restore_org(org_id: int) -> None:
    async with context(actor=SEED, org=None):
        await (await Organization.with_deleted().where(id=org_id).first_or_fail()).restore()


async def membership_of(user_id: int, org_id: int) -> Membership:
    async with context(actor=SEED, org=None):
        return await Membership.with_deleted().where(user_id=user_id, organization_id=org_id).first_or_fail()


async def only_organization(user_id: int) -> int:
    async with context(actor=SEED, org=None):
        return (await Membership.where(user_id=user_id).first_or_fail()).organization_id


async def soft_delete_membership(user_id: int, org_id: int) -> None:
    async with context(actor=SEED, org=None):
        await (await Membership.where(user_id=user_id, organization_id=org_id).first_or_fail()).soft_delete()


async def restore_membership(user_id: int, org_id: int) -> None:
    async with context(actor=SEED, org=None):
        found = await Membership.with_deleted().where(user_id=user_id, organization_id=org_id).first_or_fail()
        await found.restore()


async def raw_flip_membership(user_id: int, org_id: int, deleted: bool = True) -> None:
    """Flag the membership deleted (or live) by raw SQL: no hook runs, nothing is revoked."""
    async with context(actor=SEED, org=None) as ctx:
        table = Membership.__table__
        await ctx.session.execute(
            update(table)
            .where(table.c.user_id == user_id, table.c.organization_id == org_id)
            .values(is_deleted=deleted)
        )


async def soft_delete_user(user_id: int) -> None:
    async with context(actor=SEED, org=None):
        await (await User.find_or_fail(user_id)).soft_delete()


async def add_membership(user_id: int, org_id: int, role: str) -> None:
    async with context(actor=SEED, org=None):
        await Membership(user_id=user_id, organization_id=org_id, role=role).save()


async def mcp_tokens_of(user_id: int) -> list[int | None]:
    """The organization of each of the user's MCP tokens."""
    async with context(actor=SEED, org=None):
        return sorted(getattr(token, "organization_id") for token in await McpToken.where(user_id=user_id).get())  # noqa: B009


def answer(result: Result) -> tuple[int, str | None, str | None, Any]:
    """What a caller sees of a refusal."""
    assert result.error is not None, (result.via, result.data)
    return result.status, result.error, result.message, result.details


def bearer(token: str, org: int | None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if org is not None:
        headers["X-Organization"] = str(org)
    return headers


def refusal_code(refusal: str) -> str:
    return "organization_not_found" if refusal == "not_found" else "forbidden"


async def people(client: TestClient) -> tuple[Organization, User, User, User]:
    """Acme, with Ada (owner) and Bo (admin); Cy, a member of another organization only (an outsider here)."""
    acme = await client.orgs.create("Acme")
    ada = await client.users.create(email="ada@example.com", org=acme, role="owner")
    bo = await client.users.create(email="bo@example.com", org=acme, role="admin")
    cy = await client.users.create(email="cy@example.com", org="Elsewhere", role="owner")
    return acme, ada, bo, cy


async def invitation(org_id: int, email: str, role: str) -> str:
    plaintext, token_hash = new_opaque_token()
    async with context(actor=SEED, org=None):
        expires_at = datetime.now(UTC) + timedelta(days=1)
        await Invitation(organization_id=org_id, email=email, role=role, token_hash=token_hash, expires_at=expires_at).save()
    return plaintext


# --- a soft-deleted organization ------------------------------------------------------------------------


@pytest.mark.parametrize("refusal", ["forbidden", "not_found"])
async def test_acting_in_a_soft_deleted_org_is_refused_with_organization_refusal(
    auth_app: AppFactory, refusal: str
) -> None:
    """A member acting in a soft-deleted organization gets exactly a non-member's answer, on every door, with an
    access token and with a personal MCP token."""
    async with auth_app(organization_refusal=refusal) as client:
        acme, ada, _, cy = await people(client)
        ada_token, cy_token = issue_access_token(ada.id), issue_access_token(cy.id)
        ada_mcp = await make_token(ada.id, acme.id)
        assert (await client.with_headers(bearer(ada_token, acme.id)).call("who_am_i")).ok()["roles"] == ["owner"]
        await soft_delete_org(acme.id)
        for via in ALL_DOORS:
            deleted = await client.with_headers(bearer(ada_token, acme.id)).call("who_am_i", via=via)
            outsider = await client.with_headers(bearer(cy_token, acme.id)).call("who_am_i", via=via)
            assert answer(deleted) == answer(outsider), via
            assert deleted.error == refusal_code(refusal), via
        token = await client.with_headers(bearer(ada_mcp, None)).call("who_am_i", via="tool")
        assert token.error == refusal_code(refusal)
        with pytest.raises(CallerDenied):
            await resolve_stored_member(ada.id, acme.id)  # a queued job's actor, in the organization
        # Outside the organization the account is untouched.
        assert (await client.with_headers(bearer(ada_token, None)).call("who_am_i")).ok()["organization_id"] is None


async def test_acting_in_a_soft_deleted_org_is_refused_on_a_cookie_session(tmp_path: Path) -> None:
    async for app in built_app(tmp_path):
        world = await make_world()
        async with browser(app) as laptop:
            await sign_in(laptop, "solo@x.io")
            assert listed_customers((await laptop.get("/customers")).text) == ["Ada"]
            await soft_delete_org(world.org)
            response = await laptop.get("/customers")
            assert response.status_code == 403
            assert "Ada" not in response.text


@pytest.mark.parametrize("refusal", ["forbidden", "not_found"])
async def test_api_key_of_a_soft_deleted_org_is_refused(auth_app: AppFactory, refusal: str) -> None:
    """Refused as an API key naming another organization is, on every door, with and without the header; a
    queued job's stored key too."""
    async with auth_app(organization_refusal=refusal) as client:
        acme, *_ = await people(client)
        key = await client.api_keys.create(org=acme, role="admin")
        assert (await client.as_api_key(key).call("who_am_i")).ok()["organization_id"] == acme.id
        await soft_delete_org(acme.id)
        for via in ALL_DOORS:
            for headers in ({"X-API-Key": key.secret}, {"X-API-Key": key.secret, "X-Organization": str(acme.id)}):
                refused = await client.with_headers(headers).call("who_am_i", via=via)
                assert refused.error == refusal_code(refusal), (via, headers)
        with pytest.raises(CallerDenied):
            await resolve_stored_api_key(key.model.id)


async def test_tenant_rows_of_a_soft_deleted_org_are_unreachable(client: TestClient) -> None:
    acme, ada, _, _ = await people(client)
    key = await client.api_keys.create(org=acme, role="admin")
    as_ada = client.as_user(ada, org=acme)
    memo = (await as_ada.call("write_memo", {"text": "secret"})).ok()
    await soft_delete_org(acme.id)
    for via in ALL_DOORS:
        assert (await as_ada.call("get_memo", {"memo_id": memo["id"]}, via=via)).error == "forbidden", via
        assert (await as_ada.call("write_memo", {"text": "more"}, via=via)).error == "forbidden", via
        assert (await client.as_api_key(key).call("get_memo", {"memo_id": memo["id"]}, via=via)).error == "forbidden", via


async def test_restoring_an_org_brings_back_memberships_and_keys(client: TestClient) -> None:
    """An organization's soft delete revoked nothing: restored, its members act with their roles again, its API
    keys work, and its rows are there."""
    acme, ada, bo, _ = await people(client)
    key = await client.api_keys.create(org=acme, role="admin")
    ada_mcp = await make_token(ada.id, acme.id)
    memo = (await client.as_user(ada, org=acme).call("write_memo", {"text": "kept"})).ok()
    await soft_delete_org(acme.id)
    assert (await client.as_user(bo, org=acme).call("who_am_i")).error == "forbidden"
    await restore_org(acme.id)
    for via in ALL_DOORS:
        assert (await client.as_user(bo, org=acme).call("who_am_i", via=via)).ok()["roles"] == ["admin"], via
        assert (await client.as_api_key(key).call("who_am_i", via=via)).ok()["organization_id"] == acme.id, via
        got = await client.as_user(ada, org=acme).call("get_memo", {"memo_id": memo["id"]}, via=via)
        assert got.ok()["text"] == "kept", via
    assert (await client.with_headers(bearer(ada_mcp, None)).call("who_am_i", via="tool")).ok()["roles"] == ["owner"]
    assert await mcp_tokens_of(ada.id) == [acme.id]


# --- a soft-deleted membership --------------------------------------------------------------------------


async def test_soft_deleted_membership_loses_access_at_once_and_realtime_closes(auth_app: AppFactory) -> None:
    """`membership.soft_delete()`: the next request on every door is a non-member's, the member's MCP tokens there
    are deleted, and their realtime connection in the organization closes at once (4442)."""
    async with auth_app(realtime_recheck_interval=3600) as client:
        acme, ada, bo, cy = await people(client)
        elsewhere = await only_organization(cy.id)
        await add_membership(bo.id, elsewhere, "member")
        bo_here, bo_there = await make_token(bo.id, acme.id), await make_token(bo.id, elsewhere, name="other")
        bo_token, cy_token = issue_access_token(bo.id), issue_access_token(cy.id)
        async with client.as_user(bo, org=acme).websocket() as ws, client.as_user(ada, org=acme).websocket() as bystander:
            await soft_delete_membership(bo.id, acme.id)
            assert await ws.closed(timeout=3) == CloseCode.REMOVED
            assert (await bystander.ping("p"))["type"] == "pong"
        for via in ALL_DOORS:
            removed = await client.with_headers(bearer(bo_token, acme.id)).call("who_am_i", via=via)
            outsider = await client.with_headers(bearer(cy_token, acme.id)).call("who_am_i", via=via)
            assert answer(removed) == answer(outsider), via
        assert await mcp_tokens_of(bo.id) == [elsewhere]
        assert (await client.with_headers(bearer(bo_here, None)).call("who_am_i", via="tool")).error == "unauthenticated"
        assert (await client.with_headers(bearer(bo_there, None)).call("who_am_i", via="tool")).ok()["roles"] == ["member"]
        with pytest.raises(CallerDenied):
            await resolve_stored_member(bo.id, acme.id)


async def test_a_raw_flipped_membership_is_refused_at_the_next_request(client: TestClient) -> None:
    """A flag set by raw SQL runs no hook (the MCP token is not deleted): the reads still refuse the membership."""
    acme, _, bo, cy = await people(client)
    bo_mcp = await make_token(bo.id, acme.id)
    bo_token, cy_token = issue_access_token(bo.id), issue_access_token(cy.id)
    await raw_flip_membership(bo.id, acme.id)
    for via in ALL_DOORS:
        removed = await client.with_headers(bearer(bo_token, acme.id)).call("who_am_i", via=via)
        outsider = await client.with_headers(bearer(cy_token, acme.id)).call("who_am_i", via=via)
        assert answer(removed) == answer(outsider), via
    assert await mcp_tokens_of(bo.id) == [acme.id]
    token = await client.with_headers(bearer(bo_mcp, None)).call("who_am_i", via="tool")
    assert (token.error, token.message) == ("forbidden", NOT_A_MEMBER)
    with pytest.raises(CallerDenied):
        await resolve_stored_member(bo.id, acme.id)


@pytest.mark.parametrize("flip", ["soft_delete", "raw_sql"])
async def test_a_soft_deleted_membership_ends_a_cookie_sessions_organization(tmp_path: Path, flip: str) -> None:
    async for app in built_app(tmp_path):
        world = await make_world()
        async with browser(app) as laptop:
            await sign_in(laptop, "solo@x.io")
            assert listed_customers((await laptop.get("/customers")).text) == ["Ada"]
            if flip == "soft_delete":
                await soft_delete_membership(world.solo, world.org)
            else:
                await raw_flip_membership(world.solo, world.org)
            response = await laptop.get("/customers")
            assert response.status_code == 403
            assert "Ada" not in response.text


@pytest.mark.parametrize("mode", ["hard", "soft", "default"])
async def test_remove_member_follows_delete_mode(auth_app: AppFactory, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    """Hard (the default): the row goes; soft: it is flagged deleted. Either way, on every door serving the action,
    the member loses access, their MCP tokens there go (not elsewhere), and `member.removed` is emitted once."""
    overrides = {} if mode == "default" else {"delete_mode": mode}
    effective = DEFAULT_DELETE_MODE if mode == "default" else mode
    emitted: list[str] = []
    original = Context.emit

    def recording(self: Context, name: str, payload: Any) -> None:
        emitted.append(name)
        original(self, name, payload)

    monkeypatch.setattr(Context, "emit", recording)
    async with auth_app(**overrides) as client:
        acme, ada, _, _ = await people(client)
        other = await client.orgs.create("Other")
        for via in doors_for(client.app, "remove_member"):
            member = await client.users.create(email=f"member-{via}@example.com", org=acme, role="member")
            await add_membership(member.id, other.id, "member")
            await make_token(member.id, acme.id)
            await make_token(member.id, other.id, name="other")
            emitted.clear()
            removed = await client.as_user(ada, org=acme).call("remove_member", {"user_id": member.id}, via=via)
            assert removed.ok()["ok"] is True, via
            assert emitted.count("member.removed") == 1, (via, emitted)
            async with context(actor=SEED, org=None):
                rows = await Membership.with_deleted().where(user_id=member.id, organization_id=acme.id).get()
            assert [row.is_deleted for row in rows] == ([] if effective == "hard" else [True]), via
            assert await mcp_tokens_of(member.id) == [other.id], via
            refused = await client.as_user(member, org=acme).call("who_am_i", via=via)
            assert refused.error == "forbidden", via
            again = await client.as_user(ada, org=acme).call("remove_member", {"user_id": member.id}, via=via)
            assert (again.error, again.message) == ("not_found", "Member not found"), via


async def test_owner_counts_ignore_deleted_memberships(client: TestClient) -> None:
    """Ada is Acme's only live owner: Bo's owner membership is soft-deleted, and Cy, an owner, is a soft-deleted
    user. An owner API key cannot remove Ada (the last owner), on any door; it may remove Cy's membership."""
    acme, ada, bo, cy = await people(client)
    async with context(actor=SEED, org=None):
        bo_row = await Membership.where(user_id=bo.id, organization_id=acme.id).first_or_fail()
        bo_row.role = "owner"
        await bo_row.save()
    await soft_delete_membership(bo.id, acme.id)  # Bo's row stays, an owner's, flagged deleted
    await add_membership(cy.id, acme.id, "owner")
    await soft_delete_user(cy.id)
    key = await client.api_keys.create(org=acme, role="owner")
    for via in doors_for(client.app, "remove_member"):
        refused = await client.as_api_key(key).call("remove_member", {"user_id": ada.id}, via=via)
        assert (refused.error, refused.message) == ("validation_error", "An organization must keep at least one owner"), via
    assert (await membership_of(ada.id, acme.id)).is_deleted is False
    removed = await client.as_api_key(key).call("remove_member", {"user_id": cy.id})
    assert removed.ok()["ok"] is True
    assert (await client.as_user(ada, org=acme).call("who_am_i")).ok()["roles"] == ["owner"]


async def test_re_adding_a_member_restores_the_row_with_fresh_role_and_status(auth_app: AppFactory) -> None:
    """A soft-removed (and suspended) member who accepts a new invitation, on every door serving it, gets the same
    row back: the invitation's role, `active`, joined now, live; the `users:grant` command does the same."""
    async with auth_app(delete_mode="soft") as client:
        acme, ada, _, _ = await people(client)
        for via in doors_for(client.app, "accept_invitation"):
            member = await client.users.create(email=f"back-{via}@example.com", org=acme, role="admin")
            first = await membership_of(member.id, acme.id)
            (await client.as_user(ada, org=acme).call("suspend_member", {"user_id": member.id})).ok()
            (await client.as_user(ada, org=acme).call("remove_member", {"user_id": member.id})).ok()
            token = await invitation(acme.id, member.email, "viewer")
            accepted = await client.anonymous().call("accept_invitation", {"token": token, "password": PASSWORD}, via=via)
            assert accepted.ok()["ok"] is True, (via, accepted.data)
            back = await membership_of(member.id, acme.id)
            assert (back.id, back.role, back.status, back.is_deleted) == (first.id, "viewer", "active", False), via
            assert back.created_at > first.created_at, via
            assert (await client.as_user(member, org=acme).call("who_am_i", via=via)).ok()["roles"] == ["viewer"], via
        from bast.cli import _grant  # pyright: ignore[reportPrivateUsage]

        granted = await client.users.create(email="granted@example.com", org=acme, role="admin")
        first = await membership_of(granted.id, acme.id)
        await soft_delete_membership(granted.id, acme.id)
        assert await _grant(client.app, granted.email, "editor", acme.slug) == f"Granted editor to {granted.email} in {acme.slug}"
        back = await membership_of(granted.id, acme.id)
        assert (back.id, back.role, back.status, back.is_deleted) == (first.id, "editor", "active", False)
        assert back.created_at > first.created_at


async def test_add_member_re_adds_a_removed_member_on_the_same_row(client: TestClient) -> None:
    """The public `add_member` (17tnw2bv7e9): a removed member comes back on the same row (same id and public id)
    with the new role, `active` and joined now; a live member is left unchanged; a new one gets a new row."""
    from bast.organizations import add_member

    acme, ada, bo, cy = await people(client)
    (await client.as_user(ada, org=acme).call("suspend_member", {"user_id": bo.id})).ok()
    first = await membership_of(bo.id, acme.id)
    await soft_delete_membership(bo.id, acme.id)
    async with context(actor=SEED, org=None):
        back, added = await add_member(bo.id, acme.id, "viewer")
    assert added is True
    again = await membership_of(bo.id, acme.id)
    assert (back.id, again.id) == (first.id, first.id)  # the same row, so its public id too
    assert (again.role, again.status, again.is_deleted) == ("viewer", "active", False)
    assert again.created_at > first.created_at
    assert (await client.as_user(bo, org=acme).call("who_am_i")).ok()["roles"] == ["viewer"]

    async with context(actor=SEED, org=None):
        live, added = await add_member(ada.id, acme.id, "viewer")
    assert (added, live.role) == (False, "owner")
    async with context(actor=SEED, org=None):
        new, added = await add_member(cy.id, acme.id, "member")
    assert (added, new.role, new.status) == (True, "member", "active")


REFUSED_SAVE: Final = "This user already has a membership in this organization."


async def test_a_plain_save_over_an_existing_membership_is_refused_in_neutral_words(client: TestClient) -> None:
    """A new `Membership` saved for a user who has a row in the organization, removed or live, is refused before
    anything is written, with one message either way (a client cannot tell a removed member from a live one by
    it), also for a new row flagged deleted; the context stays usable (17tnw2bv7e9). The message and its detail
    reach API clients, so they name no Python function: `add_member` is for developers, in the docs
    (17tnw2bvm2y)."""
    from bast.organizations import add_member

    acme, ada, bo, _ = await people(client)
    await soft_delete_membership(bo.id, acme.id)
    async with context(actor=SEED, org=None):
        for user_id, deleted in ((bo.id, False), (bo.id, True), (ada.id, False)):
            with pytest.raises(InvalidInput) as refused:
                await Membership(user_id=user_id, organization_id=acme.id, role="viewer", is_deleted=deleted).save()
            assert refused.value.message == REFUSED_SAVE, (user_id, deleted)
            assert refused.value.details == {"user_id": [{"code": "already_member", "message": REFUSED_SAVE}]}, (user_id, deleted)
        await add_member(bo.id, acme.id, "viewer")
    assert (await client.as_user(bo, org=acme).call("who_am_i")).ok()["roles"] == ["viewer"]
    assert (await client.as_user(ada, org=acme).call("who_am_i")).ok()["roles"] == ["owner"]


async def test_add_member_leaves_a_live_suspended_member_unchanged(client: TestClient) -> None:
    """A live member, suspended, passed to `add_member` keeps their row as it was: `added` is False, nothing written."""
    from bast.organizations import add_member

    acme, ada, bo, _ = await people(client)
    (await client.as_user(ada, org=acme).call("suspend_member", {"user_id": bo.id})).ok()
    before = await membership_of(bo.id, acme.id)
    async with context(actor=SEED, org=None):
        _, added = await add_member(bo.id, acme.id, "viewer")
    after = await membership_of(bo.id, acme.id)
    assert added is False
    assert (after.role, after.status, after.created_at) == (before.role, before.status, before.created_at)


async def test_add_member_over_a_raw_flipped_membership_cuts_off_the_old_mcp_token(client: TestClient) -> None:
    """A row flagged deleted by raw SQL (no hook ran, the MCP token row is still there): `add_member` restores the
    same row, and the restore deletes the old token, which stays refused."""
    from bast.organizations import add_member

    acme, _, bo, _ = await people(client)
    first = await membership_of(bo.id, acme.id)
    old_mcp = await make_token(bo.id, acme.id)
    await raw_flip_membership(bo.id, acme.id)
    async with context(actor=SEED, org=None):
        back, added = await add_member(bo.id, acme.id, "member")
    assert (back.id, added) == (first.id, True)
    assert await mcp_tokens_of(bo.id) == []
    assert (await client.with_headers(bearer(old_mcp, None)).call("who_am_i", via="tool")).error == "unauthenticated"
    assert (await client.as_user(bo, org=acme).call("who_am_i")).ok()["roles"] == ["member"]


async def test_add_member_checks_nothing_about_the_organization(client: TestClient) -> None:
    """`add_member` re-adds a member of a soft-deleted organization (it checks no actor, role or liveness), and
    the membership gives no access while the organization stays deleted."""
    from bast.organizations import add_member

    acme, _, bo, _ = await people(client)
    await soft_delete_membership(bo.id, acme.id)
    await soft_delete_org(acme.id)
    async with context(actor=SEED, org=None):
        _, added = await add_member(bo.id, acme.id, "member")
    assert added is True
    assert (await client.as_user(bo, org=acme).call("who_am_i")).error == "forbidden"


async def test_mcp_tokens_from_before_removal_stay_dead_after_restore(client: TestClient) -> None:
    """Soft-deleted then restored, the membership acts again, but the token minted before is gone. A membership
    flipped by raw SQL keeps its token row until re-adding the member restores it, which deletes it."""
    acme, _, bo, _ = await people(client)
    bo_mcp = await make_token(bo.id, acme.id)
    await soft_delete_membership(bo.id, acme.id)
    await restore_membership(bo.id, acme.id)
    assert (await client.as_user(bo, org=acme).call("who_am_i")).ok()["roles"] == ["admin"]
    assert await mcp_tokens_of(bo.id) == []
    assert (await client.with_headers(bearer(bo_mcp, None)).call("who_am_i", via="tool")).error == "unauthenticated"

    raw_mcp = await make_token(bo.id, acme.id, name="raw")
    await raw_flip_membership(bo.id, acme.id)
    token = await invitation(acme.id, bo.email, "member")
    (await client.anonymous().call("accept_invitation", {"token": token, "password": PASSWORD})).ok()
    assert (await client.as_user(bo, org=acme).call("who_am_i")).ok()["roles"] == ["member"]
    assert await mcp_tokens_of(bo.id) == []  # no hook ran on the flip; the restore deleted it
    refused = await client.with_headers(bearer(raw_mcp, None)).call("who_am_i", via="tool")
    assert refused.error == "unauthenticated"


async def test_a_plain_restore_of_a_raw_flipped_membership_revives_no_mcp_token_and_rejoins_now(
    client: TestClient,
) -> None:
    """`Membership.restore()` itself, outside `restore_membership`, deletes the member's MCP tokens in the
    organization and sets the join date to now: a membership flagged by raw SQL (no hook) comes back with no old
    token working."""
    acme, _, bo, _ = await people(client)
    bo_mcp = await make_token(bo.id, acme.id)
    joined = (await membership_of(bo.id, acme.id)).created_at
    await raw_flip_membership(bo.id, acme.id)
    await restore_membership(bo.id, acme.id)
    assert (await client.as_user(bo, org=acme).call("who_am_i")).ok()["roles"] == ["admin"]
    assert await mcp_tokens_of(bo.id) == []
    assert (await client.with_headers(bearer(bo_mcp, None)).call("who_am_i", via="tool")).error == "unauthenticated"
    assert (await membership_of(bo.id, acme.id)).created_at > joined


async def sent_invitation(org_id: int, email: str, inviter: int) -> str:
    plaintext, token_hash = new_opaque_token()
    async with context(actor=SEED, org=None):
        expires_at = datetime.now(UTC) + timedelta(days=1)
        await Invitation(
            organization_id=org_id, email=email, role="member", token_hash=token_hash, expires_at=expires_at,
            invited_by_id=inviter,
        ).save()
    return plaintext


async def unaccepted(org_id: int) -> list[str]:
    async with context(actor=SEED, org=None):
        return sorted(i.email for i in await Invitation.where(organization_id=org_id, accepted_at=None, cancelled_at=None).get())


async def test_soft_deleting_a_membership_cancels_invitations_as_remove_member_does(client: TestClient) -> None:
    """A soft-deleted membership takes away every way back in, as `remove_member` does: the unaccepted invitations
    in that organization to the member's address and the ones the member sent. A restore brings none back, and
    the member's invitations in another organization are untouched."""
    acme, ada, bo, cy = await people(client)
    elsewhere = await only_organization(cy.id)
    await add_membership(bo.id, elsewhere, "admin")
    to_bo = await invitation(acme.id, bo.email, "member")
    by_bo = await sent_invitation(acme.id, "bo.other@example.com", bo.id)
    await sent_invitation(acme.id, "friend@example.com", ada.id)  # another member's: kept
    await invitation(elsewhere, bo.email, "member")
    await sent_invitation(elsewhere, "bo.elsewhere@example.com", bo.id)
    await soft_delete_membership(bo.id, acme.id)
    assert await unaccepted(acme.id) == ["friend@example.com"]
    assert await unaccepted(elsewhere) == ["bo.elsewhere@example.com", bo.email]
    await restore_membership(bo.id, acme.id)
    assert await unaccepted(acme.id) == ["friend@example.com"]
    for token in (to_bo, by_bo):
        refused = await client.anonymous().call("accept_invitation", {"token": token, "password": PASSWORD})
        assert (refused.error, refused.message) == ("validation_error", "Invalid or expired invitation")


async def test_a_restore_of_a_raw_flipped_membership_cancels_its_invitations(client: TestClient) -> None:
    """A membership flagged deleted by raw SQL runs no hook, so its invitations stay until the restore, which cancels
    them as the soft delete would have: no way back in survives however the membership was deleted."""
    acme, ada, bo, _cy = await people(client)
    to_bo = await invitation(acme.id, bo.email, "member")
    by_bo = await sent_invitation(acme.id, "bo.other@example.com", bo.id)
    await sent_invitation(acme.id, "friend@example.com", ada.id)  # another member's: kept
    await raw_flip_membership(bo.id, acme.id)
    assert await unaccepted(acme.id) == ["bo.other@example.com", bo.email, "friend@example.com"]
    await restore_membership(bo.id, acme.id)
    assert await unaccepted(acme.id) == ["friend@example.com"]
    for token in (to_bo, by_bo):
        refused = await client.anonymous().call("accept_invitation", {"token": token, "password": PASSWORD})
        assert (refused.error, refused.message) == ("validation_error", "Invalid or expired invitation")


# --- reads that list members ----------------------------------------------------------------------------


class Hello(Notification):
    def to_in_app(self, user: User) -> InAppContent:  # pyright: ignore[reportIncompatibleMethodOverride]
        return InAppContent(title="Hello")


async def test_list_members_and_notifications_skip_deleted_memberships(client: TestClient) -> None:
    """ListMembers lists neither a soft-deleted membership nor a soft-deleted user's (live) one, on every door
    serving it. `notify` skips a soft-deleted user as it skips an inactive one, and refuses, in the organization, a
    user whose membership there is soft-deleted."""
    acme, ada, bo, cy = await people(client)
    dee = await client.users.create(email="dee@example.com", org=acme, role="member")
    await add_membership(cy.id, acme.id, "member")
    await soft_delete_membership(bo.id, acme.id)
    await soft_delete_user(cy.id)
    for via in doors_for(client.app, "list_members"):
        listed = (await client.as_user(ada, org=acme).call("list_members", via=via)).ok()
        assert [member["email"] for member in listed] == ["ada@example.com", "dee@example.com"], via
    async with context(actor=SEED, org=None):
        await notify([cy.id, dee.id, cy], Hello(), organization=acme.id)
        with pytest.raises(InvalidInput, match=f"User {bo.id} is not a member of organization {acme.id}"):
            await notify([bo.id, dee.id], Hello(), organization=acme.id)
    async with context(actor=SEED, org=None) as ctx:
        table = InAppNotification.__table__
        sent = (await ctx.session.execute(select(table.c.user_id).order_by(table.c.id))).scalars().all()
    assert list(sent) == [dee.id]


# --- fix round 1 ----------------------------------------------------------------------------------------


async def test_soft_deleting_an_org_closes_its_realtime_connections_at_once(auth_app: AppFactory) -> None:
    """One organization-keyed re-check: a member's socket and an API key's socket in it close at once (the periodic
    re-check is an hour away); a socket in another organization stays open."""
    async with auth_app(realtime_recheck_interval=3600) as client:
        acme, ada, _, cy = await people(client)
        key = await client.api_keys.create(org=acme, role="admin")
        elsewhere = await only_organization(cy.id)
        async with (
            client.as_user(ada, org=acme).websocket() as member,
            client.as_api_key(key).websocket() as api_key,
            client.as_user(cy, org=elsewhere).websocket() as bystander,
        ):
            await soft_delete_org(acme.id)
            assert await member.closed(timeout=3) == CloseCode.REMOVED
            assert await api_key.closed(timeout=3) == CloseCode.REMOVED
            assert (await bystander.ping("p"))["type"] == "pong"


async def test_an_invitation_into_a_soft_deleted_org_is_refused_as_an_invalid_one(client: TestClient) -> None:
    """On every door: the answer of an unknown token, nothing written (the invitation stays unspent, no account, no
    membership)."""
    acme, _, bo, _ = await people(client)
    await soft_delete_membership(bo.id, acme.id)
    tokens = {via: (await invitation(acme.id, bo.email, "member"), await invitation(acme.id, f"new-{via}@example.com", "member"))
              for via in doors_for(client.app, "accept_invitation")}
    await soft_delete_org(acme.id)
    for via, (existing, fresh) in tokens.items():
        unknown = await client.anonymous().call("accept_invitation", {"token": "x" * 43, "password": PASSWORD}, via=via)
        for token in (existing, fresh):
            payload = {"token": token, "password": PASSWORD, "name": "Someone"}
            refused = await client.anonymous().call("accept_invitation", payload, via=via)
            assert answer(refused) == answer(unknown), via
            assert refused.message == "Invalid or expired invitation", via
    async with context(actor=SEED, org=None):
        assert await Invitation.where(organization_id=acme.id).count() == 2 * len(tokens)
        assert all(i.accepted_at is None for i in await Invitation.where(organization_id=acme.id).get())
        assert await User.where(email__contains="new-").count() == 0
    assert (await membership_of(bo.id, acme.id)).is_deleted is True


async def owners_world(client: TestClient) -> tuple[Organization, User, User, User]:
    """Acme's owners: Ada (live), Bo (owner membership soft-deleted), Cy (owner, a soft-deleted user), and Dee (owner,
    an inactive user): only Ada counts."""
    acme, ada, bo, cy = await people(client)
    dee = await client.users.create(email="dee@example.com", org=acme, role="owner")
    async with context(actor=SEED, org=None):
        found = await User.find_or_fail(dee.id)
        found.is_active = False
        await found.save()
    async with context(actor=SEED, org=None):
        row = await Membership.where(user_id=bo.id, organization_id=acme.id).first_or_fail()
        row.role = "owner"
        await row.save()
    await soft_delete_membership(bo.id, acme.id)
    await add_membership(cy.id, acme.id, "owner")
    await soft_delete_user(cy.id)
    return acme, ada, bo, cy


async def test_lock_owners_returns_only_the_live_owner(client: TestClient) -> None:
    from bast.organizations.actions import _lock_owners  # pyright: ignore[reportPrivateUsage]

    acme, ada, _, _ = await owners_world(client)
    ada_row = await membership_of(ada.id, acme.id)
    async with context(actor=SEED, org=None) as ctx:
        assert await _lock_owners(ctx, acme.id) == [ada_row.id]


async def test_owners_left_counts_only_the_live_owner(client: TestClient) -> None:
    from bast.organizations.actions import _owners_left  # pyright: ignore[reportPrivateUsage]

    acme, *_ = await owners_world(client)
    async with context(actor=SEED, org=None) as ctx:
        assert await _owners_left(ctx, acme.id) == 1


@pytest.mark.parametrize("mode", ["hard", "soft"])
async def test_refusing_the_last_owner_writes_no_delete_or_update(auth_app: AppFactory, mode: str) -> None:
    from sqlalchemy import event

    async with auth_app(delete_mode=mode) as client:
        acme, ada, _, _ = await owners_world(client)
        key = await client.api_keys.create(org=acme, role="owner")
        writes: list[str] = []

        def seen(_conn: object, _cursor: object, statement: str, *_: object) -> None:
            if statement.lstrip().upper().startswith(("DELETE", "UPDATE")):
                writes.append(statement)

        engine = client.app.database.engine.sync_engine
        event.listen(engine, "before_cursor_execute", seen)
        try:
            refused = await client.as_api_key(key).call("remove_member", {"user_id": ada.id})
        finally:
            event.remove(engine, "before_cursor_execute", seen)
        assert refused.message == "An organization must keep at least one owner"
        assert writes == []


async def test_signing_in_leaves_out_a_soft_deleted_organization(tmp_path: Path) -> None:
    """The owner of A and B, with B soft-deleted: signed in, the browser acts in A (their one live organization);
    switching to B answers as a switch to an organization they are not in."""
    from tests.views.support import post_form, session_cookie

    async for app in built_app(tmp_path):
        world = await make_world()
        await soft_delete_org(world.other_org)
        async with browser(app) as owner, browser(app) as solo:
            await sign_in(owner, "owner@x.io")
            assert listed_customers((await owner.get("/customers")).text) == ["Ada"]
            before = session_cookie(owner)
            switched = await post_form(owner, "/organization", {"organization": str(world.other_org)})
            assert session_cookie(owner) == before
            await sign_in(solo, "solo@x.io")
            not_member = await post_form(solo, "/organization", {"organization": str(world.other_org)})
        assert switched.status_code == not_member.status_code == 403
        assert switched.text == not_member.text
