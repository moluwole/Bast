"""The cache rung: staff list and read orders (the policies of rung 4, for `get` as well)."""

from bast import Actor, policy
from bench.ladder.common import STAFF_ROLES


@policy("orders.list")
def can_list(actor: Actor, record: object | None = None) -> bool:
    return any(actor.has_role(role) for role in STAFF_ROLES)


@policy("orders.get")
def can_get(actor: Actor, record: object | None = None) -> bool:
    return any(actor.has_role(role) for role in STAFF_ROLES)
