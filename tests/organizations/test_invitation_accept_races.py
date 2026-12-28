"""Accepting an invitation takes the organization lock first, as every other invitation and member flow does, so an
accept racing one of them queues behind it, or it behind the accept: never a deadlock, and one outcome.

Each race is forced, not left to chance: the first flow is stopped while it holds its locks until the second has sent
the statement that waits for them. SQLite has no row locks, so there is nothing to queue on: skipped there
(`_spend`'s guard, `test_invitation_accept_guards.py`, is what decides on SQLite).
"""

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import event

from bast._context import Context, context, system
from bast.actions import ExtraInput
from bast.auth import User
from bast.database import Database
from bast.errors import BastError, InvalidInput
from bast.organizations import (
    AcceptInvitation,
    CancelInvitation,
    EditInvitation,
    Invitation,
    InviteMember,
    Membership,
    MembershipStatus,
    Organization,
    RemoveMember,
    ResendInvitation,
    SuspendMember,
)
from bast.organizations import actions as organization_actions
from bast.settings import Settings
from tests.auth.test_auth_actions import PASSWORD, _owner_org, outbox, register, run, token_in, user_actor  # pyright: ignore[reportPrivateUsage]
from tests.organizations.test_members import _member  # pyright: ignore[reportPrivateUsage]

SYSTEM = system("test")
NEW = "new@example.com"
scopes: list[str | None] = []
"""What each `accepted` hook got: the status of the membership when it had a scope, else None."""


@pytest.fixture(autouse=True)
def _row_locks(database: Database, settings: Settings) -> Iterator[None]:
    if database.engine.dialect.name == "sqlite":
        pytest.skip("SQLite has no row locks to queue on")
    settings.invitation_resend_cooldown = 0
    scopes.clear()
    yield


def _hooked() -> type[AcceptInvitation]:
    class OrganizationLockingAccept(AcceptInvitation, override=True):
        """Accept, writing something the app guards with the organization lock."""

        async def accepted(
            self, scoped: Context | None, invitation: Invitation, user: User, membership: Membership, extra: ExtraInput
        ) -> None:
            scopes.append(None if scoped is None else membership.status)
            await Organization.where(id=invitation.organization_id).for_update(key_share=True).first_or_fail()

    return OrganizationLockingAccept


class Waiting:
    """Set once the task `name` has sent a statement that waits for a lock on the organization, or finished."""

    def __init__(self, database: Database, name: str) -> None:
        self.engine = database.engine.sync_engine
        self.name = name
        self.sent = asyncio.Event()

    def __enter__(self) -> "Waiting":
        event.listen(self.engine, "before_cursor_execute", self._before)
        return self

    def __exit__(self, *exc: object) -> None:
        event.remove(self.engine, "before_cursor_execute", self._before)

    def _before(self, conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        task = asyncio.current_task()
        flat = " ".join(statement.split())
        locks = "FROM organizations" in flat and (" FOR " in flat or "UPDLOCK" in flat)
        if task is not None and task.get_name() == self.name and (locks or flat.startswith("INSERT INTO memberships")):
            self.sent.set()

    async def wait(self) -> None:
        """Until it waits, or 3 seconds: a flow that queues elsewhere fails `_race`'s check, not this one."""
        for _ in range(300):
            if self.sent.is_set():
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)  # for the database to receive it and queue it on the lock


async def _result(work: Awaitable[Any]) -> Any:
    try:
        return await work
    except BastError as refused:
        return refused


