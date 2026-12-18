"""A small app (`database`, `mcp`, `realtime`) with two soft-delete models served on every door, for
tests/test_soft_delete_doors.py: `Card`, named by its id, and `Badge`, named by a UUID public id. Each has every
CRUD operation, as an MCP tool too, and every policy lets anyone in.

It declares its models itself, so it is built with the `fresh_process` fixture.
"""

from typing import Any
from uuid import UUID, uuid4

from bast import SoftDelete, field, policy
from bast._context import Actor

OPERATIONS = ["list", "get", "create", "update", "delete"]


class Card(SoftDelete):
    name: str = field(max_length=40)

    class Meta:
        global_model = True
        expose = OPERATIONS
        tools = OPERATIONS


class Badge(SoftDelete):
    uid: UUID = field(unique=True, default=uuid4, read_only=True)
    name: str = field(max_length=40)

    class Meta:
        global_model = True
        public_id = "uid"
        expose = OPERATIONS
        tools = OPERATIONS


def _anyone(actor: Actor, record: Any | None) -> bool:
    return True


for _plural in ("cards", "badges"):
    for _op in OPERATIONS:
        policy(f"{_plural}.{_op}")(_anyone)
