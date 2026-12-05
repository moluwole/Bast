"""Built-in auth policies. Registered when `bast.auth` is imported; like "public", they are always present.

- "members.invite": owners and admins of the current organization may invite members.
- "api_keys.create": owners and admins of the current organization may create API keys (without
  `organizations`: global owners and admins create global keys).
- "api_keys.manage": owners and admins of the current organization may list, revoke and rotate its
  API keys (without `organizations`: global owners and admins manage every key).
- "roles.assign": global owners and admins may assign app-wide roles (apps without `organizations`).
"""

from typing import Any

from bast._context import Actor
from bast.policies import register_builtin

MANAGER_ROLES = ("owner", "admin")


def is_manager(actor: Actor, record: Any | None = None) -> bool:
    """The actor is an owner or admin in the organization it acts in (app-wide without organizations)."""
    return any(actor.has_role(role) for role in MANAGER_ROLES)


register_builtin("members.invite", is_manager)
register_builtin("api_keys.create", is_manager)
register_builtin("api_keys.manage", is_manager)
register_builtin("roles.assign", is_manager)