async def _race(
    database: Database, monkeypatch: pytest.MonkeyPatch, holds: str, first: Callable[[], Awaitable[Any]],
    second: Callable[[], Awaitable[Any]],
) -> tuple[Any, Any]:
    """Run `first` until it holds its locks (just after `holds`, or before it for `add_member`), start `second`, and
    let `first` go on once `second` waits. Their results; a refusal is returned, anything else raised."""
    held = asyncio.Event()
    real = getattr(organization_actions, holds)

    with Waiting(database, "second") as waiting:

        async def stop(*args: Any, **kwargs: Any) -> Any:
            task = asyncio.current_task()
            if task is None or task.get_name() != "first" or held.is_set():
                return await real(*args, **kwargs)
            before = holds == "add_member"
            result = None if before else await real(*args, **kwargs)
            held.set()
            await waiting.wait()
            return await real(*args, **kwargs) if before else result

        monkeypatch.setattr(organization_actions, holds, stop)
        leading = asyncio.create_task(_result(first()), name="first")
        await asyncio.wait_for(held.wait(), timeout=10)
        following = asyncio.create_task(_result(second()), name="second")
        results = await asyncio.wait_for(asyncio.gather(leading, following, return_exceptions=True), timeout=30)
    for result in results:
        if isinstance(result, BaseException) and not isinstance(result, InvalidInput):
            raise result
    assert waiting.sent.is_set(), "the second flow never waited for the organization"
    return results[0], results[1]


@dataclass
class Setting:
    organization: int
    owner: int
    inviter: int
    invitation: int
    token: str
    member: int | None


async def _setting(member: bool) -> Setting:
    """An organization whose admin (not the owner) invited `NEW`; with `member`, `NEW` has since joined another way."""
    owner_id, org_id = await _owner_org()
    inviter = await _member(org_id, "admin@example.com", "admin")
    member_id: int | None = None
    if member:
        await register(NEW, "Their Org")
        async with context(actor=SYSTEM, org=None):
            member_id = (await User.where(email=NEW).first_or_fail()).id
    await run(InviteMember, {"email": NEW, "role": "member"}, actor=user_actor(inviter, "admin"), org=org_id)
    token = token_in(outbox()[-1].text or "")
    async with context(actor=SYSTEM, org=None):
        invitation = await Invitation.where(organization_id=org_id).first_or_fail()
        if member_id is not None:
            await Membership(user_id=member_id, organization_id=org_id, role="member").save()
    return Setting(org_id, owner_id, inviter, invitation.id, token, member_id)


def _accept(setting: Setting, hooked: bool) -> Callable[[], Awaitable[Any]]:
    action = _hooked() if hooked else AcceptInvitation
    payload = {"token": setting.token, "password": PASSWORD, "name": "New"}
    return lambda: run(action, payload)


def _other(name: str, setting: Setting) -> Callable[[], Awaitable[Any]]:
    owner, org = user_actor(setting.owner, "owner"), setting.organization
    action, payload = {
        "resend": (ResendInvitation, {"invitation_id": setting.invitation}),
        "cancel": (CancelInvitation, {"invitation_id": setting.invitation}),
        "suspend the inviter": (SuspendMember, {"user_id": setting.inviter}),
        "remove the inviter": (RemoveMember, {"user_id": setting.inviter}),
        "suspend the member": (SuspendMember, {"user_id": setting.member}),
        "remove the member": (RemoveMember, {"user_id": setting.member}),
    }[name]
    return lambda: run(action, payload, actor=owner, org=org)


async def _status(setting: Setting) -> str | None:
    """The status of `NEW`'s membership in the organization; None without one."""
    async with context(actor=SYSTEM, org=None):
        user = await User.where(email=NEW).first()
        if user is None:
            return None
        found = await Membership.where(user_id=user.id, organization_id=setting.organization).get()
    assert len(found) <= 1
    return found[0].status if found else None


async def _accepted(setting: Setting) -> bool:
    async with context(actor=SYSTEM, org=None):
        return (await Invitation.find_or_fail(setting.invitation)).accepted_at is not None


def _refused(result: Any) -> None:
    assert isinstance(result, InvalidInput), result
    assert result.details == {"token": [{"code": "invalid_or_expired", "message": "Invalid or expired"}]}


CLOSES = ("resend", "cancel", "suspend the inviter", "remove the inviter", "remove the member")
"""The flows after which the invitation's token no longer works."""
FLOWS = (*CLOSES, "suspend the member")


