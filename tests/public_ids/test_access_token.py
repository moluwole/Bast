"""The access token with public ids: its `sub` is the user's public id (with `sk: "public"`), never the primary key;
a token of the other kind, every token issued before the change included, is refused as `unauthenticated` on every
door; and the caller is still resolved in one account query."""

import hashlib
import re
import hmac
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Final

import jwt
import pytest
from starlette.datastructures import Headers

from bast import Action, Bast, Context
from bast._context import context
from bast.actions import registry as action_registry
from bast.auth.request import AuthStep
from bast.doors import run_caller_steps
from bast.hooks import Caller
from bast.notifications import InAppContent, Notification, notify
from bast.auth import User, access_subject, decode_access_claims, hash_password, issue_access_token, resolve_request
from bast.errors import ConfigurationError, Unauthenticated
from bast.testing import TestClient
from bast.testing.result import Via
from tests.support.caller_counts import count_caller_queries
from tests.support.public_ids import SECRET, SYSTEM, http_client, make_member, public_shop, uid

INVALID = "^Invalid or expired access token$"


def _key() -> bytes:
    """The key access tokens are signed with: derived from APP_KEY for "bast.auth"."""
    return hmac.new(SECRET.get_secret_value().encode(), b"bast.auth", hashlib.sha256).digest()


def _signed(**claims: Any) -> str:
    """A token signed with the app's access token key, holding exactly `claims` (with a fresh `iat` and `exp`)."""
    now = int(time.time())
    return jwt.encode({"iat": now, "exp": now + 60, "typ": "access", "gen": 0, **claims}, _key(), algorithm="HS256")


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[Bast]:
    async with public_shop(tmp_path) as built:
        yield built


async def _user(email: str = "ada@shop.io") -> User:
    async with context(actor=SYSTEM, org=None):
        user = User(email=email, password_hash=hash_password("correct horse battery"), name="Ada")
        await user.save()
        return user


# --- the token itself --------------------------------------------------------------------------------------------


async def test_the_token_names_the_user_by_public_id_only(app: Bast) -> None:
    user = await _user()
    claims = jwt.decode(issue_access_token(access_subject(user)), _key(), algorithms=["HS256"])
    assert claims["sub"] == uid(user)
    assert claims["sk"] == "public"
    assert user.id not in claims.values() and str(user.id) not in claims.values()
    assert decode_access_claims(issue_access_token(access_subject(user))) == (getattr(user, "uid"), 0)


async def test_a_token_issued_before_the_change_is_refused(app: Bast) -> None:
    user = await _user()
    with pytest.raises(Unauthenticated, match=INVALID):
        decode_access_claims(_signed(sub=str(user.id)))


async def test_a_primary_key_with_the_marker_is_refused(app: Bast) -> None:
    user = await _user()
    with pytest.raises(Unauthenticated, match=INVALID):
        decode_access_claims(_signed(sub=str(user.id), sk="public"))


async def test_the_public_id_without_the_marker_is_refused(app: Bast) -> None:
    user = await _user()
    with pytest.raises(Unauthenticated, match=INVALID):
        decode_access_claims(_signed(sub=uid(user)))


async def test_a_token_of_the_wrong_kind_is_never_called_expired(app: Bast) -> None:
    user = await _user()
    now = int(time.time())
    expired = jwt.encode(
        {"sub": str(user.id), "iat": now - 120, "exp": now - 60, "typ": "access", "gen": 0}, _key(), algorithm="HS256"
    )
    with pytest.raises(Unauthenticated, match=INVALID):
        decode_access_claims(expired)


async def test_issuing_by_primary_key_is_a_configuration_error(app: Bast) -> None:
    user = await _user()
    with pytest.raises(ConfigurationError, match="public id"):
        issue_access_token(user.id)


async def test_a_user_without_a_public_id_value_gets_no_token(app: Bast) -> None:
    user = await _user()
    setattr(user, "uid", None)
    with pytest.raises(ConfigurationError, match="no public id"):
        access_subject(user)


# --- every door ---------------------------------------------------------------------------------------------------

ORG_APP: Final = "tests.apps.org_argument_app"
ORG_FEATURES: Final = ("database", "auth", "organizations", "audit", "mcp", "realtime")
DOORS: Final[tuple[Via, ...]] = ("rest", "graphql", "tool", "websocket", "internal")
PASSWORD: Final = "correct horse battery"


@pytest.fixture
async def client(tmp_path: Path, fresh_process: None) -> AsyncIterator[TestClient]:
    async with (
        public_shop(tmp_path, ORG_FEATURES, module=ORG_APP, realtime_broker="memory", rate_limit_store="memory") as built,
        TestClient(built) as running,
    ):
        yield running


def _bearer(client: TestClient, token: str, **headers: str) -> TestClient:
    return client.with_headers({"Authorization": f"Bearer {token}", **headers})


