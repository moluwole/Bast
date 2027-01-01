"""Who may act through an OAuth connection, and when connections go: the rules every other credential follows.

A connection stops working, for calls and for refresh, as soon as its person's personal MCP token would: the user or
the organization is soft-deleted, the membership is suspended or soft-deleted, or the app's own membership check
refuses them. Removing or soft-deleting a member, and soft-deleting a user, deletes their connections."""

import asyncio
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
from sqlalchemy import delete, select, update

from bast import Bast, Settings
from bast._context import Context, context, current_context, system
from bast.audit import AuditEntry
from bast.auth import actions as auth_actions
from bast.auth import Credential, User, issue_access_token
from bast.database.dialect import for_update
from bast.oauth import accounts as accounts_module
from bast.oauth import consent as consent_module
from bast.oauth import TOKEN_PATH, OAuthConnection, OAuthRequest, OAuthToken
from bast.oauth.material import new_request_key
from bast.organizations import Membership, Organization
from tests.support.mcp_tokens import World, bearer, built, database_url, make_token, make_world, quick
from tests.support.oauth import APP_URL, CHATGPT, connect, oauth_shop

SYSTEM = system("test")
DENIED: set[tuple[int, int]] = set()
"""The (user, organization) pairs the app's own membership check refuses."""


async def check(user_id: int, organization_id: int, role: str) -> bool:
    return (user_id, organization_id) not in DENIED


@pytest.fixture(autouse=True)
def codes_last(monkeypatch: pytest.MonkeyPatch) -> None:
    """An hour, not a minute: no test here depends on how fast the machine is."""
    monkeypatch.setattr(consent_module, "CODE_TTL", 3600)


@pytest.fixture
async def shop(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Bast]:
    DENIED.clear()
    capped = settings.model_copy(update={"oauth_connections_max_per_user": 2})
    async for app in built(oauth_shop(capped, database_url(tmp_path, "oauth-rules"), membership_check=check)):
        yield app


@pytest.fixture
async def world(shop: Bast) -> World:
    return await make_world()


async def flag(model: Any, row_id: int, **values: Any) -> None:
    """Set columns directly, so no hook runs: the check at the next use is what refuses."""
    async with context(actor=SYSTEM, org=None):
        table = model.__table__
        await current_context().session.execute(update(table).where(table.c.id == row_id).values(**values))


async def membership_id(world: World) -> int:
    async with context(actor=SYSTEM, org=None):
        found = await Membership.where(user_id=world.ada, organization_id=world.org_a).first()
    assert found is not None
    return found.id


async def refresh(app: Bast, token: str) -> httpx.Response:
    form = {"grant_type": "refresh_token", "refresh_token": token, "client_id": CHATGPT}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=APP_URL) as http:
        return await http.post(
            TOKEN_PATH, content=urlencode(form), headers={"Content-Type": "application/x-www-form-urlencoded"}
        )


async def post(app: Bast, path: str, body: dict[str, Any], user_id: int, org: int | None = None) -> httpx.Response:
    headers = {"Authorization": f"Bearer {issue_access_token(user_id)}"}
    if org is not None:
        headers["X-Organization"] = str(org)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=APP_URL) as http:
        return await http.post(f"/api{path}", json=body, headers=headers)


async def pending(key: str) -> str:
    async with context(actor=SYSTEM, org=None):
        await OAuthRequest(
            key=key,
            client_id=CHATGPT,
            client_name="ChatGPT",
            redirect_uri="https://chatgpt.com/cb",
            state=None,
            code_challenge="E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
        ).save()
    return key


