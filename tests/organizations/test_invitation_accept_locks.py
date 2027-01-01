"""What `AcceptInvitation` locks, when, and what it checks again under the locks: the organization, then the
invitation, then the user, with all password work done before any of them."""

from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete, event, update

from bast._context import Actor, Context, context, system
from bast.audit import AuditEntry
from bast.auth import User, hash_password
from bast.auth import actions as auth_actions
from bast.auth.actions import utcnow
from bast.database import Database
from bast.errors import InvalidInput
from bast.models.base import Model
from bast.organizations import AcceptInvitation, Invitation, InviteMember, Membership, Organization
from bast.organizations import actions as organization_actions
from bast.organizations.models import DeliveryStatus
from tests.auth.test_auth_actions import PASSWORD, _owner_org, outbox, register, run, token_in, user_actor  # pyright: ignore[reportPrivateUsage]

SYSTEM = system("test")
NEW = "new@example.com"


async def _invite(role: str = "member") -> tuple[int, str]:
    owner_id, org_id = await _owner_org()
    await run(InviteMember, {"email": NEW, "role": role}, actor=user_actor(owner_id, "owner"), org=org_id)
    return org_id, token_in(outbox()[-1].text or "")


async def _account() -> int:
    async with context(actor=SYSTEM, org=None):
        user = User(email=NEW, password_hash=hash_password(PASSWORD), name="New")
        await user.save()
        return user.id


async def _set(model: type[Model], **values: Any) -> None:
    """Change every row of `model`, committed by a connection of its own."""
    async with context(actor=SYSTEM, org=None) as other:
        await other.session.execute(update(model.__table__).values(**values))


async def _accept(token: str, actor: Actor | None = None, **payload: Any) -> Any:
    given = {"token": token, "password": PASSWORD, "name": "New", **payload}
    sent = {field: value for field, value in given.items() if value is not None}
    return await (run(AcceptInvitation, sent) if actor is None else run(AcceptInvitation, sent, actor=actor))


def _invalid(error: InvalidInput) -> None:
    assert error.message == "Invalid or expired invitation"
    assert error.details == {"token": [{"code": "invalid_or_expired", "message": "Invalid or expired"}]}


