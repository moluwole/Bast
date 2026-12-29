"""Global models whose rows each belong to an organization, and the links between them, for
tests/organizations/test_owned_links.py (17tnw2bwgmt).

- `Crane` belongs to an organization, or to none, and links to each kind of row: a `Dock` (owned through a relation of its
  own name, `home`), a `Pier` (owned or of no organization, with a public id), a `Memo` (a tenant model), a `Country` (of no
  organization at all) and another `Crane`.
- `Sign` belongs to no organization and links to a `Dock` and a `Pier`.
- `Boat` belongs to an organization, or to none, through a relation (`owner`), and links to a `Dock` and another
  `Boat`.

It declares its models itself, so it is built with the `fresh_process` fixture."""

from typing import Any
from uuid import UUID, uuid4

from bast import Model, field, policy
from bast._context import Actor
from bast.models.soft_delete import SoftDelete
from bast.organizations.models import Organization


class Country(Model):
    title: str = field(max_length=40)

    class Meta:
        global_model = True


class Dock(SoftDelete, Model):
    title: str = field(max_length=40)
    home: Organization
    home_id: int

    class Meta:
        global_model = True


class Pier(Model):
    uid: UUID = field(unique=True, default=uuid4, read_only=True)
    title: str = field(max_length=40)
    organization_id: int | None

    class Meta:
        global_model = True
        public_id = "uid"


class Memo(Model):
    title: str = field(max_length=40)


class Crane(Model):
    title: str = field(max_length=40)
    organization_id: int | None
    dock: Dock | None
    dock_id: int | None
    pier: Pier | None
    pier_id: int | None
    memo: Memo | None
    memo_id: int | None
    country: Country | None
    country_id: int | None
    twin: "Crane | None"
    twin_id: int | None

    class Meta:
        global_model = True
        expose = ["create", "update"]
        tools = ["create", "update"]


class Boat(Model):
    title: str = field(max_length=40)
    owner: Organization | None
    owner_id: int | None
    dock: Dock | None
    dock_id: int | None
    twin: "Boat | None"
    twin_id: int | None

    class Meta:
        global_model = True
        expose = ["create", "update"]
        tools = ["create", "update"]


class Sign(Model):
    title: str = field(max_length=40)
    dock: Dock | None
    dock_id: int | None
    pier: Pier | None
    pier_id: int | None

    class Meta:
        global_model = True
        expose = ["create", "update"]
        tools = ["create", "update"]


@policy("boats.create")
@policy("boats.update")
@policy("cranes.create")
@policy("cranes.update")
@policy("signs.create")
@policy("signs.update")
def _anyone(actor: Actor, record: Any | None) -> bool:
    return True
