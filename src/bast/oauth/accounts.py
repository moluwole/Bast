"""Whether an OAuth connection's account may still act: the check refresh runs, and the MCP caller step
(`bast.oauth.step`) runs joined to the token (`account_from`).

One query joins the connection to its user and, with `organizations`, to the user's membership in the
connection's organization (else to the user's app-wide roles). The account may act when:

- the connection and its user exist and the user is active;
- with `organizations`: the user has a membership in the connection's organization created no later than
  the connection. A person who left the organization, or left and rejoined after approving, must approve
  the client again: rejoining does not revive a connection made under the old membership.
- without `organizations`: an active user is enough (app-wide roles may be empty).
"""

from dataclasses import dataclass
from typing import Any

from sqlalchemy import ColumnElement, FromClause, and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from bast.auth.models import User, UserRole
from bast.hooks import get_hooks
from bast.oauth.models import OAuthConnection

__all__ = ["ConnectionAccount", "account_from", "connection_account"]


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
    `organizations`, outer-joined to the user's membership in the connection's organization created no later
    than the connection (else to the user's app-wide roles); with the columns the account rules read:
    `user_id`, `client_id`, `client_name`, `is_active`, `role` (None when nothing qualifies) and, with
    `organizations`, `organization_id`. A row per app-wide role without `organizations`."""
    connections, users = OAuthConnection.__table__, User.__table__
    joined = start.join(users, users.c.id == connections.c.user_id)
    columns: list[ColumnElement[Any]] = [
        connections.c.user_id, connections.c.client_id, connections.c.client_name, users.c.is_active
    ]
    if with_organizations:
        from bast.organizations.models import Membership

        memberships = Membership.__table__
        joined = joined.outerjoin(
            memberships,
            and_(
                memberships.c.user_id == connections.c.user_id,
                memberships.c.organization_id == connections.c.organization_id,
                memberships.c.created_at <= connections.c.created_at,
            ),
        )
        return joined, [*columns, memberships.c.role, connections.c.organization_id]
    user_roles = UserRole.__table__
    joined = joined.outerjoin(user_roles, user_roles.c.user_id == connections.c.user_id)
    return joined, [*columns, user_roles.c.role]


async def connection_account(session: AsyncSession, connection_id: int) -> ConnectionAccount | None:
    """The connection's account, if it may act (module docstring); None if the connection is gone, the user
    is gone or inactive, or (with `organizations`) no membership qualifies. One query on `session`."""
    connections = OAuthConnection.__table__
    with_organizations = "organizations" in get_hooks().features
    joined, columns = account_from(connections, with_organizations=with_organizations)
    rows = (await session.execute(select(*columns).select_from(joined).where(connections.c.id == connection_id))).all()
    if not rows or not rows[0].is_active:
        return None
    roles = frozenset(row.role for row in rows if row.role is not None)
    if with_organizations and not roles:
        return None
    first = rows[0]
    return ConnectionAccount(
        connection_id=connection_id,
        user_id=first.user_id,
        organization_id=first.organization_id if with_organizations else None,
        client_id=first.client_id,
        client_name=first.client_name,
        roles=roles,
    )
