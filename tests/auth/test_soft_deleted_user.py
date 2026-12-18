"""A soft-deleted user is refused on every auth path, through every door, and soft-deleting one revokes every
credential it holds (ClickUp 17tnw2bu95x, G38 part 2, Task 8).

- Every raw user statement treats `is_deleted` as it treats `is_active = false` (`bast.auth.request.account_live`): a
  soft-deleted account gets exactly the answer an inactive one gets, so a deleted account cannot be told apart.
- `User._bast_soft_deleted` signs the user out everywhere (refresh tokens revoked, the session generation moved on,
  so every access token and browser session of both stores ends, and `CREDENTIALS_CHANGED`, which closes realtime
  connections), spends open password resets and email verifications, and deletes the user's MCP tokens.
- A restore revives none of them: the user signs in again with their password.
- A flag flipped by raw SQL runs no hook: the resolve-time checks still refuse the account at the next request.

The API doors are tested on tests/apps/testing_auth_app.py (with and without `organizations`), the cookie sessions on
the views test app (tests/views/support.py), on the database store and on Redis (`TEST_REDIS_URL`).
"""

import re
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any, Final

import pytest
from sqlalchemy import select, update

from bast import Bast
from bast._context import Actor, context, system
from bast.auth import User, issue_access_token
from bast.auth.models import EmailVerification, PasswordReset, RefreshToken
from bast.auth.policies import is_verified
from bast.auth.request import resolve_stored_user
from bast.auth.verification import start_verification
from bast.database import engine as bast_db
from bast.errors import Unauthenticated
from bast.mcp.tokens import McpToken
from bast.realtime import CloseCode
from bast.settings import Settings
from bast.testing import MailFake, TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url
from bast.testing.doors import doors_for
from bast.testing.result import ALL_DOORS, Result, Via
from tests.support.mcp_tokens import make_token
from tests.views.support import PASSWORD as VIEWS_PASSWORD
from tests.views.support import browser, built_app, make_world, sign_in

APP: Final = "tests.apps.testing_auth_app"
WITH_ORGANIZATIONS: Final = ("database", "auth", "organizations", "audit", "mail", "mcp", "realtime")
WITHOUT_ORGANIZATIONS: Final = ("database", "auth", "audit", "mail", "mcp", "realtime")
SEED: Final = system("seed")
PASSWORD: Final = "password-for-tests"  # `client.users.create`'s
BAD_CREDENTIALS: Final = "Invalid email or password"
BAD_REFRESH: Final = "Invalid or expired refresh token"
BAD_ACCESS: Final = "Invalid or expired access token"
BAD_RESET: Final = "Invalid or expired reset token"
BAD_VERIFICATION: Final = "Invalid or expired verification token"
TOKEN_LINE: Final = re.compile(r"token: (\S+)")

type AppFactory = Callable[..., AbstractAsyncContextManager[TestClient]]


@pytest.fixture
def auth_app(tmp_path: Path, settings: Settings, fresh_process: None) -> AppFactory:
    """Build and run the app: `async with auth_app(organizations=...) as client`."""

    @asynccontextmanager
    async def build(*, organizations: bool = True, **overrides: Any) -> AsyncIterator[TestClient]:
        sys.modules.pop(APP, None)
        configured = settings.model_copy(
            update={"database_url": test_database_url(tmp_path), "email_verification": "optional", **overrides}
        )
        features = WITH_ORGANIZATIONS if organizations else WITHOUT_ORGANIZATIONS
        app = Bast(modules=[APP], features=features, settings=configured)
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


async def soft_delete(user_id: int) -> None:
    """`User.soft_delete()`, as app code does it (whatever `DELETE_MODE` is)."""
    async with context(actor=SEED, org=None):
        await (await User.find_or_fail(user_id)).soft_delete()


async def restore(user_id: int) -> None:
    async with context(actor=SEED, org=None):
        await (await User.with_deleted().where(id=user_id).first_or_fail()).restore()


async def raw_flip(user_id: int) -> None:
    """Flag the user deleted by raw SQL: no hook runs, nothing is revoked."""
    async with context(actor=SEED, org=None) as ctx:
        table = User.__table__
        await ctx.session.execute(update(table).where(table.c.id == user_id).values(is_deleted=True))


