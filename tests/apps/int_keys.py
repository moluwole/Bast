"""Tenant models for the start-up check of 64-bit `int` fields shown as GraphQL `Int`
(tests/test_graphql_scalars.py): `Crate` belongs to a `Rack`, so it has the generated `id` and `organization_id`
and a `rack_id` key, and declares one plain `count: int`, the only field the check names.

- `Unserved` declares a plain `int` but is exposed on no door, so its type is not in the GraphQL schema.
- `Secret` hides its plain `int`, so the field is not in its GraphQL type."""

from typing import Any

from bast import Model, field, policy
from bast._context import Actor


class Rack(Model):
    label: str = field(max_length=80)

    class Meta:
        expose = ["list", "get"]


class Crate(Model):
    rack: Rack
    rack_id: int
    count: int = 0

    class Meta:
        expose = ["list", "get"]


class Secret(Model):
    pin: int = field(hidden=True, default=0)

    class Meta:
        expose = ["list"]


class Unserved(Model):
    unseen: int = 0

    class Meta:
        expose = []


def _anyone(actor: Actor, record: Any | None) -> bool:
    return True


for _name in ("racks", "crates", "secrets"):
    for _op in ("list", "get"):
        policy(f"{_name}.{_op}")(_anyone)
