"""The transaction `AcceptInvitation` ends before it takes its locks (`end_unwritten_transaction`): what an app put in
it before the locks is never committed by a refused accept, nor lost by a successful one, and nothing loaded before is
touched expired."""

from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import update

import bast
from bast import Bast, Context, Settings
from bast._context import context, current_context, system
from bast.actions import ExtraInput, _registry_snapshot  # pyright: ignore[reportPrivateUsage]
from bast.auth import User, hash_password, issue_access_token
from bast.auth.actions import utcnow
from bast.database import Database
from bast.errors import InvalidInput
from bast.hooks import get_hooks
from bast.models.base import Model
from bast.organizations import AcceptInvitation, Invitation, InviteMember, Membership, Organization
from bast.organizations import actions as organization_actions
from tests.auth.test_auth_actions import PASSWORD, _owner_org, outbox, run, token_in, user_actor  # pyright: ignore[reportPrivateUsage]
from tests.support.mcp_tokens import built, database_url, token_shop

SYSTEM = system("test")
NEW = "new@example.com"
NOTE = "written-by-a-rule@example.com"


async def _invite() -> tuple[int, str]:
    owner_id, org_id = await _owner_org()
    await run(InviteMember, {"email": NEW, "role": "member"}, actor=user_actor(owner_id, "owner"), org=org_id)
    return org_id, token_in(outbox()[-1].text or "")


def _cancel_before_the_locks(monkeypatch: pytest.MonkeyPatch) -> None:
    real = organization_actions._locked_organization  # pyright: ignore[reportPrivateUsage]

    async def cancelled(ctx: Context, organization_id: int) -> Organization:
        # In the accept's own transaction: SQLite allows no second writer while a rule's write is open.
        await ctx.session.execute(update(Invitation.__table__).values(cancelled_at=utcnow()))
        return await real(ctx, organization_id)

    monkeypatch.setattr(organization_actions, "_locked_organization", cancelled)


async def _notes() -> int:
    async with context(actor=SYSTEM, org=None):
        return await User.where(email=NOTE).count()


@pytest.mark.parametrize("refused", [True, False], ids=["refused", "accepted"])
async def test_what_a_password_rule_wrote_ends_as_the_accept_does(
    database: Database, monkeypatch: pytest.MonkeyPatch, refused: bool
) -> None:
    heard: list[Any] = []

    async def heard_it(payload: Any) -> None:
        heard.append(payload)

    async def writing_rule(password: str, user: object | None) -> None:
        await User(email=NOTE, password_hash="x", name="Note").save()
        current_context().emit("rule.ran", {"n": 1})

    _, token = await _invite()
    bast.on("rule.ran")(heard_it)
    monkeypatch.setattr(get_hooks(), "password_policy", (writing_rule,))
    payload = {"token": token, "password": PASSWORD, "name": "New"}
    if refused:
        _cancel_before_the_locks(monkeypatch)
        with pytest.raises(InvalidInput, match="Invalid or expired invitation"):
            await run(AcceptInvitation, payload)
    else:
        await run(AcceptInvitation, payload)
    assert await _notes() == (0 if refused else 1)
    assert heard == ([] if refused else [{"n": 1}])


@pytest.mark.parametrize(
    ("mode", "refused"),
    # In SQLAlchemy's default mode any refused action rolls the outer transaction back, so only a success can keep it.
    [("create_savepoint", True), ("create_savepoint", False), ("conditional_savepoint", False)],
)
async def test_an_accept_inside_an_outer_transaction_leaves_its_rows(
    database: Database, monkeypatch: pytest.MonkeyPatch, mode: Any, refused: bool
) -> None:
    """An app's suite that binds every session to one connection, in a transaction it rolls back after each test."""
    org_id, token = await _invite()
    async with database.engine.connect() as connection:
        outer = await connection.begin()
        await connection.execute(User.__table__.insert().values(email=NOTE, password_hash="x", name="N"))
        real = database.session

        def bound(bind: Any = None) -> Any:
            session = real(bind=connection)
            session.sync_session.join_transaction_mode = mode
            return session

        monkeypatch.setattr(database, "session", bound)
        payload = {"token": token, "password": PASSWORD, "name": "New"}
        if refused:
            _cancel_before_the_locks(monkeypatch)
            with pytest.raises(InvalidInput):
                await run(AcceptInvitation, payload)
        else:
            assert (await run(AcceptInvitation, payload))["organization_id"] == org_id
        assert outer.is_active
        assert await _notes() == 1
        await outer.rollback()
        monkeypatch.undo()
    async with context(actor=SYSTEM, org=None):
        assert await User.where(email=NEW).count() == 0  # all of it went with the outer transaction


