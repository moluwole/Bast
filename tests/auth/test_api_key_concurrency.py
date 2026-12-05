"""Revoking and rotating an API key are single-winner on every supported database.

Several revokes or rotates of one key race: exactly one acts on it, the others find it gone. The losers wait
on the winner's row lock (PostgreSQL, MySQL, MariaDB, SQL Server) or fail the deleted-row-count guard
(SQLite, which has no row locks); either way the key is replaced or removed once.
"""

import asyncio
from typing import Any

from bast._context import context, system
from bast.audit import AuditEntry
from bast.auth import ApiKey, decode_access_token
from bast.auth.actions import CreateApiKey, RevokeApiKey, RotateApiKey
from bast.database import Database
from bast.errors import NotFound
from tests.auth.test_auth_actions import register, run, user_actor

SYSTEM = system("test")


async def _owner_with_key(name: str) -> tuple[Any, int, dict[str, Any]]:
    result = await register()
    owner = user_actor(decode_access_token(result["access_token"]), "owner")
    org_id = result["organization_id"]
    key = await run(CreateApiKey, {"name": name, "role": "agent"}, actor=owner, org=org_id)
    return owner, org_id, key


async def _attempt(action: Any, key_id: int, owner: Any, org_id: int) -> Any:
    try:
        return await run(action, {"id": key_id}, actor=owner, org=org_id)
    except NotFound as refused:
        return refused


async def _race(*attempts: Any) -> list[Any]:
    return list(await asyncio.wait_for(asyncio.gather(*attempts), timeout=20))


async def test_concurrent_rotates_replace_the_key_once(database: Database) -> None:
    owner, org_id, key = await _owner_with_key("ci")

    results = await _race(*(_attempt(RotateApiKey, key["id"], owner, org_id) for _ in range(3)))

    winners: list[dict[str, Any]] = [r for r in results if isinstance(r, dict)]
    losers = [r for r in results if isinstance(r, NotFound)]
    assert (len(winners), len(losers)) == (1, 2), results
    async with context(actor=SYSTEM, org=None):
        live = await ApiKey.where(organization_id=org_id).get()
    assert [(row.id, row.name) for row in live] == [(winners[0]["id"], "ci")]


async def test_concurrent_revoke_and_rotate_act_once(database: Database) -> None:
    owner, org_id, key = await _owner_with_key("ci")

    results = await _race(
        _attempt(RevokeApiKey, key["id"], owner, org_id),
        _attempt(RotateApiKey, key["id"], owner, org_id),
    )

    revoked, rotated = results
    assert [isinstance(r, NotFound) for r in results].count(True) == 1, results
    async with context(actor=SYSTEM, org=None):
        live = await ApiKey.where(organization_id=org_id).get()
    if revoked == {"ok": True}:
        assert live == []
    else:
        assert isinstance(rotated, dict)
        assert [(row.id, row.name) for row in live] == [(rotated["id"], "ci")]


async def test_concurrent_revokes_succeed_once(database: Database) -> None:
    owner, org_id, key = await _owner_with_key("ci")

    results = await _race(*(_attempt(RevokeApiKey, key["id"], owner, org_id) for _ in range(3)))

    assert [r for r in results if r == {"ok": True}] == [{"ok": True}], results
    assert len([r for r in results if isinstance(r, NotFound)]) == 2, results
    async with context(actor=SYSTEM, org=None):
        entries = await AuditEntry.where(action="revoke_api_key").get()
        assert await ApiKey.where(organization_id=org_id).get() == []
    assert sorted(e.outcome for e in entries).count("succeeded") == 1