async def set_verified(user_id: int, verified: bool) -> None:
    async with context(actor=SEED, org=None):
        user = await User.find_or_fail(user_id)
        user.email_verified = verified
        await user.save()


async def deactivate(user_id: int) -> None:
    async with context(actor=SEED, org=None):
        user = await User.find_or_fail(user_id)
        user.is_active = False
        await user.save()


async def users(client: TestClient, *, organizations: bool = True) -> tuple[int | None, User, User]:
    """An organization (None without `organizations`), Ada (to be soft-deleted) and Bo (to be deactivated), both
    members of it."""
    if not organizations:
        return None, await client.users.create(email="ada@example.com"), await client.users.create(email="bo@example.com")
    acme = await client.orgs.create("Acme")
    ada = await client.users.create(email="ada@example.com", org=acme, role="owner")
    bo = await client.users.create(email="bo@example.com", org=acme, role="member")
    return acme.id, ada, bo


def answer(result: Result) -> tuple[int, str | None, str | None, Any]:
    """What a caller sees of a refusal."""
    assert result.error is not None, (result.via, result.data)
    return result.status, result.error, result.message, result.details


def bearer(token: str, org: int | None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if org is not None:
        headers["X-Organization"] = str(org)
    return headers


async def login(client: TestClient, email: str, via: Via = "internal") -> dict[str, Any]:
    result = await client.anonymous().call("login", {"email": email, "password": PASSWORD}, via=via)
    return result.ok()


async def refresh_rows(user_id: int) -> list[tuple[str | None]]:
    async with context(actor=SEED, org=None) as ctx:
        table = RefreshToken.__table__
        found = await ctx.session.execute(select(table.c.revoked_reason).where(table.c.user_id == user_id))
        return [tuple(row) for row in found.all()]


async def mcp_tokens_of(user_id: int) -> int:
    async with context(actor=SEED, org=None):
        return await McpToken.where(user_id=user_id).count()


async def reset_token(client: TestClient, email: str) -> str:
    """A password reset token, as `RequestPasswordReset` mails it."""
    mail = MailFake.for_app(client.app)
    (await client.anonymous().call("request_password_reset", {"email": email}, via="internal")).ok()
    match = TOKEN_LINE.search(mail.assert_sent(to=email, subject="Reset your password").text or "")
    assert match is not None
    return match.group(1)


async def verification_token(client: TestClient, user_id: int) -> str:
    """A "register" verification link for the (unverified) user, as `start_verification` mails it."""
    mail = MailFake.for_app(client.app)
    async with context(actor=SEED, org=None):
        user = await User.find_or_fail(user_id)
        user.email_verified = False
        await user.save()
        await start_verification(user, user.email)
    match = TOKEN_LINE.search(mail.assert_sent(to=user.email, subject="Confirm your email address").text or "")
    assert match is not None
    return match.group(1)


async def unspent(model: type[PasswordReset] | type[EmailVerification], user_id: int) -> int:
    async with context(actor=SEED, org=None) as ctx:
        table = model.__table__
        found = await ctx.session.execute(
            select(table.c.id).where(table.c.user_id == user_id, table.c.used_at.is_(None))
        )
        return len(found.all())


# --- signing in ---------------------------------------------------------------------------------------


async def test_soft_deleted_user_cannot_sign_in(client: TestClient) -> None:
    """Every door serving `login` answers a soft-deleted account exactly as an inactive one: invalid credentials."""
    _, ada, bo = await users(client)
    await soft_delete(ada.id)
    await deactivate(bo.id)
    doors = doors_for(client.app, "login")
    assert set(doors) >= {"rest", "graphql", "internal"}
    for via in doors:
        deleted = await client.anonymous().call("login", {"email": ada.email, "password": PASSWORD}, via=via)
        inactive = await client.anonymous().call("login", {"email": bo.email, "password": PASSWORD}, via=via)
        assert answer(deleted) == answer(inactive), via
        assert deleted.error == "unauthenticated" and deleted.message == BAD_CREDENTIALS, via


async def test_soft_deleted_user_cannot_sign_in_through_the_sign_in_page(tmp_path: Path) -> None:
    """The cookie sign-in (the views door) answers a soft-deleted account as an inactive one and starts no session."""
    async for app in built_app(tmp_path):
        world = await make_world()
        await soft_delete(world.solo)
        await deactivate(world.outsider)
        async with browser(app) as deleted_browser, browser(app) as inactive_browser:
            deleted = await sign_in(deleted_browser, "solo@x.io", VIEWS_PASSWORD)
            inactive = await sign_in(inactive_browser, "outsider@x.io", VIEWS_PASSWORD)
            assert deleted.status_code == inactive.status_code
            assert BAD_CREDENTIALS in deleted.text and BAD_CREDENTIALS in inactive.text
            assert deleted_browser.cookies.get("__Host-bast_session") is None
            assert "home anonymous" in (await deleted_browser.get("/")).text


# --- refresh tokens -----------------------------------------------------------------------------------


async def test_soft_deleted_user_cannot_refresh(client: TestClient) -> None:
    """The soft delete revokes every refresh token; each door serving `refresh` answers as for an inactive user's."""
    _, ada, bo = await users(client)
    doors = doors_for(client.app, "refresh")
    ada_tokens = {via: (await login(client, ada.email))["refresh_token"] for via in doors}
    bo_tokens = {via: (await login(client, bo.email))["refresh_token"] for via in doors}
    await soft_delete(ada.id)
    await deactivate(bo.id)
    assert await refresh_rows(ada.id) == [("sign_out",)] * len(doors)
    for via in doors:
        deleted = await client.anonymous().call("refresh", {"refresh_token": ada_tokens[via]}, via=via)
        inactive = await client.anonymous().call("refresh", {"refresh_token": bo_tokens[via]}, via=via)
        assert answer(deleted) == answer(inactive), via
        assert deleted.error == "unauthenticated" and deleted.message == BAD_REFRESH, via


# --- access tokens ------------------------------------------------------------------------------------


@pytest.mark.parametrize("organizations", [True, False], ids=["organizations", "no-organizations"])
async def test_soft_deleted_users_access_token_is_refused(auth_app: AppFactory, organizations: bool) -> None:
    """On every door, in an organization and in none: the answer an inactive user's token gets."""
    async with auth_app(organizations=organizations) as client:
        org, ada, bo = await users(client, organizations=organizations)
        ada_token, bo_token = issue_access_token(ada.id), issue_access_token(bo.id)
        await soft_delete(ada.id)
        await deactivate(bo.id)
        for via in ALL_DOORS:
            for in_org in {None, org}:
                deleted = await client.with_headers(bearer(ada_token, in_org)).call("who_am_i", via=via)
                inactive = await client.with_headers(bearer(bo_token, in_org)).call("who_am_i", via=via)
                assert answer(deleted) == answer(inactive), (via, in_org)
                assert deleted.error == "unauthenticated" and deleted.message == BAD_ACCESS, (via, in_org)


async def test_soft_deleting_a_user_closes_their_realtime_connections_at_once(auth_app: AppFactory) -> None:
    async with auth_app(realtime_recheck_interval=3600) as client:
        _, ada, bo = await users(client)
        async with client.as_user(ada).websocket() as ws, client.as_user(bo).websocket() as bystander:
            await soft_delete(ada.id)
            assert await ws.closed(timeout=3) == CloseCode.REVOKED
            assert (await bystander.ping("p"))["type"] == "pong"


# --- personal MCP tokens ------------------------------------------------------------------------------


@pytest.mark.parametrize("organizations", [True, False], ids=["organizations", "no-organizations"])
async def test_soft_deleted_users_mcp_token_is_refused(auth_app: AppFactory, organizations: bool) -> None:
    """The soft delete deletes the user's MCP tokens: the tool door answers as for an inactive user's token."""
    async with auth_app(organizations=organizations) as client:
        org, ada, bo = await users(client, organizations=organizations)
        ada_token, bo_token = await make_token(ada.id, org), await make_token(bo.id, org)
        await soft_delete(ada.id)
        await deactivate(bo.id)
        assert await mcp_tokens_of(ada.id) == 0
        deleted = await client.with_headers(bearer(ada_token, org)).call("who_am_i", via="tool")
        inactive = await client.with_headers(bearer(bo_token, org)).call("who_am_i", via="tool")
        assert answer(deleted) == answer(inactive)
        assert deleted.error == "unauthenticated" and deleted.message == "Invalid MCP token"


# --- password resets and email verification -----------------------------------------------------------


async def test_soft_deleted_user_cannot_request_or_complete_a_password_reset_or_verification(client: TestClient) -> None:
    """Asking answers ok and mails nothing, as for an inactive account; a link mailed before the soft delete was
    spent by it and is refused, on every door serving the action."""
    _, ada, bo = await users(client)
    mail = MailFake.for_app(client.app)
    reset_doors = doors_for(client.app, "reset_password")
    confirm_doors = doors_for(client.app, "confirm_email")
    resets = {via: await reset_token(client, ada.email) for via in reset_doors}
    links = {via: await verification_token(client, ada.id) for via in confirm_doors}
    await soft_delete(ada.id)
    assert await unspent(PasswordReset, ada.id) == 0
    assert await unspent(EmailVerification, ada.id) == 0
    await deactivate(bo.id)
    await set_verified(bo.id, False)
    sent = len(mail.sent)
    for via in doors_for(client.app, "request_password_reset"):
        for email in (ada.email, bo.email):
            assert (await client.anonymous().call("request_password_reset", {"email": email}, via=via)).ok() == {"ok": True}
    for via in doors_for(client.app, "request_email_verification"):
        for email in (ada.email, bo.email):
            asked = await client.anonymous().call("request_email_verification", {"email": email}, via=via)
            assert asked.ok() == {"ok": True}
    assert len(mail.sent) == sent  # nothing mailed to either account
    for via in reset_doors:
        refused = await client.anonymous().call(
            "reset_password", {"token": resets[via], "password": "a brand new passphrase"}, via=via
        )
        assert refused.error == "validation_error" and refused.message == BAD_RESET, via
    for via in confirm_doors:
        refused = await client.anonymous().call("confirm_email", {"token": links[via]}, via=via)
        assert refused.error == "validation_error" and refused.message == BAD_VERIFICATION, via


async def test_a_soft_deleted_users_address_cannot_be_claimed_by_an_email_change(client: TestClient) -> None:
    """The address stays taken: asking to change to it mails nothing (as for a live holder's), and a change link to an
    address a user registered and then lost to a soft delete answers EMAIL_TAKEN."""
    _, ada, bo = await users(client)
    mail = MailFake.for_app(client.app)
    await soft_delete(ada.id)
    sent = len(mail.sent)
    asked = await client.as_user(bo).call("change_email", {"password": PASSWORD, "new_email": ada.email}, via="internal")
    assert asked.ok() == {"ok": True}
    assert len(mail.sent) == sent
    # A change link to an address that was free, which a user then registers and is soft-deleted from.
    (await client.as_user(bo).call("change_email", {"password": PASSWORD, "new_email": "cy@example.com"})).ok()
    match = TOKEN_LINE.search(mail.assert_sent(to="cy@example.com").text or "")
    assert match is not None
    cy = await client.users.create(email="cy@example.com")
    await soft_delete(cy.id)
    for via in doors_for(client.app, "confirm_email"):
        refused = await client.anonymous().call("confirm_email", {"token": match.group(1)}, via=via)
        assert refused.error == "validation_error", via
        assert refused.message == "An account with this email already exists", via
    async with context(actor=SEED, org=None):
        assert (await User.find_or_fail(bo.id)).email == bo.email


async def test_a_soft_deleted_users_invitation_is_refused_as_an_inactive_users(client: TestClient) -> None:
    """Accepting an invitation to a soft-deleted account's address answers as for an inactive account's."""
    from datetime import UTC, datetime, timedelta

    from bast.auth import new_opaque_token
    from bast.organizations import Invitation

    org, ada, bo = await users(client)
    assert org is not None
    tokens: dict[str, str] = {}
    async with context(actor=SEED, org=None):
        for email in (ada.email, bo.email):
            plaintext, token_hash = new_opaque_token()
            tokens[email] = plaintext
            expires_at = datetime.now(UTC) + timedelta(days=1)
            await Invitation(organization_id=org, email=email, role="admin", token_hash=token_hash, expires_at=expires_at).save()
    await soft_delete(ada.id)
    await deactivate(bo.id)
    for via in doors_for(client.app, "accept_invitation"):
        payload = {"password": PASSWORD, "name": "Someone"}
        deleted = await client.anonymous().call("accept_invitation", {"token": tokens[ada.email], **payload}, via=via)
        inactive = await client.anonymous().call("accept_invitation", {"token": tokens[bo.email], **payload}, via=via)
        assert answer(deleted) == answer(inactive), via
        assert deleted.message == "This account is disabled", via


async def test_a_soft_deleted_users_sent_invitations_are_revoked_and_a_restore_does_not_bring_them_back(
    client: TestClient,
) -> None:
    """The invitations a user sent and nobody accepted stop working when the user is soft-deleted (they were a way
    back in, to another mailbox of theirs, say), and stay dead after a restore. Another member's stay."""
    from datetime import UTC, datetime, timedelta

    from bast.auth import new_opaque_token
    from bast.organizations import Invitation

    org, ada, bo = await users(client)
    assert org is not None
    tokens: dict[int, str] = {}
    async with context(actor=SEED, org=None):
        for inviter, email in ((ada.id, "ada.other@example.com"), (bo.id, "bo.friend@example.com")):
            plaintext, token_hash = new_opaque_token()
            tokens[inviter] = plaintext
            await Invitation(
                organization_id=org, email=email, role="admin", token_hash=token_hash,
                expires_at=datetime.now(UTC) + timedelta(days=1), invited_by_id=inviter,
            ).save()
    await soft_delete(ada.id)
    await restore(ada.id)
    payload = {"password": PASSWORD, "name": "Someone"}
    refused = await client.anonymous().call("accept_invitation", {"token": tokens[ada.id], **payload})
    assert (refused.error, refused.message) == ("validation_error", "Invalid or expired invitation")
    (await client.anonymous().call("accept_invitation", {"token": tokens[bo.id], **payload})).ok()


# --- the email.verified policy ------------------------------------------------------------------------


@pytest.mark.parametrize("flip", ["soft_delete", "raw_sql"])
async def test_email_verified_policy_refuses_a_soft_deleted_user(client: TestClient, flip: str) -> None:
    _, ada, _ = await users(client)
    await set_verified(ada.id, True)
    actor = Actor(type="user", id=str(ada.id))
    async with context(actor=SEED, org=None):
        assert await is_verified(actor) is True
    await (soft_delete if flip == "soft_delete" else raw_flip)(ada.id)
    async with context(actor=SEED, org=None):
        assert await is_verified(actor) is False


async def test_email_verified_policy_refuses_an_inactive_user(client: TestClient) -> None:
    """The policy reads the account through `account_live`: an inactive, verified user is refused too."""
    _, ada, _ = await users(client)
    await set_verified(ada.id, True)
    await deactivate(ada.id)
    async with context(actor=SEED, org=None):
        assert await is_verified(Actor(type="user", id=str(ada.id))) is False


# --- where the account predicate lives ----------------------------------------------------------------

ACCOUNT_CHECKERS: Final = (
    "bast.auth.actions",
    "bast.auth.verification",
    "bast.auth.policies",
    "bast.organizations.actions",
    "bast.views.signin",
)


def test_the_account_predicate_lives_with_the_user_model_and_request_re_exports_it() -> None:
    import bast.auth.models as models
    import bast.auth.request as request

    assert request.account_live is models.account_live
    assert request.account_columns is models.account_columns


def test_the_account_checkers_take_the_predicate_from_the_models_not_the_door_layer() -> None:
    """The actions, policies and sign-in that check an account do not pull in `bast.auth.request` (door side)."""
    from tests.architecture._bast import bast_imports, describe

    pulling = [describe(e) for e in bast_imports() if e.source in ACCOUNT_CHECKERS and e.target == "bast.auth.request"]
    assert pulling == []


# --- restore ------------------------------------------------------------------------------------------


async def test_restore_does_not_revive_sessions_or_tokens_and_the_user_can_sign_in_again(client: TestClient) -> None:
    org, ada, _ = await users(client)
    tokens = await login(client, ada.email)
    mcp = await make_token(ada.id, org)
    reset = await reset_token(client, ada.email)
    link = await verification_token(client, ada.id)
    await soft_delete(ada.id)
    await restore(ada.id)
    for via in ALL_DOORS:
        refused = await client.with_headers(bearer(tokens["access_token"], org)).call("who_am_i", via=via)
        assert refused.error == "unauthenticated", via
    refused = await client.with_headers(bearer(mcp, org)).call("who_am_i", via="tool")
    assert refused.error == "unauthenticated"
    assert answer(await client.anonymous().call("refresh", {"refresh_token": tokens["refresh_token"]}))[2] == BAD_REFRESH
    assert (await client.anonymous().call("reset_password", {"token": reset, "password": "a brand new passphrase"})).message == BAD_RESET
    assert (await client.anonymous().call("confirm_email", {"token": link})).message == BAD_VERIFICATION
    fresh = await login(client, ada.email, via="rest")
    for via in ALL_DOORS:
        result = await client.with_headers(bearer(fresh["access_token"], org)).call("who_am_i", via=via)
        assert result.ok()["id"] == str(ada.id), via


async def attribute_flip(user_id: int) -> None:
    """Flag the user deleted by setting the attribute and letting the context commit, without `save()`: no hook."""
    async with context(actor=SEED, org=None):
        user = await User.find_or_fail(user_id)
        user.is_deleted = True


@pytest.mark.parametrize("flip", ["raw_sql", "attribute"])
async def test_a_restore_after_a_delete_that_ran_no_hook_revives_no_credential(client: TestClient, flip: str) -> None:
    """The restore revokes what the soft delete revokes, so a user flagged deleted without the hook (raw SQL, an
    attribute committed without `save()`) comes back with none of the credentials it held working."""
    org, ada, _ = await users(client)
    tokens = await login(client, ada.email)
    mcp = await make_token(ada.id, org)
    reset = await reset_token(client, ada.email)
    link = await verification_token(client, ada.id)
    await (raw_flip if flip == "raw_sql" else attribute_flip)(ada.id)
    assert await mcp_tokens_of(ada.id) == 1  # no hook ran
    await restore(ada.id)
    for via in ALL_DOORS:
        refused = await client.with_headers(bearer(tokens["access_token"], org)).call("who_am_i", via=via)
        assert refused.error == "unauthenticated", via
    refused = await client.with_headers(bearer(mcp, org)).call("who_am_i", via="tool")
    assert refused.error == "unauthenticated"
    assert await mcp_tokens_of(ada.id) == 0
    assert answer(await client.anonymous().call("refresh", {"refresh_token": tokens["refresh_token"]}))[2] == BAD_REFRESH
    assert (await client.anonymous().call("reset_password", {"token": reset, "password": "a brand new passphrase"})).message == BAD_RESET
    assert (await client.anonymous().call("confirm_email", {"token": link})).message == BAD_VERIFICATION
    fresh = await login(client, ada.email)
    assert (await client.with_headers(bearer(fresh["access_token"], org)).call("who_am_i")).ok()["id"] == str(ada.id)


# --- a flag flipped by raw SQL ------------------------------------------------------------------------


@pytest.mark.parametrize("organizations", [True, False], ids=["organizations", "no-organizations"])
async def test_raw_sql_flip_is_still_refused_at_resolve_time(auth_app: AppFactory, organizations: bool) -> None:
    """No hook ran, so nothing was revoked: the account checks refuse every credential at its next use, as an
    inactive account's."""
    async with auth_app(organizations=organizations) as client:
        org, ada, bo = await users(client, organizations=organizations)
        ada_tokens, bo_tokens = await login(client, ada.email), await login(client, bo.email)
        ada_mcp, bo_mcp = await make_token(ada.id, org), await make_token(bo.id, org)
        await raw_flip(ada.id)
        await deactivate(bo.id)
        assert await mcp_tokens_of(ada.id) == 1 and await refresh_rows(ada.id) == [(None,)]  # nothing revoked
        for via in ALL_DOORS:
            for in_org in {None, org}:
                deleted = await client.with_headers(bearer(ada_tokens["access_token"], in_org)).call("who_am_i", via=via)
                inactive = await client.with_headers(bearer(bo_tokens["access_token"], in_org)).call("who_am_i", via=via)
                assert answer(deleted) == answer(inactive), (via, in_org)
                assert deleted.message == BAD_ACCESS, (via, in_org)
        deleted = await client.with_headers(bearer(ada_mcp, org)).call("who_am_i", via="tool")
        inactive = await client.with_headers(bearer(bo_mcp, org)).call("who_am_i", via="tool")
        assert answer(deleted) == answer(inactive)
        for via in doors_for(client.app, "refresh"):
            deleted = await client.anonymous().call("refresh", {"refresh_token": ada_tokens["refresh_token"]}, via=via)
            inactive = await client.anonymous().call("refresh", {"refresh_token": bo_tokens["refresh_token"]}, via=via)
            assert answer(deleted) == answer(inactive), via
            assert deleted.message == BAD_REFRESH, via
        for via in doors_for(client.app, "login"):
            refused = await client.anonymous().call("login", {"email": ada.email, "password": PASSWORD}, via=via)
            assert refused.message == BAD_CREDENTIALS, via
        with pytest.raises(Unauthenticated):
            await resolve_stored_user(ada.id)  # a queued job's actor, in no organization
        if org is not None:
            from bast.organizations.request import resolve_stored_member

            with pytest.raises(Unauthenticated):
                await resolve_stored_member(ada.id, org)  # a queued job's actor, in the organization


async def test_raw_sql_flip_refuses_a_password_reset_and_a_verification_link(client: TestClient) -> None:
    _, ada, _ = await users(client)
    reset = await reset_token(client, ada.email)
    link = await verification_token(client, ada.id)
    await raw_flip(ada.id)
    for via in doors_for(client.app, "reset_password"):
        refused = await client.anonymous().call("reset_password", {"token": reset, "password": "a brand new passphrase"}, via=via)
        assert refused.message == BAD_RESET, via
    for via in doors_for(client.app, "confirm_email"):
        assert (await client.anonymous().call("confirm_email", {"token": link}, via=via)).message == BAD_VERIFICATION, via


# --- cookie sessions, on both stores ------------------------------------------------------------------


@pytest.fixture(params=["database", "redis"])
def session_store(request: pytest.FixtureRequest) -> dict[str, Any]:
    if request.param == "database":
        return {"session_store": "database"}
    return {"session_store": "redis", "redis_url": request.getfixturevalue("redis_url")}


@pytest.mark.parametrize("flip", ["soft_delete", "raw_sql"])
async def test_soft_deleted_users_cookie_session_ends(
    tmp_path: Path, session_store: dict[str, Any], flip: str
) -> None:
    """A signed-in browser of the user is anonymous at its next page; another user's browser stays signed in."""
    async for app in built_app(tmp_path, **session_store):
        world = await make_world()
        async with browser(app) as laptop, browser(app) as bystander:
            await sign_in(laptop, "solo@x.io")
            await sign_in(bystander, "owner@x.io")
            assert "solo@x.io" in (await laptop.get("/")).text
            await (soft_delete if flip == "soft_delete" else raw_flip)(world.solo)
            assert "home anonymous" in (await laptop.get("/")).text
            assert "owner@x.io" in (await bystander.get("/")).text
        if session_store["session_store"] == "redis":
            from bast.hooks import get_hooks

            runtime = get_hooks().views
            assert runtime is not None and runtime.sessions is not None
            await runtime.sessions.close()


async def test_a_restored_users_cookie_session_stays_ended(tmp_path: Path) -> None:
    async for app in built_app(tmp_path):
        world = await make_world()
        async with browser(app) as laptop:
            await sign_in(laptop, "solo@x.io")
            await soft_delete(world.solo)
            await restore(world.solo)
            assert "home anonymous" in (await laptop.get("/")).text
            await sign_in(laptop, "solo@x.io")
            assert "solo@x.io" in (await laptop.get("/")).text


async def test_a_restore_after_a_raw_sql_delete_ends_the_cookie_session(tmp_path: Path) -> None:
    async for app in built_app(tmp_path):
        world = await make_world()
        async with browser(app) as laptop:
            await sign_in(laptop, "solo@x.io")
            await raw_flip(world.solo)
            await restore(world.solo)
            assert "home anonymous" in (await laptop.get("/")).text