async def approve(app: Bast, door: str, key: str, org: int, user_id: int) -> str:
    """Approve over `door` ("rest" or "graphql"); "ok" or the error's code."""
    if door == "rest":
        answer = (await post(app, "/oauth/requests/approve", {"request": key, "organization_id": org}, user_id)).json()
        return answer["error"]["code"] if "error" in answer else "ok"
    query = "mutation($r: String!, $o: Int!) { approveAuthorization(request: $r, organizationId: $o) { redirectTo } }"
    headers = {"Authorization": f"Bearer {issue_access_token(user_id)}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=APP_URL) as http:
        body = {"query": query, "variables": {"r": key, "o": org}}
        answer = (await http.post("/graphql", json=body, headers=headers)).json()
    return answer["errors"][0]["extensions"]["code"] if answer.get("errors") else "ok"


# GraphQL opens no transaction before the action, REST does (the caller's lookup).
DOORS = pytest.mark.parametrize("door", ["rest", "graphql"])


async def approved_code(app: Bast, user_id: int, org: int) -> str:
    key = await pending(new_request_key())
    answer = await post(app, "/oauth/requests/approve", {"request": key, "organization_id": org}, user_id)
    assert answer.status_code == 200, answer.text
    return parse_qs(urlsplit(answer.json()["redirect_to"]).query)["code"][0]


async def exchange(app: Bast, code: str) -> httpx.Response:
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": CHATGPT,
        "redirect_uri": "https://chatgpt.com/cb",
        "code_verifier": "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk",  # of `pending`'s challenge (RFC 7636 B)
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=APP_URL) as http:
        return await http.post(TOKEN_PATH, data=form)


async def left() -> list[tuple[int, int]]:
    """The (user, organization) of every connection left."""
    async with context(actor=SYSTEM, org=None):
        rows: list[Any] = await OAuthConnection.where().order_by("id").get()
        return [(row.user_id, row.organization_id) for row in rows]


async def tokens_left() -> int:
    async with context(actor=SYSTEM, org=None):
        return await OAuthToken.where().count()


async def block(world: World, case: str) -> None:
    if case == "user deactivated":
        await flag(User, world.ada, is_active=False)
    elif case == "user soft-deleted":
        await flag(User, world.ada, is_deleted=True)
    elif case == "organization soft-deleted":
        await flag(Organization, world.org_a, is_deleted=True)
    elif case == "membership soft-deleted":
        await flag(Membership, await membership_id(world), is_deleted=True)
    elif case == "membership suspended":
        await flag(Membership, await membership_id(world), status="suspended")
    else:
        DENIED.add((world.ada, world.org_a))


USER_CASES = ["user deactivated", "user soft-deleted"]
MEMBER_CASES = ["organization soft-deleted", "membership soft-deleted", "membership suspended", "app's check"]
CASES = [*USER_CASES, *MEMBER_CASES]


@pytest.mark.parametrize("case", CASES)
async def test_a_blocked_account_is_refused_as_with_a_personal_token(shop: Bast, world: World, case: str) -> None:
    connected = await connect(world.ada, world.org_a)
    personal = await make_token(world.ada, world.org_a)
    assert (await quick(shop, bearer(connected.access)))["id"] == str(world.ada)
    await block(world, case)
    refused, expected = await quick(shop, bearer(connected.access)), await quick(shop, bearer(personal))
    assert refused["code"] == expected["code"], refused
    assert refused["code"] == ("unauthenticated" if case in USER_CASES else "forbidden")


@pytest.mark.parametrize("case", CASES)
async def test_a_blocked_account_cannot_refresh(shop: Bast, world: World, case: str) -> None:
    connected = await connect(world.ada, world.org_a)
    await block(world, case)
    response = await refresh(shop, connected.refresh)
    assert (response.status_code, response.json()) == (400, {"error": "invalid_grant"})
    assert await left() == [(world.ada, world.org_a)]  # blocked, not ended: an unsuspended member goes on