@pytest.mark.parametrize("hooked", [False, True], ids=["built-in", "hook-locks-organization"])
@pytest.mark.parametrize("name", FLOWS)
async def test_an_accept_behind_another_flow_waits_and_sees_what_it_did(
    database: Database, monkeypatch: pytest.MonkeyPatch, name: str, hooked: bool
) -> None:
    setting = await _setting(member="member" in name)
    accepting = _accept(setting, hooked)

    other, accept = await _race(database, monkeypatch, "_locked_organization", _other(name, setting), accepting)

    assert isinstance(other, dict), other
    if name in CLOSES:
        _refused(accept)
        assert await _accepted(setting) is False
        assert await _status(setting) is None
        assert scopes == []
    else:  # suspended: their accept succeeds, and neither lifts the suspension nor gives the hook a scope
        assert accept == {"ok": True, "organization_id": setting.organization}
        assert await _accepted(setting) is True
        assert await _status(setting) == MembershipStatus.SUSPENDED
        assert scopes == ([None] if hooked else [])


@pytest.mark.parametrize("hooked", [False, True], ids=["built-in", "hook-locks-organization"])
@pytest.mark.parametrize("name", FLOWS)
async def test_another_flow_behind_an_accept_waits_and_sees_the_invitation_accepted(
    database: Database, monkeypatch: pytest.MonkeyPatch, name: str, hooked: bool
) -> None:
    setting = await _setting(member="member" in name)
    accepting = _accept(setting, hooked)

    accept, other = await _race(database, monkeypatch, "add_member", accepting, _other(name, setting))

    assert accept == {"ok": True, "organization_id": setting.organization}
    assert await _accepted(setting) is True
    assert scopes == ([MembershipStatus.ACTIVE] if hooked else [])
    if name in ("resend", "cancel"):
        assert isinstance(other, InvalidInput), other
        assert other.details == {"invitation_id": [{"code": "already_accepted", "message": "Already accepted"}]}
    else:
        assert isinstance(other, dict), other
    after = {"suspend the member": MembershipStatus.SUSPENDED, "remove the member": None}
    assert await _status(setting) == after.get(name, MembershipStatus.ACTIVE)


@pytest.mark.parametrize("hooked", [False, True], ids=["built-in", "hook-locks-organization"])
@pytest.mark.parametrize("existing", [False, True], ids=["new-account", "existing-account"])
async def test_a_second_accept_waits_and_is_refused(
    database: Database, monkeypatch: pytest.MonkeyPatch, existing: bool, hooked: bool
) -> None:
    if existing:
        await register(NEW, "Their Org")
    setting = await _setting(member=False)
    accepting = _accept(setting, hooked)

    first, second = await _race(database, monkeypatch, "add_member", accepting, accepting)

    assert first == {"ok": True, "organization_id": setting.organization}
    _refused(second)
    assert await _status(setting) == MembershipStatus.ACTIVE
    async with context(actor=SYSTEM, org=None):
        assert await User.where(email=NEW).count() == 1


def _edit(setting: Setting) -> Callable[[], Awaitable[Any]]:
    owner, payload = user_actor(setting.owner, "owner"), {"invitation_id": setting.invitation, "role": "editor"}
    return lambda: run(EditInvitation, payload, actor=owner, org=setting.organization)


async def test_an_accept_behind_an_edit_joins_with_the_new_role(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    setting = await _setting(member=False)
    edit, accept = await _race(database, monkeypatch, "_locked_organization", _edit(setting), _accept(setting, False))
    assert edit == {"ok": True, "role": "editor"}
    assert accept == {"ok": True, "organization_id": setting.organization}
    async with context(actor=SYSTEM, org=None):
        assert await Membership.where(organization_id=setting.organization, role="editor").count() == 1


async def test_an_edit_behind_an_accept_is_refused_and_changes_no_role(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    setting = await _setting(member=False)
    accept, edit = await _race(database, monkeypatch, "add_member", _accept(setting, False), _edit(setting))
    assert accept == {"ok": True, "organization_id": setting.organization}
    assert isinstance(edit, InvalidInput), edit
    assert edit.details == {"invitation_id": [{"code": "already_accepted", "message": "Already accepted"}]}
    async with context(actor=SYSTEM, org=None):
        assert (await Invitation.find_or_fail(setting.invitation)).role == "member"
        assert await Membership.where(organization_id=setting.organization, role="editor").count() == 0
