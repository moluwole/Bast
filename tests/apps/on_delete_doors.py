"""An app whose relations carry `on_delete` (tests/models/test_on_delete_doors.py, ticket 17tnw2bu798), built with
`auth`, `organizations` and `audit`, so its callers are real users in an organization.

- `OdrOwner`, a global parent (as a user is), deleted through every door by `delete_odr_owner`.
- `OdrNote`, a tenant child with two set_null references to the owner (the created_by and updated_by shape).
- `OdrLock`, a global child with a restrict reference to the owner.
- `OdrProject`, a tenant parent, and `OdrTask`, its tenant child with a set_null reference.

It declares its models itself, so it is built with the `fresh_process` fixture.
"""

from typing import Any

from bast import Model, field, policy
from bast._context import Actor


class OdrOwner(Model):
    name: str = field(max_length=40)

    class Meta:
        global_model = True
        expose = ["get", "delete"]
        tools = ["get", "delete"]


class OdrNote(Model):
    text: str = field(max_length=40)
    created_by: OdrOwner | None = field(on_delete="set_null")
    updated_by: OdrOwner | None = field(on_delete="set_null")


class OdrLock(Model):
    label: str = field(max_length=40)
    owner: OdrOwner | None = field(on_delete="restrict")

    class Meta:
        global_model = True


class OdrProject(Model):
    name: str = field(max_length=40)

    class Meta:
        expose = ["get", "delete"]
        tools = ["get", "delete"]


class OdrTask(Model):
    name: str = field(max_length=40)
    project: OdrProject | None = field(on_delete="set_null")


def _user(actor: Actor, record: Any | None) -> bool:
    return actor.type == "user"


for _name in ("odr_owners.get", "odr_owners.delete", "odr_projects.get", "odr_projects.delete"):
    policy(_name)(_user)