@contextmanager
def _statements(database: Database) -> Generator[list[str]]:
    sent: list[str] = []

    def before(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        sent.append(" ".join(statement.split()))

    engine = database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", before)
    try:
        yield sent
    finally:
        event.remove(engine, "before_cursor_execute", before)


@pytest.fixture
def locks(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The tables accept locks rows of, in order, on every database (SQLite's SQL shows no lock)."""
    taken: list[str] = []

    def recording(real: Any) -> Any:
        def lock(statement: Any, table: Any, **options: Any) -> Any:
            taken.append(table.name)
            return real(statement, table, **options)

        return lock

    for module in (organization_actions, auth_actions):
        monkeypatch.setattr(module, "for_update", recording(getattr(module, "for_update")))
    return taken


UNUSABLE: dict[str, Callable[[], Awaitable[None]] | None] = {
    "unknown": None,
    "expired": lambda: _set(Invitation, expires_at=utcnow() - timedelta(seconds=1)),
    "no expiry": lambda: _set(Invitation, expires_at=None),
    "held": lambda: _set(Invitation, delivery_status=DeliveryStatus.HELD),
    "cancelled": lambda: _set(Invitation, cancelled_at=utcnow()),
    "accepted": lambda: _set(Invitation, accepted_at=utcnow()),
    "deleted organization": lambda: _set(Organization, is_deleted=True),
}


@pytest.mark.parametrize("why", sorted(UNUSABLE))
async def test_an_unusable_token_costs_one_read_and_locks_nothing(database: Database, locks: list[str], why: str) -> None:
    """The same answer and the same statements for every reason, so neither tells a stranger the invitation exists."""
    _, token = await _invite()
    change = UNUSABLE[why]
    if change is None:
        token = "unknown"
    else:
        await change()
    locks.clear()

    with _statements(database) as sent, pytest.raises(InvalidInput) as raised:
        await _accept(token)

    _invalid(raised.value)
    assert locks == []
    reads = [s for s in sent if "FROM invitations" in s or "FROM organizations" in s or "FROM users" in s]
    assert len(reads) == 1, reads


@pytest.mark.parametrize("why", sorted(UNUSABLE))
async def test_an_unusable_token_never_waits_for_a_lock(database: Database, why: str) -> None:
    if database.engine.dialect.name == "sqlite":
        pytest.skip("SQLite has no row locks")
    org_id, token = await _invite()
    change = UNUSABLE[why]
    if change is None:
        token = "unknown"
    else:
        await change()
    async with context(actor=SYSTEM, org=None):
        await Organization.with_deleted().where(id=org_id).for_update().first_or_fail()
        await Invitation.where(organization_id=org_id).for_update().first_or_fail()
        with pytest.raises(InvalidInput) as raised:  # a wait would end in the suite's lock timeout: Busy
            await _accept(token)
    _invalid(raised.value)


@pytest.mark.parametrize("payload", [{"password": "not the password"}, {"password": None}], ids=["wrong", "none"])
async def test_a_live_token_without_proof_locks_nothing(database: Database, locks: list[str], payload: dict[str, Any]) -> None:
    await _account()
    _, token = await _invite()
    locks.clear()
    with pytest.raises(InvalidInput) as raised:
        await _accept(token, **payload)
    assert set(raised.value.details or {}) == {"password"}
    assert locks == []


@pytest.mark.parametrize("work", ["verify_password_async", "check_new_password", "hash_new_password"])
async def test_password_work_runs_before_any_lock(
    database: Database, monkeypatch: pytest.MonkeyPatch, locks: list[str], work: str
) -> None:
    if work == "verify_password_async":
        await _account()
    org_id, token = await _invite()
    locks.clear()
    real = getattr(organization_actions, work)
    held: list[list[str]] = []

    async def watched(*args: Any) -> Any:
        held.append(list(locks))
        if database.engine.dialect.name != "sqlite":  # both rows are free: another connection locks them at once
            async with context(actor=SYSTEM, org=None):
                await Organization.where(id=org_id).for_update(nowait=True).first_or_fail()
                await Invitation.where(organization_id=org_id).for_update(nowait=True).first_or_fail()
            locks.clear()
        return await real(*args)

    monkeypatch.setattr(organization_actions, work, watched)
    assert await _accept(token) == {"ok": True, "organization_id": org_id}
    assert held == [[]]


async def test_accept_locks_the_organization_then_the_invitation_then_the_user(database: Database, locks: list[str]) -> None:
    await _account()
    _, token = await _invite()
    locks.clear()
    await _accept(token)
    assert locks == ["organizations", "invitations", "users"]


async def test_accept_for_a_new_account_locks_the_organization_then_the_invitation(database: Database, locks: list[str]) -> None:
    _, token = await _invite()
    locks.clear()
    await _accept(token)
    assert locks == ["organizations", "invitations"]


async def test_the_first_lock_begins_a_new_transaction(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without one, MySQL and MariaDB answer the reads after the locks from before the wait. Checked on every database."""
    _, token = await _invite()
    real = organization_actions._locked_organization  # pyright: ignore[reportPrivateUsage]
    open_at_the_lock: list[bool] = []

    async def watched(ctx: Context, organization_id: int) -> Organization:
        open_at_the_lock.append(ctx.session.in_transaction())
        return await real(ctx, organization_id)

    monkeypatch.setattr(organization_actions, "_locked_organization", watched)
    await _accept(token)
    assert open_at_the_lock == [False]


# --- checked again under the locks -------------------------------------------------------------------------------


def _before_the_locks(monkeypatch: pytest.MonkeyPatch, change: Callable[[], Awaitable[Any]]) -> None:
    """Run `change`, committed by another connection, after accept's password work and before its first lock."""
    real = organization_actions._locked_organization  # pyright: ignore[reportPrivateUsage]

    async def changed_then_locked(ctx: Context, organization_id: int) -> Organization:
        monkeypatch.setattr(organization_actions, "_locked_organization", real)
        await change()
        return await real(ctx, organization_id)

    monkeypatch.setattr(organization_actions, "_locked_organization", changed_then_locked)


async def _nothing_written(org_id: int, accounts: int) -> None:
    async with context(actor=SYSTEM, org=None):
        assert await Membership.where(organization_id=org_id).count() == 1  # the owner's
        assert await User.with_deleted().where(email__contains="new").count() == accounts


async def _organization_gone() -> None:
    async with context(actor=SYSTEM, org=None) as other:
        for model in (AuditEntry, Invitation, Membership, Organization):
            await other.session.execute(delete(model.__table__))


CHANGES: dict[str, Callable[[], Awaitable[Any]]] = {
    "expired": lambda: _set(Invitation, expires_at=utcnow() - timedelta(seconds=1)),
    "held": lambda: _set(Invitation, delivery_status=DeliveryStatus.HELD),
    "cancelled": lambda: _set(Invitation, cancelled_at=utcnow()),
    "resent": lambda: _set(Invitation, token_hash="0" * 64),
    "organization deleted": lambda: _set(Organization, is_deleted=True),
    "organization gone": lambda: _organization_gone(),
}


@pytest.mark.parametrize("existing", [False, True], ids=["new-account", "existing-account"])
@pytest.mark.parametrize("change", sorted(CHANGES))
async def test_an_invitation_closed_during_the_password_work_is_refused(
    database: Database, monkeypatch: pytest.MonkeyPatch, change: str, existing: bool
) -> None:
    if existing:
        await _account()
    org_id, token = await _invite()
    _before_the_locks(monkeypatch, CHANGES[change])
    with pytest.raises(InvalidInput) as raised:
        await _accept(token)
    _invalid(raised.value)
    if change != "organization gone":
        await _nothing_written(org_id, accounts=int(existing))


async def test_an_account_registered_during_the_password_work_must_be_proven(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whoever registered the address meanwhile need not be the person invited: the invitation stays open."""
    org_id, token = await _invite()
    _before_the_locks(monkeypatch, lambda: register(NEW, "Their Org"))
    with pytest.raises(InvalidInput) as raised:
        await _accept(token)
    assert raised.value.details == {
        "password": [{"code": "proof_required", "message": "Sign in as the invited account, or send its password"}]
    }
    await _nothing_written(org_id, accounts=1)
    assert await _accept(token) == {"ok": True, "organization_id": org_id}  # with that account's password


@pytest.mark.parametrize("signed_in", [False, True], ids=["password", "session"])
async def test_an_account_that_changed_its_address_during_the_proof_is_refused(
    database: Database, monkeypatch: pytest.MonkeyPatch, signed_in: bool
) -> None:
    """The invitation is for the address, which the account proven no longer holds."""
    user_id = await _account()
    org_id, token = await _invite()

    async def moved() -> None:
        async with context(actor=SYSTEM, org=None):
            user = await User.find_or_fail(user_id)
            user.email = "newer@example.com"
            await user.save()

    _before_the_locks(monkeypatch, moved)
    with pytest.raises(InvalidInput) as raised:
        await _accept(token, user_actor(user_id) if signed_in else None, password=None if signed_in else PASSWORD)
    code = "proof_required" if signed_in else "wrong_password"
    assert [entry["code"] for entry in (raised.value.details or {})["password"]] == [code]
    await _nothing_written(org_id, accounts=1)
