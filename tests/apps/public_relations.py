"""Per-model public ids (`Meta.public_id`) in an app without the app-wide setting, for
tests/public_ids/test_relations.py: built with `database` and `auth` only, so nothing is a tenant.

- `Shelf`, named by a slug (`Meta.public_id = "slug"`: a str public id), with every CRUD operation.
- `Book`, named by a UUID (`uid`), belonging to a shelf, with every CRUD operation: its `shelf_id` input,
  output and list filter are the shelf's slug.
- `Note`, with no public id: its id stays its primary key. It may belong to a shelf, whose public id its
  `shelf_id` input, output and filter then take: no shelf's primary key reaches a client through it.

Every policy lets anyone in. It declares its models itself, so it is built with the `fresh_process` fixture.
"""

from typing import Any
from uuid import UUID, uuid4

from bast import Model, field, policy
from bast._context import Actor


class Shelf(Model):
    slug: str = field(max_length=40, unique=True, read_only=True, default=lambda: uuid4().hex)
    label: str = field(max_length=80)

    class Meta:
        public_id = "slug"
        plural = "shelves"
        expose = ["list", "get", "create", "update", "delete"]


class Book(Model):
    uid: UUID = field(unique=True, default=uuid4, read_only=True)
    title: str = field(max_length=80)
    shelf: Shelf
    shelf_id: int

    class Meta:
        public_id = "uid"
        expose = ["list", "get", "create", "update", "delete"]


class Note(Model):
    text: str = field(max_length=80)
    shelf: Shelf | None
    shelf_id: int | None

    class Meta:
        expose = ["list", "get", "create", "update"]


def _anyone(actor: Actor, record: Any | None) -> bool:
    return True


for _name in ("shelves", "books", "notes"):
    for _op in ("list", "get", "create", "update", "delete"):
        policy(f"{_name}.{_op}")(_anyone)