async def _signed_in(client: TestClient) -> tuple[Any, Any, str]:
    """An organization, its owner, and the access token signing in answered them (over REST)."""
    mine = await client.orgs.create("Mine")
    ada = await client.users.create(email="ada@example.test", password=PASSWORD, org=mine, role="owner")
    answer = (await client.call("login", {"email": "ada@example.test", "password": PASSWORD})).ok()
    return mine, ada, answer["access_token"]


@pytest.mark.parametrize("via", DOORS)
async def test_signing_in_names_the_user_by_public_id_and_the_token_acts(client: TestClient, via: Via) -> None:
    mine, ada, token = await _signed_in(client)
    claims = jwt.decode(token, _key(), algorithms=["HS256"])
    assert claims["sub"] == uid(ada) and str(ada.id) not in map(str, claims.values())
    added = await _bearer(client, token).call("add_note", {"organization_id": uid(mine), "text": "hi"}, via=via)
    assert added.ok()["text"] == "hi"
    listed = await _bearer(client, token, **{"X-Organization": uid(mine)}).call(
        "list_notes", {"organization_id": uid(mine)}, via=via
    )
    assert listed.error is None, listed


@pytest.mark.parametrize("via", DOORS)
async def test_a_token_issued_before_the_change_is_unauthenticated_on_every_door(client: TestClient, via: Via) -> None:
    mine, ada, _ = await _signed_in(client)
    old = _signed(sub=str(ada.id))
    refused = await _bearer(client, old).call("add_note", {"organization_id": uid(mine), "text": "hi"}, via=via)
    assert refused.error == "unauthenticated", refused
    assert str(ada.id) not in (refused.message or "")


# --- still one query ----------------------------------------------------------------------------------------------


async def test_a_public_id_bearer_and_header_resolve_in_one_query(app: Bast) -> None:
    member = await make_member("walker@shop.io")
    async with http_client(app) as http:
        with count_caller_queries(app.database.engine) as counts:
            response = await http.get("/api/orders", headers=member.headers)
    assert response.status_code == 200, response.text
    assert (counts.caller_checkouts, counts.caller_transactions, counts.caller_statements) == (1, 1, 1)


async def test_a_public_id_session_with_a_header_is_one_query_and_refused_after_logout(app: Bast) -> None:
    """17tnw2bv5tg: the session's check is in the same one query on the public-id path, and logout ends it."""
    member = await make_member("logout@shop.io")
    async with http_client(app) as http:
        signed = await http.post("/api/auth/login", json={"email": "logout@shop.io", "password": "correct horse battery"})
        assert signed.status_code == 200, signed.text
        tokens = signed.json()
        headers = {**member.headers, "Authorization": f"Bearer {tokens['access_token']}"}
        with count_caller_queries(app.database.engine) as counts:
            response = await http.get("/api/orders", headers=headers)
        assert response.status_code == 200, response.text
        assert (counts.caller_checkouts, counts.caller_transactions, counts.caller_statements) == (1, 1, 1)
        ended = await http.post("/api/auth/logout", json={"refresh_token": tokens["refresh_token"]})
        assert ended.json() == {"ok": True}
        with count_caller_queries(app.database.engine) as counts:
            response = await http.get("/api/orders", headers=headers)
    assert response.status_code == 401, response.text
    assert counts.caller_statements == 1


async def test_without_organizations_a_public_id_bearer_resolves_in_one_query(tmp_path: Path) -> None:
    async with public_shop(tmp_path, ("database", "auth")) as built:
        user = await _user()
        with count_caller_queries(built.database.engine) as counts:
            actor, organization = await resolve_request(
                {"Authorization": f"Bearer {issue_access_token(access_subject(user))}"}, built.settings
            )
        assert (actor.type, actor.id, organization) == ("user", str(user.id), None)
        assert counts.caller_statements == 1


class _DropsPending:
    """A custom caller step that rebuilds the caller and loses `pending_user_id` (and its generation)."""

    async def resolve(self, spec: Any, headers: Any, caller: Caller) -> Caller:
        return Caller(caller.actor, caller.organization_id, credential=caller.credential)


async def test_a_step_dropping_a_pending_public_id_user_still_gets_the_checked_user(app: Bast) -> None:
    member = await make_member("walker@shop.io")
    steps = [AuthStep(app.settings), _DropsPending()]
    bearer = Headers({"Authorization": member.headers["Authorization"]})
    caller = await run_caller_steps(action_registry["list_orders"], bearer, steps)
    assert caller.actor.id == str(member.user.id)
    async with context(actor=SYSTEM, org=None):
        member.user.is_active = False
        await member.user.save()
    with pytest.raises(Unauthenticated):
        await run_caller_steps(action_registry["list_orders"], bearer, steps)


# --- nothing keyed on the caller before the check sees a missing id -----------------------------------------------


@pytest.fixture
async def limited(tmp_path: Path, fresh_process: None) -> AsyncIterator[TestClient]:
    features = (*ORG_FEATURES, "rate_limits")
    async with (
        public_shop(tmp_path, features, module=ORG_APP, realtime_broker="memory", rate_limit_store="memory") as built,
        TestClient(built) as running,
    ):
        yield running


