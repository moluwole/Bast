"""Built-in auth policies, registered when `bast.auth` is imported.

An app may replace these with its own (`@bast.policy("members.invite")`); one that does not keeps "owner or admin":

- "members.invite": invite someone to the current organization, and resend, edit or cancel an invitation.
- "members.manage": list, remove, suspend and reinstate its members, and list its invitations.
- "api_keys.create": create API keys for the current organization (without `organizations`: global keys, for global
  owners and admins).
- "api_keys.manage": list, revoke and rotate its API keys (without `organizations`: every key).
- "roles.assign": assign app-wide roles (apps without `organizations`).

Two more say how far a caller those let in may go. An app may replace them too:

- "roles.grant" (the record is the role's name, a `str`): may the actor hand out this role? Asked by an invitation,
  a resend, an edit (about both roles), a cancel, a new, rotated or revoked API key, and an assigned role. See `may_grant`.
- "members.act_on" (the record is the `Membership`): may the actor remove, suspend or reinstate this member? See
  `may_act_on`.

Bast's own rules about owners are not policies and hold whatever an app's say: only an owner grants the owner role,
removes an owner, or revokes or rotates an owner's key; an owner is never suspended.

Fixed, like "public":

- "email.verified": a live user whose email is verified (see `is_verified`); system actors pass, anonymous and API keys do not.
"""

from typing import Any

from sqlalchemy import select

from bast._context import Actor, current_context
from bast.auth.actions import user_id_of
from bast.auth.models import User, account_columns, account_live
from bast.errors import PolicyDenied
from bast.policies import register_builtin, register_default

MANAGER_ROLES = ("owner", "admin")


def is_manager(actor: Actor, record: Any | None = None) -> bool:
    """The actor is an owner or admin in the organization it acts in (app-wide without organizations)."""
    return any(actor.has_role(role) for role in MANAGER_ROLES)


def may_grant(actor: Actor, role: Any) -> bool:
    """The default "roles.grant": an owner or admin grants any role, anyone else only a role they hold.

    Bast does not know how an app ranks its own roles, so the caller's own is the only one it can tell is not above
    them."""
    if is_manager(actor) or actor.has_role(role):
        return True
    raise PolicyDenied("Your role cannot grant this role")


def may_act_on(actor: Actor, membership: Any) -> bool:
    """The default "members.act_on": an owner or admin acts on any member, anyone else only on one with a role they
    hold (as `may_grant`)."""
    if is_manager(actor) or actor.has_role(membership.role):
        return True
    raise PolicyDenied("Your role cannot act on this member")


async def is_verified(actor: Actor, record: Any | None = None) -> bool:
    """The actor is a user whose email counts as verified (one query by id), or a system actor.

    Anonymous and API-key actors are not: verification is a property of a user account, and an account that is
    inactive or soft-deleted (`account_live`) is not either. A user whose
    `email_verified` is NULL (from before verification) counts as verified; only an explicit False does not.
    Reads on the current context's session, so call it inside an action or `bast.context()`.
    """
    if actor.type == "system":
        return True
    user_id = user_id_of(actor)
    if user_id is None:
        return False
    table = User.__table__
    statement = select(*account_columns(table), table.c.email_verified).where(table.c.id == user_id)
    row = (await current_context().session.execute(statement)).first()
    return row is not None and account_live(row) and row.email_verified is not False


register_default("members.invite", is_manager)
register_default("members.manage", is_manager)
register_default("api_keys.create", is_manager)
register_default("api_keys.manage", is_manager)
register_default("roles.assign", is_manager)
register_default("roles.grant", may_grant)
register_default("members.act_on", may_act_on)
register_builtin("email.verified", is_verified)