@pytest.mark.parametrize("case", MEMBER_CASES)
async def test_consent_offers_only_organizations_one_may_act_in(shop: Bast, world: World, case: str) -> None:
    await block(world, case)
    key = await pending("k1")
    read = await post(shop, "/oauth/requests/read", {"request": key}, world.ada)
    assert read.status_code == 200, read.text
    assert [o["id"] for o in read.json()["organizations"]] == [world.org_b]
    approve = await post(shop, "/oauth/requests/approve", {"request": key, "organization_id": world.org_a}, world.ada)
    assert (approve.status_code, approve.json()["error"]["code"]) == (404, "organization_not_found")
    # The refusal left the request pending.
    again = await post(shop, "/oauth/requests/approve", {"request": key, "organization_id": world.org_b}, world.ada)
    assert again.status_code == 200, again.text


@pytest.mark.parametrize("case", USER_CASES)
async def test_a_blocked_user_reaches_no_consent_action(shop: Bast, world: World, case: str) -> None:
    await block(world, case)
    key = await pending("k1")
    for path, body in (("read", {}), ("approve", {"organization_id": world.org_a}), ("approve", {"organization_id": world.org_b}), ("deny", {})):
        refused = await post(shop, f"/oauth/requests/{path}", {"request": key, **body}, world.ada)
        assert refused.status_code == 401, (path, refused.text)


@pytest.mark.parametrize("case", CASES)
async def test_a_code_is_not_exchanged_for_a_blocked_account(shop: Bast, world: World, case: str) -> None:
    code = await approved_code(shop, world.ada, world.org_a)
    await block(world, case)
    response = await exchange(shop, code)
    assert (response.status_code, response.json()) == (400, {"error": "invalid_grant"})
    assert await left() == []


@pytest.mark.parametrize("case", CASES)
async def test_lifting_a_block_lets_the_connection_work_again(shop: Bast, world: World, case: str) -> None:
    """Blocked is not ended (the flags are set here without the hooks that delete connections)."""
    connected = await connect(world.ada, world.org_a)
    member = await membership_id(world)
    await block(world, case)
    await flag(User, world.ada, is_active=True, is_deleted=False)
    await flag(Organization, world.org_a, is_deleted=False)
    await flag(Membership, member, is_deleted=False, status="active")
    DENIED.clear()
    assert (await quick(shop, bearer(connected.access)))["id"] == str(world.ada)
    assert (await refresh(shop, connected.refresh)).status_code == 200


# --- a refusal says nothing about another organization ---------------------------------------------------


@pytest.fixture(params=["forbidden", "not_found"])
async def either(tmp_path: Path, settings: Settings, fresh_process: None, request: pytest.FixtureRequest) -> AsyncIterator[Bast]:
    DENIED.clear()
    changed = settings.model_copy(update={"organization_refusal": request.param})
    async for app in built(oauth_shop(changed, database_url(tmp_path, "oauth-hidden"), membership_check=check)):
        yield app


async def test_an_organization_that_exists_and_one_that_does_not_are_refused_alike(either: Bast) -> None:
    world = await make_world()
    connected = await connect(world.bo, world.org_a)
    key = await pending("k1")
    read = await post(either, "/oauth/requests/read", {"request": key}, world.bo)
    assert [o["id"] for o in read.json()["organizations"]] == [world.org_a]
    answers: list[tuple[Any, ...]] = []
    for organization in (world.org_b, 99999):  # Bo is not a member of B
        approve = await post(either, "/oauth/requests/approve", {"request": key, "organization_id": organization}, world.bo)
        call = await quick(either, {**bearer(connected.access), "X-Organization": str(organization)})
        answers.append((approve.status_code, approve.json(), call["code"], call["message"]))
    assert answers[0] == answers[1]
    hidden = either.settings.organization_refusal == "not_found"
    assert answers[0][2] == ("organization_not_found" if hidden else "forbidden")


# --- connections go with the membership and the user -----------------------------------------------------


async def connect_everyone(world: World) -> None:
    await connect(world.ada, world.org_a)
    await connect(world.ada, world.org_b)
    await connect(world.bo, world.org_a)