# --- over REST, where the caller lookup, the accept and the hooks share one session -------------------------------

read: list[str] = []


def _read_all(where: str, *records: Model) -> None:
    """Read every column: an expired one would need a query, and fail."""
    for record in records:
        for column in type(record).__table__.columns:
            getattr(record, column.key)
    read.append(where)


def _declare() -> None:
    class ReadingAccept(AcceptInvitation, override=True):  # pyright: ignore[reportUnusedClass]
        """Accept with hooks that read all they are given."""

        async def check(self, ctx: Context, invitation: Invitation, user: User, extra: ExtraInput) -> None:
            _read_all("check", invitation, user)

        async def new_account(self, ctx: Context, invitation: Invitation, user: User, extra: ExtraInput) -> None:
            _read_all("new_account", invitation, user)

        async def accepted(
            self, scoped: Context | None, invitation: Invitation, user: User, membership: Membership, extra: ExtraInput
        ) -> None:
            assert scoped is not None and scoped.actor.id == str(user.id)
            _read_all("accepted", invitation, user, membership)


@pytest.fixture
def _reading() -> Iterator[None]:
    read.clear()
    with _registry_snapshot():
        _declare()
        yield


@pytest.fixture
async def client(_reading: None, tmp_path: Path, settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    async for app in built(token_shop(settings, database_url(tmp_path, "accept-transaction"))):
        assert isinstance(app, Bast)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            yield http


@pytest.mark.parametrize("proof", ["session", "password", "new account"])
async def test_no_hook_and_no_caller_meets_an_expired_object(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, proof: str
) -> None:
    real = organization_actions._locked_organization  # pyright: ignore[reportPrivateUsage]
    open_at_the_lock: list[bool] = []

    async def watched(ctx: Context, organization_id: int) -> Organization:
        open_at_the_lock.append(ctx.session.in_transaction())
        return await real(ctx, organization_id)

    async with context(actor=SYSTEM, org=None):
        org = Organization(name="Acme", slug="acme")
        await org.save()
        owner = User(email="owner@example.com", password_hash=hash_password(PASSWORD), name="Owner")
        await owner.save()
        await Membership(user_id=owner.id, organization_id=org.id, role="owner").save()
        invited = User(email=NEW, password_hash=hash_password(PASSWORD), name="New")
        if proof != "new account":
            await invited.save()
    sender = {"Authorization": f"Bearer {issue_access_token(owner.id)}", "X-Organization": str(org.id)}
    sent = await client.post("/api/auth/invitations", json={"email": NEW, "role": "member"}, headers=sender)
    assert sent.status_code == 200, sent.text
    payload = {"token": token_in(outbox()[-1].text or "")}
    headers: dict[str, str] = {}
    if proof == "session":
        headers = {"Authorization": f"Bearer {issue_access_token(invited.id)}"}
    else:
        payload |= {"password": PASSWORD, "name": "New"}

    monkeypatch.setattr(organization_actions, "_locked_organization", watched)
    response = await client.post("/api/auth/invitations/accept", json=payload, headers=headers)

    assert response.status_code == 200, response.text
    assert open_at_the_lock == [False]
    assert read == (["check", "new_account", "accepted"] if proof == "new account" else ["check", "accepted"])
