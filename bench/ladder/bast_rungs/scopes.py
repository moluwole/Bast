"""Rungs 4-5: the clerk scope."""

from bast import Actor, Query, scope
from bench.ladder.common import CLERK_ORDER_LIMIT, CLERK_ROLE, CLERK_SEES_ALL_ROLES

from .shop_models import Order


@scope(Order)
def clerks_see_small_orders(actor: Actor, query: Query[Order]) -> Query[Order]:
    """A clerk sees (lists, reads, acts on) only orders below the clerk limit."""
    if actor.has_role(CLERK_ROLE) and not any(actor.has_role(role) for role in CLERK_SEES_ALL_ROLES):
        return query.where(total__lt=CLERK_ORDER_LIMIT)
    return query
