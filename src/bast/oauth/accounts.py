"""Whether an OAuth connection's account may still act: the check refresh runs, and the MCP caller step will.

One query joins the connection to its user and, with `organizations`, to the user's membership in the
connection's organization (else to the user's app-wide roles). The account may act when:

- the connection and its user exist and the user is active;
- with `organizations`: the user has a membership in the connection's organization created no later than
  the connection. A person who left the organization, or left and rejoined after approving, must approve
  the client again: rejoining does not revive a connection made under the old membership.
- without `organizations`: an active user is enough (app-wide roles may be empty).
"""

from dataclasses import dataclass

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from bast.auth.models import User, UserRole
from bast.hooks import get_hooks
from bast.oauth.models import OAuthConnection

__all__ = ["ConnectionAccount", "connection_account"]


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


async def connection_account(session: AsyncSession, connection_id: int) -> ConnectionAccount | None:
    """The connection's account, if it may act (module docstring); None if the connection is gone, the user
    is gone or inactive, or (with `organizations`) no membership qualifies. One query on `session`."""
    connections, users = OAuthConnection.__table__, User.__table__
    with_organizations = "organizations" in get_hooks().features
    if with_organizations:
        from bast.organizations.models import Membership

        memberships = Membership.__table__
        organization_id = connections.c.organization_id
        role = memberships.c.role
        joined = connections.join(users, users.c.id == connections.c.user_id).outerjoin(
            memberships,
            and_(
                memberships.c.user_id == connections.c.user_id,
                memberships.c.organization_id == connections.c.organization_id,
                memberships.c.created_at <= connections.c.created_at,
            ),
        )
    else:
        user_roles = UserRole.__table__
        organization_id = None
        role = user_roles.c.role
        joined = connections.join(users, users.c.id == connections.c.user_id).outerjoin(
            user_roles, user_roles.c.user_id == connections.c.user_id
        )
    columns = [connections.c.user_id, connections.c.client_id, connections.c.client_name, users.c.is_active, role]
    if organization_id is not None:
        columns.append(organization_id)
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