@pytest.mark.parametrize("via", ["rest", "graphql"])
async def test_two_public_id_users_get_their_own_caller_budget(limited: TestClient, via: Via) -> None:
    """`change_password` is limited to 10 an hour `by="caller"`: each user counts apart."""
    tokens: list[str] = []
    for name in ("ada", "bob"):
        await limited.users.create(email=f"{name}@example.test", password=PASSWORD)
        tokens.append((await limited.call("login", {"email": f"{name}@example.test", "password": PASSWORD})).ok()["access_token"])
    wrong = {"current_password": "not it", "new_password": "a new password for tests"}
    ada, bob = (_bearer(limited, token) for token in tokens)
    answers = [await ada.call("change_password", wrong, via=via) for _ in range(11)]
    assert [answer.error for answer in answers[:10]] == ["validation_error"] * 10, answers[0]
    assert answers[10].error == "rate_limited"
    assert (await bob.call("change_password", wrong, via=via)).error == "validation_error"


@pytest.mark.parametrize("via", ["rest", "graphql", "tool", "websocket"])
async def test_a_refused_non_member_is_audited_by_their_primary_key(client: TestClient, via: Via) -> None:
    from bast.audit import AuditEntry

    _, ada, token = await _signed_in(client)
    theirs = await client.orgs.create("Theirs")
    refused = await _bearer(client, token).call("add_note", {"organization_id": uid(theirs), "text": "hi"}, via=via)
    assert refused.error == "organization_not_found"
    async with context(actor=SYSTEM, org=None):
        denied = await AuditEntry.where(outcome="denied").get()
    assert [(entry.action, entry.actor_id) for entry in denied] == [("add_note", str(ada.id))]


async def test_the_organization_rules_step_names_a_public_id_user_by_primary_key(app: Bast) -> None:
    from bast.hooks import CallerDenied, OrganizationNotFound
    from bast.organizations.request import OrganizationRulesStep

    member = await make_member("walker@shop.io")
    other = await make_member("other@shop.io")
    steps = [AuthStep(app.settings), OrganizationRulesStep(app.settings)]
    own = await run_caller_steps(action_registry["list_orders"], Headers(member.headers), steps)
    assert (own.actor.id, own.organization_id) == (str(member.user.id), member.org.id)
    alone = await run_caller_steps(
        action_registry["list_orders"], Headers({"Authorization": member.headers["Authorization"]}), steps
    )
    assert alone.actor.id == str(member.user.id)
    foreign = Headers({**member.headers, "X-Organization": other.org_uid})
    with pytest.raises((CallerDenied, OrganizationNotFound)) as refused:
        await run_caller_steps(action_registry["list_orders"], foreign, steps)
    assert refused.value.actor.id == str(member.user.id)


# --- no error text names a user's primary key -------------------------------------------------------------------


class _Hello(Notification):
    def to_in_app(self, user: User) -> InAppContent:  # pyright: ignore[reportIncompatibleMethodOverride]
        return InAppContent(title="Hello")


def _define_notify_stranger() -> None:
    """An app action that notifies a user, in the caller's organization, whether or not they are a member."""

    class NotifyStranger(Action):
        """Send `email`'s user an in-app hello in this organization."""

        policy = "authenticated"
        tool = True

        async def handle(self, ctx: Context, email: str) -> dict[str, bool]:
            user = await User.where(email=email).first()
            assert user is not None
            await notify([user], _Hello(), organization=ctx.organization_id)
            return {"sent": True}

    del NotifyStranger


@pytest.fixture
async def notifying(tmp_path: Path, fresh_process: None) -> AsyncIterator[TestClient]:
    _define_notify_stranger()
    features = (*ORG_FEATURES, "notifications")
    async with (
        public_shop(tmp_path, features, module=ORG_APP, realtime_broker="memory", rate_limit_store="memory") as built,
        TestClient(built) as running,
    ):
        yield running


@pytest.mark.parametrize("via", ["rest", "graphql", "tool", "websocket"])
async def test_the_member_check_names_users_and_the_organization_by_public_id(notifying: TestClient, via: Via) -> None:
    mine = await notifying.orgs.create("Mine")
    ada = await notifying.users.create(email="ada@example.test", org=mine, role="owner")
    stranger = await notifying.users.create(email="stranger@example.test")
    refused = await notifying.as_user(ada, org=mine).call("notify_stranger", {"email": "stranger@example.test"}, via=via)
    assert refused.error == "validation_error", refused
    message = refused.message or ""
    assert uid(stranger) in message and uid(mine) in message, message
    without_public_ids = message.replace(uid(stranger), "").replace(uid(mine), "")
    assert not re.search(r"\d", without_public_ids), message


async def test_issuing_a_value_that_is_not_a_public_id_is_a_configuration_error(app: Bast) -> None:
    with pytest.raises(ConfigurationError, match="not a User public id"):
        issue_access_token("not-a-uuid")
