"""Rungs 3-5: staff list orders, managers approve pending ones (roles are app-wide at rung 3 and per
organization from rung 4: the same policy reads `actor.has_role` either way)."""

from bast import Actor, policy
from bench.ladder.common import MANAGER_ROLE, STAFF_ROLES

from .shop_models import Order


@policy("orders.list")
def is_staff(actor: Actor, record: object | None = None) -> bool:
    return any(actor.has_role(role) for role in STAFF_ROLES)


@policy("orders.approve")
def can_approve(actor: Actor, order: Order | None) -> bool:
    return actor.has_role(MANAGER_ROLE) and order is not None and order.status == "pending"
