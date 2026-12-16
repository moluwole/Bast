"""Tenant models whose belongs-to is a create and update input, for tests/public_ids/test_cross_organization.py:
a member names another organization's rack by its public id, and is told what an unknown id is told.

- `Rack`, an organization's row, with list, get and create.
- `Crate`, an organization's row belonging to a rack, with list, get, create and update: its `rack_id` input and
  list filter take the rack's public id.

Every policy lets in anyone acting in an organization. It declares its models itself, so it is built with the
`fresh_process` fixture.
"""

from typing import Any

from bast import Model, field, policy
from bast._context import Actor


class Rack(Model):
    label: str = field(max_length=80)

    class Meta:
        expose = ["list", "get", "create"]


class Crate(Model):
    title: str = field(max_length=80)
    rack: Rack
    rack_id: int

    class Meta:
        expose = ["list", "get", "create", "update"]


def _member(actor: Actor, record: Any | None) -> bool:
    return bool(actor.roles)


for _name in ("racks", "crates"):
    for _op in ("list", "get", "create", "update"):
        policy(f"{_name}.{_op}")(_member)
