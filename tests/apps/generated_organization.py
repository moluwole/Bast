"""Global models whose rows each belong to an organization, with the generated create and update, for
tests/organizations/test_generated_organization.py (17tnw2bwxpk).

- `Depot` belongs to one through a relation of its own name (`home`); `Permit` has a plain `organization_id` that may be
  NULL, and a public id; `Trade` belongs to two, and is held through the first (`seller`); `Locker` marks its column
  read-only; `Memo` is a tenant model, to compare with.

It declares its models itself, so it is built with the `fresh_process` fixture."""

from typing import Any
from uuid import UUID, uuid4

from bast import Model, field, policy
from bast._context import Actor
from bast.organizations.models import Organization

OPERATIONS = ["list", "get", "create", "update"]


class Depot(Model):
    title: str = field(max_length=40)
    home: Organization
    home_id: int

    class Meta:
        global_model = True
        expose = OPERATIONS
        tools = OPERATIONS


class Permit(Model):
    uid: UUID = field(unique=True, default=uuid4, read_only=True)
    title: str = field(max_length=40)
    organization_id: int | None

    class Meta:
        global_model = True
        public_id = "uid"
        expose = OPERATIONS
        tools = OPERATIONS


class Trade(Model):
    title: str = field(max_length=40)
    seller: Organization
    seller_id: int
    buyer: Organization
    buyer_id: int

    class Meta:
        global_model = True
        expose = OPERATIONS
        tools = OPERATIONS


class Locker(Model):
    title: str = field(max_length=40)
    organization_id: int = field(read_only=True)

    class Meta:
        global_model = True
        expose = OPERATIONS
        tools = OPERATIONS


class Memo(Model):
    title: str = field(max_length=40)

    class Meta:
        expose = OPERATIONS
        tools = OPERATIONS


@policy("generated_organization.anyone")
def _anyone(actor: Actor, record: Any | None) -> bool:
    return True


for _plural in ("depots", "permits", "trades", "lockers", "memos"):
    for _operation in OPERATIONS:
        policy(f"{_plural}.{_operation}")(_anyone)
