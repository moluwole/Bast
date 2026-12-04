"""Who may do what in the shop (see README.md for the table).

Roles are per organization. `owner` comes from registering (and `admin` is Bast's other managing
role); `manager` and `clerk` are the shop's own roles, granted by an owner or admin through an
invitation or an API key. A policy gets the actor and, for actions about a record, that record
(loaded within the caller's organization, so it is never another organization's).
"""

from typing import Any

from bast import Actor, Query, policy, scope

from .models import Order

OWNERS = ("owner", "admin")
STAFF = (*OWNERS, "manager", "clerk")
CLERK_ORDER_LIMIT = 1000


def has_any(actor: Actor, roles: tuple[str, ...]) -> bool:
    return any(actor.has_role(role) for role in roles)


def is_staff(actor: Actor, record: Any | None = None) -> bool:
    """Anyone working in the shop: every role above."""
    return has_any(actor, STAFF)


def is_owner(actor: Actor, record: Any | None = None) -> bool:
    return has_any(actor, OWNERS)


policy("customers.list")(is_staff)
policy("customers.get")(is_staff)
policy("customers.create")(is_staff)
policy("customers.import")(is_owner)  # a bulk import, run later by a worker: owners and admins

policy("orders.list")(is_staff)
policy("orders.get")(is_staff)
policy("orders.create")(is_staff)  # `create_order` and `Checkout`
policy("orders.update")(is_owner)  # a raw edit (customer, total; never status): owners only


@policy("orders.approve")
def can_approve(actor: Actor, order: Order | None) -> bool:
    """Managers approve orders that are still pending."""
    return actor.has_role("manager") and order is not None and order.status == "pending"


@scope(Order)
def clerks_see_small_orders(actor: Actor, query: Query[Order]) -> Query[Order]:
    """A clerk sees (lists, reads, acts on) only orders below the clerk limit."""
    if actor.has_role("clerk") and not has_any(actor, ("owner", "admin", "manager")):
        return query.where(total__lt=CLERK_ORDER_LIMIT)
    return query
