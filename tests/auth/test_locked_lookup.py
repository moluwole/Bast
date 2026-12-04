"""`locked_by_hash`: the row is found by hash without a lock, then locked by primary key (see its
docstring). What happens to the row between the two statements must not leak through: a row deleted
or re-hashed in between is missing, and the locked read returns the row as it now is, even when the
session already holds an older copy of it."""

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import delete, update

from bast._context import Context, context, system
from bast.auth import RefreshToken, hash_token
from bast.auth import actions as auth_actions
from bast.auth.actions import Refresh, RequestPasswordReset, ResetPassword, locked_by_hash
from bast.database import Database
from bast.errors import InvalidInput, Unauthenticated
from bast.models.base import Model
from bast.organizations.actions import AcceptInvitation, InviteMember
from tests.auth.test_auth_actions import PASSWORD, outbox, register, run, token_in, user_actor
from tests.auth.test_auth_actions import _owner_org  # pyright: ignore[reportPrivateUsage]

SYSTEM = system("test")

type Change = Callable[[type[Model], int], Awaitable[None]]


async def _deleted(model: type[Model], row_id: int) -> None:
    table = model.__table__
    async with context(actor=SYSTEM, org=None) as other:
        await other.session.execute(delete(table).where(table.c.id == row_id))


async def _rehashed(model: type[Model], row_id: int) -> None:
    table = model.__table__
    async with context(actor=SYSTEM, org=None) as other:
        await other.session.execute(update(table).where(table.c.id == row_id).values(token_hash=hash_token("other")))


def _between_lookup_and_lock(monkeypatch: pytest.MonkeyPatch, change: Change) -> None:
    """Run `change` on the found row, committed by another connection, before it is locked."""
    find = auth_actions.token_row_id

    async def find_then_change(ctx: Context, model: type[Model], token_hash: str) -> int | None:
        row_id = await find(ctx, model, token_hash)
        if row_id is not None:
            await change(model, row_id)
        return row_id

    monkeypatch.setattr(auth_actions, "token_row_id", find_then_change)


async def _refresh_token() -> dict[str, Any]:
    first = await register()
    return {"refresh_token": first["refresh_token"]}


async def _reset_token() -> dict[str, Any]:
    await register()
    await run(RequestPasswordReset, {"email": "owner@example.com"})
    return {"token": token_in(outbox().outbox[-1].body), "password": "an entirely new passphrase"}


async def _invitation_token() -> dict[str, Any]:
    owner_id, org_id = await _owner_org()
    await run(InviteMember, {"email": "new@example.com", "role": "member"}, actor=user_actor(owner_id, "owner"), org=org_id)
    return {"token": token_in(outbox().outbox[-1].body), "password": PASSWORD, "name": "New"}


CALLERS = {
    "refresh": (Refresh, _refresh_token, Unauthenticated),
    "reset_password": (ResetPassword, _reset_token, InvalidInput),
    "accept_invitation": (AcceptInvitation, _invitation_token, InvalidInput),
}


@pytest.mark.parametrize("change", [_deleted, _rehashed], ids=["deleted", "rehashed"])
@pytest.mark.parametrize("caller", sorted(CALLERS))
async def test_a_row_changed_before_its_lock_is_missing(
    database: Database, monkeypatch: pytest.MonkeyPatch, caller: str, change: Change
) -> None:
    action, payload, missing = CALLERS[caller]
    given = await payload()
    _between_lookup_and_lock(monkeypatch, change)
    with pytest.raises(missing):
        await run(action, given)


async def test_the_locked_read_replaces_an_older_copy_in_the_session(database: Database) -> None:
    given = await _refresh_token()
    token_hash = hash_token(given["refresh_token"])
    async with context(actor=SYSTEM, org=None) as ctx:
        stale = await RefreshToken.where(token_hash=token_hash).first_or_fail()  # held by the session
        assert stale.revoked_at is None
        async with context(actor=SYSTEM, org=None):
            fresh = await RefreshToken.where(token_hash=token_hash).first_or_fail()
            fresh.revoked_at = auth_actions.utcnow()
            await fresh.save()
        locked = await locked_by_hash(ctx, RefreshToken, token_hash)
        assert locked is stale and locked.revoked_at is not None