@pytest.mark.parametrize("mode", ["hard", "soft"])
async def test_removing_a_member_deletes_their_connections_there(
    shop: Bast, world: World, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast.settings import get_settings

    monkeypatch.setattr(get_settings(), "delete_mode", mode)
    await connect_everyone(world)
    removed = await post(shop, "/auth/members/remove", {"user_id": world.bo}, world.ada, world.org_a)
    assert removed.status_code == 200, removed.text
    assert await left() == [(world.ada, world.org_a), (world.ada, world.org_b)]
    assert await tokens_left() == 4


async def test_soft_deleting_and_restoring_a_membership_delete_its_connections(shop: Bast, world: World) -> None:
    await connect_everyone(world)
    async with context(actor=SYSTEM, org=world.org_a):
        member = await Membership.where(user_id=world.bo).first()
        assert member is not None
        member.is_deleted = True
        await member.save()
    assert await left() == [(world.ada, world.org_a), (world.ada, world.org_b)]
    await connect(world.bo, world.org_a)
    async with context(actor=SYSTEM, org=world.org_a):
        gone = await Membership.with_deleted().where(user_id=world.bo).first()
        assert gone is not None
        gone.is_deleted = False
        await gone.save()
    assert await left() == [(world.ada, world.org_a), (world.ada, world.org_b)]


async def test_soft_deleting_a_user_deletes_all_their_connections(shop: Bast, world: World) -> None:
    await connect_everyone(world)
    async with context(actor=SYSTEM, org=None):
        ada = await User.find_or_fail(world.ada)
        ada.is_deleted = True
        await ada.save()
    assert await left() == [(world.bo, world.org_a)]
    assert await tokens_left() == 2


@pytest.mark.parametrize("gone", ["removed", "membership soft-deleted", "user soft-deleted"])
async def test_a_code_approved_before_leaving_is_dead_after_a_quick_return(shop: Bast, world: World, gone: str) -> None:
    """Back within the code's minute, with a live account again: the client still needs a new approval."""
    code = await approved_code(shop, world.bo, world.org_a)
    others = await approved_code(shop, world.ada, world.org_a)
    if gone == "removed":
        assert (await post(shop, "/auth/members/remove", {"user_id": world.bo}, world.ada, world.org_a)).status_code == 200
        async with context(actor=SYSTEM, org=None):
            await Membership(user_id=world.bo, organization_id=world.org_a, role="member").save()
    else:
        async with context(actor=SYSTEM, org=world.org_a):
            for deleted in (True, False):
                row: Any
                if gone == "user soft-deleted":
                    row = await User.with_deleted().where(id=world.bo).first()
                else:
                    row = await Membership.with_deleted().where(user_id=world.bo).first()
                assert row is not None
                row.is_deleted = deleted
                await row.save()
    assert (await exchange(shop, code)).json() == {"error": "invalid_grant"}
    assert (await exchange(shop, others)).status_code == 200


async def test_a_code_from_an_earlier_membership_is_dead(shop: Bast, world: World) -> None:
    """An approval that a removal running at the same moment did not see leaves a code: a return does not revive it."""
    code = await approved_code(shop, world.bo, world.org_a)
    async with context(actor=SYSTEM, org=world.org_a):  # by statement: no hook voids the code
        table = Membership.__table__
        await current_context().session.execute(delete(table).where(table.c.user_id == world.bo))
    async with context(actor=SYSTEM, org=None):
        await Membership(user_id=world.bo, organization_id=world.org_a, role="member").save()
    assert (await exchange(shop, code)).json() == {"error": "invalid_grant"}
    assert await left() == []


async def test_a_connection_dates_from_its_approval(shop: Bast, world: World) -> None:
    assert (await exchange(shop, await approved_code(shop, world.ada, world.org_a))).status_code == 200
    async with context(actor=SYSTEM, org=None):
        request = await OAuthRequest.where(user_id=world.ada).first_or_fail()
        connection = await OAuthConnection.where(user_id=world.ada).first_or_fail()
    assert connection.created_at == request.decided_at


@pytest.mark.parametrize("leaving", ["removed", "user soft-deleted"])
async def test_leaving_during_an_exchange(shop: Bast, world: World, monkeypatch: pytest.MonkeyPatch, leaving: str) -> None:
    """The exchange has claimed its code when the person leaves. Neither waits for the other in a circle (a deadlock
    would fail one of them), and what the exchange issued is dead, also once the person is back."""
    code = await approved_code(shop, world.bo, world.org_a)
    claimed, resume = asyncio.Event(), asyncio.Event()
    save = OAuthConnection.save

    async def save_later(self: OAuthConnection) -> OAuthConnection:
        claimed.set()
        await asyncio.wait_for(resume.wait(), timeout=10)
        return await save(self)

    async def leave() -> None:
        if leaving == "removed":
            body = {"user_id": world.bo}
            assert (await post(shop, "/auth/members/remove", body, world.ada, world.org_a)).status_code == 200
        else:
            await soft_delete_user(world.bo, deleted=True)

    monkeypatch.setattr(OAuthConnection, "save", save_later)
    exchanging = asyncio.create_task(exchange(shop, code))
    await asyncio.wait_for(claimed.wait(), timeout=10)
    going = asyncio.create_task(leave())
    await asyncio.sleep(0.5)  # until the leaving has taken its locks, or waits for the exchange's
    resume.set()
    answer, _ = await asyncio.wait_for(asyncio.gather(exchanging, going), timeout=30)
    assert answer.status_code in (200, 400), answer.text
    if leaving == "removed":
        async with context(actor=SYSTEM, org=None):
            await Membership(user_id=world.bo, organization_id=world.org_a, role="member").save()
    else:
        await soft_delete_user(world.bo, deleted=False)
    if answer.status_code == 200:
        issued = answer.json()
        assert (await quick(shop, bearer(issued["access_token"])))["code"] in ("unauthenticated", "forbidden")
        assert (await refresh(shop, issued["refresh_token"])).json() == {"error": "invalid_grant"}


async def soft_delete_user(user_id: int, *, deleted: bool) -> None:
    async with context(actor=SYSTEM, org=None):
        user = await User.with_deleted().where(id=user_id).first()
        assert user is not None
        user.is_deleted = deleted
        await user.save()


# --- the cap on connections ------------------------------------------------------------------------------


async def test_a_full_person_must_disconnect_one_first(shop: Bast, world: World) -> None:
    first = await connect(world.ada, world.org_a)
    await connect(world.ada, world.org_a)
    await connect(world.bo, world.org_a)
    key = await pending("k2")
    body = {"request": key, "organization_id": world.org_a}
    full = await post(shop, "/oauth/requests/approve", body, world.ada)
    assert full.status_code == 422, full.text
    assert "You already have the maximum of 2 connected clients (an approved sign-in counts for a minute); disconnect one first" in full.text
    # Another organization has its own count, and the request is still pending.
    gone = await post(shop, "/oauth/connections/disconnect", {"id": first.connection_id}, world.ada, world.org_a)
    assert gone.status_code == 200, gone.text
    assert (await post(shop, "/oauth/requests/approve", body, world.ada)).status_code == 200


async def test_the_cap_is_per_organization(shop: Bast, world: World) -> None:
    await connect(world.ada, world.org_a)
    await connect(world.ada, world.org_a)
    body = {"request": await pending("k3"), "organization_id": world.org_b}
    assert (await post(shop, "/oauth/requests/approve", body, world.ada)).status_code == 200


async def test_a_dead_connection_does_not_count_and_is_removed(shop: Bast, world: World) -> None:
    """Every token of it has expired, so nobody can use or refresh it again."""
    await connect(world.ada, world.org_a, expires_in=timedelta(seconds=-1))
    await connect(world.ada, world.org_a)
    await connect(world.bo, world.org_a, expires_in=timedelta(seconds=-1))
    body = {"request": await pending("k4"), "organization_id": world.org_a}
    assert (await post(shop, "/oauth/requests/approve", body, world.ada)).status_code == 200
    assert await left() == [(world.ada, world.org_a), (world.bo, world.org_a)]


async def test_an_approved_code_counts_until_it_is_exchanged_or_expires(shop: Bast, world: World) -> None:
    first = await approved_code(shop, world.ada, world.org_a)
    await approved_code(shop, world.ada, world.org_a)
    body = {"request": await pending("k5"), "organization_id": world.org_a}
    assert (await post(shop, "/oauth/requests/approve", body, world.ada)).status_code == 422
    assert (await exchange(shop, first)).status_code == 200  # now a connection, counted once
    assert (await post(shop, "/oauth/requests/approve", body, world.ada)).status_code == 422
    async with context(actor=SYSTEM, org=None):
        table = OAuthRequest.__table__
        past = datetime.now(UTC) - timedelta(seconds=1)
        await current_context().session.execute(update(table).where(table.c.used_at.is_(None)).values(code_expires_at=past))
    assert (await post(shop, "/oauth/requests/approve", body, world.ada)).status_code == 200


def keep_the_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    """As where the app's own code already wrote in it."""

    async def stays_open(ctx: Context) -> bool:
        return False

    monkeypatch.setattr(auth_actions, "end_unwritten_transaction", stays_open)


@DOORS
@pytest.mark.parametrize("written", [False, True], ids=["new transaction", "the app wrote first"])
async def test_approvals_at_once_cannot_pass_the_cap(
    shop: Bast, world: World, monkeypatch: pytest.MonkeyPatch, written: bool, door: str
) -> None:
    if written:
        keep_the_transaction(monkeypatch)
    await connect(world.ada, world.org_a)
    counted = consent_module.live_connections

    async def count_then_wait(*args: Any, **how: Any) -> int:
        found = await counted(*args, **how)
        await asyncio.sleep(0.2)  # time for the others to count too, unless they must wait their turn
        return found

    monkeypatch.setattr(consent_module, "live_connections", count_then_wait)
    keys = [await pending(new_request_key()) for _ in range(3)]
    answers = await asyncio.gather(*(approve(shop, door, key, world.org_a, world.ada) for key in keys))
    assert sorted(answers) == ["ok", "validation_error", "validation_error"]


async def test_an_exchange_and_an_approval_at_once_are_both_counted(shop: Bast, world: World) -> None:
    """However the two are ordered, the code being exchanged is a code or a connection to the approval's count."""
    await connect(world.ada, world.org_a)
    code = await approved_code(shop, world.ada, world.org_a)
    body = {"request": await pending("k6"), "organization_id": world.org_a}
    exchanged, refused = await asyncio.gather(exchange(shop, code), post(shop, "/oauth/requests/approve", body, world.ada))
    assert (exchanged.status_code, refused.status_code) == (200, 422), (exchanged.text, refused.text)


async def test_people_approving_at_once_do_not_disturb_each_other(shop: Bast, world: World) -> None:
    people = [world.ada, world.bo] * 2
    bodies = [{"request": await pending(new_request_key()), "organization_id": world.org_a} for _ in people]
    answers = await asyncio.gather(
        *(post(shop, "/oauth/requests/approve", body, who) for body, who in zip(bodies, people, strict=True))
    )
    assert [a.status_code for a in answers] == [200] * 4, [a.text for a in answers]


def pause_between_counts(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Half a second between an approval's count of connections and its count of codes; set once there."""
    there = asyncio.Event()
    codes = accounts_module._open_codes  # pyright: ignore[reportPrivateUsage]

    async def later(user_id: int, organization_id: int | None, lock: Any) -> list[OAuthRequest]:
        if lock != "skip":
            there.set()
            await asyncio.sleep(0.5)
        return await codes(user_id, organization_id, lock)

    monkeypatch.setattr(accounts_module, "_open_codes", later)
    return there


async def test_a_code_exchanged_between_the_two_counts_is_still_counted(
    shop: Bast, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exchange waits for the approval (the user's row): else its code would be neither a connection nor a code."""
    await connect(world.ada, world.org_a)
    code = await approved_code(shop, world.ada, world.org_a)
    key = await pending(new_request_key())
    there = pause_between_counts(monkeypatch)
    approving = asyncio.create_task(approve(shop, "rest", key, world.org_a, world.ada))
    await asyncio.wait_for(there.wait(), timeout=10)
    exchanged = await exchange(shop, code)
    assert (await approving, exchanged.status_code) == ("validation_error", 200)


async def test_a_removal_during_an_approval_that_locks_its_counts(
    shop: Bast, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both take the connections, then the codes: the other order would be a deadlock."""
    keep_the_transaction(monkeypatch)
    await connect(world.bo, world.org_a)
    await approved_code(shop, world.bo, world.org_a)
    key = await pending(new_request_key())
    there = pause_between_counts(monkeypatch)
    approving = asyncio.create_task(approve(shop, "rest", key, world.org_a, world.bo))
    await asyncio.wait_for(there.wait(), timeout=10)
    removed = await post(shop, "/auth/members/remove", {"user_id": world.bo}, world.ada, world.org_a)
    assert (await approving, removed.status_code) == ("validation_error", 200)


@DOORS
async def test_an_approval_waits_for_no_other_person(shop: Bast, world: World, door: str) -> None:
    """MariaDB reads a small table whole where a person owns much of it: a count that locked what it read would wait
    for other people's rows, and two such counts for each other (a deadlock)."""
    table = OAuthRequest.__table__
    for _ in range(20):
        await pending(new_request_key())
    async with context(actor=SYSTEM, org=None):  # twenty codes exchanged a moment ago
        now = datetime.now(UTC)
        done = {"user_id": world.ada, "organization_id": world.org_a, "decided_at": now, "used_at": now, "code_expires_at": now}
        await current_context().session.execute(update(table).values(**done))
    theirs = await pending(new_request_key())
    mine = await pending(new_request_key())
    async with context(actor=SYSTEM, org=None):
        held = select(table.c.id).where(table.c.key == theirs)
        assert (await current_context().session.execute(for_update(held, table))).scalar_one()
        approved = await asyncio.wait_for(approve(shop, door, mine, world.org_a, world.ada), timeout=10)
    assert approved == "ok"


# --- the audit log -----------------------------------------------------------------------------------------


async def test_a_refresh_is_audited_with_the_callers_address(shop: Bast, world: World) -> None:
    connected = await connect(world.ada, world.org_a)
    assert (await refresh(shop, connected.refresh)).status_code == 200
    async with context(actor=SYSTEM, org=None):
        entry = await AuditEntry.where(action="refresh_connection").first()
    assert entry is not None and entry.client_address == "127.0.0.0"  # masked, as AUDIT_IP_ADDRESSES says


# --- who may approve ---------------------------------------------------------------------------------------


class AppSessions:
    """An app's own credential step: `Authorization: Bearer app_<user id>`."""

    async def authenticate(self, headers: Mapping[str, str]) -> Credential | None:
        token = headers.get("authorization", "").removeprefix("Bearer ")
        return Credential(user_id=int(token.removeprefix("app_")), generation=0) if token.startswith("app_") else None


async def test_a_person_signed_in_by_the_apps_own_step_may_approve(
    tmp_path: Path, settings: Settings, fresh_process: None
) -> None:
    url = database_url(tmp_path, "oauth-own-sign-in")
    async for app in built(oauth_shop(settings, url, credential_steps=[AppSessions()])):
        world = await make_world()
        headers = {"Authorization": f"Bearer app_{world.ada}"}
        body = {"request": await pending("own"), "organization_id": world.org_a}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=APP_URL) as http:
            approved = await http.post("/api/oauth/requests/approve", json=body, headers=headers)
        assert approved.status_code == 200, approved.text
