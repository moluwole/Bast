"""Built-in auth policies. Registered when `bast.auth` is imported; like "public", they are always present.

- "members.invite": owners and admins of the current organization may invite members.
- "members.manage": owners and admins of the current organization may list and remove its members.
- "api_keys.create": owners and admins of the current organization may create API keys (without
  `organizations`: global owners and admins create global keys).
- "api_keys.manage": owners and admins of the current organization may list, revoke and rotate its
  API keys (without `organizations`: global owners and admins manage every key).
- "email.verified": a user whose email is verified (see `is_verified`); system actors pass, anonymous and API keys do not.
- "roles.assign": global owners and admins may assign app-wide roles (apps without `organizations`).
"""

from typing import Any

from sqlalchemy import select

from bast._context import Actor, current_context
from bast.auth.actions import user_id_of
from bast.auth.models import User
from bast.policies import register_builtin

MANAGER_ROLES = ("owner", "admin")


def is_manager(actor: Actor, record: Any | None = None) -> bool:
    """The actor is an owner or admin in the organization it acts in (app-wide without organizations)."""
    return any(actor.has_role(role) for role in MANAGER_ROLES)


async def is_verified(actor: Actor, record: Any | None = None) -> bool:
    """The actor is a user whose email counts as verified (one query by id), or a system actor.

    Anonymous and API-key actors are not: verification is a property of a user account. A user whose
    `email_verified` is NULL (from before verification) counts as verified; only an explicit False does not.
    Reads on the current context's session, so call it inside an action or `bast.context()`.
    """
    if actor.type == "system":
        return True
    user_id = user_id_of(actor)
    if user_id is None:
        return False
    table = User.__table__
    result = await current_context().session.execute(select(table.c.email_verified).where(table.c.id == user_id))
    row = result.first()
    return row is not None and row[0] is not False


register_builtin("members.invite", is_manager)
register_builtin("members.manage", is_manager)
register_builtin("api_keys.create", is_manager)
register_builtin("api_keys.manage", is_manager)
register_builtin("roles.assign", is_manager)
register_builtin("email.verified", is_verified)
