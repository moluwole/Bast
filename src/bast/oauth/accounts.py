"""Whether an OAuth connection's account may still act: the check refresh runs, and the MCP caller step
(`bast.oauth.step`) runs joined to the token (`account_from`).

One query joins the connection to its user and, with `organizations`, to the user's membership in the
connection's organization (else to the user's app-wide roles). The rules are the ones every other credential
follows (`account_live`, `live_membership`, `allowed_role`). The account may act when:

- the connection and its user exist and the user is active and not soft-deleted;
- with `organizations`: the user has an active, live membership in the connection's organization, itself live,
  created no later than the connection, and the app's membership check (`Bast(membership_check=...)`) passes. A
  person who left the organization, or left and rejoined after approving, must approve the client again:
  rejoining does not revive a connection made under the old membership.
- without `organizations`: a live user is enough (app-wide roles may be empty).

This module also deletes a person's connections (`delete_user_connections`) and counts them (`live_connections`).
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import ColumnElement, FromClause, and_, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from bast._context import Context
from bast.auth.actions import REVOKE_BATCH
from bast.auth.models import User, UserRole
from bast.auth.request import account_columns, account_live
from bast.hooks import get_hooks
from bast.oauth.models import OAuthConnection, OAuthRequest, OAuthToken

__all__ = [
    "ConnectionAccount",
    "account_from",
    "connection_account",
    "delete_connections",
    "delete_tokens",
    "delete_user_connections",
    "live_connections",
]


@dataclass(frozen=True)
class ConnectionAccount:
    """A connection whose account may act, with what a caller needs."""

    connection_id: int
    user_id: int
    organization_id: int | None
    """None without `organizations`."""
    client_id: str
    client_name: str
    roles: frozenset[str]
    """The membership's role (with `organizations`, exactly one), else the user's app-wide roles."""


def account_from(start: FromClause, *, with_organizations: bool) -> tuple[FromClause, list[ColumnElement[Any]]]:
    """`start` (the connections table, or a join that contains it) joined to the connection's user and, with
    `organizations`, outer-joined to the user's live membership in the connection's organization created no
    later than the connection (else to the user's app-wide roles); with the columns the account rules read:
    `user_id`, `client_id`, `client_name`, `account_live`'s, `role` (None when nothing qualifies) and, with
    `organizations`, `organization_id`. A row per app-wide role without `organizations`."""
    connections, users = OAuthConnection.__table__, User.__table__
    joined = start.join(users, users.c.id == connections.c.user_id)
    columns: list[ColumnElement[Any]] = [
        connections.c.user_id, connections.c.client_id, connections.c.client_name, *account_columns(users)
    ]
    if with_organizations:
        from bast.models import registry
        from bast.organizations.models import Membership
        from bast.organizations.request import live_membership, live_membership_join

        memberships = Membership.__table__
        joined = joined.outerjoin(
            live_membership_join(memberships, registry.models["Organization"].__table__),
            and_(
                memberships.c.user_id == connections.c.user_id,
                memberships.c.organization_id == connections.c.organization_id,
                memberships.c.created_at <= connections.c.created_at,
                live_membership(memberships),
            ),
        )
        return joined, [*columns, memberships.c.role, connections.c.organization_id]
    user_roles = UserRole.__table__
    joined = joined.outerjoin(user_roles, user_roles.c.user_id == connections.c.user_id)
    return joined, [*columns, user_roles.c.role]


async def connection_account(session: AsyncSession, connection_id: int) -> ConnectionAccount | None:
    """The connection's account, if it may act (module docstring); None if the connection is gone, the user
    is gone, inactive or soft-deleted, or (with `organizations`) no membership qualifies or the app's membership
    check refuses it. One query on `session`, and what that check runs."""
    connections = OAuthConnection.__table__
    with_organizations = "organizations" in get_hooks().features
    joined, columns = account_from(connections, with_organizations=with_organizations)
    rows = (await session.execute(select(*columns).select_from(joined).where(connections.c.id == connection_id))).all()
    if not rows or not account_live(rows[0]):
        return None
    roles = frozenset(row.role for row in rows if row.role is not None)
    first = rows[0]
    if with_organizations:
        from bast.organizations.request import allowed_role

        if await allowed_role(first.user_id, first.organization_id, first.role) is None:
            return None
    return ConnectionAccount(
        connection_id=connection_id,
        user_id=first.user_id,
        organization_id=first.organization_id if with_organizations else None,
        client_id=first.client_id,
        client_name=first.client_name,
        roles=roles,
    )


async def delete_tokens(session: AsyncSession, *conditions: ColumnElement[bool]) -> None:
    """Delete the tokens that meet `conditions`: found first, then deleted by primary key, REVOKE_BATCH to a
    statement (a delete through `connection_id`'s index would lock the gaps a concurrent insert needs on MariaDB)."""
    tokens = OAuthToken.__table__
    ids = list((await session.execute(select(tokens.c.id).where(*conditions).order_by(tokens.c.id))).scalars())
    for start in range(0, len(ids), REVOKE_BATCH):
        await session.execute(delete(tokens).where(tokens.c.id.in_(ids[start : start + REVOKE_BATCH])))


async def delete_connections(session: AsyncSession, connection_ids: Sequence[int]) -> None:
    """Delete these connections and their tokens (idempotent), REVOKE_BATCH to a statement. A token that a refresh
    running at the same time adds goes with its connection (the foreign key's ON DELETE CASCADE)."""
    tokens, connections = OAuthToken.__table__, OAuthConnection.__table__
    for start in range(0, len(connection_ids), REVOKE_BATCH):
        batch = connection_ids[start : start + REVOKE_BATCH]
        await delete_tokens(session, tokens.c.connection_id.in_(batch))
        await session.execute(delete(connections).where(connections.c.id.in_(batch)))


async def _connection_ids(ctx: Context, user_id: int, organization_id: int | None) -> list[int]:
    connections = OAuthConnection.__table__
    found = select(connections.c.id).where(connections.c.user_id == user_id)
    if organization_id is not None:
        found = found.where(connections.c.organization_id == organization_id)
    return list((await ctx.session.execute(found.order_by(connections.c.id))).scalars())


async def _open_codes(user_id: int, organization_id: int | None, lock: Literal["no", "wait", "skip"]) -> list[OAuthRequest]:
    """The requests `user_id` approved (in `organization_id`; None: in an app without `organizations`) whose code was not
    exchanged yet and has not expired. `lock`: locked until the action ends, those another transaction has locked waited
    for ("wait") or left out ("skip")."""
    now = datetime.now(UTC)
    found = OAuthRequest.where(user_id=user_id, organization_id=organization_id, used_at=None, code_expires_at__gt=now)
    return await (found if lock == "no" else found.for_update(skip_locked=lock == "skip")).get()


async def delete_user_connections(ctx: Context, user_id: int, organization_id: int | None = None) -> None:
    """Delete `user_id`'s OAuth connections (in `organization_id` only, when given), their tokens, and the approved
    codes not exchanged yet (a person who is back within a code's minute must approve again), in the current action.
    Used beside `bast.mcp.tokens.delete_user_tokens`, and for the same events."""
    # The connections, then the codes: the order in which an approval locks them.
    await delete_connections(ctx.session, await _connection_ids(ctx, user_id, organization_id))
    # A code being exchanged at this moment is skipped, not waited for (the exchange may be waiting for a row this
    # action holds): the account check refuses the connection it makes.
    requests = OAuthRequest.__table__
    places: list[int | None] = [organization_id]
    if organization_id is None:
        approved = select(requests.c.organization_id).where(requests.c.user_id == user_id, requests.c.used_at.is_(None))
        places = list((await ctx.session.execute(approved.distinct())).scalars())
    ids = [code.id for place in places for code in await _open_codes(user_id, place, "skip")]
    for start in range(0, len(ids), REVOKE_BATCH):
        await ctx.session.execute(delete(requests).where(requests.c.id.in_(ids[start : start + REVOKE_BATCH])))


async def live_connections(ctx: Context, user_id: int, organization_id: int | None, *, lock: bool) -> int:
    """How many live connections `user_id` has (in `organization_id`, when given), and approved codes that can still
    become one, after deleting the dead connections: those whose every token has expired, which no client can use or
    refresh again. Exact while the
    user's row is locked (`bast.auth.actions.locked_user_first`).

    On MySQL and MariaDB a plain read sees the database as it was at the transaction's first plain read. Where that came
    before the lock (`locked_user_first` gave False), it misses what the approval or exchange ahead of this one did: pass
    `lock=True`, which counts with locking reads. Only then, since those may also wait for other people's rows (MariaDB
    reads a small table whole), and only after the action has written its own request (they lock the gaps beside the
    person's index entries too)."""
    ids = await _connection_ids(ctx, user_id, organization_id)
    connections, tokens = OAuthConnection.__table__, OAuthToken.__table__
    if ids:
        mine = [connections.c.user_id == user_id]
        if organization_id is not None:
            mine.append(connections.c.organization_id == organization_id)
        usable = select(tokens.c.connection_id).join(connections, connections.c.id == tokens.c.connection_id)
        usable = usable.where(*mine, tokens.c.expires_at > datetime.now(UTC)).distinct()
        live = set((await ctx.session.execute(usable)).scalars())
        await delete_connections(ctx.session, [each for each in ids if each not in live])
    place = {} if organization_id is None else {"organization_id": organization_id}
    held = OAuthConnection.where(user_id=user_id, **place)
    kept = len(await (held.for_update() if lock else held).get())
    return kept + len(await _open_codes(user_id, organization_id, "wait" if lock else "no"))
